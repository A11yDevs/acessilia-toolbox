"""``document.math.mark_inline@1``: inline math in a PDF text layer (C-09, #1132).

A typeset PDF keeps no trace of the ``$…$`` its author wrote, but its glyphs
do: TeX sets variables in a math italic font (``CMMI``), symbols in ``CMSY``,
a blackboard ``R`` in ``MSBM``, and scripts in a smaller size on a raised or lowered
baseline. Layout models report none of it, so ``s(t) = t³`` reaches the text
as ``s ( t ) = t 3``.

The capability reads the text layer of the production PDF through
``document.text.spans``'s own extraction (``pymupdf-pdf``, ADR-0032), finds
each run of inline math in an element's lines with
:func:`docstruct.text.inline_math.detect_inline_math_by_page` and writes it
back as ``$latex$`` where both character sequences align
(:func:`~docstruct.text.inline_math.splice_inline_math`). A table
(``type="table"``) carries no cell boxes, so its runs are given to the cell
whose text holds them (:func:`~docstruct.text.inline_math.assign_runs_to_cells`)
and spliced there. No raw spans cross the capability boundary.

Three contracts live here, per the R6 addendum (Core
``design-proposals/core-804-c08-c09-implementation-addendum.md``, section 5):

- **Production input** is the generic execute envelope: the stored PDF
  arrives as the primary ``artifact_id`` and its bytes reach the provider
  already resolved. ``pages``, ``policy``, ``elements`` and
  ``overlay_candidates`` are the closed operation parameter object below;
  ``spans_by_page`` is a test-only fixture of the same page shape
  ``document.text.spans@1`` publishes (minus the redundant ``page_number``),
  with ``coord_origin="TOPLEFT"``.
- **``policy="off"``** processes no span and returns ``status="marked"`` with
  every element unchanged, preserving the existing text.
- **``spans_unavailable``** is a successful degradation, returned only after
  the source was read and the requested pages carry no usable text spans (a
  scanned or vector-only page). An unresolved artifact reference is the
  execute envelope's 404 ``artifact_not_found``; a provider or extraction
  failure stays its own error and is never reported as this status.

The caller owns every workflow decision (whether to adopt a result, how to
correlate ``input_fingerprint`` with its own revision, when to renew derived
results): this module returns input-bound observations only, like
``operations.unicode_repair`` and ``operations.structure_repair``.
"""

from __future__ import annotations

import copy
from dataclasses import dataclass
from importlib.metadata import version
from typing import Annotated, Any, Final, Literal

from docstruct.geometry.boxes import boxes_overlap
from docstruct.tables.ast import TABLE_SECTIONS
from docstruct.text.inline_math import (
    InlineMathDetection,
    InlineMathRun,
    Placement,
    assign_runs_to_cells,
    detect_inline_math_by_page,
    splice_inline_math,
)
from pydantic import Field, field_validator, model_validator

from acessilia_toolbox import __version__ as toolbox_version
from acessilia_toolbox.core.errors import InvalidInputError, ProviderUnavailableError
from acessilia_toolbox.core.fingerprint import canonical_json, fingerprint_bytes
from acessilia_toolbox.operations.text_batch import (
    MAX_ID_LENGTH,
    OperationalDTO,
    bounded_array,
)

DOCSTRUCT_VERSION = version("acessilia-docstruct")
CONTRACT: Final[Literal["inline-math@1"]] = "inline-math@1"

#: The binary payload the capability accepts: the R6 section 5.1 limit, checked
#: before the execution cache by the provider's ``pre_cache_input_ceiling``.
MAX_INPUT_BYTES = 12 * 1024 * 1024
#: Bounded batches, so a request cannot ask for unbounded work.
MAX_ELEMENTS = 2_000
MAX_OVERLAYS = 2_000
MAX_TEXT_LENGTH = MAX_INPUT_BYTES
#: The page count ``document.text.spans@1`` reads in one call, which bounds the
#: ``pages`` this capability can ask it for.
MAX_PAGES = 200
MAX_BBOX_ITEMS = 4
MAX_ORIGIN_ITEMS = 2

FINGERPRINT_PATTERN = r"^sha256:[0-9a-f]{64}$"
BlockType = Literal["paragraph", "heading", "table", "list_item", "caption", "footnote", "other"]
Policy = Literal["off", "fonts"]


def _require_utf8(value: object) -> None:
    """Reject a string JSON escaped into an unpaired surrogate (no UTF-8 identity)."""
    if isinstance(value, str):
        value.encode("utf-8")
    elif isinstance(value, dict):
        for key, item in value.items():
            _require_utf8(key)
            _require_utf8(item)
    elif isinstance(value, list | tuple):
        for item in value:
            _require_utf8(item)


def _frozen(value: object) -> object:
    """Freeze a decoded JSON array, keeping the strict validation of its items."""
    return tuple(value) if isinstance(value, list) else value


@dataclass(frozen=True)
class TopLeftBox:
    """A ``Placement`` box: the four edges ``docstruct`` reads, origin explicit.

    The capability's contract is top-left points end to end (``text-spans@1``
    publishes ``coord_origin="TOPLEFT"``), so no other origin is offered: a
    box in another frame would be silently misread.
    """

    left: float
    top: float
    right: float
    bottom: float
    coord_origin: str = "TOPLEFT"


def _bbox_field(value: object, name: str) -> tuple[float, float, float, float]:
    """A published four-item bbox, refused rather than truncated when malformed."""
    if not isinstance(value, list | tuple) or len(value) != MAX_BBOX_ITEMS:
        raise ValueError(f"{name} needs exactly {MAX_BBOX_ITEMS} numbers")
    items = tuple(value)
    if not all(isinstance(item, int | float) and not isinstance(item, bool) for item in items):
        raise ValueError(f"{name} needs exactly {MAX_BBOX_ITEMS} numbers")
    left, top, right, bottom = (float(item) for item in items)
    return left, top, right, bottom


class ElementPlacement(OperationalDTO):
    """Where an element lies: one page and its box there."""

    page_number: int = Field(ge=1)
    bbox: tuple[float, float, float, float]

    @field_validator("bbox", mode="before")
    @classmethod
    def read_bbox(cls, value: object) -> object:
        return _bbox_field(value, "bbox")


class ElementWithPlacements(OperationalDTO):
    """One element the caller may have inline math in, with its provenance.

    ``input_fingerprint`` is computed by the caller before the request and is
    echoed back verbatim: the capability never recomputes consumer identity.
    """

    id: str = Field(min_length=1, max_length=MAX_ID_LENGTH)
    type: BlockType
    input_fingerprint: str = Field(pattern=FINGERPRINT_PATTERN)
    text: str | None = Field(default=None, max_length=MAX_TEXT_LENGTH)
    table_ast: dict[str, Any] | None = None
    placements: tuple[ElementPlacement, ...] = Field(max_length=MAX_ELEMENTS)

    @field_validator("id", "text", "table_ast")
    @classmethod
    def valid_unicode(cls, value: object) -> object:
        _require_utf8(value)
        return value

    @field_validator("placements", mode="before")
    @classmethod
    def freeze_placements(cls, value: object) -> object:
        return bounded_array(value, limit=MAX_ELEMENTS)


class OverlayCandidate(OperationalDTO):
    """An overlay region that may host inline math (a picture or formula region)."""

    id: str = Field(min_length=1, max_length=MAX_ID_LENGTH)
    page_number: int = Field(ge=1)
    bbox: tuple[float, float, float, float]
    text: str = Field(max_length=MAX_TEXT_LENGTH)
    input_fingerprint: str = Field(pattern=FINGERPRINT_PATTERN)

    @field_validator("bbox", mode="before")
    @classmethod
    def read_bbox(cls, value: object) -> object:
        return _bbox_field(value, "bbox")

    @field_validator("id", "text")
    @classmethod
    def valid_unicode(cls, value: object) -> object:
        _require_utf8(value)
        return value


class TextSpan(OperationalDTO):
    """One span of a ``text-spans@1`` page: ``document.text.spans`` publishes it."""

    text: str = Field(min_length=1, max_length=MAX_TEXT_LENGTH)
    font: str = Field(max_length=MAX_ID_LENGTH)
    size: float = Field(ge=0.0)
    flags: int = Field(ge=0)
    bbox: tuple[float, float, float, float]
    origin: tuple[float, float]

    @field_validator("bbox", mode="before")
    @classmethod
    def read_bbox(cls, value: object) -> object:
        return _bbox_field(value, "bbox")

    @field_validator("origin", mode="before")
    @classmethod
    def read_origin(cls, value: object) -> object:
        if not isinstance(value, list | tuple) or len(value) != MAX_ORIGIN_ITEMS:
            raise ValueError(f"origin needs exactly {MAX_ORIGIN_ITEMS} numbers")
        items = tuple(value)
        if not all(isinstance(item, int | float) and not isinstance(item, bool) for item in items):
            raise ValueError(f"origin needs exactly {MAX_ORIGIN_ITEMS} numbers")
        return items

    @field_validator("text", "font")
    @classmethod
    def valid_unicode(cls, value: str) -> str:
        _require_utf8(value)
        return value


class TextSpanLine(OperationalDTO):
    bbox: tuple[float, float, float, float]
    spans: tuple[TextSpan, ...] = Field(min_length=1, max_length=MAX_ELEMENTS)

    @field_validator("bbox", mode="before")
    @classmethod
    def read_bbox(cls, value: object) -> object:
        return _bbox_field(value, "bbox")

    @field_validator("spans", mode="before")
    @classmethod
    def freeze_spans(cls, value: object) -> object:
        return bounded_array(value, limit=MAX_ELEMENTS)


class TextSpansPage(OperationalDTO):
    """A ``text-spans@1`` page object, minus the redundant ``page_number``.

    The fixture is the page as ``document.text.spans`` returns it, keyed by the
    page number the request supplies, so a capture of production output can be
    replayed verbatim.
    """

    width: float = Field(ge=0.0)
    height: float = Field(ge=0.0)
    rotation: Literal[0, 90, 180, 270]
    lines: tuple[TextSpanLine, ...] = Field(max_length=MAX_ELEMENTS)

    @field_validator("lines", mode="before")
    @classmethod
    def freeze_lines(cls, value: object) -> object:
        return bounded_array(value, limit=MAX_ELEMENTS)


class InlineMathParameters(OperationalDTO):
    """The closed operation parameter object (``inline-math-request@1``).

    Exactly one source of spans: the production route names the pages of the
    PDF the execute envelope resolved, and leaves the fixture fields out; the
    test-only fixture route carries ``spans_by_page`` with
    ``coord_origin="TOPLEFT"`` and names no pages.
    """

    contract: Literal["inline-math@1"]
    pages: tuple[Annotated[int, Field(ge=1)], ...] | None = Field(
        default=None, max_length=MAX_PAGES
    )
    coord_origin: Literal["TOPLEFT"] | None = None
    spans_by_page: dict[str, TextSpansPage] | None = None
    policy: Policy = "fonts"
    elements: tuple[ElementWithPlacements, ...] = Field(max_length=MAX_ELEMENTS)
    overlay_candidates: tuple[OverlayCandidate, ...] = Field(max_length=MAX_OVERLAYS)

    @field_validator("pages", "elements", "overlay_candidates", mode="before")
    @classmethod
    def freeze_arrays(cls, value: object) -> object:
        return _frozen(value)

    @field_validator("spans_by_page")
    @classmethod
    def positive_page_keys(
        cls, value: dict[str, TextSpansPage] | None
    ) -> dict[str, TextSpansPage] | None:
        if value is None:
            return None
        for key in value:
            if not key.isdigit() or key.startswith("0"):
                raise ValueError("spans_by_page keys must be positive page numbers")
        if not value:
            raise ValueError("spans_by_page needs at least one page")
        return value

    @field_validator("elements")
    @classmethod
    def unique_element_ids(
        cls, elements: tuple[ElementWithPlacements, ...]
    ) -> tuple[ElementWithPlacements, ...]:
        if len({element.id for element in elements}) != len(elements):
            raise ValueError("element ids must be unique")
        return elements

    @field_validator("overlay_candidates")
    @classmethod
    def unique_overlay_ids(
        cls, overlays: tuple[OverlayCandidate, ...]
    ) -> tuple[OverlayCandidate, ...]:
        if len({overlay.id for overlay in overlays}) != len(overlays):
            raise ValueError("overlay ids must be unique")
        return overlays

    @model_validator(mode="after")
    def exactly_one_source(self) -> InlineMathParameters:
        """The production and fixture routes exclude each other (R6 section 5.2)."""
        if self.spans_by_page is not None:
            if self.coord_origin != "TOPLEFT":
                raise ValueError('coord_origin "TOPLEFT" is required with spans_by_page')
            if self.pages is not None:
                raise ValueError("pages is not accepted with spans_by_page")
            return self
        if self.coord_origin is not None:
            raise ValueError("coord_origin requires spans_by_page")
        if not self.pages:
            raise ValueError("pages is required when the PDF comes from the execute envelope")
        return self


class InlineMathStats(OperationalDTO):
    """Document-level totals: elements processed, and the runs written or not."""

    elements: int = Field(ge=0)
    marked: int = Field(ge=0)
    unmatched: int = Field(ge=0)


class ElementResult(OperationalDTO):
    """What became of one element: its final text/table, and the run counts."""

    id: str
    input_fingerprint: str = Field(pattern=FINGERPRINT_PATTERN)
    changed: bool
    text: str | None = None
    table_ast: dict[str, Any] | None = None
    matched_runs: int = Field(ge=0)
    unmatched_runs: int = Field(ge=0)


class ClaimedOverlay(OperationalDTO):
    """An overlay candidate this capability read inline math in."""

    overlay_id: str
    host_id: str
    outcome: Literal["inline-math"]
    input_fingerprint: str = Field(pattern=FINGERPRINT_PATTERN)


class Binding(OperationalDTO):
    """What the result was bound to: the request and the components behind it."""

    request_fingerprint: str = Field(pattern=FINGERPRINT_PATTERN)
    versions: dict[str, str] = Field(
        json_schema_extra={
            "required": ["docstruct", "docstruct_math", "pymupdf", "span_source_digest"]
        }
    )


class InlineMathResult(OperationalDTO):
    contract: Literal["inline-math@1"]
    binding: Binding
    status: Literal["marked", "spans_unavailable"]
    stats: InlineMathStats
    results: tuple[ElementResult, ...] = Field(max_length=MAX_ELEMENTS)
    claimed_overlays: tuple[ClaimedOverlay, ...] = Field(max_length=MAX_OVERLAYS)

    @field_validator("results", "claimed_overlays", mode="before")
    @classmethod
    def freeze_arrays(cls, value: object) -> object:
        return bounded_array(value, limit=MAX_ELEMENTS)


def pymupdf_version() -> str:
    """The PyMuPDF version, refusing a deployment that cannot read a text layer."""
    from acessilia_toolbox.providers.pymupdf_pdf import pymupdf_version as version_of_fitz

    value = version_of_fitz()
    if value is None:
        raise ProviderUnavailableError(
            "PyMuPDF (fitz) is not installed. Install it with: pip install pymupdf"
        )
    return value


def parse_inline_math_parameters(parameters: object) -> InlineMathParameters:
    """Validate the closed parameter object, disclosing no part of the input."""
    if not isinstance(parameters, dict):
        raise InvalidInputError("inline math marking takes a parameter object")
    if not parameters:
        raise InvalidInputError("inline math marking takes no empty parameter object")
    try:
        return InlineMathParameters.model_validate(parameters)
    except ValueError as exc:
        raise InvalidInputError("invalid inline math parameters") from exc


def _fixture_spans(
    spans_by_page: dict[str, TextSpansPage] | None,
) -> dict[int, dict[str, Any]]:
    """The fixture pages, keyed by page number, in their published JSON shape."""
    if not spans_by_page:
        return {}
    return {int(key): page.model_dump(mode="json") for key, page in spans_by_page.items()}


def _production_spans(pdf: bytes, pages: tuple[int, ...]) -> dict[int, dict[str, Any]]:
    """The production chunk's text layer, read by ``pymupdf-pdf`` (ADR-0032)."""
    from acessilia_toolbox.providers.pymupdf_pdf import text_spans

    document = text_spans(pdf, list(pages))
    return {page["page_number"]: page for page in document["pages"]}


def _usable_spans(spans: dict[int, dict[str, Any]], pages: tuple[int, ...]) -> bool:
    """Whether any requested page carries at least one span to read."""
    for page_number in pages:
        page = spans.get(page_number)
        if page is None:
            continue
        for line in page.get("lines") or ():
            if line.get("spans"):
                return True
    return False


def _placements(element: ElementWithPlacements) -> list[Placement]:
    """The element's pages and boxes, as ``docstruct.text.inline_math`` reads them."""
    return [
        (placement.page_number, TopLeftBox(*placement.bbox)) for placement in element.placements
    ]


def _table_cells(table_ast: dict[str, Any]) -> list[dict[str, Any]]:
    """The table's text cells, in reading order: every section, row and cell."""
    cells: list[dict[str, Any]] = []
    for section_name in TABLE_SECTIONS:
        section = table_ast.get(section_name)
        if not isinstance(section, list):
            continue
        for row in section:
            if not isinstance(row, dict):
                continue
            row_cells = row.get("cells")
            if not isinstance(row_cells, list):
                continue
            for cell in row_cells:
                if isinstance(cell, dict) and isinstance(cell.get("text"), str):
                    cells.append(cell)
    return cells


def _splice_prose(
    element: ElementWithPlacements, detection: InlineMathDetection
) -> tuple[str | None, list[InlineMathRun], int]:
    """The element's text with its runs written, and the run counts.

    An element that carries no text has nowhere to write a run: it stays
    ``None`` instead of becoming an empty string, so ``changed`` reports what
    actually changed.
    """
    if element.text is None:
        return None, [], len(detection.runs)
    spliced = splice_inline_math(element.text, detection)
    return spliced.text, list(spliced.marked), len(spliced.unmatched)


def _splice_table(
    table_ast: dict[str, Any], detection: InlineMathDetection
) -> tuple[dict[str, Any], list[InlineMathRun], int]:
    """The table with its cells' runs written, and the run counts.

    The table's cells carry no boxes, so each run goes to the cell whose text
    holds it; a run no single cell takes is left out rather than guessed.
    """
    spliced = copy.deepcopy(table_ast)
    cells = _table_cells(spliced)
    detections, left_out = assign_runs_to_cells(detection, [cell["text"] for cell in cells])
    marked: list[InlineMathRun] = []
    unmatched = len(left_out)
    for cell, cell_detection in zip(cells, detections, strict=True):
        if not cell_detection.runs:
            continue
        result = splice_inline_math(cell["text"], cell_detection)
        cell["text"] = result.text
        marked.extend(result.marked)
        unmatched += len(result.unmatched)
    return spliced, marked, unmatched


def _claimed(
    overlays: tuple[OverlayCandidate, ...],
    marked: dict[str, list[InlineMathRun]],
) -> tuple[ClaimedOverlay, ...]:
    """The overlay candidates a written run lies in, in the order they arrived.

    An overlay hosts inline math when a run this capability wrote overlaps its
    box on the same page (R6 section 5.5); the host is the element whose text
    the run was written into. An overlay no written run reaches is not claimed:
    merely overlapping a failed run would resolve an element nothing accounted
    for.
    """
    claims: list[ClaimedOverlay] = []
    for overlay in overlays:
        for host_id, runs in marked.items():
            if any(
                run.page == overlay.page_number and boxes_overlap(overlay.bbox, run.bbox)
                for run in runs
            ):
                claims.append(
                    ClaimedOverlay(
                        overlay_id=overlay.id,
                        host_id=host_id,
                        outcome="inline-math",
                        input_fingerprint=overlay.input_fingerprint,
                    )
                )
                break
    return tuple(claims)


def _unchanged(element: ElementWithPlacements) -> ElementResult:
    """The result of an element this request did not touch."""
    return ElementResult(
        id=element.id,
        input_fingerprint=element.input_fingerprint,
        changed=False,
        text=element.text,
        table_ast=element.table_ast,
        matched_runs=0,
        unmatched_runs=0,
    )


def _fingerprint(parameters: InlineMathParameters, span_source_digest: str) -> str:
    """The request's canonical identity: its parameters and the span source."""
    material = {**parameters.model_dump(mode="json"), "span_source_digest": span_source_digest}
    return fingerprint_bytes(canonical_json(material, allow_nan=False).encode("utf-8"))


def _fixture_digest(parameters: InlineMathParameters) -> str:
    """The canonical digest of the submitted fixture, per R6 section 5.3."""
    fixture = {
        key: page.model_dump(mode="json") for key, page in (parameters.spans_by_page or {}).items()
    }
    return fingerprint_bytes(canonical_json(fixture, allow_nan=False).encode("utf-8"))


def _unchanged_result(
    binding: Binding,
    parameters: InlineMathParameters,
    *,
    status: Literal["marked", "spans_unavailable"],
) -> InlineMathResult:
    """The result of a request that changes nothing: every element is echoed."""
    untouched = tuple(_unchanged(element) for element in parameters.elements)
    return InlineMathResult(
        contract=CONTRACT,
        binding=binding,
        status=status,
        stats=InlineMathStats(elements=len(untouched), marked=0, unmatched=0),
        results=untouched,
        claimed_overlays=(),
    )


def mark_inline_math(
    parameters: InlineMathParameters, *, pdf: bytes | None = None
) -> InlineMathResult:
    """Mark the inline math of ``pdf`` (production) or of the fixture pages.

    ``pdf`` is the bytes the execute envelope resolved for the primary
    ``artifact_id``; without it the test-only ``spans_by_page`` fixture is the
    source. Both routes run the same detection and splicing, so a captured
    production text layer replayed as a fixture answers identically.

    ``policy="off"`` answers before the text layer is read at all: the digest
    is over the bytes, so neither route opens the source and the existing text
    is preserved even for a layer that could not be read.
    """
    # The span source is named here, but the text layer is not read yet: the
    # digest is over the bytes (production) or over the submitted page map
    # (fixture), so ``policy="off"`` can answer without opening either.
    if pdf is None:
        if parameters.spans_by_page is None:
            raise InvalidInputError("inline math marking needs the PDF or the fixture pages")
        span_source_digest = _fixture_digest(parameters)
        requested = tuple(sorted(int(page) for page in parameters.spans_by_page))
    else:
        if parameters.spans_by_page is not None:
            raise InvalidInputError(
                "the execute envelope's PDF cannot be combined with spans_by_page"
            )
        assert parameters.pages is not None  # the DTO guarantees it on this route
        requested = tuple(sorted(set(parameters.pages)))
        span_source_digest = fingerprint_bytes(pdf)

    binding = Binding(
        request_fingerprint=_fingerprint(parameters, span_source_digest),
        versions={
            "docstruct": DOCSTRUCT_VERSION,
            # ``docstruct.text.inline_math`` has no version of its own: the
            # distribution that ships it identifies the algorithms (R6 5.4).
            "docstruct_math": DOCSTRUCT_VERSION,
            "pymupdf": pymupdf_version(),
            "runtime": toolbox_version,
            "span_source_digest": span_source_digest,
        },
    )

    if parameters.policy == "off":
        # ``off`` processes no span: the text layer is never read, so an
        # unreadable or encrypted layer still preserves the existing text.
        return _unchanged_result(binding, parameters, status="marked")

    spans = (
        _fixture_spans(parameters.spans_by_page)
        if pdf is None
        else _production_spans(pdf, requested)
    )
    if not _usable_spans(spans, requested):
        # A successful read with nothing to read: the documented degradation,
        # never an error.
        return _unchanged_result(binding, parameters, status="spans_unavailable")

    results: list[ElementResult] = []
    written: dict[str, list[InlineMathRun]] = {}
    for element in parameters.elements:
        if not element.placements:
            results.append(_unchanged(element))
            continue
        detection = detect_inline_math_by_page(_placements(element), spans, {})
        table_ast: dict[str, Any] | None = element.table_ast
        if element.type == "table" and element.table_ast is not None:
            table_ast, marked, unmatched = _splice_table(element.table_ast, detection)
            text = element.text
            changed = table_ast != element.table_ast
        else:
            text, marked, unmatched = _splice_prose(element, detection)
            changed = text != element.text
        if marked:
            written[element.id] = marked
        results.append(
            ElementResult(
                id=element.id,
                input_fingerprint=element.input_fingerprint,
                changed=changed,
                text=text,
                table_ast=table_ast,
                matched_runs=len(marked),
                unmatched_runs=unmatched,
            )
        )

    return InlineMathResult(
        contract=CONTRACT,
        binding=binding,
        status="marked",
        stats=InlineMathStats(
            elements=len(results),
            marked=sum(result.matched_runs for result in results),
            unmatched=sum(result.unmatched_runs for result in results),
        ),
        results=tuple(results),
        claimed_overlays=_claimed(parameters.overlay_candidates, written),
    )
