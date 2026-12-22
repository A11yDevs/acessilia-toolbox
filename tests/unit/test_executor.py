"""Capability execution against a stubbed provider.

Keeps the orchestration path — validation, resolution, normalization,
provenance — testable without Docker or ML models.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import pytest
from botocore.exceptions import ClientError
from tests.fixtures.documents import FakeDocument
from tests.fixtures.storage import s3_store

from acessilia_toolbox.core.capability import CapabilityManifest, CapabilityRegistry
from acessilia_toolbox.core.errors import (
    ConfigurationError,
    InvalidInputError,
    ProviderExecutionError,
    ProviderNotBoundError,
    ProviderUnavailableError,
    ToolboxError,
    UnsupportedMediaTypeError,
)
from acessilia_toolbox.core.executor import CapabilityExecutor
from acessilia_toolbox.core.fingerprint import fingerprint_bytes
from acessilia_toolbox.core.normalization.extraction import BinaryOutput, ExtractionResult
from acessilia_toolbox.core.provider import (
    ProviderDescriptor,
    ProviderHealth,
    ProviderRegistry,
)
from acessilia_toolbox.providers.storage import (
    FailoverArtifactStore,
    FilesystemArtifactStore,
    S3ArtifactStore,
)

PDF = "application/pdf"
PAYLOAD = b"%PDF-test"

MANIFEST = {
    "id": "document.structure.extract",
    "version": 1,
    "description": "Extract document structure.",
    "input": {"schema": "artifact/document@1", "media_types": [PDF]},
    "output": {"schema": "artifact/structured-document@1"},
}


class StubProvider:
    """Records what the executor asked for and returns a canned extraction."""

    def __init__(self, descriptor: ProviderDescriptor) -> None:
        self.descriptor = descriptor
        self.calls: list[dict[str, Any]] = []
        self.cache_write_allowed = True

    def execute(
        self,
        capability_id: str,
        payload: bytes,
        *,
        filename: str,
        media_type: str,
        parameters: Mapping[str, Any] | None = None,
    ) -> ExtractionResult:
        self.calls.append(
            {
                "capability": capability_id,
                "size": len(payload),
                "filename": filename,
                "media_type": media_type,
                "parameters": dict(parameters or {}),
            }
        )
        timestamp = datetime(2026, 9, 6, tzinfo=UTC)
        return ExtractionResult(
            document=FakeDocument(),
            backend=self.descriptor.id,
            started_at=timestamp,
            completed_at=timestamp,
            duration_ms=42,
            version="1.32-stub",
            configuration={"extractor": "stub"},
            cache_write_allowed=self.cache_write_allowed,
        )

    def health(self) -> ProviderHealth:
        return ProviderHealth(
            provider=self.descriptor.id, healthy=True, checked_at=datetime.now(UTC)
        )

    def versions(self) -> dict[str, str]:
        return {"provider": "1.32-stub"}


@pytest.fixture
def descriptor() -> ProviderDescriptor:
    return ProviderDescriptor.model_validate(
        {
            "id": "docling",
            "version": "1.32",
            "endpoint": "http://docling-serve:5001",
            "capabilities": ["document.structure.extract"],
        }
    )


@pytest.fixture
def provider(descriptor: ProviderDescriptor) -> StubProvider:
    return StubProvider(descriptor)


@pytest.fixture
def executor(descriptor: ProviderDescriptor, provider: StubProvider) -> CapabilityExecutor:
    return CapabilityExecutor(
        CapabilityRegistry([CapabilityManifest.model_validate(MANIFEST)]),
        ProviderRegistry([descriptor]),
        lambda _: provider,
    )


def run(executor: CapabilityExecutor, **overrides: Any):
    request: dict[str, Any] = {
        "capability_id": "document.structure.extract",
        "payload": PAYLOAD,
        "filename": "sample.pdf",
        "media_type": PDF,
    }
    request.update(overrides)
    capability_id = request.pop("capability_id")
    payload = request.pop("payload")
    return executor.execute(capability_id, payload, **request)


def test_execution_returns_a_normalized_document(executor: CapabilityExecutor) -> None:
    result = run(executor)

    assert result.status == "succeeded"
    assert result.capability == "document.structure.extract@1"
    assert result.provider == "docling"
    assert result.document["$schema"] == "urn:a11y-devs:schema:processing-manifest:1.1.0"
    assert result.document["summary"]["element_count"] == 3


def test_execution_records_provenance(executor: CapabilityExecutor) -> None:
    result = run(executor)
    provenance = result.provenance

    assert provenance.provider_version == "1.32-stub"
    assert provenance.input_fingerprints == [fingerprint_bytes(PAYLOAD)]
    assert provenance.duration_ms == 42
    assert provenance.cache_key
    assert provenance.cache_hit is False


def test_cache_key_is_reproducible_across_executions(executor: CapabilityExecutor) -> None:
    assert run(executor).provenance.cache_key == run(executor).provenance.cache_key


def test_parameters_change_the_cache_key(executor: CapabilityExecutor) -> None:
    plain = run(executor).provenance.cache_key
    with_params = run(executor, parameters={"tables": True}).provenance.cache_key

    assert plain != with_params


def test_provider_receives_the_original_upload(
    executor: CapabilityExecutor, provider: StubProvider
) -> None:
    run(executor, parameters={"tables": True})

    assert provider.calls == [
        {
            "capability": "document.structure.extract",
            "size": len(PAYLOAD),
            "filename": "sample.pdf",
            "media_type": PDF,
            "parameters": {"tables": True},
        }
    ]


def test_rejects_unsupported_media_types(executor: CapabilityExecutor) -> None:
    with pytest.raises(UnsupportedMediaTypeError):
        run(executor, media_type="application/zip")


def test_rejects_empty_payloads(executor: CapabilityExecutor) -> None:
    with pytest.raises(InvalidInputError):
        run(executor, payload=b"")


@pytest.mark.parametrize(
    "filename",
    ["../../etc/passwd", "sub/dir/sample.pdf", "..", "", "/absolute.pdf"],
)
def test_rejects_filenames_that_escape_the_staging_directory(
    executor: CapabilityExecutor, filename: str
) -> None:
    """Uploads are untrusted; the name must never steer a write off the staging dir."""
    with pytest.raises(InvalidInputError):
        run(executor, filename=filename)


def test_rejects_a_provider_that_lacks_the_capability(
    descriptor: ProviderDescriptor, provider: StubProvider
) -> None:
    other = ProviderDescriptor.model_validate(
        {"id": "mineru", "capabilities": ["document.ocr"]}
    )
    executor = CapabilityExecutor(
        CapabilityRegistry([CapabilityManifest.model_validate(MANIFEST)]),
        ProviderRegistry([descriptor, other]),
        lambda _: provider,
    )

    with pytest.raises(ProviderNotBoundError):
        run(executor, provider_id="mineru")


def test_language_reaches_the_normalized_document(executor: CapabilityExecutor) -> None:
    assert run(executor, language="en-US").document["language"] == "en-US"



def test_incompatible_cached_result_is_replaced(executor, provider) -> None:
    class StaleCache:
        def __init__(self):
            self.value = {"old_schema": True}

        def get(self, key):
            return self.value

        def put(self, key, value):
            self.value = value

    executor._cache = StaleCache()
    first = run(executor)
    assert first.status == "succeeded"
    assert first.provenance.cache_hit is False
    assert len(provider.calls) == 1
    second = run(executor)
    assert second.provenance.cache_hit is True
    assert len(provider.calls) == 1


@pytest.mark.parametrize("with_store", [False, True], ids=["inline", "stored-json"])
def test_cached_json_remains_usable(
    executor: CapabilityExecutor, provider: StubProvider, tmp_path: Path, with_store: bool
) -> None:
    class MemoryCache:
        def __init__(self):
            self.data = {}

        def get(self, key):
            return self.data.get(key)

        def put(self, key, value):
            self.data[key] = value

    executor._cache = MemoryCache()
    store = FilesystemArtifactStore(tmp_path) if with_store else None
    executor._store = store
    first = run(executor)
    assert run(executor).provenance.cache_hit
    assert len(provider.calls) == 1

    if store is not None:
        store._path(first.artifacts[0].artifact_id).unlink()
        refreshed = run(executor)
        assert not refreshed.provenance.cache_hit
        assert len(provider.calls) == 2
        payload, ref = executor.retrieve_artifact(refreshed.artifacts[0].artifact_id)
        assert fingerprint_bytes(payload) == ref.artifact_id
        assert json.loads(payload) == refreshed.document
        assert run(executor).provenance.cache_hit
        assert len(provider.calls) == 2
    else:
        assert first.artifacts[0].storage_backend is None
        assert run(executor).document == first.document
        assert len(provider.calls) == 1


class DictCache:
    def __init__(self):
        self.data = {}

    def get(self, key):
        return self.data.get(key)

    def put(self, key, value):
        self.data[key] = value


def test_result_can_opt_out_of_the_cache(executor, provider):
    """A result that must not be stored still reaches the caller, without a key."""
    executor._cache = DictCache()
    provider.cache_write_allowed = False

    first = run(executor)
    second = run(executor)

    assert first.provenance.cache_key is None
    assert second.provenance.cache_key is None
    assert second.provenance.cache_hit is False
    assert len(provider.calls) == 2


def test_result_is_cached_when_the_adapter_does_not_opt_out(executor, provider):
    executor._cache = DictCache()

    first = run(executor)
    second = run(executor)

    assert first.provenance.cache_key is not None
    assert second.provenance.cache_hit is True
    assert len(provider.calls) == 1


def outage_store(tmp_path):
    from tests.fixtures.storage import FakeS3Client

    primary = object.__new__(S3ArtifactStore)
    primary.bucket = "test"
    primary._client = client = FakeS3Client()
    return FailoverArtifactStore(primary, FilesystemArtifactStore(tmp_path)), client


def test_json_storage_outage_returns_inline_and_caches_it(executor, provider, tmp_path):
    executor._store, client = outage_store(tmp_path)
    executor._cache = cache = DictCache()
    client.available = False

    result = run(executor)

    assert result.status == "succeeded"
    assert result.document["summary"]["element_count"] == 3
    assert result.artifacts[0].storage_backend is None
    assert result.artifacts[0].uri is None
    assert len(cache.data) == 1
    # Repeated requests during the outage are served from the cache.
    for _ in range(2):
        repeated = run(executor)
        assert repeated.provenance.cache_hit
        assert repeated.artifacts[0].uri is None
    assert len(provider.calls) == 1

    # After recovery the never-written object invalidates the entry: the next
    # execution publishes the JSON and replaces the cached reference.
    client.available = True
    recovered = run(executor)
    assert not recovered.provenance.cache_hit
    assert recovered.artifacts[0].storage_backend == "s3"
    assert len(provider.calls) == 2
    payload, ref = executor.retrieve_artifact(recovered.artifacts[0].artifact_id)
    assert fingerprint_bytes(payload) == ref.artifact_id
    assert run(executor).provenance.cache_hit
    assert len(provider.calls) == 2


def test_permanent_json_storage_failure_is_not_hidden(executor):
    store = Mock()
    store.put.side_effect = InvalidInputError("invalid storage request")
    executor._store = store
    with pytest.raises(InvalidInputError):
        run(executor)


@pytest.mark.parametrize("by_reference", [False, True])
def test_storage_outage_does_not_hide_required_outputs(executor, provider, by_reference):
    store = Mock()
    store.put.side_effect = ProviderUnavailableError("S3 offline")
    executor._store = store
    if by_reference:
        executor._capabilities.get("document.structure.extract").output.by_reference = True
    else:
        execute = provider.execute
        provider.execute = lambda *args, **kwargs: replace(
            execute(*args, **kwargs),
            outputs=(BinaryOutput(b"required", "application/pdf", "result.pdf"),),
        )
    with pytest.raises(ProviderUnavailableError):
        run(executor)


@pytest.mark.parametrize("by_reference", [False, True], ids=["inline-json", "required-reference"])
def test_hot_cache_during_s3_outage(executor, provider, tmp_path, by_reference):
    executor._store, client = outage_store(tmp_path)
    executor._cache = cache = DictCache()
    executor._capabilities.get("document.structure.extract").output.by_reference = by_reference
    first = run(executor)
    ref = first.artifacts[0]
    assert ref.storage_backend == "s3"
    client.available = False

    if by_reference:
        with pytest.raises(ProviderUnavailableError):
            run(executor)
        return

    second = run(executor)
    assert second.provenance.cache_hit
    assert second.document == first.document
    assert len(provider.calls) == 1
    assert second.artifacts[0].artifact_id == ref.artifact_id
    assert second.artifacts[0].uri is None
    assert second.artifacts[0].storage_backend is None
    # Returning inline must not rewrite the shared cache's persisted reference.
    assert next(iter(cache.data.values()))["artifacts"][0]["storage_backend"] == "s3"
    client.available = True
    recovered = run(executor)
    assert recovered.provenance.cache_hit
    assert recovered.artifacts[0].storage_backend == "s3"
    assert executor.retrieve_artifact(ref.artifact_id)[0]
    assert len(provider.calls) == 1


@pytest.mark.parametrize("by_reference", [False, True])
@pytest.mark.parametrize("failure,expected,code", [
    ("programming", ToolboxError, "internal_error"),
    ("configuration", ConfigurationError, "configuration_error"),
    ("request", ProviderExecutionError, "provider_execution_failed"),
])
def test_s3_cache_verification_failure_does_not_reexecute_the_provider(
    executor: CapabilityExecutor, provider: StubProvider, tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
    by_reference: bool, failure: str, expected: type[ToolboxError], code: str,
) -> None:
    primary = s3_store()
    backup = Mock(wraps=FilesystemArtifactStore(tmp_path / "backup"))
    executor._store = FailoverArtifactStore(primary, backup, fallback_mode="local")
    executor._cache = cache = DictCache()
    executor._capabilities.get("document.structure.extract").output.by_reference = by_reference
    first = run(executor)
    before = json.dumps(cache.data, sort_keys=True)
    private = "PRIVATE_STORAGE_MARKER https://access:secret@private.test/bucket"
    if failure == "programming":
        error = TypeError(private)
    else:
        error = ClientError({"Error": {
            "Code": "AccessDenied" if failure == "configuration" else "InvalidRequest",
            "Message": private,
        }}, "HeadObject")
    monkeypatch.setattr(primary._client, "head_object", Mock(side_effect=error))
    with pytest.raises(expected) as caught:
        run(executor)
    assert type(caught.value) is expected and caught.value.code == code
    assert caught.value.__cause__ is error
    assert len(provider.calls) == 1
    assert json.dumps(cache.data, sort_keys=True) == before
    assert backup.mock_calls == []
    assert private not in caplog.text and private not in str(caught.value.to_payload())
    assert first.provenance.cache_hit is False
