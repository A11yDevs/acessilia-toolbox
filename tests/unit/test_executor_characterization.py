"""Characterization tests for the CapabilityExecutor split (issue #143).

These cases pin behaviour the refactor must preserve but that the existing
suites did not state explicitly. They are added before the extraction so the
split can be reviewed against a stable baseline.
"""

from __future__ import annotations

from copy import deepcopy
from dataclasses import replace
from datetime import UTC, datetime
from io import BytesIO
from pathlib import Path
from typing import Any, BinaryIO
from unittest.mock import Mock

import pytest
from tests.fixtures.documents import FakeDocument
from tests.unit.test_executor import MANIFEST, PAYLOAD, PDF, StubProvider

from acessilia_toolbox.core.artifact import ArtifactRef
from acessilia_toolbox.core.capability import CapabilityManifest, CapabilityRegistry
from acessilia_toolbox.core.errors import (
    ConfigurationError,
    OperationCancelledError,
    ProviderUnavailableError,
)
from acessilia_toolbox.core.executor import CapabilityExecutor
from acessilia_toolbox.core.normalization.extraction import BinaryOutput, ExtractionResult
from acessilia_toolbox.core.operations import Operation
from acessilia_toolbox.core.output_validation import OutputValidator
from acessilia_toolbox.core.provider import ProviderDescriptor, ProviderRegistry
from acessilia_toolbox.providers.storage import FilesystemArtifactStore


def manifest_for(**overrides: Any) -> CapabilityManifest:
    data = deepcopy(MANIFEST)
    data.update(overrides)
    return CapabilityManifest.model_validate(data)


def executor_for(
    manifest: CapabilityManifest,
    provider: Any,
    *,
    cache: Any | None = None,
    store: Any | None = None,
    descriptor: ProviderDescriptor | None = None,
) -> CapabilityExecutor:
    descriptor = descriptor or ProviderDescriptor(
        id="docling", capabilities=["document.structure.extract"]
    )
    return CapabilityExecutor(
        CapabilityRegistry([manifest]),
        ProviderRegistry([descriptor]),
        lambda _: provider,
        cache=cache,
        store=store,
    )


def execute(executor: CapabilityExecutor, **overrides: Any) -> Any:
    request: dict[str, Any] = {
        "filename": "sample.pdf",
        "media_type": PDF,
    }
    request.update(overrides)
    payload = request.pop("payload", PAYLOAD)
    return executor.execute("document.structure.extract", payload, **request)


class RecordingCache:
    def __init__(self) -> None:
        self.data: dict[str, Any] = {}
        self.gets: list[str] = []
        self.puts: list[str] = []

    def get(self, key: str) -> Any | None:
        self.gets.append(key)
        return self.data.get(key)

    def put(self, key: str, value: Any) -> None:
        self.puts.append(key)
        self.data[key] = value


def test_by_reference_without_store_fails_before_resolution_and_cache() -> None:
    manifest = manifest_for(output={"schema": "artifact/binary@1", "by_reference": True})
    cache = RecordingCache()
    calls: list[str] = []
    descriptor = ProviderDescriptor(
        id="docling", capabilities=["document.structure.extract"]
    )

    class RecordingRegistry(ProviderRegistry):
        def __init__(self, descriptors: list[ProviderDescriptor]) -> None:
            super().__init__(descriptors)
            self.resolve_calls: list[tuple[str, str | None]] = []

        def resolve(self, capability_id: str, provider_id: str | None = None) -> ProviderDescriptor:
            self.resolve_calls.append((capability_id, provider_id))
            return super().resolve(capability_id, provider_id)

    registry = RecordingRegistry([descriptor])

    def factory(_: ProviderDescriptor) -> Any:
        calls.append("factory")
        raise AssertionError("the adapter must not be built")

    provider = Mock()
    executor = CapabilityExecutor(
        CapabilityRegistry([manifest]),
        registry,
        factory,
        cache=cache,
    )

    with pytest.raises(ConfigurationError, match="artifact storage"):
        execute(executor)

    assert registry.resolve_calls == []
    assert calls == []
    assert cache.gets == []
    assert provider.execute.call_count == 0


def test_runtime_binary_output_without_store_fails_after_the_provider() -> None:
    provider = StubProvider(
        ProviderDescriptor(id="docling", capabilities=["document.structure.extract"])
    )
    original = provider.execute
    provider.execute = lambda *args, **kwargs: replace(
        original(*args, **kwargs),
        outputs=(BinaryOutput(b"binary", "application/pdf", "result.pdf"),),
    )
    executor = executor_for(manifest_for(), provider, store=None)

    with pytest.raises(ConfigurationError, match="artifact storage"):
        execute(executor)

    assert provider.calls


def test_configured_store_outage_surfaces_after_the_provider() -> None:
    manifest = manifest_for(output={"schema": "artifact/binary@1", "by_reference": True})
    provider = StubProvider(
        ProviderDescriptor(id="docling", capabilities=["document.structure.extract"])
    )
    store = Mock()
    store.put.side_effect = ProviderUnavailableError("S3 offline")
    executor = executor_for(manifest, provider, store=store)

    with pytest.raises(ProviderUnavailableError, match="S3 offline"):
        execute(executor)

    assert provider.calls
    store.put.assert_called_once()


def test_no_cache_skips_the_read_but_still_writes_the_result() -> None:
    provider = StubProvider(
        ProviderDescriptor(id="docling", capabilities=["document.structure.extract"])
    )
    cache = RecordingCache()
    executor = executor_for(manifest_for(), provider, cache=cache)

    first = execute(executor, no_cache=True)
    assert first.provenance.cache_hit is False
    assert cache.gets == []
    assert len(cache.puts) == 1

    second = execute(executor)
    assert second.provenance.cache_hit is True
    assert len(cache.gets) == 1
    assert len(provider.calls) == 1


def test_preparation_precedes_bounded_materialization_and_cache_lookup(monkeypatch) -> None:
    monkeypatch.setenv("TOOLBOX_MAX_IN_MEMORY_INPUT_BYTES", "8")
    events: list[tuple[str, Any]] = []

    class RecordingStream(BytesIO):
        def read(self, size: int = -1) -> bytes:
            events.append(("read", size))
            return super().read(size)

    class Provider:
        def execute(self, capability_id: str, payload: bytes, **kwargs: Any) -> ExtractionResult:
            now = datetime.now(UTC)
            return ExtractionResult(
                document={"latex": "x"},
                backend="docling",
                started_at=now,
                completed_at=now,
                duration_ms=1,
                version="1.0",
            )

        def versions(self) -> dict[str, str]:
            events.append(("versions", None))
            return {"provider": "1.0"}

    class Cache(RecordingCache):
        def get(self, key: str) -> Any | None:
            events.append(("cache.get", None))
            return super().get(key)

    executor = executor_for(
        manifest_for(output={"schema": "artifact/latex@1"}), Provider(), cache=Cache(),
    )

    execute(executor, payload=RecordingStream(b"%PDF-1"))

    assert [kind for kind, _ in events] == [
        "read",
        "read",
        "read",
        "versions",
        "read",
        "cache.get",
    ]
    # Validation peeks one byte, fingerprinting reads the stream, then the
    # bounded materialization (limit + 1) follows the version probe and
    # precedes the cache lookup.
    assert events[0] == ("read", 1)
    assert events[4] == ("read", 9)


class VersionRecordingProvider:
    supports_streaming_input = True

    def __init__(self, descriptor: ProviderDescriptor) -> None:
        self.descriptor = descriptor
        self.kwargs: list[dict[str, Any]] = []
        self.payloads: list[bytes | BinaryIO] = []

    def execute(
        self, capability_id: str, payload: bytes | BinaryIO, **kwargs: Any
    ) -> ExtractionResult:
        self.kwargs.append(dict(kwargs))
        self.payloads.append(payload)
        now = datetime.now(UTC)
        return ExtractionResult(
            document=FakeDocument(),
            backend=self.descriptor.id,
            started_at=now,
            completed_at=now,
            duration_ms=1,
            version="1.0",
        )

    def versions(self) -> dict[str, str]:
        return {"provider": "1.0"}


@pytest.mark.parametrize(("version", "expected"), [(1, None), (2, 2)])
@pytest.mark.parametrize("streamed", [False, True], ids=["bytes", "stream"])
def test_capability_version_is_forwarded_only_above_one(
    version: int, expected: int | None, streamed: bool
) -> None:
    descriptor = ProviderDescriptor(
        id="docling", capabilities=["document.structure.extract"]
    )
    provider = VersionRecordingProvider(descriptor)
    executor = executor_for(manifest_for(version=version), provider, descriptor=descriptor)

    payload = BytesIO(PAYLOAD) if streamed else PAYLOAD
    execute(executor, payload=payload)

    assert provider.payloads[0] is payload
    if isinstance(payload, BytesIO):
        assert not payload.closed

    kwargs = provider.kwargs[0]
    if expected is None:
        assert "capability_version" not in kwargs
    else:
        assert kwargs["capability_version"] == expected


def test_cache_uses_the_probed_version_while_provenance_uses_the_result_version() -> None:
    class VersionedProvider:
        def __init__(self, probe_version: str, result_version: str) -> None:
            self.probe_version = probe_version
            self.result_version = result_version
            self.calls = 0

        def execute(self, capability_id: str, payload: bytes, **kwargs: Any) -> ExtractionResult:
            self.calls += 1
            now = datetime.now(UTC)
            return ExtractionResult(
                document=FakeDocument(),
                backend="docling",
                started_at=now,
                completed_at=now,
                duration_ms=1,
                version=self.result_version,
            )

        def versions(self) -> dict[str, str]:
            return {"provider": self.probe_version, "model": "m1"}

    cache = RecordingCache()
    first_provider = VersionedProvider("probe-1", "result-1")
    second_provider = VersionedProvider("probe-2", "result-1")
    first = execute(executor_for(manifest_for(), first_provider, cache=cache))
    second = execute(executor_for(manifest_for(), second_provider, cache=cache))

    assert len(cache.gets) == 2
    assert first.provenance.cache_key == cache.gets[0]
    assert second.provenance.cache_key == cache.gets[1]
    assert first.provenance.cache_key != second.provenance.cache_key
    assert first.provenance.provider_version == second.provenance.provider_version == "result-1"
    from acessilia_toolbox.core.normalization.builder import normalization_versions

    assert first.provenance.model_versions == second.provenance.model_versions == {
        "model": "m1", **normalization_versions(),
    }
    assert first_provider.calls == second_provider.calls == 1


@pytest.mark.parametrize(
    ("document", "suffix"),
    [({"items": [1, 2]}, "sample.json"), ([{"id": 1}], "sample.json")],
    ids=["dict", "list"],
)
def test_dict_and_list_documents_bypass_the_manifest_builder(
    document: Any, suffix: str, tmp_path: Path
) -> None:
    descriptor = ProviderDescriptor(
        id="docling", capabilities=["document.structure.extract"]
    )

    class Provider(VersionRecordingProvider):
        def execute(self, capability_id: str, payload: bytes, **kwargs: Any) -> ExtractionResult:
            now = datetime.now(UTC)
            return ExtractionResult(
                document=document,
                backend=descriptor.id,
                started_at=now,
                completed_at=now,
                duration_ms=1,
                version="1.0",
            )

    (tmp_path / "characterization@1.json").write_text(
        '{"$schema":"http://json-schema.org/draft-07/schema#","type":["object","array"]}',
    )
    executor = executor_for(
        manifest_for(output={"schema": "artifact/characterization@1"}),
        Provider(descriptor),
        descriptor=descriptor,
        store=FilesystemArtifactStore(tmp_path),
    )
    executor.output_validation = OutputValidator(schemas_dir=tmp_path)

    result = execute(executor)

    assert result.document == document
    assert result.artifacts[0].filename == suffix


def test_cache_hit_preserves_the_original_timings() -> None:
    provider = StubProvider(
        ProviderDescriptor(id="docling", capabilities=["document.structure.extract"])
    )
    executor = executor_for(manifest_for(), provider, cache=RecordingCache())

    first = execute(executor)
    second = execute(executor)

    assert second.provenance.cache_hit is True
    assert second.provenance.started_at == first.provenance.started_at
    assert second.provenance.completed_at == first.provenance.completed_at
    assert second.provenance.duration_ms == first.provenance.duration_ms
    assert len(provider.calls) == 1


def test_cache_read_failure_propagates_before_the_provider() -> None:
    provider = StubProvider(
        ProviderDescriptor(id="docling", capabilities=["document.structure.extract"])
    )

    class FailingRead(RecordingCache):
        def get(self, key: str) -> Any | None:
            raise RuntimeError("cache read failed")

    executor = executor_for(manifest_for(), provider, cache=FailingRead())

    with pytest.raises(RuntimeError, match="cache read failed"):
        execute(executor)

    assert not provider.calls


def test_cache_write_failure_propagates_after_the_provider() -> None:
    provider = StubProvider(
        ProviderDescriptor(id="docling", capabilities=["document.structure.extract"])
    )

    class FailingWrite(RecordingCache):
        def put(self, key: str, value: Any) -> None:
            raise RuntimeError("cache write failed")

    executor = executor_for(manifest_for(), provider, cache=FailingWrite())

    with pytest.raises(RuntimeError, match="cache write failed"):
        execute(executor)

    assert provider.calls


def test_artifact_order_is_json_then_binary_outputs(tmp_path: Path) -> None:
    provider = StubProvider(
        ProviderDescriptor(id="docling", capabilities=["document.structure.extract"])
    )
    original = provider.execute
    provider.execute = lambda *args, **kwargs: replace(
        original(*args, **kwargs),
        outputs=(
            BinaryOutput(b"first", "application/pdf", "first.pdf"),
            BinaryOutput(b"second", "text/plain", "second.txt"),
        ),
    )
    executor = executor_for(
        manifest_for(), provider, store=FilesystemArtifactStore(tmp_path)
    )

    result = execute(executor)

    assert [artifact.media_type for artifact in result.artifacts] == [
        "application/json",
        "application/pdf",
        "text/plain",
    ]
    assert [artifact.filename for artifact in result.artifacts] == [
        "sample.structured-document.json",
        "first.pdf",
        "second.txt",
    ]
    assert all(isinstance(artifact, ArtifactRef) for artifact in result.artifacts)


def test_auto_orientation_runs_before_the_cache_lookup() -> None:
    from types import SimpleNamespace

    from tests.unit.test_page_auto_orientation import make_test_image

    events: list[str] = []
    extractor_descriptor = ProviderDescriptor(
        id="extractor", capabilities=["document.structure.extract"], media_types=["image/png"]
    )
    orient_descriptor = ProviderDescriptor(
        id="orient", capabilities=["image.page.orient"], media_types=["image/png"]
    )

    class Extractor:
        descriptor = extractor_descriptor

        def execute(self, capability_id: str, payload: bytes, **kwargs: Any) -> ExtractionResult:
            now = datetime.now(UTC)
            return ExtractionResult(
                document=FakeDocument(),
                backend=extractor_descriptor.id,
                started_at=now,
                completed_at=now,
                duration_ms=1,
                version="1.0",
            )

        def versions(self) -> dict[str, str]:
            return {"provider": "1.0"}

    class Orient:
        def execute(self, *args: Any, **kwargs: Any) -> Any:
            events.append("orientation")
            return SimpleNamespace(
                document={
                    "angle": 0,
                    "confidence": 0.9,
                    "stage": "upright",
                    "auto_rotated": False,
                }
            )

        def versions(self) -> dict[str, str]:
            return {"provider": "1.0"}

    class Cache(RecordingCache):
        def get(self, key: str) -> Any | None:
            events.append("cache.get")
            return super().get(key)

    manifest = manifest_for(input={"schema": "artifact/document@1", "media_types": ["image/png"]})
    executor = CapabilityExecutor(
        CapabilityRegistry([manifest]),
        ProviderRegistry([extractor_descriptor, orient_descriptor]),
        lambda desc: Orient() if desc.id == "orient" else Extractor(),
        cache=Cache(),
    )

    execute(
        executor,
        payload=make_test_image(200, 100),
        filename="page.png",
        media_type="image/png",
        parameters={"auto_rotate": True},
    )

    assert events[:2] == ["orientation", "cache.get"]


def test_cancel_after_the_provider_prevents_storage_and_cache() -> None:
    provider = StubProvider(
        ProviderDescriptor(id="docling", capabilities=["document.structure.extract"])
    )
    cache = RecordingCache()
    store = Mock()
    operation = Operation(
        operation_id="op-cancel",
        task_id="task-cancel",
        attempt_id=None,
        capability_id="document.structure.extract",
    )
    original = provider.execute

    def execute_and_cancel(*args: Any, **kwargs: Any) -> ExtractionResult:
        result = original(*args, **kwargs)
        operation.cancel_event.set()
        return result

    provider.execute = execute_and_cancel
    executor = executor_for(manifest_for(), provider, cache=cache, store=store)

    with pytest.raises(OperationCancelledError):
        execute(executor, operation=operation)

    assert provider.calls
    store.put.assert_not_called()
    assert cache.puts == []


def test_public_executor_imports_remain_available() -> None:
    from acessilia_toolbox.core import dispatch, executor, result_builder

    assert executor.CapabilityResult is result_builder.CapabilityResult
    assert executor.AdapterFactory is dispatch.AdapterFactory
