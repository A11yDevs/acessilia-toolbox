"""Version-1 DTOs and the bounded Docstruct Unicode-repair pass.

``document.text.repair_unicode@1`` wraps two pure Docstruct libraries over a
bounded, page-aware batch of elements:

- :mod:`docstruct.text.unicode_repair` (``detect_legacy_unicode``,
  ``repair_legacy_unicode``): legacy TeX extraction artifacts (NFD runs,
  dotless ``i``, spacing diacritics, the crase and split ligatures) in prose,
  heading and table-cell text.
- :mod:`docstruct.text.negation_overlay` (``is_detached_overlay``,
  ``compose_in_text``, ``compose_in_grid``): a detached ``≠``-style slash
  glyph reattached to the relation it negates in a host element's text or
  table cell, purely from the overlay's and host's boxes.

``mode="detect"`` only aggregates document-level evidence across the batch:
no overlay is resolved and no element's ``text``/``table_ast`` changes
(``LEGACY_UNICODE_REPAIR=detect`` stays report-only, like the Acessilia
core's own handler, A11yDevs/acessilia
``pipeline/handlers/unicode_repair.py``). ``mode="repair"`` resolves
detached negation-overlay slashes into their host first, then rewrites
eligible prose/heading/table targets in place using the (possibly
overlay-composed) text. A formula host whose text already carries LaTeX
markup is left untouched (``host-is-latex``): recomposing a recognized
formula's markup is not this capability's job. An element flagged
``overlay_already_resolved`` is skipped for overlay resolution, so a caller
retrying the same batch (a plan retry) is idempotent: the host is not
mutated a second time.

The caller owns workflow decisions (which mode to call, whether to adopt the
result, the ``policy`` thresholds): this module returns input-bound
observations only, like ``operations.text_normalization`` and
``operations.text_repetition``.
"""

from __future__ import annotations

import copy
from importlib.metadata import version
from typing import Any, Literal, Self, cast

from docstruct.geometry.boxes import downward_edges
from docstruct.tables.ast import TABLE_SECTIONS, raw_rows_from_table_ast
from docstruct.text.latex import has_latex_markup
from docstruct.text.negation_overlay import compose_in_grid, compose_in_text, is_detached_overlay
from docstruct.text.unicode_repair import (
    Detection,
    UnicodeRepairContext,
    detect_legacy_unicode,
    repair_legacy_unicode,
)
from pydantic import Field, field_validator, model_validator

from acessilia_toolbox.core.fingerprint import canonical_json, fingerprint_bytes
from acessilia_toolbox.core.normalization.models import BoundingBox
from acessilia_toolbox.operations.text_batch import MAX_ID_LENGTH, OperationalDTO, bounded_array

DOCSTRUCT_VERSION = version("acessilia-docstruct")
COMPOSITION = "unicode-repair/1.0.0"

MAX_ELEMENTS = 2_000
MAX_REQUEST_BYTES = 8 * 1024 * 1024
MAX_TEXT_LENGTH = MAX_REQUEST_BYTES
MAX_TABLE_AST_DEPTH = 64  # Object/array containers, including the table_ast object.
TABLE_AST_DEPTH_ERROR = f"table_ast exceeds {MAX_TABLE_AST_DEPTH} container levels"

BlockType = Literal["prose", "heading", "table", "formula", "other"]
RepairMode = Literal["detect", "repair"]
OverlayOutcome = Literal[
    "composed", "host-is-latex", "ambiguous", "no-candidate", "ambiguous-host", "no-host"
]

#: Block types the pass acts on. ``prose``/``heading`` rewrite ``text``
#: directly; ``table`` rewrites ``table_ast`` cells and caption, under the
#: library's own ``"prose"`` context (the core's
#: ``_apply_unicode_repair_to_element``). ``formula``/``other`` are never
#: direct repair targets, though they may still host a composed overlay.
_ELIGIBLE_BLOCK_TYPES = frozenset({"prose", "heading", "table"})


def _require_utf8(value: object) -> None:
    """Raise ``ValueError`` on non-UTF-8 strings or containers nested too deep.

    JSON can escape unpaired surrogates, which cannot be encoded. Containers
    (only ``table_ast`` has any) are limited to ``MAX_TABLE_AST_DEPTH`` levels
    on any path, the outermost being level 1. The walk is depth-first over an
    explicit stack: a reference back to an ancestor is not followed, and a
    shared container is walked again only when reached deeper than before, so
    neither deep nesting nor a self-referencing structure can crash or stall it.
    """
    pending = [(value, 1)]
    path: list[int] = []  # ids of the current container's ancestors
    ancestors: set[int] = set()
    walked: dict[int, int] = {}  # container id -> deepest level walked
    while pending:
        item, depth = pending.pop()
        if isinstance(item, str):
            item.encode("utf-8")
        elif isinstance(item, (dict, list, tuple)):
            while len(path) >= depth:
                ancestors.remove(path.pop())
            key = id(item)
            if key in ancestors or walked.get(key, 0) >= depth:
                continue
            if depth > MAX_TABLE_AST_DEPTH:
                raise ValueError(TABLE_AST_DEPTH_ERROR)
            walked[key] = depth
            path.append(key)
            ancestors.add(key)
            if isinstance(item, dict):
                pending.extend((child, depth + 1) for child in item)
                pending.extend((child, depth + 1) for child in item.values())
            else:
                pending.extend((child, depth + 1) for child in item)


class RepairPolicy(OperationalDTO):
    standalone_spacing_min: int = Field(ge=0, le=MAX_ELEMENTS)
    allow_standalone_override: bool | None
    overlay_host_tolerance: float = Field(ge=0.0, le=1_000.0)


class UnicodeRepairElement(OperationalDTO):
    id: str = Field(min_length=1, max_length=MAX_ID_LENGTH)
    block_type: BlockType
    page_number: int = Field(ge=1)
    bbox: BoundingBox | None = None
    text: str | None = Field(default=None, max_length=MAX_TEXT_LENGTH)
    table_ast: dict[str, Any] | None = None
    overlay_already_resolved: bool = False

    @field_validator("id", "text", "table_ast")
    @classmethod
    def valid_unicode(cls, value: object) -> object:
        _require_utf8(value)
        return value

    def fingerprint(self) -> str:
        return fingerprint_bytes(canonical_json(self.model_dump(mode="json")).encode("utf-8"))


class UnicodeRepairRequest(OperationalDTO):
    contract: Literal["unicode-repair@1"]
    mode: RepairMode
    language: str = Field(min_length=1, max_length=32)
    policy: RepairPolicy
    elements: tuple[UnicodeRepairElement, ...] = Field(max_length=MAX_ELEMENTS)

    @field_validator("language")
    @classmethod
    def valid_unicode(cls, value: str) -> str:
        _require_utf8(value)
        return value

    @field_validator("elements", mode="before")
    @classmethod
    def freeze_elements(cls, value: object) -> object:
        return bounded_array(value, limit=MAX_ELEMENTS)

    @field_validator("elements")
    @classmethod
    def unique_ids(
        cls, elements: tuple[UnicodeRepairElement, ...]
    ) -> tuple[UnicodeRepairElement, ...]:
        if len({element.id for element in elements}) != len(elements):
            raise ValueError("element ids must be unique")
        return elements

    def fingerprint(self) -> str:
        return fingerprint_bytes(canonical_json(self.model_dump(mode="json")).encode("utf-8"))


class OverlayResolution(OperationalDTO):
    overlay_id: str
    outcome: OverlayOutcome
    host_id: str | None = None


class UnicodeRepairObservation(OperationalDTO):
    id: str
    input_fingerprint: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    edited: bool
    text: str | None = None
    table_ast: dict[str, Any] | None = None
    rules: tuple[str, ...] = ()
    edits: int = Field(ge=0)
    needs_review: bool
    confidence: float | None = None
    negation_overlays_composed: int = Field(ge=0)

    @field_validator("rules", mode="before")
    @classmethod
    def freeze_rules(cls, value: object) -> object:
        return tuple(value) if isinstance(value, list) else value


class DocumentEvidence(OperationalDTO):
    elements_with_signal: int = Field(ge=0)
    combining_runs: int = Field(ge=0)
    combining_marks: int = Field(ge=0)
    dotless: int = Field(ge=0)
    spacing_diacritics: int = Field(ge=0)
    spacing_word_internal: int = Field(ge=0)
    replacement_characters: int = Field(ge=0)
    allow_standalone_applied: bool


class Binding(OperationalDTO):
    request_fingerprint: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    versions: dict[str, str]


class UnicodeRepairResult(OperationalDTO):
    contract: Literal["unicode-repair@1"]
    mode: RepairMode
    binding: Binding
    document_evidence: DocumentEvidence
    overlays: tuple[OverlayResolution, ...] = Field(max_length=MAX_ELEMENTS)
    results: tuple[UnicodeRepairObservation, ...] = Field(max_length=MAX_ELEMENTS)

    @field_validator("overlays", "results", mode="before")
    @classmethod
    def freeze_lists(cls, value: object) -> object:
        return bounded_array(value, limit=MAX_ELEMENTS)

    @model_validator(mode="after")
    def consistent_ids(self) -> Self:
        if len({item.id for item in self.results}) != len(self.results):
            raise ValueError("result ids must be unique")
        return self


def _combined_table_text(table_ast: dict[str, Any] | None) -> str:
    """Text the detection/repair sees for a table: every cell, then the caption.

    Mirrors the core's ``unicode_repair_text`` for ``element.type == "table"``
    (A11yDevs/acessilia ``manifest/detectors/text.py``).
    """
    if not isinstance(table_ast, dict):
        return ""
    parts = [value for row in raw_rows_from_table_ast(table_ast) for value in row if value]
    caption = table_ast.get("caption")
    if isinstance(caption, str) and caption.strip():
        parts.append(caption)
    return " ".join(parts)


def _detection_text(
    element: UnicodeRepairElement,
    working_text: str | None,
    working_table_ast: dict[str, Any] | None,
) -> str:
    if element.block_type == "table":
        return _combined_table_text(working_table_ast)
    return working_text or ""


def _repair_table_ast(
    table_ast: dict[str, Any], *, context: UnicodeRepairContext
) -> tuple[dict[str, Any], bool, set[str], int, bool]:
    """Repair every cell and the caption in place on a private copy.

    Mirrors the core's ``_repair_table_cells``: the table's structure is
    untouched, only the text of the caption and of the cells.
    """
    repaired = copy.deepcopy(table_ast)
    edited = False
    rules: set[str] = set()
    edits = 0
    review = False

    def repair_text(current: str) -> str:
        nonlocal edited, edits, review
        decision = repair_legacy_unicode(current, context=context)
        if decision.repaired != current:
            edited = True
        rules.update(edit.rule for edit in decision.edits)
        edits += len(decision.edits)
        review = review or decision.needs_review
        return decision.repaired

    caption = repaired.get("caption")
    if isinstance(caption, str) and caption:
        repaired["caption"] = repair_text(caption)
    for section_name in TABLE_SECTIONS:
        section = repaired.get(section_name)
        if not isinstance(section, list):
            continue
        for row in section:
            if not isinstance(row, dict):
                continue
            cells = row.get("cells")
            if not isinstance(cells, list):
                continue
            for cell in cells:
                if not isinstance(cell, dict):
                    continue
                text = cell.get("text")
                if isinstance(text, str) and text:
                    cell["text"] = repair_text(text)
    return repaired, edited, rules, edits, review


def _compose_in_host(
    element: UnicodeRepairElement,
    working_text: dict[str, str | None],
    working_table_ast: dict[str, dict[str, Any] | None],
    x_fraction: float,
    y_fraction: float,
    height: float,
    slash_height: float,
) -> OverlayOutcome:
    """Negate the relation under the slash in ``element``; returns the outcome.

    Mirrors the core's ``_compose_in_host``: a table composes in its grid, a
    formula already carrying LaTeX markup is left untouched, anything else
    composes in its plain text.
    """
    if element.block_type == "table":
        table_ast = working_table_ast.get(element.id)
        if not isinstance(table_ast, dict):
            return "no-candidate"
        # Compose on a private copy: the shared dict may still be the
        # element's own, untouched since initialization.
        candidate = copy.deepcopy(table_ast)
        outcome = cast("OverlayOutcome", compose_in_grid(candidate, x_fraction, y_fraction))
        if outcome == "composed":
            working_table_ast[element.id] = candidate
        return outcome
    text = working_text.get(element.id)
    if element.block_type == "formula" and has_latex_markup(text):
        return "host-is-latex"
    raw_outcome, composed = compose_in_text(
        text or "", x_fraction, y_fraction, height, slash_height
    )
    if composed is not None:
        working_text[element.id] = composed
    return cast("OverlayOutcome", raw_outcome)


def _find_hosts(
    elements: list[UnicodeRepairElement],
    overlay: UnicodeRepairElement,
    *,
    x: float,
    y: float,
    tolerance: float,
) -> list[UnicodeRepairElement]:
    hosts = []
    for element in elements:
        if element.id == overlay.id or is_detached_overlay(element.text):
            continue
        if element.page_number != overlay.page_number or element.bbox is None:
            continue
        box = element.bbox
        top, bottom = downward_edges(box)
        if box.left - tolerance <= x <= box.right + tolerance and (
            top - tolerance <= y <= bottom + tolerance
        ):
            hosts.append(element)
    return hosts


def _resolve_overlays(
    request: UnicodeRepairRequest,
    working_text: dict[str, str | None],
    working_table_ast: dict[str, dict[str, Any] | None],
) -> tuple[list[OverlayResolution], dict[str, int]]:
    """Reattach every unresolved detached negation slash to its host.

    Returns the resolutions (in element order) and, per host id, how many
    slashes were composed into it. Elements flagged
    ``overlay_already_resolved`` are left out: a retry with the same batch
    does not mutate a host a second time.
    """
    elements = list(request.elements)
    resolutions: list[OverlayResolution] = []
    composed_counts: dict[str, int] = {}
    for overlay in elements:
        if not is_detached_overlay(overlay.text) or overlay.overlay_already_resolved:
            continue
        if overlay.bbox is None:
            resolutions.append(OverlayResolution(overlay_id=overlay.id, outcome="no-host"))
            continue
        box = overlay.bbox
        x = (box.left + box.right) / 2
        top, bottom = downward_edges(box)
        y = (top + bottom) / 2
        slash_height = (bottom - top) or 12.0
        hosts = _find_hosts(
            elements, overlay, x=x, y=y, tolerance=request.policy.overlay_host_tolerance
        )
        if len(hosts) > 1:
            resolutions.append(OverlayResolution(overlay_id=overlay.id, outcome="ambiguous-host"))
            continue
        if not hosts:
            resolutions.append(OverlayResolution(overlay_id=overlay.id, outcome="no-host"))
            continue
        host = hosts[0]
        host_box = host.bbox
        assert host_box is not None
        host_top, host_bottom = downward_edges(host_box)
        height = max(host_bottom - host_top, 1e-6)
        width = max(host_box.right - host_box.left, 1e-6)
        y_fraction = min(max((y - host_top) / height, 0.0), 1.0)
        x_fraction = min(max((x - host_box.left) / width, 0.0), 1.0)
        outcome = _compose_in_host(
            host, working_text, working_table_ast, x_fraction, y_fraction, height, slash_height
        )
        if outcome == "composed":
            composed_counts[host.id] = composed_counts.get(host.id, 0) + 1
        resolutions.append(
            OverlayResolution(overlay_id=overlay.id, outcome=outcome, host_id=host.id)
        )
    return resolutions, composed_counts


def _collect_detections(
    request: UnicodeRepairRequest,
    working_text: dict[str, str | None],
    working_table_ast: dict[str, dict[str, Any] | None],
) -> tuple[dict[str, int], dict[str, Detection]]:
    """Per-element detections and their document-level totals.

    Eligible elements only (prose, heading, table), excluding any element
    that is itself a detached negation overlay (the core's
    ``_collect_unicode_repair_targets``). Reads the post-overlay working
    text/table AST, so the evidence matches what ``mode="repair"`` would
    then act on.
    """
    detections: dict[str, Detection] = {}
    totals = {
        "elements_with_signal": 0,
        "combining_runs": 0,
        "combining_marks": 0,
        "dotless": 0,
        "spacing_diacritics": 0,
        "spacing_word_internal": 0,
        "replacement_characters": 0,
    }
    for element in request.elements:
        if element.block_type not in _ELIGIBLE_BLOCK_TYPES or is_detached_overlay(element.text):
            continue
        text = _detection_text(
            element, working_text.get(element.id), working_table_ast.get(element.id)
        )
        if not text:
            continue
        detection = detect_legacy_unicode(text)
        detections[element.id] = detection
        totals["elements_with_signal"] += int(detection.has_signal)
        totals["combining_runs"] += detection.combining_runs
        totals["combining_marks"] += detection.combining_marks
        totals["dotless"] += detection.dotless
        totals["spacing_diacritics"] += detection.spacing_diacritics
        totals["spacing_word_internal"] += detection.spacing_word_internal
        totals["replacement_characters"] += detection.replacement_characters
    return totals, detections


def repair_unicode(request: UnicodeRepairRequest) -> UnicodeRepairResult:
    """Return input-bound observations without deciding workflow success.

    ``mode="detect"`` resolves no overlay and edits nothing: it only reports
    ``document_evidence``. ``mode="repair"`` reattaches negation overlays
    first, then rewrites eligible prose/heading/table targets using the
    (possibly overlay-composed) text, respecting ``policy``.
    """
    working_text: dict[str, str | None] = {e.id: e.text for e in request.elements}
    working_table_ast: dict[str, dict[str, Any] | None] = {
        e.id: e.table_ast for e in request.elements
    }
    resolutions: list[OverlayResolution] = []
    composed_counts: dict[str, int] = {}
    if request.mode == "repair":
        resolutions, composed_counts = _resolve_overlays(request, working_text, working_table_ast)

    totals, detections = _collect_detections(request, working_text, working_table_ast)
    allow_standalone_applied = (
        request.policy.allow_standalone_override
        if request.policy.allow_standalone_override is not None
        else totals["spacing_word_internal"] >= request.policy.standalone_spacing_min
    )
    document_evidence = DocumentEvidence(
        **totals, allow_standalone_applied=allow_standalone_applied
    )

    results: list[UnicodeRepairObservation] = []
    for element in request.elements:
        final_text = working_text.get(element.id)
        final_table_ast = working_table_ast.get(element.id)
        rules: tuple[str, ...] = ()
        edits = 0
        needs_review = False
        confidence: float | None = None
        eligible = element.block_type in _ELIGIBLE_BLOCK_TYPES and not is_detached_overlay(
            element.text
        )
        if request.mode == "repair" and eligible:
            detection = detections.get(element.id, Detection())
            allow_spacing = detection.spacing_diacritics > 0
            context = UnicodeRepairContext(
                language=request.language,
                block_type="prose" if element.block_type == "table" else element.block_type,
                page=element.page_number,
                allow_spacing_diacritics=allow_spacing,
                allow_standalone_spacing_diacritics=allow_spacing and allow_standalone_applied,
                allow_legacy_tex_artifacts=allow_standalone_applied,
            )
            if element.block_type == "table":
                if isinstance(final_table_ast, dict):
                    (
                        final_table_ast,
                        table_edited,
                        rule_set,
                        edits,
                        needs_review,
                    ) = _repair_table_ast(final_table_ast, context=context)
                    rules = tuple(sorted(rule_set))
                    if table_edited:
                        working_table_ast[element.id] = final_table_ast
            else:
                decision = repair_legacy_unicode(final_text or "", context=context)
                if decision.repaired != (final_text or ""):
                    final_text = decision.repaired
                rules = tuple(sorted({edit.rule for edit in decision.edits}))
                edits = len(decision.edits)
                needs_review = decision.needs_review
                confidence = decision.confidence

        edited = (final_text != element.text) or (final_table_ast != element.table_ast)
        results.append(
            UnicodeRepairObservation(
                id=element.id,
                input_fingerprint=element.fingerprint(),
                edited=edited,
                text=final_text,
                table_ast=final_table_ast,
                rules=rules,
                edits=edits,
                needs_review=needs_review,
                confidence=confidence,
                negation_overlays_composed=composed_counts.get(element.id, 0),
            )
        )

    return UnicodeRepairResult(
        contract="unicode-repair@1",
        mode=request.mode,
        binding=Binding(
            request_fingerprint=request.fingerprint(),
            versions={"composition": COMPOSITION, "docstruct": DOCSTRUCT_VERSION},
        ),
        document_evidence=document_evidence,
        overlays=tuple(resolutions),
        results=tuple(results),
    )
