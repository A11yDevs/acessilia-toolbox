"""Provider version changes must invalidate cached results."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest
from tests.fixtures.documents import FakeDocument

from acessilia_toolbox.core.capability import CapabilityManifest, CapabilityRegistry
from acessilia_toolbox.core.executor import CapabilityExecutor
from acessilia_toolbox.core.normalization.builder import normalization_versions
from acessilia_toolbox.core.normalization.extraction import ExtractionResult
from acessilia_toolbox.core.provider import ProviderDescriptor, ProviderRegistry

MANIFEST = {
    "id": "document.structure.extract",
    "version": 1,
    "description": "Extract document structure.",
    "input": {"schema": "artifact/document@1"},
    "output": {"schema": "artifact/structured-document@1"},
}


class VersionedProvider:
    def __init__(self, descriptor: ProviderDescriptor, components: dict[str, str]) -> None:
        self.descriptor = descriptor
        self._components = components

    def execute(self, capability_id: str, payload: bytes, **_: Any) -> ExtractionResult:
        timestamp = datetime(2026, 9, 6, tzinfo=UTC)
        return ExtractionResult(
            document=FakeDocument(),
            backend="docling",
            started_at=timestamp,
            completed_at=timestamp,
            duration_ms=1,
            version=self._components["docling-serve"],
            configuration={"component_versions": self._components},
        )

    def health(self) -> Any: ...

    def versions(self) -> dict[str, str]:
        return {"provider": self._components["docling-serve"], **self._components}


def cache_key_for(components: dict[str, str]) -> str:
    descriptor = ProviderDescriptor.model_validate(
        {"id": "docling", "capabilities": ["document.structure.extract"]}
    )
    executor = CapabilityExecutor(
        CapabilityRegistry([CapabilityManifest.model_validate(MANIFEST)]),
        ProviderRegistry([descriptor]),
        lambda d: VersionedProvider(d, components),
    )
    result = executor.execute(
        "document.structure.extract",
        b"%PDF-test",
        filename="sample.pdf",
        media_type="application/pdf",
    )
    return result.provenance.cache_key or ""


BASELINE = {"docling-serve": "1.32.0", "docling": "2.124.0"}


def test_identical_component_versions_yield_the_same_key() -> None:
    assert cache_key_for(dict(BASELINE)) == cache_key_for(dict(BASELINE))


def test_upgrading_an_underlying_model_changes_the_key() -> None:
    """docling-serve may stay put while Docling itself changes the output."""
    upgraded = {**BASELINE, "docling": "2.125.0"}

    assert cache_key_for(upgraded) != cache_key_for(dict(BASELINE))


def test_component_versions_are_recorded_in_provenance() -> None:
    descriptor = ProviderDescriptor.model_validate(
        {"id": "docling", "capabilities": ["document.structure.extract"]}
    )
    executor = CapabilityExecutor(
        CapabilityRegistry([CapabilityManifest.model_validate(MANIFEST)]),
        ProviderRegistry([descriptor]),
        lambda d: VersionedProvider(d, dict(BASELINE)),
    )
    result = executor.execute(
        "document.structure.extract",
        b"%PDF-test",
        filename="sample.pdf",
        media_type="application/pdf",
    )

    assert result.provenance.model_versions == {**BASELINE, **normalization_versions()}


def test_old_normalizer_cache_is_bypassed_and_new_results_remain_reusable(monkeypatch) -> None:
    from tests.unit.test_executor import DictCache

    from acessilia_toolbox.core import execution_input

    descriptor = ProviderDescriptor.model_validate(
        {"id": "docling", "capabilities": ["document.structure.extract"]}
    )
    provider = VersionedProvider(descriptor, dict(BASELINE))
    executor = CapabilityExecutor(
        CapabilityRegistry([CapabilityManifest.model_validate(MANIFEST)]),
        ProviderRegistry([descriptor]), lambda _: provider,
    )
    executor._cache = cache = DictCache()

    old_versions = {
        **normalization_versions(),
        "toolbox.normalization": "structural-document-v2",
    }

    def run():
        return executor.execute(
            "document.structure.extract", b"%PDF-test",
            filename="sample.pdf", media_type="application/pdf",
        )

    # Seed the previous normalizer identity with a recognizably obsolete result.
    with monkeypatch.context() as legacy:
        legacy.setattr(execution_input, "normalization_versions", lambda: old_versions)
        old = run()
        cache.data[old.provenance.cache_key]["document"]["elements"][0]["metadata"] = {
            "callout_id": "legacy-wrong-group",
        }
        assert run().document["elements"][0]["metadata"]["callout_id"] == "legacy-wrong-group"

    fresh = run()
    assert not fresh.provenance.cache_hit
    assert fresh.provenance.cache_key != old.provenance.cache_key
    assert fresh.document["elements"][0]["metadata"].get("callout_id") is None
    assert fresh.provenance.model_versions["toolbox.normalization"] == "structural-document-v3"
    assert run().provenance.cache_hit
    assert old.provenance.cache_key in cache.data  # no global cache flush


@pytest.mark.parametrize("change", ["revision", "titles", "thresholds", "library"])
def test_normalization_identity_covers_output_affecting_policy(monkeypatch, change: str) -> None:
    from dataclasses import replace

    from acessilia_toolbox.core.normalization import builder

    before = cache_key_for(dict(BASELINE))
    if change == "revision":
        monkeypatch.setattr(builder, "NORMALIZATION_VERSION", "future-geometry-policy")
    elif change == "titles":
        monkeypatch.setattr(builder, "_default_callout_titles", lambda: frozenset({"custom title"}))
    elif change == "thresholds":
        monkeypatch.setattr(
            builder, "CALLOUT_OPTIONS", replace(builder.CALLOUT_OPTIONS, min_group_size=4),
        )
    else:
        monkeypatch.setattr(builder, "docstruct_version", "future-version")
    assert cache_key_for(dict(BASELINE)) != before


def test_unrelated_output_keeps_its_old_cache_key(monkeypatch) -> None:
    from dataclasses import replace

    from tests.unit.test_executor import DictCache

    from acessilia_toolbox.core.normalization import builder

    manifest = CapabilityManifest.model_validate({
        **MANIFEST, "id": "math.recognize", "output": {"schema": "artifact/latex@1"},
    })
    descriptor = ProviderDescriptor.model_validate(
        {"id": "math", "capabilities": ["math.recognize"]}
    )

    class PlainProvider(VersionedProvider):
        def execute(self, *args, **kwargs):
            return replace(super().execute(*args, **kwargs), document={"latex": "x"})

    executor = CapabilityExecutor(
        CapabilityRegistry([manifest]), ProviderRegistry([descriptor]),
        lambda d: PlainProvider(d, dict(BASELINE)),
    )
    executor._cache = DictCache()

    def run():
        return executor.execute(
            "math.recognize", b"test", filename="x.pdf", media_type="application/pdf",
        )

    before = run()
    monkeypatch.setattr(builder, "NORMALIZATION_VERSION", "new-policy")
    monkeypatch.setattr(builder, "docstruct_version", "new-library")
    after = run()
    assert after.provenance.cache_hit
    assert before.provenance.cache_key == after.provenance.cache_key
    assert after.provenance.model_versions == BASELINE
