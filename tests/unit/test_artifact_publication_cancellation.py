"""Cancellation stops later publication without deleting shared content."""

import asyncio
import errno

import pytest
from tests.fixtures.persistence import (
    CAPABILITY,
    OUTPUTS,
    PAYLOAD,
    PDF,
    ObservedFilesystemStore,
    RecordingCache,
    persistence_executor,
)

from acessilia_toolbox.core.errors import (
    OperationCancelledError,
    ProviderTimeoutError,
    ProviderUnavailableError,
)
from acessilia_toolbox.core.fingerprint import fingerprint_bytes
from acessilia_toolbox.core.operations import OperationRegistry
from acessilia_toolbox.core.result_builder import CapabilityResult
from acessilia_toolbox.providers import storage
from acessilia_toolbox.providers.storage import FilesystemArtifactStore


def operation_fixture():
    registry = OperationRegistry()
    operation, _ = registry.begin("op", task_id="task", attempt_id=None, capability_id=CAPABILITY)
    return registry, operation


def execute(executor, operation):
    return executor.execute(CAPABILITY, PAYLOAD, filename="input.pdf", media_type=PDF,
                            operation=operation)


@pytest.mark.parametrize("cancel_after", [1, 2, 3], ids=["json", "first-binary", "last-binary"])
def test_cancel_during_a_write_stops_later_artifacts_and_keeps_shared_objects(
    tmp_path, cancel_after,
):
    registry, operation = operation_fixture()
    store = ObservedFilesystemStore(tmp_path)
    shared = FilesystemArtifactStore.put(store, OUTPUTS[0].payload, filename="shared.bin")

    def cancel(ref):
        if len(store.written) == cancel_after:
            registry.cancel("op", task_id="task")

    store.after_write = cancel
    cache = RecordingCache()
    cache.entries["shared-existing-entry"] = {"fixture": "shared cache data"}
    existing_cache = dict(cache.entries)
    executor, provider = persistence_executor(store, cache)

    with pytest.raises(OperationCancelledError):
        execute(executor, operation)

    assert provider.calls == 1
    assert len(store.attempts) == len(store.written) == cancel_after
    assert cache.entries == existing_cache
    assert not cache.puts
    assert store.stat(shared.artifact_id) == shared
    assert store.get(shared.artifact_id) == OUTPUTS[0].payload
    for ref in store.written:
        assert store.exists(ref.artifact_id)


def test_cancel_during_json_serialization_prevents_artifact_publication(tmp_path, monkeypatch):
    from acessilia_toolbox.core import output_validation

    registry, operation = operation_fixture()
    store, cache = ObservedFilesystemStore(tmp_path), RecordingCache()
    executor, provider = persistence_executor(store, cache)
    original = output_validation.json.dumps

    def serialize(value, *args, **kwargs):
        result = original(value, *args, **kwargs)
        if value is provider.document:
            registry.cancel("op", task_id="task")
        return result

    monkeypatch.setattr(output_validation.json, "dumps", serialize)
    with pytest.raises(OperationCancelledError):
        execute(executor, operation)
    assert provider.calls == 1
    assert store.attempts == []
    assert not cache.entries


def test_cancel_during_cache_publication_withholds_result_but_keeps_started_cache_write(tmp_path):
    registry, operation = operation_fixture()
    store = ObservedFilesystemStore(tmp_path)
    cache = RecordingCache(after_put=lambda: registry.cancel("op", task_id="task"))
    executor, provider = persistence_executor(store, cache)

    with pytest.raises(OperationCancelledError):
        execute(executor, operation)

    assert provider.calls == 1
    assert len(store.written) == 3
    assert len(cache.puts) == len(cache.entries) == 1
    retained = CapabilityResult.model_validate(next(iter(cache.entries.values())))
    assert len(retained.artifacts) == 3
    assert all(store.exists(ref.artifact_id) for ref in retained.artifacts)


@pytest.mark.parametrize("by_reference", [False, True])
@pytest.mark.parametrize("stage", ["content", "metadata"])
def test_cancel_during_failed_json_write_wins_without_rollback_or_inline_result(
    tmp_path, monkeypatch, by_reference, stage,
):
    registry, operation = operation_fixture()
    store, cache = ObservedFilesystemStore(tmp_path), RecordingCache()
    executor, provider = persistence_executor(store, cache, outputs=(), by_reference=by_reference)

    def denied(*args, **kwargs):
        registry.cancel("op", task_id="task")
        raise PermissionError(errno.EACCES, "private filesystem failure", str(tmp_path))

    monkeypatch.setattr(
        storage.tempfile if stage == "content" else storage,
        "mkstemp" if stage == "content" else "_atomic_write", denied,
    )
    with pytest.raises(OperationCancelledError):
        execute(executor, operation)
    assert provider.calls == 1
    assert len(store.attempts) == 1 and not store.written
    assert store.exists(fingerprint_bytes(store.attempts[0])) is (stage == "metadata")
    assert not cache.entries and not cache.puts


def test_filesystem_outage_preserves_the_existing_inline_json_fallback(tmp_path, monkeypatch):
    store, cache = ObservedFilesystemStore(tmp_path), RecordingCache()
    executor, _ = persistence_executor(store, cache, outputs=(), by_reference=False)

    def denied(*args, **kwargs):
        raise PermissionError("filesystem unavailable")

    monkeypatch.setattr(storage.tempfile, "mkstemp", denied)
    result = execute(executor, None)
    assert result.status == "succeeded"
    assert len(result.artifacts) == 1
    assert result.artifacts[0].uri is None
    assert result.artifacts[0].storage_backend is None
    assert len(cache.puts) == 1


@pytest.mark.parametrize("position", [1, 2, 3], ids=["json", "first-binary", "last-binary"])
@pytest.mark.parametrize("cancelled", [False, True])
@pytest.mark.parametrize("error_type", [ProviderUnavailableError, ProviderTimeoutError])
def test_failed_artifact_write_preserves_operational_error_or_cancellation(
    tmp_path, position, cancelled, error_type,
):
    registry, operation = operation_fixture()
    store, cache = ObservedFilesystemStore(tmp_path), RecordingCache()
    executor, provider = persistence_executor(store, cache)
    error = error_type("expected storage failure")

    def failed(ref):
        if len(store.written) == position:
            if cancelled:
                registry.cancel("op", task_id="task")
            raise error

    store.after_write = failed
    expected = OperationCancelledError if cancelled else error_type
    with pytest.raises(expected) as caught:
        execute(executor, operation)
    if not cancelled:
        assert caught.value is error
    assert provider.calls == 1
    assert len(store.attempts) == len(store.written) == position
    assert not cache.entries and not cache.puts
    assert all(store.exists(ref.artifact_id) for ref in store.written)


@pytest.mark.parametrize("cancelled", [False, True])
@pytest.mark.parametrize("error_type", [ProviderUnavailableError, ProviderTimeoutError])
def test_failed_cache_write_preserves_operational_error_or_cancellation(
    tmp_path, cancelled, error_type,
):
    registry, operation = operation_fixture()
    store = ObservedFilesystemStore(tmp_path)
    error = error_type("expected cache failure")

    def failed():
        if cancelled:
            registry.cancel("op", task_id="task")
        raise error

    cache = RecordingCache(after_put=failed)
    executor, provider = persistence_executor(store, cache)
    with pytest.raises(OperationCancelledError if cancelled else error_type) as caught:
        execute(executor, operation)
    if not cancelled:
        assert caught.value is error
    assert len(cache.puts) == len(cache.entries) == 1
    assert provider.calls == 1
    assert all(store.exists(ref.artifact_id) for ref in store.written)


@pytest.mark.parametrize("error_type", [
    ValueError, TypeError, RuntimeError, KeyboardInterrupt, SystemExit, asyncio.CancelledError,
])
def test_unexpected_cache_failures_are_not_reclassified_even_if_cancelled(tmp_path, error_type):
    registry, operation = operation_fixture()
    error = error_type()

    def failed():
        registry.cancel("op", task_id="task")
        raise error

    cache = RecordingCache(after_put=failed)
    executor, _ = persistence_executor(ObservedFilesystemStore(tmp_path), cache)
    with pytest.raises(error_type) as caught:
        execute(executor, operation)
    assert caught.value is error
