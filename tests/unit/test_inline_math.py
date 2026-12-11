"""``document.math.mark_inline@1``: inline math over a PDF text layer (C-09, #1132).

Every case runs the real manifests, executor, provider registry and adapter:
the PDF input, the operation parameters and Docstruct's own detection are the
production ones. Only the deployment's execution cache is a memory double.

The contracts these tests are the regression for, per the ratified R6 addendum
(Core ``design-proposals/core-804-c08-c09-implementation-addendum.md``,
section 5):

- the production PDF is the execute envelope's primary ``artifact_id``, and
  the provider receives its bytes — never the artifact store (section 5.2);
- ``pages``, ``policy``, ``elements`` and ``overlay_candidates`` are the closed
  parameter object, and the test-only page-map fixture is refused on that
  route;
- ``policy="off"`` processes no span, and ``spans_unavailable`` is a
  successful degradation returned only after a successful read with no usable
  text spans (sections 5.2 and 5.3);
- every element and overlay fingerprint is echoed verbatim, and the binding
  publishes the canonical digest of the span source;
- the error taxonomy stays exactly as published: 404 ``artifact_not_found``,
  502 invalid output, 503 unavailable, 504 timeout and 409
  ``operation_cancelled``, none of them reported as ``spans_unavailable``.

The parity case (R6 section 5.5, DQ-4) runs both span sources over
``tests/fixtures/inline-math/inline-math.pdf``: a minimal TeX document, whose
source is committed next to it, so the marked runs come from a real typeset
math layer (variables in ``CMMI``, the ``\\neq`` negation slash in ``CMSY``)
read by the real extraction path. What remains open for PR-E is the capture of
the production reference document, not the parity mechanism: this repository
holds no such capture, and none is synthesized here.
"""

from __future__ import annotations

import copy
import dataclasses
import hashlib
import importlib.util
import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import fitz
import jsonschema
import pytest
from fastapi.testclient import TestClient

from acessilia_toolbox.api import auth
from acessilia_toolbox.api.app import create_app
from acessilia_toolbox.core.capability import CapabilityRegistry
from acessilia_toolbox.core.errors import (
    ArtifactNotFoundError,
    InvalidInputError,
    OperationCancelledError,
    PayloadTooLargeError,
    ProviderExecutionError,
    ProviderOutputInvalidError,
    ProviderTimeoutError,
    ProviderUnavailableError,
    UnsupportedMediaTypeError,
)
from acessilia_toolbox.core.executor import CapabilityExecutor
from acessilia_toolbox.core.normalization.extraction import ExtractionResult
from acessilia_toolbox.core.operations import Operation
from acessilia_toolbox.core.output_validation import OutputValidator
from acessilia_toolbox.core.provider import (
    ProviderDescriptor,
    ProviderRegistry,
    ValidatedRequest,
)
from acessilia_toolbox.operations.inline_math import (
    DOCSTRUCT_VERSION,
    InlineMathParameters,
    InlineMathResult,
    mark_inline_math,
)
from acessilia_toolbox.providers import create_adapter, docstruct_math
from acessilia_toolbox.providers.docstruct_math import DocstructMathProvider
from acessilia_toolbox.providers.pymupdf_pdf import text_spans
from acessilia_toolbox.providers.storage import FilesystemArtifactStore

PROJECT_ROOT = Path(__file__).resolve().parents[2]
CAPABILITIES = CapabilityRegistry.from_directory(PROJECT_ROOT / "capabilities")
REQUEST_SCHEMA = json.loads(
    (PROJECT_ROOT / "schemas" / "inline-math-request@1.json").read_text(encoding="utf-8")
)
RESULT_SCHEMA = json.loads(
    (PROJECT_ROOT / "schemas" / "inline-math-result@1.json").read_text(encoding="utf-8")
)
CAPABILITY = "document.math.mark_inline"
SAMPLE_PDF = PROJECT_ROOT / "tests" / "fixtures" / "sidecar-smoke" / "sample.pdf"
TEX_PDF = PROJECT_ROOT / "tests" / "fixtures" / "inline-math" / "inline-math.pdf"


def fingerprint(tag: str) -> str:
    return "sha256:" + hashlib.sha256(tag.encode("utf-8")).hexdigest()


ELEMENT_FINGERPRINT = fingerprint("element")
OVERLAY_FINGERPRINT = fingerprint("overlay")


# ── fixtures over the published shape ───────────────────────────────────────


def span(
    text: str,
    font: str,
    *,
    left: float,
    size: float = 12.0,
    top: float = 40.0,
    width: float | None = None,
) -> dict[str, Any]:
    """One ``text-spans@1`` span, with a box wide enough for its characters."""
    step = size * 0.5
    right = left + (width if width is not None else step * len(text))
    return {
        "text": text,
        "font": font,
        "size": size,
        "flags": 4,
        "bbox": [left, top, right, top + size],
        "origin": [left, top + size - 2.0],
    }


def math_line(left: float = 10.0, top: float = 40.0) -> dict[str, Any]:
    """``s(t)`` exactly as TeX writes it: math italic, with upright parentheses."""
    spans = [
        span("s", "CMMI12", left=left, top=top),
        span("(", "CMR12", left=left + 6.0, top=top),
        span("t", "CMMI12", left=left + 11.0, top=top),
        span(")", "CMR12", left=left + 16.0, top=top),
    ]
    return {"bbox": [left, top, left + 20.0, top + 12.0], "spans": spans}


def prose_line(left: float = 10.0, top: float = 60.0) -> dict[str, Any]:
    return {
        "bbox": [left, top, left + 60.0, top + 12.0],
        "spans": [span("texto comum", "Helvetica", left=left, top=top)],
    }


def page(*lines: Mapping[str, Any], rotation: int = 0) -> dict[str, Any]:
    return {
        "width": 200.0,
        "height": 100.0,
        "rotation": rotation,
        "lines": list(lines),
    }


def element(
    element_id: str = "p1",
    *,
    text: str | None = "s(t)",
    type: str = "paragraph",
    bbox: list[float] | None = None,
    table_ast: dict[str, Any] | None = None,
    placements: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    return {
        "id": element_id,
        "type": type,
        "input_fingerprint": ELEMENT_FINGERPRINT,
        "text": text,
        "table_ast": table_ast,
        "placements": (
            [{"page_number": 1, "bbox": bbox or [0.0, 30.0, 200.0, 70.0]}]
            if placements is None
            else placements
        ),
    }


def overlay(
    overlay_id: str = "o1", *, bbox: list[float] | None = None, page_number: int = 1
) -> dict[str, Any]:
    return {
        "id": overlay_id,
        "page_number": page_number,
        "bbox": bbox or [8.0, 38.0, 34.0, 54.0],
        "text": "s(t)",
        "input_fingerprint": OVERLAY_FINGERPRINT,
    }


def production(**overrides: Any) -> dict[str, Any]:
    """The production parameter object: the envelope supplies the PDF."""
    parameters: dict[str, Any] = {
        "contract": "inline-math@1",
        "pages": [1],
        "policy": "fonts",
        "elements": [element()],
        "overlay_candidates": [overlay()],
    }
    return {**parameters, **overrides}


def fixture(**overrides: Any) -> dict[str, Any]:
    """The test-only page-map route, with the published ``text-spans@1`` shape."""
    parameters: dict[str, Any] = {
        "contract": "inline-math@1",
        "coord_origin": "TOPLEFT",
        "spans_by_page": {"1": page(math_line(), prose_line())},
        "policy": "fonts",
        "elements": [element()],
        "overlay_candidates": [overlay()],
    }
    return {**parameters, **overrides}


def parameters(payload: Mapping[str, Any]) -> InlineMathParameters:
    jsonschema.validate(payload, REQUEST_SCHEMA)
    return InlineMathParameters.model_validate(payload)


def mark(payload: Mapping[str, Any], *, pdf: bytes | None = None) -> InlineMathResult:
    result = mark_inline_math(parameters(payload), pdf=pdf)
    jsonschema.validate(result.model_dump(mode="json"), RESULT_SCHEMA)
    return result


def captured_page_map(pdf: bytes) -> dict[str, dict[str, Any]]:
    """A PDF's text layer, captured the way ``text-spans@1`` publishes it."""
    document = text_spans(pdf, [1])
    return {
        str(entry["page_number"]): {
            key: value for key, value in entry.items() if key != "page_number"
        }
        for entry in document["pages"]
    }


def captured_elements(captured: Mapping[str, Any]) -> list[dict[str, Any]]:
    """One paragraph per captured line, with the text that same layer reads.

    Both routes receive these identical elements, so the parity assertion
    compares the span sources rather than two different requests.
    """
    elements: list[dict[str, Any]] = []
    for page_number, text_page in captured.items():
        for index, line in enumerate(text_page["lines"]):
            elements.append(
                {
                    "id": f"p{page_number}-{index + 1}",
                    "type": "paragraph",
                    "text": " ".join(span["text"] for span in line["spans"]),
                    "input_fingerprint": fingerprint(f"line-{page_number}-{index}"),
                    "placements": [{"page_number": int(page_number), "bbox": list(line["bbox"])}],
                }
            )
    return elements


def observations(result: InlineMathResult) -> str:
    """Everything the parity case compares, serialized for a byte-level check."""
    return json.dumps(
        {
            "status": result.status,
            "stats": result.stats.model_dump(mode="json"),
            "results": [item.model_dump(mode="json") for item in result.results],
            "claimed_overlays": [
                claim.model_dump(mode="json") for claim in result.claimed_overlays
            ],
        },
        sort_keys=True,
    )


# ── the executor harness ────────────────────────────────────────────────────


class SpyCache:
    """The deployment cache, as a memory map that records its traffic."""

    def __init__(self) -> None:
        self.entries: dict[str, dict[str, Any]] = {}
        self.reads: list[str] = []
        self.writes: list[str] = []

    def get(self, key: str) -> dict[str, Any] | None:
        self.reads.append(key)
        return self.entries.get(key)

    def put(self, key: str, value: dict[str, Any]) -> None:
        self.writes.append(key)
        self.entries[key] = value


def descriptor(**overrides: Any) -> ProviderDescriptor:
    base = {
        "id": "docstruct-math",
        "version": "1.0.0",
        "transport": "in_process",
        "timeout_seconds": 30.0,
        "capabilities": [CAPABILITY],
        "media_types": ["application/pdf"],
    }
    return ProviderDescriptor.model_validate({**base, **overrides})


def runtime(
    tmp_path: Path,
    *,
    factory: Any = None,
    cache: SpyCache | None = None,
    output_validation: OutputValidator | None = None,
) -> CapabilityExecutor:
    provider = descriptor()
    return CapabilityExecutor(
        CAPABILITIES,
        ProviderRegistry([provider]),
        factory if factory is not None else create_adapter,
        store=FilesystemArtifactStore(tmp_path),
        cache=cache if cache is not None else SpyCache(),
        output_validation=output_validation,
    )


def execute(
    executor: CapabilityExecutor,
    pdf: bytes = b"%PDF-1.7 empty",
    *,
    parameters: Mapping[str, Any] | None = None,
    media_type: str = "application/pdf",
    **kwargs: Any,
):
    return executor.execute(
        CAPABILITY,
        pdf,
        filename="document.pdf",
        media_type=media_type,
        parameters=parameters if parameters is not None else production(),
        **kwargs,
    )


# ── published surface ───────────────────────────────────────────────────────


def test_the_manifest_publishes_the_r6_contract() -> None:
    manifest = CAPABILITIES.get(CAPABILITY, 1)

    assert manifest.input.schema_ref == "artifact/document@1"
    assert manifest.input.media_types == ["application/pdf"]
    assert manifest.output.schema_ref == "artifact/inline-math-result@1"
    assert manifest.execution.timeout_hint_seconds == 30
    assert manifest.execution.deterministic is True
    assert manifest.execution.idempotent is True
    assert manifest.execution.cacheable is True
    assert manifest.execution.pre_cache_validation is True
    assert [(binding.id, binding.version) for binding in manifest.providers] == [
        ("docstruct-math", "1.0.0")
    ]


def test_the_provider_is_registered_in_every_provider_file() -> None:
    """The catalogue, the shipped topology and the three derived files agree."""
    import yaml

    files = [
        PROJECT_ROOT / "providers-config.yaml",
        PROJECT_ROOT / "deploy" / "providers-config.default.yaml",
        PROJECT_ROOT / "deploy" / "providers-config.music.yaml",
        PROJECT_ROOT / "deploy" / "providers-config.nougat.yaml",
    ]
    for path in files:
        entries = yaml.safe_load(path.read_text(encoding="utf-8"))["providers"]
        entry = next(item for item in entries if item["id"] == "docstruct-math")
        assert entry["version"] == "1.0.0"
        assert entry["transport"] == "in_process"
        assert entry["capabilities"] == [CAPABILITY]
        assert entry["media_types"] == ["application/pdf"]
        assert entry["timeout_seconds"] == 30


def test_the_provider_reports_the_docstruct_versions_without_a_module_version() -> None:
    """``docstruct.text.inline_math`` publishes no version: the distribution does."""
    assert not hasattr(__import__("docstruct.text.inline_math").text.inline_math, "__version__")

    versions = DocstructMathProvider(descriptor()).versions()

    assert versions["docstruct"] == DOCSTRUCT_VERSION
    assert versions["docstruct_math"] == DOCSTRUCT_VERSION
    assert versions["pymupdf"] == fitz.__version__
    assert versions["runtime"]


def test_the_request_schema_publishes_the_closed_parameter_object() -> None:
    assert REQUEST_SCHEMA["required"] == ["contract", "elements", "overlay_candidates"]
    assert REQUEST_SCHEMA["additionalProperties"] is False
    fixture_map = REQUEST_SCHEMA["properties"]["spans_by_page"]["anyOf"][0]
    assert fixture_map["patternProperties"] == {"^[1-9]\\d*$": {"$ref": "#/$defs/TextSpansPage"}}
    assert fixture_map["additionalProperties"] is False
    assert REQUEST_SCHEMA["properties"]["policy"]["enum"] == ["off", "fonts"]
    types = REQUEST_SCHEMA["$defs"]["ElementWithPlacements"]["properties"]["type"]
    assert "footnote" in types["enum"]


def test_the_result_schema_requires_the_binding_components() -> None:
    assert RESULT_SCHEMA["required"] == [
        "contract",
        "binding",
        "status",
        "stats",
        "results",
        "claimed_overlays",
    ]
    versions = RESULT_SCHEMA["$defs"]["Binding"]["properties"]["versions"]
    assert versions["required"] == [
        "docstruct",
        "docstruct_math",
        "pymupdf",
        "span_source_digest",
    ]


def test_the_schemas_are_generated_from_the_operational_dtos() -> None:
    script = PROJECT_ROOT / "scripts" / "export_inline_math_schemas.py"
    spec = importlib.util.spec_from_file_location("export_inline_math", script)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    for path, content in module.outputs().items():
        assert path.read_text(encoding="utf-8") == content


# ── policy="fonts" and the fixture route ────────────────────────────────────


def test_fonts_policy_marks_the_run_and_claims_the_overlay() -> None:
    result = mark(fixture())

    observation = result.results[0]
    assert result.status == "marked"
    assert observation.changed is True
    assert observation.text == "$s(t)$"
    assert observation.matched_runs == 1
    assert result.stats.marked == 1
    assert [claim.model_dump() for claim in result.claimed_overlays] == [
        {
            "overlay_id": "o1",
            "host_id": "p1",
            "outcome": "inline-math",
            "input_fingerprint": OVERLAY_FINGERPRINT,
        }
    ]


def test_an_overlay_no_written_run_reaches_is_not_claimed() -> None:
    """Merely being in the request is not a claim: the run must lie in it."""
    result = mark(fixture(overlay_candidates=[overlay(bbox=[120.0, 80.0, 180.0, 95.0])]))

    assert result.claimed_overlays == ()


def test_a_prose_only_page_marks_nothing_and_stays_a_success() -> None:
    result = mark(fixture(spans_by_page={"1": page(prose_line())}))

    assert result.status == "marked"
    assert result.stats.marked == 0
    assert result.results[0].changed is False
    assert result.results[0].text == "s(t)"


def test_a_real_text_layer_without_math_fonts_is_not_spans_unavailable() -> None:
    """Spans exist, so the capability read them: it simply found no math."""
    result = mark(production(), pdf=SAMPLE_PDF.read_bytes())

    assert result.status == "marked"
    assert result.stats.elements == 1
    assert result.stats.marked == 0


def test_policy_off_processes_no_span_and_preserves_the_text() -> None:
    """``off`` never reads the fixture layer, so an empty one cannot degrade it."""
    payload = fixture(policy="off", spans_by_page={"1": page()})

    result = mark(payload)

    assert result.status == "marked"
    assert result.stats.marked == 0
    assert result.results[0].changed is False
    assert result.results[0].text == "s(t)"
    assert result.claimed_overlays == ()


def test_policy_off_never_reads_the_production_text_layer(tmp_path: Path) -> None:
    """``off`` answers from the request: an unreadable layer still keeps the text.

    The digest is over the bytes, so the source is not opened at all: a PDF the
    extraction cannot read is not an error under ``off`` (R6 section 5.3, "no
    spans processed").
    """
    executor = runtime(tmp_path)

    result = execute(executor, b"not a pdf at all", parameters=production(policy="off"))

    assert result.document["status"] == "marked"
    assert result.document["stats"]["marked"] == 0
    assert result.document["results"][0]["changed"] is False
    assert result.document["results"][0]["text"] == "s(t)"
    assert result.document["claimed_overlays"] == []


def test_spans_unavailable_after_a_successful_read_with_no_usable_spans() -> None:
    result = mark(fixture(spans_by_page={"1": page()}))

    assert result.status == "spans_unavailable"
    assert result.stats.marked == 0
    assert result.results[0].changed is False
    assert result.claimed_overlays == ()


def test_spans_unavailable_on_a_pdf_page_without_a_text_layer() -> None:
    """A real read of a page with no text is the documented degradation (200)."""
    document = fitz.open()
    try:
        document.new_page(width=200, height=100)
        blank = document.tobytes()
    finally:
        document.close()

    result = mark(production(), pdf=blank)

    assert result.status == "spans_unavailable"
    assert result.stats.marked == 0


def test_a_rotated_page_is_left_out_by_the_shared_extraction() -> None:
    """Docstruct places no span on a rotated page, and the capability invents none."""
    result = mark(fixture(spans_by_page={"1": page(math_line(), rotation=90)}))

    assert result.stats.marked == 0
    assert result.results[0].changed is False


# ── table cell marking ──────────────────────────────────────────────────────


def table_ast() -> dict[str, Any]:
    """A table in the shape ``docstruct`` publishes: header, body and footer."""
    return {
        "caption": None,
        "header": [{"cells": [{"text": "s(t)"}, {"text": "valor"}]}],
        "body": [{"cells": [{"text": "h"}, {"text": "2 + h"}]}],
        "footer": [],
    }


def test_table_cells_receive_the_marks_inside_their_own_text() -> None:
    line = {
        "bbox": [10.0, 40.0, 120.0, 56.0],
        "spans": [
            span("s", "CMMI12", left=10.0, top=40.0),
            span("(", "CMR12", left=16.0, top=40.0),
            span("t", "CMMI12", left=21.0, top=40.0),
            span(")", "CMR12", left=26.0, top=40.0),
            span("valor", "Helvetica", left=60.0, top=40.0),
            span("2 + h", "CMMI12", left=100.0, top=40.0),
        ],
    }
    element_payload = element(
        "t1", type="table", text=None, table_ast=table_ast(), bbox=[0.0, 30.0, 200.0, 70.0]
    )

    result = mark(
        fixture(
            spans_by_page={"1": page(line)},
            elements=[element_payload],
            overlay_candidates=[],
        )
    )

    observation = result.results[0]
    assert observation.changed is True
    assert observation.matched_runs >= 1
    cells = [
        cell["text"]
        for section in ("header", "body")
        for row in observation.table_ast[section]
        for cell in row["cells"]
    ]
    assert "$s(t)$" in cells
    assert "valor" in cells


def test_a_table_without_an_ast_is_not_mutated() -> None:
    result = mark(fixture(elements=[element("t1", type="table", text=None, table_ast=None)]))

    assert result.results[0].changed is False
    assert result.results[0].table_ast is None


# ── fingerprints, digest and cache identity ─────────────────────────────────


def test_element_and_overlay_fingerprints_are_echoed_verbatim() -> None:
    """The capability never recomputes consumer identity (D3)."""
    payload = fixture(
        elements=[element("p1"), element("p2", text="nada", placements=[])],
        overlay_candidates=[overlay("o1"), overlay("o2", bbox=[150.0, 80.0, 190.0, 95.0])],
    )
    payload["elements"][0]["input_fingerprint"] = fingerprint("kept-element")
    payload["overlay_candidates"][0]["input_fingerprint"] = fingerprint("kept-overlay")

    result = mark(payload)

    assert [item.input_fingerprint for item in result.results] == [
        fingerprint("kept-element"),
        ELEMENT_FINGERPRINT,
    ]
    assert result.claimed_overlays[0].input_fingerprint == fingerprint("kept-overlay")


def test_identical_pdf_bytes_keep_one_identity_and_distinct_bytes_do_not() -> None:
    """Content addressing: the digest is the bytes', so identity cannot drift."""
    pdf = SAMPLE_PDF.read_bytes()
    other = fitz.open()
    try:
        other_page = other.new_page(width=120, height=80)
        other_page.insert_text((10, 40), "outro", fontsize=12)
        distinct = other.tobytes()
    finally:
        other.close()

    first = mark(production(), pdf=pdf)
    repeated = mark(production(), pdf=pdf)
    different = mark(production(), pdf=distinct)

    assert (
        first.binding.versions["span_source_digest"]
        == repeated.binding.versions["span_source_digest"]
        == "sha256:" + hashlib.sha256(pdf).hexdigest()
    )
    assert first.binding.request_fingerprint == repeated.binding.request_fingerprint
    assert (
        different.binding.versions["span_source_digest"]
        != first.binding.versions["span_source_digest"]
    )
    assert different.binding.request_fingerprint != first.binding.request_fingerprint


def test_the_cache_identity_binds_the_content_the_components_and_the_request(
    tmp_path: Path,
) -> None:
    pdf = SAMPLE_PDF.read_bytes()
    cache = SpyCache()
    executor = runtime(tmp_path, cache=cache)
    operations: dict[str, str] = {}
    for name, data in (("first", pdf), ("repeated", pdf)):
        result = execute(executor, data)
        operations[name] = result.document["binding"]["request_fingerprint"]

    other = fitz.open()
    try:
        other.new_page(width=120, height=80)
        distinct = other.tobytes()
    finally:
        other.close()
    distinct_result = execute(executor, distinct)

    assert operations["first"] == operations["repeated"]
    assert distinct_result.document["binding"]["request_fingerprint"] != operations["first"]
    # Three requests, two of them identical: the repeated one is served warm.
    assert len(cache.writes) == 2


def test_the_fixture_route_replays_the_tex_extraction_byte_for_byte() -> None:
    """Parity on real typeset math: same request, both span sources, same bytes.

    ``tests/fixtures/inline-math/inline-math.pdf`` is typeset by TeX, so the
    real extraction path finds math fonts and the marked runs are the ones a
    production document would carry. Both routes get the identical elements
    and the identical overlay, and everything except the source-specific
    binding must match byte for byte (R6 section 5.5, DQ-4).
    """
    pdf = TEX_PDF.read_bytes()
    captured = captured_page_map(pdf)
    elements = captured_elements(captured)
    first_glyph_of_last_line = captured["1"]["lines"][-1]["spans"][0]["bbox"]
    overlays = [overlay("o1", bbox=list(first_glyph_of_last_line))]

    from_pdf = mark(production(elements=elements, overlay_candidates=overlays), pdf=pdf)
    from_fixture = mark(
        fixture(
            spans_by_page=captured,
            elements=elements,
            overlay_candidates=overlays,
        )
    )

    # The fixture is only evidence if the real path marks real math.
    marked = [item.text or "" for item in from_pdf.results if item.changed]
    assert from_pdf.stats.marked >= 2, marked
    assert any("$s(t)=t^3$" in text for text in marked), marked
    assert any("$h\\neq0$" in text for text in marked), marked
    assert from_pdf.claimed_overlays, "a written run inside the overlay is claimed"

    assert observations(from_fixture) == observations(from_pdf)
    # The binding stays source-specific by contract: the digest names the bytes
    # the spans came from (section 5.3), so only the marking is compared.
    assert (
        from_fixture.binding.versions["span_source_digest"]
        != from_pdf.binding.versions["span_source_digest"]
    )


def test_the_parity_case_detects_a_divergent_span_source() -> None:
    """The parity assertion is sensitive: a moved captured span breaks it.

    Moving one math span out of its element's box on the fixture side only
    cannot change the production result, so the two routes must now disagree.
    A parity test that could not tell them apart would not be evidence.
    """
    pdf = TEX_PDF.read_bytes()
    captured = captured_page_map(pdf)
    elements = captured_elements(captured)
    tampered = copy.deepcopy(captured)
    for line in tampered["1"]["lines"]:
        moved = False
        for span in line["spans"]:
            if span["font"].startswith("CMMI"):
                span["bbox"] = [
                    span["bbox"][0],
                    span["bbox"][1] + 400.0,
                    span["bbox"][2],
                    span["bbox"][3] + 400.0,
                ]
                span["origin"] = [span["origin"][0], span["origin"][1] + 400.0]
                moved = True
                break
        if moved:
            break

    from_pdf = mark(production(elements=elements, overlay_candidates=[]), pdf=pdf)
    from_tampered = mark(fixture(spans_by_page=tampered, elements=elements, overlay_candidates=[]))

    assert from_pdf.stats.marked >= 1
    assert observations(from_tampered) != observations(from_pdf)


def test_the_fixture_digest_changes_with_the_fixture_content() -> None:
    one = mark(fixture())
    other_line = math_line(left=40.0)
    changed = mark(fixture(spans_by_page={"1": page(other_line, prose_line())}))

    assert (
        one.binding.versions["span_source_digest"] != changed.binding.versions["span_source_digest"]
    )


# ── DTO round-trip and the closed contract ─────────────────────────────────


def test_the_request_and_result_round_trip_with_extra_forbidden() -> None:
    payload = fixture()
    request = parameters(payload)
    assert InlineMathParameters.model_validate_json(request.model_dump_json()) == request

    result = mark(payload)
    assert InlineMathResult.model_validate_json(result.model_dump_json()) == result

    with pytest.raises(ValueError):
        InlineMathParameters.model_validate({**payload, "unknown": 1})
    with pytest.raises(ValueError):
        InlineMathResult.model_validate({**result.model_dump(mode="json"), "unknown": 1})


@pytest.mark.parametrize("footnote_payload", [element("f1", type="footnote", text="s(t)")])
def test_a_footnote_element_is_accepted_and_marked(
    footnote_payload: dict[str, Any], tmp_path: Path
) -> None:
    """D2: ``footnote`` is a first-class element type, not an "other" fallback."""
    executor = runtime(tmp_path)
    result = execute(
        executor,
        SAMPLE_PDF.read_bytes(),
        parameters=production(elements=[footnote_payload], overlay_candidates=[]),
    )

    assert result.document["results"][0]["id"] == "f1"
    assert result.document["status"] == "marked"


def test_the_parameter_object_refuses_a_missing_source() -> None:
    with pytest.raises(ValueError, match="pages is required"):
        InlineMathParameters.model_validate(
            {
                "contract": "inline-math@1",
                "elements": [],
                "overlay_candidates": [],
            }
        )


def test_the_parameter_object_refuses_both_sources_at_once() -> None:
    with pytest.raises(ValueError, match="pages is not accepted"):
        InlineMathParameters.model_validate(fixture(pages=[1]))


def test_the_parameter_object_requires_the_explicit_fixture_origin() -> None:
    payload = fixture()
    payload.pop("coord_origin")

    with pytest.raises(ValueError, match="coord_origin"):
        InlineMathParameters.model_validate(payload)


def test_the_fixture_keys_must_be_page_numbers() -> None:
    with pytest.raises(ValueError, match="positive page numbers"):
        InlineMathParameters.model_validate(fixture(spans_by_page={"0": page(math_line())}))


def test_the_capability_is_reachable_through_the_rest_envelope(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The stored PDF travels by reference and the operation parameters decide."""
    monkeypatch.setattr(auth, "TOOLBOX_API_KEY", "")
    monkeypatch.setenv("TOOLBOX_ALLOW_UNAUTHENTICATED", "1")
    store = FilesystemArtifactStore(tmp_path)
    app = create_app(CAPABILITIES, ProviderRegistry([descriptor()]), store=store, cache=SpyCache())
    client = TestClient(app)
    reference = store.put(SAMPLE_PDF.read_bytes(), media_type="application/pdf")

    response = client.post(
        f"/v1/capabilities/{CAPABILITY}:execute",
        data={
            "artifact_id": reference.artifact_id,
            "parameters": json.dumps(production()),
        },
    )

    assert response.status_code == 200, response.text
    document = response.json()["document"]
    jsonschema.validate(document, RESULT_SCHEMA)
    assert document["binding"]["versions"]["span_source_digest"] == (
        "sha256:" + hashlib.sha256(SAMPLE_PDF.read_bytes()).hexdigest()
    )


# ── error taxonomy ─────────────────────────────────────────────────────────


def test_a_missing_artifact_answers_404_without_reaching_the_provider(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(auth, "TOOLBOX_API_KEY", "")
    monkeypatch.setenv("TOOLBOX_ALLOW_UNAUTHENTICATED", "1")
    store = FilesystemArtifactStore(tmp_path)
    built: list[str] = []

    def counting_factory(descriptor_: ProviderDescriptor) -> Any:
        built.append(descriptor_.id)
        return create_adapter(descriptor_)

    app = create_app(
        CAPABILITIES,
        ProviderRegistry([descriptor()]),
        store=store,
        cache=SpyCache(),
    )
    app.state.executor = CapabilityExecutor(
        CAPABILITIES,
        ProviderRegistry([descriptor()]),
        counting_factory,
        store=store,
        cache=SpyCache(),
    )
    client = TestClient(app)

    response = client.post(
        f"/v1/capabilities/{CAPABILITY}:execute",
        data={"artifact_id": "sha256:" + "0" * 64, "parameters": json.dumps(production())},
    )

    assert response.status_code == 404
    assert response.json()["code"] == "artifact_not_found"
    assert built == []


def test_a_missing_artifact_is_the_published_typed_error(tmp_path: Path) -> None:
    """The 404 the envelope raises is the published ``artifact_not_found``."""
    with pytest.raises(ArtifactNotFoundError) as missing:
        FilesystemArtifactStore(tmp_path).stat("sha256:" + "0" * 64)

    assert missing.value.http_status == 404
    assert missing.value.code == "artifact_not_found"


def test_the_fixture_route_is_refused_on_the_execute_route(tmp_path: Path) -> None:
    executor = runtime(tmp_path)

    with pytest.raises(InvalidInputError) as refused:
        execute(executor, parameters=fixture())

    assert refused.value.http_status == 400
    assert refused.value.details.get("reason") == "fixture_fields"


def test_the_parameters_must_be_the_closed_object(tmp_path: Path) -> None:
    executor = runtime(tmp_path)
    payload = production()
    payload["source_artifact_id"] = "art_" + "a" * 20

    with pytest.raises(InvalidInputError) as refused:
        execute(executor, parameters=payload)

    assert refused.value.http_status == 400


def test_pages_are_required_on_the_execute_route(tmp_path: Path) -> None:
    executor = runtime(tmp_path)
    payload = production()
    payload.pop("pages")

    with pytest.raises(InvalidInputError) as refused:
        execute(executor, parameters=payload)

    assert refused.value.http_status == 400
    assert refused.value.code == "invalid_input"


def test_only_a_pdf_is_accepted(tmp_path: Path) -> None:
    executor = runtime(tmp_path)

    with pytest.raises(UnsupportedMediaTypeError) as refused:
        execute(executor, media_type="application/json")

    assert refused.value.http_status == 415


def test_an_input_over_the_published_ceiling_is_payload_too_large(tmp_path: Path) -> None:
    """The capability's own 12 MiB limit holds before the cache is read (R6 5.1)."""
    executor = runtime(tmp_path)
    oversized = b"%" + b"0" * docstruct_math.MAX_INPUT_BYTES

    with pytest.raises(PayloadTooLargeError) as refused:
        execute(executor, oversized)

    assert refused.value.http_status == 413
    assert refused.value.code == "payload_too_large"


def test_an_invalid_result_is_provider_output_invalid(tmp_path: Path) -> None:
    """ADR-0040: a document outside the published contract never reaches a caller."""

    class BrokenProvider(DocstructMathProvider):
        def execute_validated(self, request: ValidatedRequest) -> ExtractionResult:
            result = super().execute_validated(request)
            return dataclasses.replace(result, document={"contract": "inline-math@1"})

    executor = runtime(
        tmp_path,
        factory=lambda descriptor_: BrokenProvider(descriptor_),
        output_validation=OutputValidator(mode="enforce"),
    )

    with pytest.raises(ProviderOutputInvalidError) as refused:
        execute(executor, SAMPLE_PDF.read_bytes())

    assert refused.value.http_status == 502


def test_an_unexpected_algorithm_failure_is_the_documented_502(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The published taxonomy has one 502 here: ``provider_output_invalid``."""

    def explode(parameters: Any, *, pdf: bytes | None = None) -> Any:
        raise RuntimeError("algorithm exploded")

    monkeypatch.setattr(docstruct_math, "mark_inline_math", explode)
    executor = runtime(tmp_path)

    with pytest.raises(ProviderOutputInvalidError) as refused:
        execute(executor, TEX_PDF.read_bytes())

    assert refused.value.http_status == 502
    assert refused.value.code == "provider_output_invalid"


def test_a_missing_pymupdf_installation_is_provider_unavailable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(docstruct_math, "pymupdf_version", lambda: None)

    with pytest.raises(ProviderUnavailableError) as refused:
        DocstructMathProvider(descriptor())

    assert refused.value.http_status == 503


def test_an_unavailable_provider_answers_503(tmp_path: Path) -> None:
    def unavailable(descriptor_: ProviderDescriptor) -> Any:
        raise ProviderUnavailableError("PyMuPDF is not installed", provider=descriptor_.id)

    executor = runtime(tmp_path, factory=unavailable)

    with pytest.raises(ProviderUnavailableError) as refused:
        execute(executor, SAMPLE_PDF.read_bytes())

    assert refused.value.http_status == 503


def test_an_execution_over_budget_is_provider_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(docstruct_math, "MAX_EXECUTION_SECONDS", 0.0)
    executor = runtime(tmp_path)

    with pytest.raises(ProviderTimeoutError) as refused:
        execute(executor, SAMPLE_PDF.read_bytes())

    assert refused.value.http_status == 504


def test_cancellation_is_terminal_and_answers_409(tmp_path: Path) -> None:
    cache = SpyCache()
    executor = runtime(tmp_path, cache=cache)
    operation = Operation(
        operation_id="op-c09",
        task_id="task-c09",
        attempt_id=None,
        capability_id=CAPABILITY,
    )
    operation.cancel_event.set()

    with pytest.raises(OperationCancelledError) as refused:
        execute(executor, SAMPLE_PDF.read_bytes(), operation=operation)

    assert refused.value.http_status == 409
    assert refused.value.code == "operation_cancelled"
    assert cache.writes == []


def test_a_corrupt_pdf_is_invalid_input_and_never_spans_unavailable(tmp_path: Path) -> None:
    executor = runtime(tmp_path)

    with pytest.raises(InvalidInputError) as refused:
        execute(executor, b"not a pdf at all")

    assert refused.value.http_status == 400
    assert refused.value.code == "invalid_input"


def test_the_provider_refuses_an_unknown_capability_version() -> None:
    provider = DocstructMathProvider(descriptor())

    with pytest.raises(ProviderExecutionError) as refused:
        provider.validate_request(
            CAPABILITY,
            2,
            SAMPLE_PDF.read_bytes(),
            media_type="application/pdf",
            parameters=production(),
        )

    assert refused.value.http_status == 502
