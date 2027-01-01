"""``document.export.docx@2`` and ``document.export.pdf_ua@2`` through the real executor.

The sidecar is a mocked HTTP transport that refuses the formulas a test names, so the
number, order and content of the renders are exact. Rendering with Pandoc and LaTeX is
outside this module.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import jsonschema
import pytest
from docstruct.export.pandoc_ast import build_pandoc_ast, degrade_math_to_text
from fastapi.testclient import TestClient
from tests.fixtures.doubtful_tables import DOUBTFUL_TABLES, width_warnings

from acessilia_toolbox.api.app import create_app
from acessilia_toolbox.api.mcp import ToolboxMCPServer
from acessilia_toolbox.core.capability import CapabilityRegistry
from acessilia_toolbox.core.errors import (
    InvalidInputError,
    OperationCancelledError,
    PayloadTooLargeError,
    ProviderTimeoutError,
    ProviderUnavailableError,
    RenderRejectedError,
    ToolboxError,
)
from acessilia_toolbox.core.executor import CapabilityExecutor
from acessilia_toolbox.core.operations import Operation, ProviderCallEvidence
from acessilia_toolbox.core.provider import ProviderRegistry
from acessilia_toolbox.operations import canonical_export as gate
from acessilia_toolbox.operations import canonical_render as render
from acessilia_toolbox.operations.pdf_math_recovery import MathRecovery
from acessilia_toolbox.providers import create_adapter, pandoc_canonical
from acessilia_toolbox.providers.pandoc_sidecar import PandocSidecarProvider
from acessilia_toolbox.providers.storage import FilesystemArtifactStore

ROOT = Path(__file__).resolve().parents[2]
FIXTURES = ROOT / "tests" / "fixtures" / "canonical_export" / "v1"
CAPABILITIES = CapabilityRegistry.from_directory(ROOT / "capabilities")
PROVIDERS = ProviderRegistry.from_file(ROOT / "providers-config.yaml")
VERSIONS = {
    "version": "1.1.0",
    "pandoc": "3.9.0.2",
    "engine": "lualatex",
    "engine_version": "LuaHBTeX 1.22.0",
    "latex_kernel": "2025-11-01",
    "template_sha256": "ab" * 32,
}
MAGIC = {"docx": b"PK\x03\x04", "pdf_ua": b"%PDF-1.7 "}
SECRET = "/tmp/pdf-ua-xyz/input.tex"
RECOVER = {"policy": "degrade_math", "max_attempts": 8}


class MemoryCache:
    def __init__(self) -> None:
        self.entries: dict[str, Any] = {}

    def get(self, key: str) -> Any:
        return self.entries.get(key)

    def put(self, key: str, value: Any) -> None:
        self.entries[key] = value


class Sidecar:
    """Refuses an AST that still has one of the ``refused`` formulas as math."""

    def __init__(self, refused: set[str] | None = None) -> None:
        self.refused = refused or set()
        self.renders: list[bytes] = []
        self.bodies: list[bytes] = []
        self.diagnostic_requests: list[bool] = []
        self.diagnostics: Any = None
        self.diagnostics_complete: bool | None = None
        self.before: Callable[[int], httpx.Response | None] = lambda _: None

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/version":
            return httpx.Response(200, json=VERSIONS)
        body = request.read()
        self.bodies.append(body)
        diagnose = b'name="math_diagnostics"' in body
        self.diagnostic_requests.append(diagnose)
        ast = body[body.index(b"{") : body.rindex(b"}") + 1]
        self.renders.append(ast)
        answer = self.before(len(self.renders))
        if answer is not None:
            return answer
        if self.refused & set(math_of(json.loads(ast))):
            response = refusal(f"! Undefined control sequence. {SECRET} \\chemfig{{SEGREDO}}")
            if diagnose and self.diagnostics is not None:
                return httpx.Response(
                    422, json={
                        **response.json(),
                        "rejection": "undefined_command",
                        "refused_math_indices": self.diagnostics,
                        "refused_math_indices_complete": self.diagnostics_complete,
                    }
                )
            return response
        kind = "docx" if request.url.path.endswith("docx") else "pdf_ua"
        return httpx.Response(200, content=MAGIC[kind] + ast)


MARKERS = {f"[{end}{word}]" for word in ("imagem", "tabela", "fórmula") for end in ("", "/")}


def refusal(detail: str, status: int = 422) -> httpx.Response:
    return httpx.Response(status, json={"detail": f"pandoc failed: {detail}"})


def math_of(node: Any) -> list[str]:
    if isinstance(node, list):
        return [found for item in node for found in math_of(item)]
    if isinstance(node, dict):
        if node.get("t") == "Math":
            return [node["c"][1]]
        return [found for value in node.values() for found in math_of(value)]
    return []


@pytest.fixture
def sidecar(monkeypatch) -> Sidecar:
    server = Sidecar()
    monkeypatch.setattr(
        PandocSidecarProvider,
        "_client",
        lambda self, timeout=None: httpx.Client(
            transport=httpx.MockTransport(server), base_url="http://sidecar"
        ),
    )
    return server


@pytest.fixture
def store(tmp_path: Path) -> FilesystemArtifactStore:
    return FilesystemArtifactStore(tmp_path / "store")


def request_for(
    output_format: str = "pdf_ua",
    *,
    formulas: int | None = None,
    recovery: dict[str, Any] | None = None,
) -> dict[str, Any]:
    value: dict[str, Any] = json.loads((FIXTURES / "positive/varied-request.json").read_text())
    if formulas is not None:
        value["document"]["sections"][0]["blocks"] = [
            {"id": f"m{i}", "type": "math", "text": f"x_{{{i}}}"} for i in range(formulas)
        ]
    value["contract"] = "canonical-export@2"
    value["format"] = value["authorization"]["profile"] = output_format
    value["authorization"]["recovery"] = recovery or {"policy": "none"}
    return value


def body(value: dict[str, Any]) -> bytes:
    value["source"]["digest"] = gate.digest(value["document"])
    return gate.encode(value)


def executor(store: FilesystemArtifactStore | None, **kwargs: Any) -> CapabilityExecutor:
    return CapabilityExecutor(CAPABILITIES, PROVIDERS, create_adapter, store=store, **kwargs)


def run(runner: CapabilityExecutor, value: dict[str, Any] | bytes, **kwargs: Any):
    payload = value if isinstance(value, bytes) else body(value)
    output_format = "pdf_ua" if isinstance(value, bytes) else value["format"]
    kwargs = {
        "filename": "apostila.json",
        "media_type": "application/json",
        "capability_version": 2,
        **kwargs,
    }
    return runner.execute(f"document.export.{output_format}", payload, **kwargs)


def stored_files(tmp_path: Path) -> list[Path]:
    return [path for path in (tmp_path / "store").rglob("*") if path.is_file()]


# --- Contract and results ----------------------------------------------------------


@pytest.mark.parametrize("output_format", ["docx", "pdf_ua"])
def test_the_file_is_the_one_an_ast_caller_would_get(store, sidecar, output_format):
    value = request_for(output_format)

    result = run(executor(store), value)

    document = result.document
    expected = build_pandoc_ast(
        gate.strip_internal_audit_blocks(
            gate.sanitize_canonical_document(value["document"]), output_format
        ),
        target_format=output_format,
    )
    expected.pop("source_document")
    assert [json.loads(ast) for ast in sidecar.renders] == [expected]
    artifact = store.get(document["artifact"]["artifact_id"])
    receipt = store.get(document["receipt"]["artifact_id"])
    assert artifact == MAGIC[output_format] + sidecar.renders[0]
    assert document["recovery"] == {
        "attempts": 0,
        "total_formulas": 1,
        "degraded_formulas": [],
        "stopped_by": "complete",
        "rejection": None,
    }
    render.verify_render(
        render.parse_render_request(body(value), served=output_format),
        receipt,
        artifact,
        expected_evidence_digest=document["receipt"]["artifact_id"],
    )
    names = {ref.artifact_id: ref.filename for ref in result.artifacts}
    suffix = {"docx": "docx", "pdf_ua": "pdf"}[output_format]
    assert names[document["artifact"]["artifact_id"]] == f"apostila.{suffix}"


@pytest.mark.parametrize("output_format", ["docx", "pdf_ua"])
def test_a_table_caption_reaches_the_renderer_where_it_is_printed(store, sidecar, output_format):
    """In the caption's blocks: Pandoc prints no short caption (A11yDevs/acessilia#1302)."""
    value = request_for(output_format)
    value["document"]["sections"][0]["blocks"].append(
        {
            "id": "rain",
            "type": "table",
            "table_ast": {"caption": "Tabela 1", "body": [{"cells": [{"text": "chuva"}]}]},
        }
    )

    run(executor(store), value)

    words = [{"t": "Str", "c": "Tabela"}, {"t": "Space"}, {"t": "Str", "c": "1"}]
    tables = [b for b in json.loads(sidecar.renders[0])["blocks"] if b["t"] == "Table"]
    assert tables[-1]["c"][1] == [None, [{"t": "Plain", "c": words}]]


@pytest.mark.parametrize("output_format", ["docx", "pdf_ua"])
@pytest.mark.parametrize("block,place,words", DOUBTFUL_TABLES, ids=["inferred-header", "span"])
def test_a_table_doubtful_under_its_header_is_rendered_and_named_in_the_receipt(
    store, sidecar, output_format, block, place, words
):
    value = request_for(output_format)
    value["document"]["sections"][0]["blocks"].append(block)

    document = run(executor(store), value).document

    assert [word for word in words if f'"{word}"'.encode() not in sidecar.renders[-1]] == []
    receipt = json.loads(store.get(document["receipt"]["artifact_id"]))
    assert (block["id"], *place) in width_warnings(receipt)


@pytest.mark.parametrize("output_format,refused", [("docx", None), ("pdf_ua", "x_{1}")])
def test_the_renderer_receives_each_object_between_its_markers(
    store, sidecar, output_format, refused
):
    sidecar.refused = {refused} if refused else set()
    value = request_for(
        output_format, formulas=2, recovery=RECOVER if refused else {"policy": "none"}
    )
    value["document"]["sections"][0]["blocks"] += [
        {"id": "i", "type": "image", "alt_text": "Gato"},
        {"id": "t", "type": "table", "table_ast": {"body": [{"cells": [{"text": "chuva"}]}]}},
    ]
    plain = json.loads(json.dumps(value))
    run(executor(store), plain)
    unmarked = json.loads(sidecar.renders[-1])["blocks"]
    value["authorization"]["options"]["object_markers"] = {
        "image": "imagem", "table": "tabela", "math": "fórmula"
    }

    document = run(executor(store), value).document

    # The file delivered, after the recovery: the same blocks, each one between its markers.
    blocks = json.loads(sidecar.renders[-1])["blocks"]
    markers = [
        (place, block["c"][0]["c"])
        for place, block in enumerate(blocks)
        if block["t"] == "Para" and str(block["c"][0].get("c")) in MARKERS
    ]
    assert [word for _, word in markers] == [
        *["[fórmula]", "[/fórmula]"] * 2, "[imagem]", "[/imagem]", "[tabela]", "[/tabela]",
    ]
    for (start, _), (end, _) in zip(markers[::2], markers[1::2], strict=True):
        assert end > start + 1
    places = {place for place, _ in markers}
    assert [block for place, block in enumerate(blocks) if place not in places] == unmarked
    assert math_of(blocks) == math_of(unmarked)
    receipt = json.loads(store.get(document["receipt"]["artifact_id"]))
    steps = [step["algorithm"].split("@")[0].split(".")[-1] for step in receipt["transformations"]]
    assert steps == [
        "strip_internal_audit_blocks",
        "wrap_object_markers",
        "build_pandoc_ast",
        *(["degrade_math_to_text"] if refused else []),
    ]
    assert document["recovery"]["degraded_formulas"] == ([1] if refused else [])
    for name, instance in (("request", value), ("receipt", receipt)):
        schema = json.loads((ROOT / f"schemas/canonical-export-{name}@2.json").read_text())
        jsonschema.validate(instance, schema)


@pytest.mark.parametrize("output_format,refused", [("docx", None), ("pdf_ua", "x_{1}")])
def test_published_schemas_describe_real_requests_and_results(
    store, sidecar, output_format, refused
):
    sidecar.refused = {refused} if refused else set()
    value = request_for(
        output_format, formulas=3, recovery=RECOVER if refused else {"policy": "none"}
    )

    document = run(executor(store), value).document

    receipt = json.loads(store.get(document["receipt"]["artifact_id"]))
    assert receipt["recovery"] == document["recovery"]
    assert len(receipt["transformations"]) == (3 if refused else 2)
    for name, instance in (("request", value), ("receipt", receipt), ("result", document)):
        schema = json.loads((ROOT / f"schemas/canonical-export-{name}@2.json").read_text())
        jsonschema.Draft202012Validator.check_schema(schema)
        jsonschema.validate(instance, schema)


def test_the_schema_and_the_parser_refuse_a_recovery_for_docx():
    value = request_for("docx", recovery=RECOVER)
    schema = json.loads((ROOT / "schemas/canonical-export-request@2.json").read_text())
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate(value, schema)
    with pytest.raises(InvalidInputError):
        render.parse_render_request(body(value), served="docx")


# --- Recovery ------------------------------------------------------------------------


@pytest.mark.parametrize("refused", [{0}, {5}, {1, 6}, {0, 1, 2, 3, 4, 5, 6, 7}])
def test_the_delivered_pdf_shows_exactly_the_reported_formulas_as_text(store, sidecar, refused):
    sidecar.refused = {f"x_{{{index}}}" for index in refused}

    document = run(executor(store), request_for(formulas=8, recovery=RECOVER)).document

    recovery = document["recovery"]
    degraded = set(recovery["degraded_formulas"])
    assert refused <= degraded
    assert recovery["attempts"] == len(sidecar.renders) - 1 <= 8
    assert recovery["rejection"] == "undefined_command"
    if recovery["stopped_by"] == "complete":
        assert degraded == refused
    artifact = store.get(document["artifact"]["artifact_id"])
    shown = math_of(json.loads(artifact.removeprefix(MAGIC["pdf_ua"])))
    assert shown == [f"x_{{{i}}}" for i in range(8) if i not in degraded]
    source = json.loads(sidecar.renders[0])
    assert json.loads(artifact.removeprefix(MAGIC["pdf_ua"])) == degrade_math_to_text(
        source, indices=degraded
    )


def test_a_formula_without_mathml_is_tried_first(store, sidecar):
    sidecar.refused = {"x_{6}"}
    value = request_for(formulas=8, recovery=RECOVER)
    for index, block in enumerate(value["document"]["sections"][0]["blocks"]):
        if index != 6:
            block["metadata"] = {"mathml": "<math/>"}

    recovery = run(executor(store), value).document["recovery"]

    assert (recovery["attempts"], recovery["degraded_formulas"]) == (1, [6])


def test_diagnosed_refusals_preserve_the_other_formulas_with_two_attempts(store, sidecar):
    sidecar.refused = {"x_{1}", "x_{8}", "x_{10}"}
    sidecar.diagnostics = [1, 8, 10]
    value = request_for(formulas=12, recovery={"policy": "degrade_math", "max_attempts": 2})

    document = run(executor(store), value).document

    recovery = document["recovery"]
    assert recovery["attempts"] == 2
    assert recovery["degraded_formulas"] == [1, 8, 10]
    assert recovery["stopped_by"] == "complete"
    assert sidecar.diagnostic_requests == [True, False, False]
    assert b'name="recovery_attempts"\r\n\r\n2' in sidecar.bodies[0]
    artifact = store.get(document["artifact"]["artifact_id"])
    shown = math_of(json.loads(artifact.removeprefix(MAGIC["pdf_ua"])))
    assert shown == [f"x_{{{i}}}" for i in range(12) if i not in {1, 8, 10}]
    receipt = json.loads(store.get(document["receipt"]["artifact_id"]))
    assert receipt["recovery"] == recovery


def test_complete_diagnosis_recovers_all_text_and_is_cacheable(store, sidecar):
    sidecar.refused = {"x_{0}", "x_{1}", "x_{2}"}
    sidecar.diagnostics = [0, 1, 2]
    sidecar.diagnostics_complete = True
    cache = MemoryCache()
    value = request_for(formulas=3, recovery={"policy": "degrade_math", "max_attempts": 2})

    recovery = run(executor(store, cache=cache), value).document["recovery"]

    assert recovery["attempts"] == 1
    assert recovery["degraded_formulas"] == [0, 1, 2]
    assert recovery["stopped_by"] == "complete"
    assert len(sidecar.renders) == 2  # initial refusal plus accepted recovery render
    assert cache.entries


@pytest.mark.parametrize("diagnostics", [[-1], [True], [99], ["1"], "1"])
def test_invalid_diagnostics_use_the_existing_search(store, sidecar, diagnostics):
    sidecar.refused = {"x_{1}", "x_{8}", "x_{10}"}
    sidecar.diagnostics = diagnostics
    value = request_for(formulas=12, recovery={"policy": "degrade_math", "max_attempts": 2})

    recovery = run(executor(store), value).document["recovery"]

    assert recovery["attempts"] == 2
    assert recovery["degraded_formulas"] == list(range(12))
    assert sidecar.diagnostic_requests == [True, False, False]


def test_an_incomplete_diagnosis_keeps_an_attempt_for_a_safe_fallback(store, sidecar):
    sidecar.refused = {"x_{1}", "x_{8}", "x_{10}"}
    sidecar.diagnostics = [1]
    sidecar.diagnostics_complete = False
    value = request_for(formulas=12, recovery={"policy": "degrade_math", "max_attempts": 2})

    recovery = run(executor(store), value).document["recovery"]

    assert recovery["attempts"] == 2
    assert recovery["degraded_formulas"] == [1, *range(7, 12)]
    assert recovery["stopped_by"] == "attempts"
    assert sidecar.diagnostic_requests == [True, False, False]


def test_incomplete_diagnosis_preserves_the_first_accepted_group(store, sidecar):
    sidecar.refused = {"x_{8}", "x_{9}", "x_{10}"}
    sidecar.diagnostics = [8]
    sidecar.diagnostics_complete = False
    value = request_for(formulas=12, recovery={"policy": "degrade_math", "max_attempts": 2})

    recovery = run(executor(store), value).document["recovery"]

    assert recovery["attempts"] == 2
    assert recovery["degraded_formulas"] == [7, 8, 9, 10, 11]
    assert recovery["stopped_by"] == "attempts"


def test_partial_diagnosis_keeps_valid_formulas_with_two_attempts():
    calls = []
    refused = {3, 4}

    def render(degraded):
        calls.append(degraded)
        if not refused <= degraded:
            raise RenderRejectedError("formula refused", rejection="undefined_command")
        return b"accepted PDF"

    recovery = MathRecovery(
        render,
        total=5,
        suspects=frozenset(),
        diagnosed=frozenset({3}),
        max_attempts=2,
        renders_left_in_time=lambda: 2,
        diagnosis_complete=False,
    ).run()

    assert calls == [frozenset({2, 3, 4}), frozenset({3, 4})]
    assert recovery.attempts == 2
    assert recovery.degraded == frozenset({3, 4})
    assert recovery.stopped_by == "attempts"


def test_partial_diagnosis_does_not_repeat_a_proven_refusal():
    calls = []

    def render(degraded):
        calls.append(degraded)
        if 1 not in degraded:
            raise RenderRejectedError("formula refused", rejection="undefined_command")
        return b"accepted PDF"

    recovery = MathRecovery(
        render,
        total=2,
        suspects=frozenset(),
        diagnosed=frozenset({0}),
        max_attempts=3,
        renders_left_in_time=lambda: 3,
        diagnosis_complete=False,
    ).run()

    assert calls == [frozenset({0, 1}), frozenset({0})]
    assert recovery.degraded == frozenset({0, 1})
    assert recovery.attempts == 2
    assert recovery.stopped_by == "complete"


def test_partial_diagnosis_continues_after_a_generic_single_formula_rejection():
    calls = []

    def render(degraded):
        calls.append(degraded)
        if degraded == frozenset({3, 4}):
            raise RenderRejectedError("formula rejected", rejection="render_failed")
        if 4 not in degraded:
            raise RenderRejectedError("formula refused", rejection="undefined_command")
        return b"accepted PDF"

    recovery = MathRecovery(
        render,
        total=5,
        suspects=frozenset(),
        diagnosed=frozenset({3}),
        diagnosis_complete=False,
        max_attempts=4,
        renders_left_in_time=lambda: 4,
    ).run()

    assert calls == [frozenset({2, 3, 4}), frozenset({3, 4}), frozenset({2, 3})]
    assert recovery.degraded == frozenset({2, 3, 4})
    assert recovery.attempts == 3
    assert recovery.stopped_by == "attempts"
    assert recovery.inconclusive


def test_complete_diagnosis_mismatch_falls_back_to_all_text():
    calls = []
    refused = {3, 4}

    def render(degraded):
        calls.append(degraded)
        if not refused <= degraded:
            raise RenderRejectedError("formula refused", rejection="undefined_command")
        return b"accepted PDF"

    recovery = MathRecovery(
        render,
        total=5,
        suspects=frozenset(),
        diagnosed=frozenset({3}),
        diagnosis_complete=True,
        max_attempts=2,
        renders_left_in_time=lambda: 2,
    ).run()

    assert calls == [frozenset({3}), frozenset(range(5))]
    assert recovery.degraded == frozenset(range(5))
    assert recovery.attempts == 2


def test_partial_diagnosis_tries_the_opposite_half_before_refining(store):
    calls = []
    refused = {0, 1}

    def render(degraded):
        calls.append(degraded)
        if not refused <= degraded:
            raise RenderRejectedError("formula refused", rejection="undefined_command")
        return b"accepted PDF"

    recovery = MathRecovery(
        render,
        total=12,
        suspects=frozenset(),
        diagnosed=frozenset({0}),
        max_attempts=3,
        renders_left_in_time=lambda: 3,
    ).run()

    assert calls == [frozenset({0, *range(6, 12)}), frozenset(range(6)),
                     frozenset({0, *range(3, 6)})]
    assert recovery.attempts == 3
    assert recovery.degraded == frozenset(range(6))
    assert recovery.stopped_by == "attempts"


def test_generic_refusal_still_tries_the_other_half_with_budget_left():
    calls = []

    def render(degraded):
        calls.append(degraded)
        if degraded == frozenset({3}):
            raise RenderRejectedError("other renderer failure", rejection="render_failed")
        if 2 not in degraded:
            raise RenderRejectedError("formula refused", rejection="undefined_command")
        return b"accepted PDF"

    recovery = MathRecovery(
        render,
        total=4,
        suspects=frozenset(),
        max_attempts=4,
        renders_left_in_time=lambda: 4,
    ).run()

    assert calls == [frozenset({2, 3}), frozenset({3}), frozenset({2}), frozenset()]
    assert recovery.degraded == frozenset({2})
    assert recovery.attempts == 4
    assert recovery.stopped_by == "complete"
    assert not recovery.inconclusive


def test_single_remaining_attempt_does_not_confirm_the_unprobed_half():
    calls = []
    refused = {0, 1}

    def render(degraded):
        calls.append(degraded)
        if not refused <= degraded:
            raise RenderRejectedError("formula refused", rejection="undefined_command")
        return b"accepted PDF"

    recovery = MathRecovery(
        render,
        total=3,
        suspects=frozenset(),
        diagnosed=frozenset({1}),
        max_attempts=2,
        renders_left_in_time=lambda: 2,
    ).run()

    assert calls == [frozenset({1, 2}), frozenset({0, 1, 2})]
    assert recovery.degraded == frozenset({0, 1, 2})
    assert recovery.stopped_by == "attempts"


def test_structured_diagnosis_survives_a_truncated_error_message(store, sidecar):
    sidecar.refused = {"x_{1}", "x_{8}", "x_{10}"}
    sidecar.before = lambda count: (
        httpx.Response(422, json={
            "detail": "long log tail without the original error",
            "rejection": "undefined_command",
            "refused_math_indices": [1, 8, 10],
            "refused_math_indices_complete": True,
        }) if count == 1 else None
    )
    value = request_for(formulas=12, recovery={"policy": "degrade_math", "max_attempts": 2})

    recovery = run(executor(store), value).document["recovery"]

    assert recovery["degraded_formulas"] == [1, 8, 10]
    assert recovery["rejection"] == "undefined_command"


def test_an_inconclusive_diagnosis_does_not_cache_a_degraded_file(store, sidecar):
    sidecar.refused = {"x_{1}", "x_{8}", "x_{10}"}
    cache = MemoryCache()
    runner = executor(store, cache=cache)
    value = request_for(formulas=12, recovery={"policy": "degrade_math", "max_attempts": 2})

    first = run(runner, value).document["recovery"]
    assert first["stopped_by"] == "attempts"
    assert cache.entries == {}

    sidecar.diagnostics = [1, 8, 10]
    second = run(runner, value).document["recovery"]
    assert second["degraded_formulas"] == [1, 8, 10]
    assert second["stopped_by"] == "complete"
    assert cache.entries


def test_generic_render_failures_keep_the_existing_recovery_cache_policy(store, sidecar):
    sidecar.refused = {"x_{1}", "x_{8}", "x_{10}"}
    sidecar.before = lambda count: refusal("! Missing $ inserted.") if count == 1 else None
    cache = MemoryCache()

    recovery = run(
        executor(store, cache=cache),
        request_for(formulas=12, recovery={"policy": "degrade_math", "max_attempts": 2}),
    ).document["recovery"]

    assert recovery["rejection"] == "render_failed"
    assert recovery["stopped_by"] == "attempts"
    assert cache.entries


def test_generic_rejection_during_restoration_is_inconclusive_and_not_cached(store, sidecar):
    sidecar.refused = {"x_{0}"}
    sidecar.diagnostics = [0]
    sidecar.diagnostics_complete = False
    sidecar.before = lambda count: refusal("! Missing $ inserted.") if count == 3 else None
    cache = MemoryCache()
    runner = executor(store, cache=cache)
    value = request_for(formulas=4, recovery={"policy": "degrade_math", "max_attempts": 8})

    first = run(runner, value).document["recovery"]
    assert first["stopped_by"] == "attempts"
    assert cache.entries == {}

    sidecar.before = lambda _: None
    second = run(runner, value).document["recovery"]
    assert second["stopped_by"] == "complete"
    assert second["degraded_formulas"] == [0]
    assert cache.entries


def test_generic_restoration_does_not_cache_even_after_a_generic_initial_failure(store, sidecar):
    sidecar.refused = {"x_{0}"}
    sidecar.before = lambda count: (
        refusal("! Missing $ inserted.") if count in (1, 3) else None
    )
    cache = MemoryCache()
    recovery = run(
        executor(store, cache=cache),
        request_for(formulas=4, recovery={"policy": "degrade_math", "max_attempts": 3}),
    ).document["recovery"]

    assert recovery["stopped_by"] == "attempts"
    assert cache.entries == {}


def test_legacy_diagnosis_with_generic_refusal_rechecks_all_candidates():
    calls = []

    def render(degraded):
        calls.append(degraded)
        if len(calls) == 2:
            raise RenderRejectedError("renderer failed", rejection="render_failed")
        if 0 not in degraded:
            raise RenderRejectedError("formula refused", rejection="undefined_command")
        return b"accepted PDF"

    recovery = MathRecovery(
        render,
        total=6,
        suspects=frozenset(),
        diagnosed=frozenset({0}),
        max_attempts=8,
        renders_left_in_time=lambda: 8,
    ).run()

    assert recovery.degraded == frozenset({0})
    assert recovery.stopped_by == "complete"
    assert not recovery.inconclusive


@pytest.mark.parametrize("attempts", [1, 2])
def test_diagnostics_are_only_requested_when_recovery_has_room(store, sidecar, attempts):
    sidecar.refused = {"x_{1}"}
    value = request_for(formulas=3, recovery={"policy": "degrade_math", "max_attempts": attempts})

    run(executor(store), value)

    assert sidecar.diagnostic_requests[0] is (attempts >= 2)
    assert not any(sidecar.diagnostic_requests[1:])


def test_a_majority_hint_is_ignored_when_the_refusals_are_in_its_complement(store, sidecar):
    sidecar.refused = {"x_{8}", "x_{9}", "x_{10}"}
    value = request_for(
        formulas=12,
        recovery={"policy": "degrade_math", "max_attempts": 2},
    )
    for index, block in enumerate(value["document"]["sections"][0]["blocks"]):
        if index >= 7:
            block["metadata"] = {"mathml": "<math/>"}

    document = run(executor(store), value).document

    recovery = document["recovery"]
    assert recovery["attempts"] == 2 == len(sidecar.renders) - 1
    assert recovery["total_formulas"] == 12
    assert recovery["degraded_formulas"] == list(range(6, 12))
    assert recovery["stopped_by"] == "attempts"
    assert recovery["rejection"] == "undefined_command"
    artifact = store.get(document["artifact"]["artifact_id"])
    delivered = json.loads(artifact.removeprefix(MAGIC["pdf_ua"]))
    assert math_of(delivered) == [f"x_{{{index}}}" for index in range(6)]
    receipt = json.loads(store.get(document["receipt"]["artifact_id"]))
    assert receipt["recovery"] == recovery
    assert len(sidecar.renders) <= 1 + value["authorization"]["recovery"]["max_attempts"]


@pytest.mark.parametrize("with_mathml", [False, True], ids=["all-suspects", "no-suspects"])
def test_crossing_refusals_use_safe_fallback_when_the_budget_ends(store, sidecar, with_mathml):
    sidecar.refused = {"x_{1}", "x_{8}", "x_{10}"}
    value = request_for(
        formulas=12,
        recovery={"policy": "degrade_math", "max_attempts": 2},
    )
    if with_mathml:
        for block in value["document"]["sections"][0]["blocks"]:
            block["metadata"] = {"mathml": "<math/>"}

    document = run(executor(store), value).document

    recovery = document["recovery"]
    assert recovery["attempts"] == 2 == len(sidecar.renders) - 1
    assert recovery["total_formulas"] == 12
    assert recovery["degraded_formulas"] == list(range(12))
    assert recovery["stopped_by"] == "attempts"
    artifact = store.get(document["artifact"]["artifact_id"])
    delivered = json.loads(artifact.removeprefix(MAGIC["pdf_ua"]))
    assert math_of(delivered) == []
    receipt = json.loads(store.get(document["receipt"]["artifact_id"]))
    assert receipt["recovery"] == recovery


@pytest.mark.parametrize("attempts", [1, 2, 3])
def test_the_attempt_limit_still_delivers_an_accepted_file(store, sidecar, attempts):
    sidecar.refused = {"x_{3}"}
    policy = {"policy": "degrade_math", "max_attempts": attempts}

    result = run(executor(store), request_for(formulas=8, recovery=policy))

    recovery = result.document["recovery"]
    assert recovery["attempts"] == attempts == len(sidecar.renders) - 1
    assert recovery["stopped_by"] == "attempts"
    assert 3 in recovery["degraded_formulas"]


def test_without_authorization_a_refused_formula_fails_after_one_render(
    store, sidecar, tmp_path
):
    sidecar.refused = {"x_{0}"}
    with pytest.raises(RenderRejectedError) as refused:
        run(executor(store), request_for(formulas=2))
    assert len(sidecar.renders) == 1
    assert stored_files(tmp_path) == []
    payload = json.dumps(refused.value.to_payload())
    assert refused.value.code == "invalid_input"
    assert "SEGREDO" not in payload and SECRET not in payload


def test_a_document_refused_without_any_formula_fails(store, sidecar, tmp_path):
    sidecar.before = lambda _: refusal("! LaTeX Error")
    with pytest.raises(RenderRejectedError):
        run(executor(store), request_for(formulas=4, recovery=RECOVER))
    assert len(sidecar.renders) == 4  # the first one, each half and no formula at all
    assert stored_files(tmp_path) == []


@pytest.mark.parametrize(
    "answer,error",
    [
        (refusal("AST exceeds", 413), InvalidInputError),
        (refusal("AST is not valid", 400), InvalidInputError),
        (httpx.Response(422, json={"detail": "raw TeX blocks are not accepted"}),
         InvalidInputError),
        (refusal("x", 503), ProviderUnavailableError),
        (refusal("x", 504), ProviderTimeoutError),
    ],
)
@pytest.mark.parametrize("at", [1, 2])
def test_only_a_refused_content_starts_or_continues_the_recovery(
    store, sidecar, tmp_path, answer, error, at
):
    sidecar.refused = {"x_{0}"}
    sidecar.before = lambda count: answer if count == at else None
    with pytest.raises(error) as failure:
        run(executor(store), request_for(formulas=4, recovery=RECOVER))
    assert not isinstance(failure.value, RenderRejectedError)
    assert len(sidecar.renders) == at
    assert stored_files(tmp_path) == []


# --- Time, cancellation and cache ------------------------------------------------------


def clock(monkeypatch, sidecar: Sidecar, seconds: float) -> None:
    """A clock on which each render takes ``seconds``."""
    now = [0.0]

    def advance(_: int) -> None:
        now[0] += seconds

    sidecar.before = advance
    monkeypatch.setattr(pandoc_canonical, "perf_counter", lambda: now[0])


def test_the_time_limit_delivers_the_best_file_and_does_not_cache_it(
    store, sidecar, monkeypatch
):
    sidecar.refused = {"x_{0}"}
    clock(monkeypatch, sidecar, 150.0)
    cache = MemoryCache()

    recovery = run(
        executor(store, cache=cache), request_for(formulas=8, recovery=RECOVER)
    ).document["recovery"]

    # 600 s in all and 180 s reserved for each render: 150, 300 and 450 s.
    assert len(sidecar.renders) == 3
    assert recovery["stopped_by"] == "time"
    assert 0 in recovery["degraded_formulas"]
    assert cache.entries == {}


def test_no_render_starts_without_time_for_it(store, sidecar, monkeypatch, tmp_path):
    sidecar.refused = {"x_{0}"}
    clock(monkeypatch, sidecar, 430.0)
    with pytest.raises(ProviderTimeoutError):
        run(executor(store), request_for(formulas=8, recovery=RECOVER))
    assert len(sidecar.renders) == 1
    assert stored_files(tmp_path) == []


def test_a_short_time_goes_straight_to_the_document_without_formulas(
    store, sidecar, monkeypatch
):
    sidecar.refused = {"x_{0}"}
    clock(monkeypatch, sidecar, 300.0)
    recovery = run(executor(store), request_for(formulas=8, recovery=RECOVER)).document["recovery"]
    assert recovery["attempts"] == 1
    assert recovery["degraded_formulas"] == list(range(8))
    assert recovery["stopped_by"] == "time"


@pytest.mark.parametrize(
    "build,renders", [("build_pandoc_ast", 0), ("degrade_math_to_text", 1)], ids=["first", "retry"]
)
def test_a_cancel_while_the_ast_is_built_starts_no_render(
    store, sidecar, monkeypatch, tmp_path, build, renders
):
    operation = Operation(
        operation_id="op", task_id="t", attempt_id=None, capability_id="document.export.pdf_ua"
    )
    operation.provider_call = ProviderCallEvidence()  # type: ignore[attr-defined]
    sidecar.refused = {"x_{0}"}
    original = getattr(render, build)

    def cancel_after_building(*args: Any, **kwargs: Any) -> Any:
        built = original(*args, **kwargs)
        operation.cancel_event.set()
        return built

    monkeypatch.setattr(render, build, cancel_after_building)
    with pytest.raises(OperationCancelledError):
        run(
            executor(store),
            request_for(formulas=8, recovery=RECOVER),
            operation=operation,
        )
    assert len(sidecar.renders) == renders
    assert stored_files(tmp_path) == []


def test_a_cancel_stops_before_the_next_render(store, sidecar, tmp_path):
    operation = Operation(
        operation_id="op", task_id="t", attempt_id=None, capability_id="document.export.pdf_ua"
    )
    evidence = ProviderCallEvidence()
    operation.provider_call = evidence  # type: ignore[attr-defined]
    sidecar.refused = {"x_{0}"}

    def cancel_during_the_second(count: int) -> None:
        if count == 2:
            operation.cancel_event.set()

    sidecar.before = cancel_during_the_second
    with pytest.raises(OperationCancelledError):
        run(
            executor(store),
            request_for(formulas=8, recovery=RECOVER),
            operation=operation,
        )
    assert len(sidecar.renders) == 2
    assert evidence.returned, "no render was running, so the execution is over"
    assert stored_files(tmp_path) == []


def test_the_cache_answers_a_complete_recovery_and_separates_the_policies(store, sidecar):
    sidecar.refused = {"x_{1}"}
    runner = executor(store, cache=MemoryCache())
    first = run(runner, request_for(formulas=2, recovery=RECOVER))
    renders = len(sidecar.renders)

    again = run(runner, request_for(formulas=2, recovery=RECOVER))

    assert again.provenance.cache_hit
    assert again.document == first.document
    assert len(sidecar.renders) == renders
    with pytest.raises(RenderRejectedError):
        run(runner, request_for(formulas=2))


@pytest.mark.parametrize("output_format", ["docx", "pdf_ua"])
def test_a_file_made_under_another_docstruct_is_not_reused(
    store, sidecar, monkeypatch, output_format
):
    """Docstruct builds the AST, so a file of 0.6.5 has no captions to give under 0.6.6."""
    runner = executor(store, cache=MemoryCache())
    installed = pandoc_canonical.version
    with monkeypatch.context() as old:
        old.setattr(
            pandoc_canonical,
            "version",
            lambda name: "0.6.5" if name == "acessilia-docstruct" else installed(name),
        )
        previous = run(runner, request_for(output_format))
        assert run(runner, request_for(output_format)).provenance.cache_hit

    current = run(runner, request_for(output_format))

    assert previous.provenance.model_versions["docstruct"] == "0.6.5"
    assert current.provenance.model_versions["docstruct"] == installed("acessilia-docstruct")
    assert not current.provenance.cache_hit
    assert run(runner, request_for(output_format)).provenance.cache_hit


@pytest.mark.parametrize(
    ("output_format", "name", "shapes"),
    [
        ("docx", "docx_template_sha256", True),
        ("docx", "repeated_title_filter_sha256", True),
        ("docx", "template_sha256", False),
        ("docx", "formula_alt_filter_sha256", False),
        ("pdf_ua", "template_sha256", True),
        ("pdf_ua", "repeated_title_filter_sha256", True),
        ("pdf_ua", "formula_alt_filter_sha256", True),
        ("pdf_ua", "docx_template_sha256", False),
    ],
)
def test_only_the_renderer_files_that_shape_a_format_are_in_its_identity(
    store, sidecar, monkeypatch, output_format, name, shapes
):
    """The version is the same: only the content of one template or filter differs."""
    runner = executor(store, cache=MemoryCache())
    run(runner, request_for(output_format))
    monkeypatch.setitem(VERSIONS, name, "cd" * 32)

    changed = run(runner, request_for(output_format))

    assert changed.provenance.cache_hit is not shapes
    receipt = json.loads(store.get(changed.document["receipt"]["artifact_id"]))
    assert (receipt["renderer"]["toolchain"].get(name) == "cd" * 32) is shapes


def test_a_repeated_operation_replays_a_time_limited_result(store, sidecar, monkeypatch):
    monkeypatch.setattr("acessilia_toolbox.api.auth.TOOLBOX_API_KEY", "render-key")
    sidecar.refused = {"x_{0}"}
    clock(monkeypatch, sidecar, 150.0)
    client = TestClient(
        create_app(CAPABILITIES, PROVIDERS, store=store),
        headers={
            "Authorization": "Bearer render-key",
            "X-Acessilia-Task-ID": "task",
            "X-Acessilia-Operation-ID": "op-1",
        },
    )

    def call() -> httpx.Response:
        return client.post(
            "/v1/capabilities/document.export.pdf_ua:execute",
            files={
                "file": (
                    "r.json",
                    body(request_for(formulas=8, recovery=RECOVER)),
                    "application/json",
                )
            },
            data={"version": "2"},
        )

    first = call()
    renders = len(sidecar.renders)
    second = call()

    assert first.status_code == second.status_code == 200, (first.text, second.text)
    assert first.json()["document"]["recovery"]["stopped_by"] == "time"
    assert second.json()["document"] == first.json()["document"]
    assert len(sidecar.renders) == renders


# --- Refusals --------------------------------------------------------------------------


AST = json.dumps(
    {"pandoc-api-version": [1, 23, 1], "meta": {}, "blocks": [{"t": "Para", "c": []}]}
).encode()


@pytest.mark.parametrize("output_format", ["docx", "pdf_ua"])
@pytest.mark.parametrize("version", [None, 2])
def test_an_ast_is_refused_before_rendering_unless_version_1_is_named(
    store, sidecar, output_format, version
):
    def call(**kwargs: Any):
        return executor(store).execute(
            f"document.export.{output_format}",
            AST,
            filename="a.json",
            media_type="application/json",
            parameters={"lang": "pt-BR"},
            **kwargs,
        )

    with pytest.raises(InvalidInputError) as refused:
        call(capability_version=version)
    assert type(refused.value) is InvalidInputError
    assert refused.value.details["reason"] == "pandoc_ast_not_accepted"
    assert "version 1" in refused.value.message
    assert sidecar.renders == []

    sidecar.before = lambda _: httpx.Response(200, content=MAGIC[output_format])
    result = call(capability_version=1)
    assert result.document["media_type"] == render.MEDIA_TYPES[output_format]


@pytest.mark.parametrize("output_format", ["docx", "pdf_ua"])
def test_mcp_refuses_an_ast_with_the_same_code(store, sidecar, tmp_path, output_format):
    path = tmp_path / "ast.json"
    path.write_bytes(AST)
    server = ToolboxMCPServer(CAPABILITIES, PROVIDERS, executor(store))
    [result] = server.call_tool(
        f"document_export_{output_format}", {"file": str(path), "media_type": "application/json"}
    )
    assert result["isError"]
    assert result["_meta"]["io.github.a11ydevs/error"]["code"] == "invalid_input"
    assert "takes a canonical document" in result["content"][0]["text"]
    assert sidecar.renders == []


@pytest.mark.parametrize(
    "change,code",
    [
        (lambda v: v.update(contract="canonical-export@1"), "invalid_input"),
        (lambda v: v.update(extra=1), "invalid_input"),
        (lambda v: v["authorization"].update(recovery="none"), "invalid_input"),
        (lambda v: v["authorization"].update(recovery={**RECOVER, "max_attempts": 9}),
         "invalid_input"),
        (lambda v: v["authorization"].update(recovery={**RECOVER, "max_attempts": 0}),
         "invalid_input"),
        (lambda v: v["authorization"]["options"].update(lang="fr"), "canonical_profile_invalid"),
        (lambda v: v["source"].update(document_id="other"), "canonical_binding_mismatch"),
        (lambda v: v["document"]["sections"][0]["blocks"][0].pop("id"),
         "canonical_schema_invalid"),
    ],
)
def test_a_refused_request_renders_and_stores_nothing(store, sidecar, tmp_path, change, code):
    value = request_for()
    change(value)
    with pytest.raises(ToolboxError) as refused:
        run(executor(store), value)
    assert refused.value.code == code
    assert sidecar.renders == [] and stored_files(tmp_path) == []


def test_the_adapter_serves_version_2_without_the_executor(sidecar):
    value = request_for("docx")
    adapter = create_adapter(PROVIDERS.get("pandoc-docx"))
    result = adapter.execute(  # type: ignore[call-arg]
        "document.export.docx",
        body(value),
        filename="a.json",
        media_type="application/json",
        capability_version=2,
    )
    assert result.document["source"] == value["source"]


def test_a_capability_refuses_the_other_format(store, sidecar):
    with pytest.raises(InvalidInputError) as refused:
        executor(store).execute(
            "document.export.docx",
            body(request_for("pdf_ua")),
            filename="a.json",
            media_type="application/json",
            capability_version=2,
        )
    assert refused.value.details["reason"] == "format_not_served"


def test_size_limits(store, sidecar, monkeypatch):
    big = body(request_for()) + b" " * render.MAX_BYTES
    with pytest.raises(PayloadTooLargeError):
        run(executor(store), big)
    monkeypatch.setattr(render, "MAX_AST_BYTES", 100)
    with pytest.raises(PayloadTooLargeError):
        run(executor(store), request_for())
    assert sidecar.renders == []
    monkeypatch.undo()


def test_a_rendered_file_over_the_limit_is_refused(store, sidecar, monkeypatch, tmp_path):
    monkeypatch.setattr(render, "MAX_ARTIFACT_BYTES", 10)
    with pytest.raises(gate.CanonicalRendererError):
        run(executor(store), request_for())
    assert stored_files(tmp_path) == []


@pytest.mark.parametrize(
    "tamper",
    [
        lambda r: r["recovery"].update(degraded_formulas=[0]),
        lambda r: r["recovery"].update(degraded_formulas=[1, 1]),
        lambda r: r["recovery"].update(degraded_formulas=[]),
        lambda r: r["recovery"].update(attempts=0),
        lambda r: r["recovery"].update(total_formulas=9),
        lambda r: r["recovery"].update(rejection=None),
        lambda r: r["transformations"].pop(),
        lambda r: r["renderer"].update(input_digest="sha256:" + "0" * 64),
        lambda r: r["artifact"].update(size_bytes=1),
        lambda r: r.pop("recovery"),
    ],
)
def test_a_receipt_that_does_not_describe_the_file_is_refused(store, sidecar, tamper):
    sidecar.refused = {"x_{1}"}
    value = request_for(formulas=3, recovery=RECOVER)
    document = run(executor(store), value).document
    artifact = store.get(document["artifact"]["artifact_id"])
    receipt = json.loads(store.get(document["receipt"]["artifact_id"]))
    request = render.parse_render_request(body(value), served="pdf_ua")
    tamper(receipt)
    forged = gate.encode(receipt)
    with pytest.raises(gate.CanonicalBindingError):
        render.verify_render(
            request, forged, artifact, expected_evidence_digest=gate.fingerprint_bytes(forged)
        )


def test_the_search_never_starts_without_room():
    with pytest.raises(ProviderTimeoutError):
        MathRecovery(
            lambda _: b"",
            total=2,
            suspects=frozenset(),
            max_attempts=8,
            renders_left_in_time=lambda: 0,
        ).run()


@pytest.mark.parametrize("rejection", ["undefined_command", "render_failed"])
def test_a_refused_single_formula_does_not_repeat_the_probe(rejection):
    calls = []

    def reject(degraded):
        calls.append(degraded)
        raise RenderRejectedError("refused", rejection=rejection)

    search = MathRecovery(
        reject, total=2, suspects=frozenset(), max_attempts=5, renders_left_in_time=lambda: 5
    )
    search._accepted = (b"accepted", frozenset({0, 1}))
    search._refused = {1}
    search._pending = [[0]]
    search._refine()
    assert calls == [frozenset({1})]
    assert search._refused == ({0, 1} if rejection == "undefined_command" else {1})
    assert search._inconclusive() is (rejection == "render_failed")
    assert search._accepted == (b"accepted", frozenset({0, 1}))
