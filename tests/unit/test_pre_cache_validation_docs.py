"""The published surface of ``execution.pre_cache_validation`` and of the
error precedence #302 introduced (A11yDevs/acessilia-toolbox#305).

The flag is published as a bare boolean in the OpenAPI document, and the
precedence rule is published as prose, so no schema check covers either. A
whole-document freshness check would catch a lost description only because it
compares every byte, and it says nothing about the prose; these tests name the
two properties that matter, so dropping either one fails on its own.

Each assertion is the regression it detects: the flag losing its description in
the app or in the committed document, the parent ``execution`` description
falling back to four flags, and a document that used to state the rule (or the
per-capability consequence of it) silently losing it.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from acessilia_toolbox.api.app import create_app
from acessilia_toolbox.core.capability import CapabilityRegistry
from acessilia_toolbox.core.provider import ProviderRegistry

ROOT = Path(__file__).resolve().parents[2]
FLAG = "pre_cache_validation"
OTHER_FLAGS = ("deterministic", "idempotent", "cacheable", "timeout_hint_seconds")


@pytest.fixture(autouse=True)
def _api_key(monkeypatch: pytest.MonkeyPatch) -> None:
    """Suites outside tests/integration keep the fail-closed default."""
    monkeypatch.setattr("acessilia_toolbox.api.auth.TOOLBOX_API_KEY", "pre-cache-docs-test-key")


def _published() -> dict[str, Any]:
    return create_app(CapabilityRegistry([]), ProviderRegistry([])).openapi()


def _committed() -> dict[str, Any]:
    return json.loads((ROOT / "docs" / "openapi.json").read_text(encoding="utf-8"))


def _doc(name: str) -> str:
    """A document's text with every run of whitespace collapsed to one space."""
    return " ".join((ROOT / "docs" / name).read_text(encoding="utf-8").split())


def test_every_published_document_describes_the_flag():
    """Acceptance of #305: a non-empty description, with the documented meaning."""
    for source, document in (("app", _published()), ("docs/openapi.json", _committed())):
        properties = document["components"]["schemas"]["CapabilityExecution"]["properties"]
        description = properties[FLAG].get("description", "")
        assert description.strip(), f"{source}: {FLAG} carries no description"
        # The promise docs/capability-model.md gives it: validated before the
        # cache is read, never after a hit.
        assert "before the execution cache is read" in description, source
        assert "False (the default) promises nothing" in description, source


def test_the_execution_descriptions_name_the_flag_and_every_sibling():
    """The parent description must not list four flags and leave one unnamed."""
    for source, document in (("app", _published()), ("docs/openapi.json", _committed())):
        schemas = document["components"]["schemas"]
        for name in ("CapabilitySummary", "CapabilityDetail"):
            description = schemas[name]["properties"]["execution"]["description"]
            assert FLAG in description, source
            for flag in OTHER_FLAGS:
                assert flag in description, f"{source}: {name}.execution omits {flag}"


def test_capability_model_states_the_precedence_rule():
    """Acceptance of #305: the rule ruled on PR #304 is published, verbatim."""
    doc = _doc("capability-model.md")

    assert (
        "A client error wins when `validate_request` can reach its verdict from "
        "the request and the Toolbox's own contract code alone." in doc
    )
    assert "checked afterwards, in `execute_validated`" in doc
    assert "unless the validation verdict itself depends on the faulty component" in doc
    assert "Gates the executor runs before the validator are unchanged." in doc
    # The observed consequence, so the rule is not left abstract.
    assert "`invalid_input` (400) or `upload_too_large` (413)" in doc
    assert "`provider_unavailable` (503)" in doc


def test_capability_model_states_the_per_pair_streaming_model():
    """A streaming adapter declares its validated pair; there is no class veto.

    #311 scoped the pre-cache validation and the materialization to the declared
    ``(capability, version)`` pair, so the class-wide refusal ``#306`` tracked is
    superseded. A rewrite that restores ``supports_streaming_input`` as a veto
    fails on the first two assertions; one that keeps pointing at #306 as pending
    fails on the last.
    """
    doc = _doc("capability-model.md")

    assert "a streaming adapter may declare a pre-cache validator for a specific" in doc
    assert "`pre_cache_input_ceiling`" in doc
    assert "The executor materializes the payload only for the declared pair" in doc
    assert "before the cache is read" in doc
    assert "no class-wide streaming-plus-validator" in doc
    assert "issues/306" in doc
    assert "is superseded by the per-pair model" in doc
    # The rule #311 removed must not survive anywhere in the document.
    assert "cannot register a validator" not in doc
    assert "The combination fails closed" not in doc


def test_fusion_compare_states_which_request_errors_beat_the_pin():
    """Acceptance of #305: an invalid body is 400 or 413, a valid one is 503."""
    doc = _doc("fusion-compare.md")

    assert "a request defect wins over the pin refusal" in doc
    assert "an invalid request is still `invalid_input` (400) or `upload_too_large` (413)" in doc
    assert "only a request that passes validation is `provider_unavailable` (503)" in doc


def test_fusion_candidate_states_that_only_the_code_can_differ():
    """The recorded corner: 422 either way, the code may be the request's."""
    doc = _doc("fusion-candidate-f1b.md")

    assert "the status stays `422`" in doc
    assert "the code can be the request's" in doc
    assert "`fusion_candidate_source_corrupt`" in doc
    assert "`fusion_candidate_strategy_unsupported`" in doc
    assert "A caller must branch on the code, not on the status alone" in doc
