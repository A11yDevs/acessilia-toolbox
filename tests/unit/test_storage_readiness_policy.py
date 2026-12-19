"""Write readiness follows the effective store, policy and cached evaluation."""

import asyncio
import errno
import time
from dataclasses import FrozenInstanceError
from io import BytesIO
from pathlib import Path
from unittest.mock import Mock

import pytest
from botocore import exceptions as sdk
from tests.fixtures.storage import s3_store

from acessilia_toolbox.core.errors import ConfigurationError, ProviderUnavailableError
from acessilia_toolbox.providers import storage
from acessilia_toolbox.providers.storage import (
    FailoverArtifactStore,
    FilesystemArtifactStore,
    storage_readiness,
    storage_ready,
)


@pytest.fixture(autouse=True)
def isolated_probe_cache(monkeypatch):
    monkeypatch.setattr(storage, "_STORAGE_READY_CACHE", {})


def test_readiness_clock_override_does_not_freeze_runtime_timeouts(monkeypatch):
    runtime_clock = time.monotonic
    monkeypatch.setattr(storage, "_monotonic", lambda: 100.0)
    assert storage._monotonic() == 100.0
    assert time.monotonic is runtime_clock

    async def timed_wait():
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(asyncio.Event().wait(), timeout=0.01)

    asyncio.run(timed_wait())


@pytest.mark.parametrize("mode", ["disabled", "local", "shared"])
@pytest.mark.parametrize("write", ["put", "put_stream"])
def test_writable_primary_readiness_agrees_with_both_write_methods(mode, write, caplog):
    primary, fallback = s3_store(), s3_store()
    store = FailoverArtifactStore(primary, fallback, fallback_mode=mode)

    result = storage_readiness(store)

    assert result.ready is True
    assert result.write_backend == "s3"
    assert result.fallback_mode == mode
    assert result.unavailability_code is None
    assert "readiness is served by fallback" not in caplog.text
    payload = b"bytes" if write == "put" else BytesIO(b"stream")
    assert getattr(store, write)(payload).storage_backend == "s3"
    assert fallback._client.put_calls == 0


@pytest.mark.parametrize("mode", ["disabled", "local", "shared"])
def test_permanent_primary_failure_is_not_masked_by_a_writable_fallback(mode, caplog):
    primary, fallback = s3_store(), s3_store()
    existing = fallback.put(b"already in backup", filename="backup.txt")
    primary._client.writable = False
    store = FailoverArtifactStore(primary, fallback, fallback_mode=mode)

    result = storage_readiness(store)

    assert result.ready is False
    assert result.write_backend is None
    assert result.fallback_mode == mode
    assert result.unavailability_code == "write_unavailable"
    assert storage_ready(store) is False
    assert fallback._client.head_calls == 0
    assert fallback._client.put_calls == 1  # The fixture object only.
    assert "readiness is served by fallback" not in caplog.text

    for write, payload in [(store.put, b"bytes"), (store.put_stream, BytesIO(b"stream"))]:
        with pytest.raises(ConfigurationError):
            write(payload)
    assert fallback._client.put_calls == 1

    # Backup reads remain available in every mode, including disabled.
    assert store.get(existing.artifact_id) == b"already in backup"
    assert store.stat(existing.artifact_id).filename == "backup.txt"
    assert store.exists(existing.artifact_id)
    copied = BytesIO()
    store.copy_to(existing.artifact_id, copied, max_bytes=100)
    assert copied.getvalue() == b"already in backup"


@pytest.mark.parametrize("mode", ["disabled", "local", "shared"])
def test_generic_404_from_head_bucket_is_a_configuration_failure_without_failover(
    mode, caplog,
):
    """A bucket-level 404 means the bucket is missing/misconfigured, not a
    missing object: it must stay a permanent configuration failure and must
    never let a healthy fallback serve readiness, even though the same
    generic code means "missing object" for HeadObject/GetObject.
    """
    primary, fallback = s3_store(), s3_store()
    error = sdk.ClientError(
        {
            "Error": {"Code": "404", "Message": "Not Found"},
            "ResponseMetadata": {"HTTPStatusCode": 404},
        },
        "HeadBucket",
    )
    primary._client.head_bucket = Mock(side_effect=error)
    store = FailoverArtifactStore(primary, fallback, fallback_mode=mode)

    result = storage_readiness(store)

    assert result.ready is False
    assert result.write_backend is None
    assert result.fallback_mode == mode
    assert result.unavailability_code == "write_unavailable"
    assert fallback._client.head_calls == 0
    assert "readiness is served by fallback" not in caplog.text
    assert "kind=configuration" in caplog.text


@pytest.mark.parametrize("mode", ["disabled", "local", "shared"])
@pytest.mark.parametrize("write", ["put", "put_stream"])
def test_eligible_primary_outage_lets_a_healthy_fallback_serve_readiness(
    mode, write, caplog,
):
    primary, fallback = s3_store(), s3_store()
    primary._client.available = False
    store = FailoverArtifactStore(primary, fallback, fallback_mode=mode)
    expected = mode != "disabled"

    result = storage_readiness(store)

    assert result.ready is expected
    assert result.fallback_mode == mode
    if expected:
        assert result.write_backend == "s3"
        assert result.unavailability_code is None
        assert "readiness is served by fallback" in caplog.text
        assert fallback._client.head_calls == 1
        payload = b"bytes" if write == "put" else BytesIO(b"stream")
        assert getattr(store, write)(payload).storage_backend == "s3"
        assert fallback._client.put_calls == 2  # Probe plus the write itself.
    else:
        assert result.write_backend is None
        assert result.unavailability_code == "write_unavailable"
        assert "readiness is served by fallback" not in caplog.text
        assert fallback._client.head_calls == 0
        assert fallback._client.put_calls == 0


def test_unconfigured_and_unsupported_storage_are_unready():
    assert storage_readiness(None).unavailability_code == "not_configured"
    assert storage_ready(None) is False

    class UnsupportedStore:
        backend = "unsupported"

    result = storage_readiness(UnsupportedStore())
    assert result.ready is False
    assert result.write_backend is None
    assert result.unavailability_code == "probe_unsupported"


@pytest.mark.parametrize("mode", ["disabled", "local", "shared"])
def test_filesystem_primary_ignores_global_fallback_mode(tmp_path, monkeypatch, mode):
    monkeypatch.setenv("TOOLBOX_ARTIFACT_FALLBACK_MODE", mode)
    result = storage_readiness(FilesystemArtifactStore(tmp_path))
    assert result.ready is True
    assert result.write_backend == "filesystem"
    assert result.fallback_mode is None
    assert result.unavailability_code is None
    with pytest.raises(FrozenInstanceError):
        result.ready = False


WRITE_ERRORS = [
    pytest.param(PermissionError("denied"), True, id="permission-without-errno"),
    pytest.param(TimeoutError("timeout"), True, id="timeout-without-errno"),
    pytest.param(PermissionError(errno.EROFS, "read-only"), True, id="permission-erofs"),
    pytest.param(OSError(errno.EROFS, "read-only"), True, id="oserror-erofs"),
    pytest.param(OSError(errno.EINVAL, "invalid"), False, id="oserror-ineligible"),
]


@pytest.mark.parametrize("error,eligible", WRITE_ERRORS)
@pytest.mark.parametrize("write", ["put", "put_stream"])
def test_filesystem_write_and_readiness_share_one_eligibility_predicate(
    tmp_path, monkeypatch, error, eligible, write,
):
    primary = FilesystemArtifactStore(tmp_path / "primary")
    monkeypatch.setattr(primary, "_publish", Mock(side_effect=error))
    payload = b"bytes" if write == "put" else BytesIO(b"stream")

    if eligible:
        with pytest.raises(ProviderUnavailableError) as caught:
            getattr(primary, write)(payload)
        assert caught.value.__cause__ is error
    else:
        with pytest.raises(type(error)) as caught:
            getattr(primary, write)(payload)
        assert caught.value is error

    monkeypatch.setattr(storage.tempfile, "mkstemp", Mock(side_effect=error))
    observation = storage_readiness(FilesystemArtifactStore(tmp_path / "probe"))
    assert observation.ready is False
    assert observation.unavailability_code == "write_unavailable"
    assert observation._fallback_eligible is eligible


@pytest.mark.parametrize("mode", ["disabled", "local", "shared"])
@pytest.mark.parametrize("error,eligible", WRITE_ERRORS)
def test_filesystem_failover_uses_only_eligible_write_errors(
    tmp_path, monkeypatch, error, eligible, mode,
):
    primary = FilesystemArtifactStore(tmp_path / "primary")
    fallback = FilesystemArtifactStore(tmp_path / "fallback")
    monkeypatch.setattr(primary, "_publish", Mock(side_effect=error))
    real_mkstemp = storage.tempfile.mkstemp

    def selective_mkstemp(*args, **kwargs):
        if Path(kwargs["dir"]) == primary.root:
            raise error
        return real_mkstemp(*args, **kwargs)

    monkeypatch.setattr(storage.tempfile, "mkstemp", selective_mkstemp)
    store = FailoverArtifactStore(primary, fallback, fallback_mode=mode)
    expected = eligible and mode != "disabled"

    result = storage_readiness(store)

    assert result.ready is expected
    assert result.write_backend == ("filesystem" if expected else None)
    for write, payload in [(store.put, b"bytes"), (store.put_stream, BytesIO(b"stream"))]:
        if expected:
            assert write(payload).storage_backend == "filesystem"
        elif eligible:
            with pytest.raises(ProviderUnavailableError):
                write(payload)
        else:
            with pytest.raises(type(error)):
                write(payload)


def test_filesystem_probe_failure_is_cached_without_exposing_exception(tmp_path, monkeypatch):
    store = FilesystemArtifactStore(tmp_path)
    calls = []

    def denied(**kwargs):
        calls.append(kwargs)
        raise PermissionError("private mount path /secret is read-only")

    monkeypatch.setattr(storage.tempfile, "mkstemp", denied)
    result = storage_readiness(store)
    assert not result.ready
    assert result.unavailability_code == "write_unavailable"
    assert storage_readiness(store) is result
    assert len(calls) == 1
    assert "/secret" not in repr(result)


@pytest.mark.parametrize("mode", ["disabled", "local", "shared"])
@pytest.mark.parametrize("primary_available", [False, True])
def test_unwritable_filesystem_fallback_cannot_make_storage_ready(
    tmp_path, monkeypatch, mode, primary_available,
):
    primary = s3_store()
    primary._client.available = primary_available
    fallback = FilesystemArtifactStore(tmp_path)
    calls = []

    def denied(**kwargs):
        calls.append(kwargs)
        raise PermissionError("read-only filesystem")

    monkeypatch.setattr(storage.tempfile, "mkstemp", denied)
    result = storage_readiness(FailoverArtifactStore(primary, fallback, fallback_mode=mode))
    assert result.ready is primary_available
    assert result.write_backend == ("s3" if primary_available else None)
    assert len(calls) == int(not primary_available and mode != "disabled")


def test_repeated_s3_probes_preserve_objects_and_existing_metadata(monkeypatch):
    clock = [100.0]
    monkeypatch.setattr(storage, "_monotonic", lambda: clock[0])
    store = s3_store()
    existing = store.put(
        b"acessilia-toolbox readiness probe\n", filename="first.txt", media_type="text/plain"
    )
    before = dict(store._client.objects)
    for _ in range(3):
        assert storage_ready(store)
        clock[0] += 5.0
    assert store._client.head_calls == 3
    assert store._client.put_calls == 4  # Initial artifact plus three expired probes.
    assert store._client.objects == before
    assert store.stat(existing.artifact_id) == existing


@pytest.mark.parametrize("mode", ["disabled", "local", "shared"])
def test_failover_cache_covers_loss_recovery_and_both_backends_down(monkeypatch, mode):
    clock = [100.0]
    monkeypatch.setattr(storage, "_monotonic", lambda: clock[0])
    primary, fallback = s3_store(), s3_store()
    store = FailoverArtifactStore(primary, fallback, fallback_mode=mode)
    initial = storage_readiness(store)
    assert initial.ready

    primary._client.available = False
    clock[0] += 4.9
    assert storage_readiness(store) is initial
    assert primary._client.head_calls == 1
    clock[0] += 0.1
    outage = storage_readiness(store)
    assert outage.ready is (mode != "disabled")
    assert outage.unavailability_code == ("write_unavailable" if mode == "disabled" else None)

    primary._client.available = True
    assert storage_readiness(store) is outage
    clock[0] += 5.0
    recovered = storage_readiness(store)
    assert recovered.ready

    primary._client.available = fallback._client.available = False
    assert storage_readiness(store) is recovered
    clock[0] += 5.0
    unavailable = storage_readiness(store)
    assert not unavailable.ready
    assert unavailable.write_backend is None
    assert unavailable.unavailability_code == "write_unavailable"
    calls = (primary._client.head_calls, fallback._client.head_calls)

    primary._client.available = fallback._client.available = True
    assert storage_readiness(store) is unavailable
    assert (primary._client.head_calls, fallback._client.head_calls) == calls
    clock[0] += 5.0
    assert storage_readiness(store).ready


def test_s3_readiness_sanitizes_unexpected_probe_preparation_failures(
    monkeypatch, caplog,
):
    private = "PRIVATE_STORAGE_MARKER https://access:secret@private.test/bucket"
    primary, fallback = s3_store(), s3_store()

    def failed(_payload):
        raise TypeError(private)

    # The fingerprint is computed before the S3 exception boundary, so this
    # exercises an escape path that never reaches put_object().
    monkeypatch.setattr(storage, "fingerprint_bytes", failed)
    store = FailoverArtifactStore(primary, fallback, fallback_mode="local")

    observation = storage_readiness(store)

    assert observation.ready is False
    assert observation.unavailability_code == "write_unavailable"
    assert observation._fallback_eligible is False
    assert primary._client.head_calls == 1
    assert primary._client.put_calls == 0
    assert fallback._client.head_calls == 0
    assert fallback._client.put_calls == 0
    classified = [
        record.getMessage()
        for record in caplog.records
        if "object storage readiness failed" in record.getMessage()
    ]
    assert len(classified) == 1
    assert "TypeError" in classified[0] and "kind=internal" in classified[0]
    assert not any(record.exc_info for record in caplog.records)
    assert "private.test" not in caplog.text and "secret" not in caplog.text
