"""The options docling-layout and docling-ocr always send are part of the cache key (#358).

A result cached by a version that did not send them may come from another
pipeline, so the executor must convert again instead of serving it.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import httpx
import pytest
from tests.unit import test_docling_layout_provider as layout_cases
from tests.unit import test_docling_ocr_provider as ocr_cases

from acessilia_toolbox.core.capability import CapabilityRegistry
from acessilia_toolbox.core.errors import InvalidInputError, ProviderExecutionError
from acessilia_toolbox.core.executor import CapabilityExecutor
from acessilia_toolbox.core.provider import ProviderRegistry
from acessilia_toolbox.core.result_builder import CapabilityResult
from acessilia_toolbox.providers.docling_support import DOCLING_CONVERT_OPTIONS

ROOT = Path(__file__).resolve().parents[2]
CASES = {
    "document.layout.analyze": (layout_cases, "document.pdf", "application/pdf"),
    "document.ocr": (ocr_cases, "scan.png", "image/png"),
}
SENT = {
    name: str(value).lower() if isinstance(value, bool) else value
    for name, value in DOCLING_CONVERT_OPTIONS.items()
}


class MemoryCache:
    def __init__(self) -> None:
        self.entries: dict[str, dict[str, Any]] = {}

    def get(self, key: str) -> dict[str, Any] | None:
        return self.entries.get(key)

    def put(self, key: str, value: dict[str, Any]) -> None:
        self.entries[key] = value


class Harness:
    def __init__(self, capability: str) -> None:
        self.capability = capability
        self.cases, self.filename, self.media_type = CASES[capability]
        self.cache = MemoryCache()
        self.requests: list[httpx.Request] = []
        self.status = 200

    def _handle(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/version":
            return httpx.Response(200, json={"docling-serve": "1.37.0", "docling": "2.124.0"})
        self.requests.append(request)
        if self.status != 200:
            return httpx.Response(self.status, json={"detail": "unknown pipeline"})
        return self.cases.convert_handler(request)

    def run(self, *, older: bool = False, **parameters: Any) -> CapabilityResult:
        """Execute; ``older`` stands for the adapter before it declared its options."""
        adapter = self.cases.provider_with(self._handle)
        adapter.descriptor = adapter.descriptor.model_copy(update={"version": "1.37.0"})
        executor = CapabilityExecutor(
            CapabilityRegistry.from_directory(ROOT / "capabilities"),
            ProviderRegistry([adapter.descriptor]),
            lambda _: _Undeclared(adapter) if older else adapter,
            cache=self.cache,
        )
        return executor.execute(
            self.capability,
            b"document bytes",
            filename=self.filename,
            media_type=self.media_type,
            parameters=parameters or None,
        )

    def fields(self) -> dict[str, str]:
        return self.cases.sent_form_fields(self.requests[-1])


class _Undeclared:
    """An adapter without ``effective_options``, as both were before the fix."""

    def __init__(self, adapter: Any) -> None:
        self._adapter = adapter

    def __getattr__(self, name: str) -> Any:
        if name == "effective_options":
            raise AttributeError(name)
        return getattr(self._adapter, name)


@pytest.fixture(params=sorted(CASES))
def harness(request: pytest.FixtureRequest) -> Harness:
    return Harness(request.param)


def test_a_result_cached_before_the_options_is_not_served(harness: Harness) -> None:
    old = harness.run(older=True)
    assert harness.run(older=True).provenance.cache_hit is True
    assert len(harness.requests) == 1

    fresh = harness.run()

    assert fresh.provenance.cache_hit is False
    assert len(harness.requests) == 2
    assert SENT.items() <= harness.fields().items()
    # Only the options tell the two apart.
    assert fresh.provenance.cache_key != old.provenance.cache_key
    assert fresh.provenance.model_versions == old.provenance.model_versions
    assert fresh.provenance.parameters_hash == old.provenance.parameters_hash


def test_a_result_made_with_the_options_is_served_again(harness: Harness) -> None:
    fresh = harness.run()
    again = harness.run()

    assert len(harness.requests) == 1
    assert again.provenance.cache_hit is True
    assert again.document == fresh.document
    assert again.provenance.cache_key == fresh.provenance.cache_key


def test_a_refusal_by_the_sidecar_is_an_error_and_is_not_cached(harness: Harness) -> None:
    harness.status = 422
    with pytest.raises(ProviderExecutionError):
        harness.run()

    assert len(harness.requests) == 1  # no second try without the options
    assert harness.cache.entries == {}


def test_ocr_binds_the_language_and_flag_it_sends() -> None:
    harness = Harness("document.ocr")
    default = harness.run()
    chosen = harness.run(ocr_lang="en", force_ocr=False)

    assert harness.fields()["ocr_lang"] == "iso:en"
    assert harness.fields()["force_ocr"] == "false"
    assert chosen.provenance.cache_key != default.provenance.cache_key
    assert harness.run(ocr_lang="en", force_ocr=False).provenance.cache_hit is True


def test_ocr_refuses_a_malformed_language_before_any_conversion() -> None:
    harness = Harness("document.ocr")
    with pytest.raises(InvalidInputError):
        harness.run(ocr_lang="not a language")
    assert harness.requests == []
