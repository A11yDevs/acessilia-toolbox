"""Write readiness follows the effective store, policy and cached evaluation."""

import asyncio
import time
from dataclasses import FrozenInstanceError
from io import BytesIO

import pytest
from tests.fixtures.storage import s3_store

from acessilia_toolbox.core.errors import ProviderUnavailableError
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
@pytest.mark.parametrize("primary_writable", [False, True])
@pytest.mark.parametrize("fallback_writable", [False, True])
def test_failover_readiness_matches_bytes_and_stream_writes(
    mode, primary_writable, fallback_writable, caplog,
):
    primary, fallback = s3_store(), s3_store()
    existing = fallback.put(b"already in backup", filename="backup.txt")
    primary._client.writable = primary_writable
    fallback._client.writable = fallback_writable
    store = FailoverArtifactStore(primary, fallback, fallback_mode=mode)
    expected = primary_writable or (mode in {"local", "shared"} and fallback_writable)

    result = storage_readiness(store)

    assert result.ready is expected
    assert result.write_backend == ("s3" if expected else None)
    assert result.fallback_mode == mode
    assert result.unavailability_code == (None if expected else "write_unavailable")
    calls = (primary._client.put_calls, fallback._client.put_calls)
    assert storage_ready(store) is expected
    assert (primary._client.put_calls, fallback._client.put_calls) == calls
    # Only a backend that can serve writes is considered after primary failure.
    assert fallback._client.head_calls == int(not primary_writable and mode != "disabled")
    if mode == "disabled":
        assert "readiness is served by fallback" not in caplog.text
    elif not primary_writable and fallback_writable:
        assert "readiness is served by fallback" in caplog.text

    for write, payload in [(store.put, b"bytes"), (store.put_stream, BytesIO(b"stream"))]:
        if expected:
            assert write(payload).size > 0
        else:
            with pytest.raises(ProviderUnavailableError):
                write(payload)

    assert store.get(existing.artifact_id) == b"already in backup"
    assert store.stat(existing.artifact_id).filename == "backup.txt"
    assert store.exists(existing.artifact_id)
    copied = BytesIO()
    store.copy_to(existing.artifact_id, copied, max_bytes=100)
    assert copied.getvalue() == b"already in backup"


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
@pytest.mark.parametrize("primary_writable", [False, True])
def test_unwritable_filesystem_fallback_cannot_make_storage_ready(
    tmp_path, monkeypatch, mode, primary_writable,
):
    primary = s3_store()
    primary._client.writable = primary_writable
    fallback = FilesystemArtifactStore(tmp_path)
    calls = []

    def denied(**kwargs):
        calls.append(kwargs)
        raise PermissionError("read-only filesystem")

    monkeypatch.setattr(storage.tempfile, "mkstemp", denied)
    result = storage_readiness(FailoverArtifactStore(primary, fallback, fallback_mode=mode))
    assert result.ready is primary_writable
    assert result.write_backend == ("s3" if primary_writable else None)
    assert len(calls) == int(not primary_writable and mode != "disabled")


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

    primary._client.writable = False
    clock[0] += 4.9
    assert storage_readiness(store) is initial
    assert primary._client.head_calls == 1
    clock[0] += 0.1
    outage = storage_readiness(store)
    assert outage.ready is (mode != "disabled")
    assert outage.unavailability_code == ("write_unavailable" if mode == "disabled" else None)

    primary._client.writable = True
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
