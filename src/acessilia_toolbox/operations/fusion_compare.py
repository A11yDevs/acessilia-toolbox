"""Version-1 DTOs and pure Docstruct dual-source fusion-comparison operations.

``document.fusion.compare@1`` publishes four deterministic, pure dual-source
comparison operations under one contract discriminated by ``operation``
(A11yDevs/acessilia#1130, C-05 of the accepted F2/F3 design for #804;
ADR-0032), implementing the corrected phase-1 contract of
``core-804-c05-phase1-contract-correction.md`` sections 1 to 9.

- ``skeleton_order`` (:func:`docstruct.fusion.skeleton.skeleton_reading_order`,
  paired with :func:`docstruct.fusion.similarity.pair_block`): the page's
  primary elements follow the secondary provider's own reading order (the
  MinerU skeleton) when enough of them pair.
- ``table_select`` (:func:`docstruct.tables.ast.analyze_table_complexity`,
  ``pair_block``): which provider's table each primary table should keep (the
  Dr.DocBench rule), without adopting it.
- ``rescue_omitted`` (``pair_block``,
  :func:`docstruct.fusion.noise.is_legitimate_text`,
  :func:`docstruct.fusion.similarity.is_duplicate`): secondary-only text blocks
  the page the manifest carries does not contain, with the anchor each one is
  spliced after.
- ``judge_prefilter`` (:func:`docstruct.fusion.page_select.page_norm` and
  ``ratio``): whether a page's two transcriptions diverge enough to need the
  VLM pairwise judge (calibration only).

**No-adoption invariant:** every operation returns evidence and a
recommendation only. It never mutates, splices, replaces or ranks elements as
authoritative; Core owns adoption, ID generation, splice, renumbering, the
calibrated-pair guard and replanning.

**Roles (A4).** ``primary_elements`` is the page *as the manifest carries it*,
the page the result applies to; ``secondary_elements`` is the other
transcription, used to compare or to recover from.
``context.primary_provider``/``secondary_provider`` are provenance only: the
capability never decides a direction from them.

**Element shape (A1) and reading order.** The element is a strict projection of
``id``, ``type``, ``text``, ``parent_id``, ``bbox`` and ``table_ast``. There is
no ``reading_order``: the array order *is* the reading order, and the caller
sends the page already ordered. There is no per-element ``page_number``: an
element belongs to the page that carries it.

**Opaque, versioned strategy.** ``strategy`` names a bundle of technical
thresholds calibrated here; Core passes the name only. An unknown name is
``invalid_input`` (400, ``reason="strategy_unsupported"``), never a new error
subclass.

**Limits.** At most 12 MiB of request, 2,000 primary elements and 2,000
secondary elements summed over the pages, 2,000 pages and JSON depth 32; ids of
1 to 256 characters and provider/strategy names of 1 to 64. Page sizes are
``width``/``height`` — the page geometry the box normalization needs, not byte
counts.

**Output invariants** verified before publishing (typed
``provider_output_invalid``, 502, no partial result): ``skeleton_order``
``ordered_ids`` is an exact permutation of that page's primary ids, and equal to
the input order when ``insufficient_match``; ``table_select``
``recommended_source == "secondary"`` if and only if ``reason ==
"preference-secondary"``, and ``secondary_empty`` is false without a pairing;
``rescue_omitted`` ``secondary_elements[secondary_source_index].id`` equals
``source_element_id``, insertions follow donor order, and ``after_primary_id``
is null or a primary id of the same page.

**Degradation instead of failure:** a page whose secondary side is absent,
empty or unmatchable yields degraded evidence, never an error — an
``insufficient_match`` order, a ``primary`` recommendation with a reason, no
insertions, or ``should_judge=false`` with a reason.
"""

from __future__ import annotations

import math
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from importlib.metadata import version
from typing import Annotated, Any, Literal, Self, cast

from docstruct.fusion.noise import is_legitimate_text
from docstruct.fusion.page_select import page_norm
from docstruct.fusion.page_select import ratio as page_ratio
from docstruct.fusion.similarity import Box, iou, is_duplicate, ordered_box, pair_block
from docstruct.fusion.skeleton import skeleton_reading_order
from docstruct.geometry import OrientedBox
from docstruct.tables.ast import analyze_table_complexity
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    TypeAdapter,
    ValidationError,
    field_validator,
    model_validator,
)

from acessilia_toolbox.core.errors import (
    InvalidInputError,
    ProviderOutputInvalidError,
    ProviderUnavailableError,
)
from acessilia_toolbox.core.fingerprint import canonical_json, fingerprint_bytes
from acessilia_toolbox.operations.text_batch import MAX_ID_LENGTH, bounded_array

DOCSTRUCT_VERSION = version("acessilia-docstruct")
#: The pinned Docstruct release the published algorithms come from. A runtime
#: outside the pin is a provider-unavailable condition, not a bad request.
DOCSTRUCT_PIN = "0.6.5"
PROVIDER_VERSION = "1.1.1"
COMPOSITION: Literal["fusion-compare/1.0.0"] = "fusion-compare/1.0.0"

CONTRACT: Literal["fusion-compare@1"] = "fusion-compare@1"
MAX_REQUEST_BYTES = 12 * 1024 * 1024
MAX_ELEMENTS_PER_SIDE = 2_000
MAX_PAGES = 2_000
MAX_JSON_DEPTH = 32
MAX_NAME_LENGTH = 64
MAX_EXECUTION_SECONDS = 60.0

OperationName = Literal["skeleton_order", "table_select", "rescue_omitted", "judge_prefilter"]
CoordOrigin = Literal["TOPLEFT", "BOTTOMLEFT", "UNKNOWN"]
#: The approved ``Id`` fragment: 1 to 256 characters, everywhere an id travels.
Id = Annotated[str, Field(min_length=1, max_length=MAX_ID_LENGTH)]

ElementType = Literal[
    "title",
    "heading",
    "paragraph",
    "list_item",
    "table",
    "picture",
    "formula",
    "code",
    "caption",
    "footnote",
    "page_header",
    "page_footer",
    "checkbox",
    "key_value",
    "form",
    "group",
    "unknown",
]
TableScope = Literal["none", "row", "col", "rowgroup", "colgroup"]
TableSelectReason = Literal[
    "primary-has-spans",
    "no-secondary-table",
    "no-secondary-match",
    "secondary-table-empty",
    "preference-secondary",
]
SkeletonOrderStatus = Literal["reordered", "confirmed", "insufficient_match"]
JudgePrefilterReason = Literal["divergent", "agree", "no-comparable-text", "missing-transcription"]

#: Element types whose text ``rescue_omitted`` restores. Tables, formulas and
#: pictures are what the router took the secondary page for; page headers and
#: footers are decoration (``C:pipeline/handlers/rescue.py``).
RESCUABLE_TYPES = frozenset({"title", "heading", "paragraph", "list_item", "caption", "footnote"})

#: A block inside one of these belongs to that structure, which the secondary
#: page carries in its own form (``C:pipeline/handlers/rescue.py``).
STRUCTURE_PARENTS = frozenset({"picture", "table", "group", "form"})


@dataclass(frozen=True)
class StrategyParams:
    """Calibrated technical thresholds behind a named strategy (OD-03)."""

    min_iou: float
    min_text_ratio: float
    min_skeleton_match: float
    min_contained_text: int
    max_ratio: float


#: Named, versioned calibration bundles: Core passes only the name.
STRATEGY_PARAMS: dict[str, StrategyParams] = {
    "default": StrategyParams(
        min_iou=0.3,
        min_text_ratio=0.8,
        min_skeleton_match=0.5,
        min_contained_text=8,
        max_ratio=0.97,
    ),
}
#: Independent of the name: recalibrating "default" bumps this revision, not the
#: name, so a calibration change still invalidates cached results (ADR-0032
#: item 6).
STRATEGY_VERSIONS: dict[str, str] = {"default": "1"}


def strategy_version(name: str) -> str:
    """``"<name>/<revision>"`` of a calibrated strategy, as ``binding`` reports it."""
    return f"{name}/{STRATEGY_VERSIONS[name]}"


def require_supported_strategy(name: str) -> StrategyParams:
    """The calibration of ``name``, or a typed refusal for an unknown strategy."""
    try:
        return STRATEGY_PARAMS[name]
    except KeyError:
        raise InvalidInputError(
            f"unsupported fusion-compare strategy: {name!r}",
            reason="strategy_unsupported",
            strategy=name,
        ) from None


def require_docstruct_pin() -> None:
    """Refuse to serve from an unpinned Docstruct (provider unavailable)."""
    if DOCSTRUCT_VERSION != DOCSTRUCT_PIN:
        raise ProviderUnavailableError(
            "fusion compare requires the pinned Docstruct release",
            expected=DOCSTRUCT_PIN,
            installed=DOCSTRUCT_VERSION,
        )


def canonical_bytes(value: Any) -> bytes:
    """Deterministic UTF-8 bytes of ``value``, rejecting non-finite numbers."""
    return canonical_json(value, allow_nan=False).encode("utf-8")


def digest(value: Any) -> str:
    return fingerprint_bytes(canonical_bytes(value))


def pages_digest(pages: Any) -> str:
    """``context.input_digest`` of the ``pages`` value exactly as it was sent."""
    return digest(pages)


#: Stable ``reason`` values carried in ``details`` by every ``invalid_input``
#: the contract names (section 7). They are part of the published error surface:
#: a consumer may branch on them, so they change only with the contract.
InvalidReason = Literal[
    "malformed_json",
    "duplicate_json_key",
    "non_finite_number",
    "json_too_deep",
    "limit_exceeded",
    "schema_violation",
    "unknown_operation",
    "duplicate_page_number",
    "duplicate_element_id",
    "table_ast_outside_table",
    "strategy_unsupported",
    "input_digest_mismatch",
    "parameters_not_accepted",
]

#: Errors this module raises itself, matched on the message it owns, so a
#: semantic violation reports its own reason instead of a generic one.
_SEMANTIC_ERROR_REASONS: tuple[tuple[str, InvalidReason], ...] = (
    ("page_number values must be unique", "duplicate_page_number"),
    ("primary element ids must be unique", "duplicate_element_id"),
    ("secondary element ids must be unique", "duplicate_element_id"),
    ("total primary elements exceeds", "limit_exceeded"),
    ("total secondary elements exceeds", "limit_exceeded"),
    ("table_ast is only meaningful", "table_ast_outside_table"),
    ("too many targets/results", "limit_exceeded"),
)

#: Pydantic error kinds that are a size limit, not a shape violation.
_LIMIT_ERROR_TYPES = frozenset({"too_long", "string_too_long"})


def invalid_reason_for(error: Mapping[str, Any]) -> InvalidReason:
    """Classify one Pydantic error into the contract's invalid-input reason."""
    cause = (error.get("ctx") or {}).get("error")
    if cause is not None:
        message = str(cause)
        for prefix, reason in _SEMANTIC_ERROR_REASONS:
            if message.startswith(prefix):
                return reason
    kind = str(error.get("type") or "")
    if kind in _LIMIT_ERROR_TYPES:
        return "limit_exceeded"
    if kind in ("literal_error", "enum") and "operation" in tuple(error.get("loc") or ()):
        return "unknown_operation"
    return "schema_violation"


def validation_details(
    error: ValidationError,
) -> tuple[InvalidReason, list[dict[str, Any]]]:
    """The reason of the first failure plus a bounded, value-free error summary."""
    errors = error.errors(include_url=False)
    summary = [
        {
            "loc": [str(part) for part in entry.get("loc") or ()],
            "type": str(entry.get("type") or ""),
        }
        for entry in errors[:5]
    ]
    return invalid_reason_for(errors[0] if errors else {}), summary


def _check_utf8(value: str | None) -> str | None:
    if value is not None:
        # JSON can escape unpaired surrogates, which have no UTF-8 identity.
        value.encode("utf-8")
    return value


class FusionDTO(BaseModel):
    """Strict, immutable DTO with finite-number enforcement."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True, allow_inf_nan=False)


class BoundingBox(FusionDTO):
    left: float
    top: float
    right: float
    bottom: float
    coord_origin: CoordOrigin = "UNKNOWN"


class TableCell(FusionDTO):
    text: str
    header: bool = False
    scope: TableScope = "none"
    rowspan: int = Field(default=1, ge=1)
    colspan: int = Field(default=1, ge=1)


class TableRow(FusionDTO):
    cells: tuple[TableCell, ...] = Field(min_length=1)

    @field_validator("cells", mode="before")
    @classmethod
    def freeze_cells(cls, value: object) -> object:
        return bounded_array(value, limit=MAX_ELEMENTS_PER_SIDE)


class TableAst(FusionDTO):
    """The canonical Docstruct table AST, typed down to cells and spans."""

    caption: str = ""
    header: tuple[TableRow, ...] = ()
    body: tuple[TableRow, ...] = Field(min_length=1)
    footer: tuple[TableRow, ...] = ()

    @field_validator("header", "body", "footer", mode="before")
    @classmethod
    def freeze_rows(cls, value: object) -> object:
        return bounded_array(value, limit=MAX_ELEMENTS_PER_SIDE)


class Element(FusionDTO):
    """A page element as the four operations read it (A1 strict projection)."""

    id: Id
    type: ElementType
    text: str | None
    parent_id: Id | None = None
    bbox: BoundingBox | None = None
    table_ast: TableAst | None = None

    @field_validator("id", "text", "parent_id")
    @classmethod
    def valid_unicode(cls, value: str | None) -> str | None:
        return _check_utf8(value)

    @model_validator(mode="after")
    def table_ast_only_on_tables(self) -> Self:
        if self.table_ast is not None and self.type != "table":
            raise ValueError("table_ast is only meaningful on a table element")
        return self


class PageSize(FusionDTO):
    """The page geometry the box normalization needs (contract section 6)."""

    width: float = Field(gt=0)
    height: float = Field(gt=0)


class Page(FusionDTO):
    page_number: int = Field(ge=1)
    primary_size: PageSize | None = None
    secondary_size: PageSize | None = None
    primary_elements: tuple[Element, ...] = Field(max_length=MAX_ELEMENTS_PER_SIDE)
    secondary_elements: tuple[Element, ...] = Field(max_length=MAX_ELEMENTS_PER_SIDE)

    @field_validator("primary_elements", "secondary_elements", mode="before")
    @classmethod
    def freeze_elements(cls, value: object) -> object:
        return bounded_array(value, limit=MAX_ELEMENTS_PER_SIDE)


class Context(FusionDTO):
    document_id: str = Field(min_length=1, max_length=256)
    revision: str = Field(min_length=1, max_length=256)
    primary_provider: str = Field(min_length=1, max_length=MAX_NAME_LENGTH)
    secondary_provider: str = Field(min_length=1, max_length=MAX_NAME_LENGTH)
    input_digest: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")


class FusionCompareRequest(FusionDTO):
    contract: Literal["fusion-compare@1"]
    operation: OperationName
    strategy: str = Field(min_length=1, max_length=MAX_NAME_LENGTH)
    context: Context
    pages: tuple[Page, ...] = Field(min_length=1, max_length=MAX_PAGES)

    @field_validator("pages", mode="before")
    @classmethod
    def freeze_pages(cls, value: object) -> object:
        return bounded_array(value, limit=MAX_PAGES)

    @model_validator(mode="after")
    def validate_identity_and_limits(self) -> Self:
        page_numbers = [page.page_number for page in self.pages]
        if len(set(page_numbers)) != len(page_numbers):
            raise ValueError("page_number values must be unique")
        primary_ids = [element.id for page in self.pages for element in page.primary_elements]
        secondary_ids = [element.id for page in self.pages for element in page.secondary_elements]
        if len(set(primary_ids)) != len(primary_ids):
            raise ValueError("primary element ids must be unique across the whole request")
        if len(set(secondary_ids)) != len(secondary_ids):
            raise ValueError("secondary element ids must be unique across the whole request")
        if len(primary_ids) > MAX_ELEMENTS_PER_SIDE:
            raise ValueError(f"total primary elements exceeds {MAX_ELEMENTS_PER_SIDE}")
        if len(secondary_ids) > MAX_ELEMENTS_PER_SIDE:
            raise ValueError(f"total secondary elements exceeds {MAX_ELEMENTS_PER_SIDE}")
        return self

    def fingerprint(self, *, versions: Mapping[str, str] | None = None) -> str:
        if versions is None:
            return digest({"request": self.model_dump(mode="json")})
        return digest({"request": self.model_dump(mode="json"), "versions": dict(versions)})


FusionCompareRequestAdapter: TypeAdapter[FusionCompareRequest] = TypeAdapter(FusionCompareRequest)


# ── Discriminated result models ──────────────────────────────────────────────


class FusionVersions(FusionDTO):
    composition: Literal["fusion-compare/1.0.0"]
    docstruct: str = Field(min_length=1)
    provider: str = Field(min_length=1)
    strategy: str = Field(min_length=1)


class Binding(FusionDTO):
    request_fingerprint: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    input_digest: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    versions: FusionVersions


class SkeletonOrderPage(FusionDTO):
    page_number: int = Field(ge=1)
    status: SkeletonOrderStatus
    ordered_ids: tuple[Id, ...] = Field(max_length=MAX_ELEMENTS_PER_SIDE)
    matched_count: int = Field(ge=0)
    match_ratio: float = Field(ge=0.0, le=1.0)

    @field_validator("ordered_ids", mode="before")
    @classmethod
    def freeze_ordered_ids(cls, value: object) -> object:
        return bounded_array(value, limit=MAX_ELEMENTS_PER_SIDE)


class SkeletonOrderResult(FusionDTO):
    contract: Literal["fusion-compare@1"]
    operation: Literal["skeleton_order"]
    strategy: Literal["default"]
    binding: Binding
    pages: tuple[SkeletonOrderPage, ...] = Field(max_length=MAX_PAGES)

    @field_validator("pages", mode="before")
    @classmethod
    def freeze_pages(cls, value: object) -> object:
        return bounded_array(value, limit=MAX_PAGES)


class TableSelectItem(FusionDTO):
    page_number: int = Field(ge=1)
    primary_id: Id
    matched_secondary_index: int | None = Field(ge=0)
    primary_has_spans: bool
    secondary_empty: bool
    recommended_source: Literal["primary", "secondary"]
    reason: TableSelectReason


class TableSelectResult(FusionDTO):
    contract: Literal["fusion-compare@1"]
    operation: Literal["table_select"]
    strategy: Literal["default"]
    binding: Binding
    tables: tuple[TableSelectItem, ...] = Field(max_length=MAX_ELEMENTS_PER_SIDE)

    @field_validator("tables", mode="before")
    @classmethod
    def freeze_tables(cls, value: object) -> object:
        return bounded_array(value, limit=MAX_ELEMENTS_PER_SIDE)

    @model_validator(mode="after")
    def unique_primary_ids(self) -> Self:
        if len({(item.page_number, item.primary_id) for item in self.tables}) != len(self.tables):
            raise ValueError("primary_id values must be unique per page")
        return self


class RescueInsertion(FusionDTO):
    after_primary_id: Id | None
    secondary_source_index: int = Field(ge=0)
    source_element_id: Id


class RescuePageResult(FusionDTO):
    page_number: int = Field(ge=1)
    insertions: tuple[RescueInsertion, ...] = Field(max_length=MAX_ELEMENTS_PER_SIDE)

    @field_validator("insertions", mode="before")
    @classmethod
    def freeze_insertions(cls, value: object) -> object:
        return bounded_array(value, limit=MAX_ELEMENTS_PER_SIDE)


class RescueOmittedResult(FusionDTO):
    contract: Literal["fusion-compare@1"]
    operation: Literal["rescue_omitted"]
    strategy: Literal["default"]
    binding: Binding
    pages: tuple[RescuePageResult, ...] = Field(max_length=MAX_PAGES)

    @field_validator("pages", mode="before")
    @classmethod
    def freeze_pages(cls, value: object) -> object:
        return bounded_array(value, limit=MAX_PAGES)


class JudgePrefilterPage(FusionDTO):
    page_number: int = Field(ge=1)
    should_judge: bool
    reason: JudgePrefilterReason


class JudgePrefilterResult(FusionDTO):
    contract: Literal["fusion-compare@1"]
    operation: Literal["judge_prefilter"]
    strategy: Literal["default"]
    binding: Binding
    pages: tuple[JudgePrefilterPage, ...] = Field(max_length=MAX_PAGES)

    @field_validator("pages", mode="before")
    @classmethod
    def freeze_pages(cls, value: object) -> object:
        return bounded_array(value, limit=MAX_PAGES)


FusionCompareResult = Annotated[
    SkeletonOrderResult | TableSelectResult | RescueOmittedResult | JudgePrefilterResult,
    Field(discriminator="operation"),
]
FusionCompareResultAdapter: TypeAdapter[FusionCompareResult] = TypeAdapter(FusionCompareResult)


# ── Pure execution helpers ───────────────────────────────────────────────────


def _binding(request: FusionCompareRequest) -> Binding:
    versions = FusionVersions(
        composition=COMPOSITION,
        docstruct=DOCSTRUCT_VERSION,
        provider=PROVIDER_VERSION,
        strategy=strategy_version(request.strategy),
    )
    return Binding(
        request_fingerprint=request.fingerprint(versions=versions.model_dump(mode="json")),
        input_digest=request.context.input_digest,
        versions=versions,
    )


def _normalised_box(bbox: BoundingBox | None, size: PageSize | None) -> Box | None:
    """The element box as page fractions, or ``None`` when it cannot be located.

    ``OrientedBox.page_fractions`` needs the page geometry; without it the
    pairing falls back to text, exactly as the Core does today.
    """
    if bbox is None or size is None:
        return None
    fractions = OrientedBox(
        bbox.left, bbox.top, bbox.right, bbox.bottom, bbox.coord_origin
    ).page_fractions(size.width, size.height)
    return ordered_box(*fractions) if fractions is not None else None


def _match_positions(
    sources: Sequence[Element],
    source_size: PageSize | None,
    candidates: Sequence[Element],
    candidate_size: PageSize | None,
    params: StrategyParams,
) -> dict[int, int]:
    """Pair each source element with its best free candidate index.

    Mirrors the Core's ``_pair_block``: an element with no locatable box never
    matches by position, and a used candidate is offered as ``None``.
    """
    candidate_boxes = [_normalised_box(candidate.bbox, candidate_size) for candidate in candidates]
    candidate_texts = [candidate.text for candidate in candidates]
    used: set[int] = set()
    matches: dict[int, int] = {}
    for index, element in enumerate(sources):
        box = _normalised_box(element.bbox, source_size)
        boxes: list[Box | None] = (
            []
            if box is None
            else [
                None if position in used else other
                for position, other in enumerate(candidate_boxes)
            ]
        )
        match = pair_block(
            box,
            element.text or "",
            boxes,
            candidate_texts,
            used,
            min_iou=params.min_iou,
            min_text_ratio=params.min_text_ratio,
        )
        if match is not None:
            used.add(match)
            matches[index] = match
    return matches


def _published_strategy(request: FusionCompareRequest) -> Literal["default"]:
    """The strategy name as the published result schema pins it.

    The request accepts any 1 to 64 character name so an unknown one is a typed
    refusal; the result const is ``"default"`` and each result model validates
    it, so a future name can never be published silently.
    """
    return cast(Literal["default"], request.strategy)


def _page_markdown(items: Iterable[tuple[str, str | None]]) -> str:
    """Page text with the markers the judge compares against (``_page_markdown``)."""
    parts: list[str] = []
    for kind, text in items:
        stripped = (text or "").strip()
        if kind == "table":
            parts.append(f"<table>{stripped}</table>")
        elif kind == "formula":
            parts.append(f"$${stripped}$$")
        elif stripped:
            parts.append(stripped)
    return "\n\n".join(parts)


def _contained(text: str, page_text: str, params: StrategyParams) -> bool:
    """Whether the page already carries ``text`` (``_contained`` in the Core).

    From ``min_contained_text`` characters on, a plain substring decides; a
    shorter block is matched as whole words, case and spacing folded.
    """
    if is_duplicate(text, [page_text], min_len=params.min_contained_text):
        return True
    needle, haystack = (" ".join(value.casefold().split()) for value in (text, page_text))
    return bool(needle) and re.search(rf"(?<!\w){re.escape(needle)}(?!\w)", haystack) is not None


def _omitted(
    element: Element,
    page_text: str,
    parent_types: Mapping[str, str],
    params: StrategyParams,
) -> bool:
    """Whether an unpaired donor block is legitimate text the page lacks."""
    if element.type not in RESCUABLE_TYPES:
        return False
    if parent_types.get(element.parent_id or "") in STRUCTURE_PARENTS:
        return False
    text = element.text or ""
    if not is_legitimate_text(text):
        return False
    return not _contained(text, page_text, params)


def _verify_order_permutation(
    page_number: int, ordered_ids: Sequence[str], primary_ids: Sequence[str]
) -> None:
    """Reject an order that is not an exact permutation of the page's primary ids."""
    if len(ordered_ids) != len(primary_ids) or set(ordered_ids) != set(primary_ids):
        raise ProviderOutputInvalidError(
            "skeleton_order output is not a permutation of the page's primary ids",
            page_number=page_number,
        )


def _verify_rescue_anchors(page: Page, insertions: Sequence[RescueInsertion]) -> None:
    """Reject anchors that do not resolve on the page the insertion belongs to."""
    primary_ids = {element.id for element in page.primary_elements}
    secondary = page.secondary_elements
    previous_index = -1
    for insertion in insertions:
        if insertion.after_primary_id is not None and insertion.after_primary_id not in primary_ids:
            raise ProviderOutputInvalidError(
                "rescue_omitted anchor is not a primary id of its page",
                page_number=page.page_number,
            )
        if not 0 <= insertion.secondary_source_index < len(secondary):
            raise ProviderOutputInvalidError(
                "rescue_omitted secondary_source_index is out of range",
                page_number=page.page_number,
            )
        if secondary[insertion.secondary_source_index].id != insertion.source_element_id:
            raise ProviderOutputInvalidError(
                "rescue_omitted source_element_id does not match secondary_source_index",
                page_number=page.page_number,
            )
        if insertion.secondary_source_index <= previous_index:
            raise ProviderOutputInvalidError(
                "rescue_omitted insertions are not in donor order",
                page_number=page.page_number,
            )
        previous_index = insertion.secondary_source_index


def _verify_table_selection(page: Page, items: Sequence[TableSelectItem]) -> None:
    """Reject a selection that points at an element the page does not carry."""
    secondary = page.secondary_elements
    for item in items:
        if item.recommended_source == "secondary" and item.reason != "preference-secondary":
            raise ProviderOutputInvalidError(
                "table_select recommends secondary without the preference reason",
                page_number=page.page_number,
            )
        if item.reason == "preference-secondary" and item.recommended_source != "secondary":
            raise ProviderOutputInvalidError(
                "table_select preference reason without the secondary source",
                page_number=page.page_number,
            )
        index = item.matched_secondary_index
        if index is None:
            if item.secondary_empty:
                raise ProviderOutputInvalidError(
                    "table_select reports an empty secondary without a pairing",
                    page_number=page.page_number,
                )
            continue
        if not 0 <= index < len(secondary) or secondary[index].type != "table":
            raise ProviderOutputInvalidError(
                "table_select matched_secondary_index is not a table of its page",
                page_number=page.page_number,
            )
        if item.secondary_empty and (secondary[index].text or secondary[index].table_ast):
            raise ProviderOutputInvalidError(
                "table_select reports a non-empty secondary table as empty",
                page_number=page.page_number,
            )


def _run_skeleton_order(
    request: FusionCompareRequest, params: StrategyParams
) -> SkeletonOrderResult:
    pages: list[SkeletonOrderPage] = []
    for page in request.pages:
        primary = page.primary_elements
        matches = _match_positions(
            primary, page.primary_size, page.secondary_elements, page.secondary_size, params
        )
        matched_count = len(matches)
        match_ratio = (matched_count / len(primary)) if primary else 0.0
        input_order = [element.id for element in primary]

        order = skeleton_reading_order(
            len(primary), matches, min_match_ratio=params.min_skeleton_match
        )
        status: SkeletonOrderStatus
        if order is None:
            # Fewer than two elements, or pairing below the threshold.
            status, ordered_ids = "insufficient_match", tuple(input_order)
        else:
            ordered_ids = tuple(primary[index].id for index in order)
            _verify_order_permutation(page.page_number, ordered_ids, input_order)
            status = "reordered" if list(ordered_ids) != input_order else "confirmed"

        pages.append(
            SkeletonOrderPage(
                page_number=page.page_number,
                status=status,
                ordered_ids=ordered_ids,
                matched_count=matched_count,
                match_ratio=match_ratio,
            )
        )

    return SkeletonOrderResult(
        contract=CONTRACT,
        operation="skeleton_order",
        strategy=_published_strategy(request),
        binding=_binding(request),
        pages=tuple(pages),
    )


def _run_table_select(request: FusionCompareRequest, params: StrategyParams) -> TableSelectResult:
    tables: list[TableSelectItem] = []
    # Contract section 2: one item per primary table, in page and reading order,
    # so the array is ordered by page number rather than by array position.
    for page in sorted(request.pages, key=lambda item: item.page_number):
        secondary = page.secondary_elements
        table_positions = [
            index for index, element in enumerate(secondary) if element.type == "table"
        ]
        candidates = [secondary[index] for index in table_positions]
        primary_tables = [element for element in page.primary_elements if element.type == "table"]
        single_primary_on_page = len(primary_tables) == 1
        page_tables: list[TableSelectItem] = []

        for element in primary_tables:
            # One table on each side and no position to compare them by: the
            # same table (``_match_secondary_table``). The Core pairs each
            # primary table independently, so the used set is not shared.
            matches = _match_positions(
                [element], page.primary_size, candidates, page.secondary_size, params
            )
            chosen_position = matches.get(0)
            if (
                chosen_position is None
                and len(candidates) == 1
                and single_primary_on_page
                and (
                    _normalised_box(element.bbox, page.primary_size) is None
                    or _normalised_box(candidates[0].bbox, page.secondary_size) is None
                )
            ):
                chosen_position = 0

            chosen = candidates[chosen_position] if chosen_position is not None else None
            primary_has_spans = (
                analyze_table_complexity(element.table_ast.model_dump(mode="json")).has_spans
                if element.table_ast is not None
                else False
            )
            secondary_empty = chosen is not None and not (chosen.text or chosen.table_ast)

            recommended_source: Literal["primary", "secondary"]
            reason: TableSelectReason
            if primary_has_spans:
                recommended_source, reason = "primary", "primary-has-spans"
            elif not candidates:
                recommended_source, reason = "primary", "no-secondary-table"
            elif chosen is None:
                recommended_source, reason = "primary", "no-secondary-match"
            elif secondary_empty:
                recommended_source, reason = "primary", "secondary-table-empty"
            else:
                recommended_source, reason = "secondary", "preference-secondary"

            page_tables.append(
                TableSelectItem(
                    page_number=page.page_number,
                    primary_id=element.id,
                    matched_secondary_index=(
                        table_positions[chosen_position] if chosen_position is not None else None
                    ),
                    primary_has_spans=primary_has_spans,
                    secondary_empty=secondary_empty,
                    recommended_source=recommended_source,
                    reason=reason,
                )
            )

        _verify_table_selection(page, page_tables)
        tables.extend(page_tables)

    return TableSelectResult(
        contract=CONTRACT,
        operation="table_select",
        strategy=_published_strategy(request),
        binding=_binding(request),
        tables=tuple(tables),
    )


def _run_rescue_omitted(
    request: FusionCompareRequest, params: StrategyParams
) -> RescueOmittedResult:
    """Return eligible secondary-only text insertions in donor reading order.

    Repeated normalized text is suppressed when its normalized boxes overlap
    at least ``params.min_iou``. If page size is unavailable, identical valid
    boxes with the same known coordinate origin are also duplicates. Donors
    without usable geometry are preserved, including adjacent repetitions.
    """
    pages: list[RescuePageResult] = []
    for page in request.pages:
        current = page.primary_elements
        donors = page.secondary_elements
        page_text = "\n".join(element.text or "" for element in current)
        parent_types = {element.id: element.type for element in donors}
        matches = _match_positions(donors, page.secondary_size, current, page.primary_size, params)

        insertions: list[RescueInsertion] = []
        scheduled: dict[str, list[tuple[Box | None, BoundingBox | None]]] = {}
        #: index in ``current`` after which the next insertion goes (-1: page start)
        anchor = -1
        for index, donor in enumerate(donors):
            matched = matches.get(index)
            if matched is not None:
                anchor = matched
                continue
            if not _omitted(donor, page_text, parent_types, params):
                continue

            text = " ".join((donor.text or "").casefold().split())
            original_box = donor.bbox
            valid_original_box = False
            if original_box is not None and original_box.coord_origin in (
                "TOPLEFT",
                "BOTTOMLEFT",
            ):
                left, top, right, bottom = OrientedBox(
                    original_box.left,
                    original_box.top,
                    original_box.right,
                    original_box.bottom,
                    original_box.coord_origin,
                ).top_down()
                valid_original_box = left < right and top < bottom

            # A normalized box is evidence for deduplication only when its
            # original geometry is valid in its declared coordinate system.
            box = (
                _normalised_box(original_box, page.secondary_size)
                if valid_original_box
                else None
            )
            previous = scheduled.get(text, [])

            duplicate = any(
                (
                    box is not None
                    and previous_box is not None
                    and (
                        (overlap := iou(box, previous_box)) >= params.min_iou
                        or math.isclose(
                            overlap,
                            params.min_iou,
                            rel_tol=0.0,
                            abs_tol=1e-15,
                        )
                    )
                )
                or (
                    page.secondary_size is None
                    and valid_original_box
                    and previous_original_box is not None
                    and previous_original_box == original_box
                )
                for previous_box, previous_original_box in previous
            )

            if duplicate:
                continue

            scheduled.setdefault(text, []).append(
                (box, original_box if valid_original_box else None)
            )

            insertions.append(
                RescueInsertion(
                    after_primary_id=current[anchor].id if anchor >= 0 else None,
                    secondary_source_index=index,
                    source_element_id=donor.id,
                )
            )

        _verify_rescue_anchors(page, insertions)
        pages.append(RescuePageResult(page_number=page.page_number, insertions=tuple(insertions)))

    return RescueOmittedResult(
        contract=CONTRACT,
        operation="rescue_omitted",
        strategy=_published_strategy(request),
        binding=_binding(request),
        pages=tuple(pages),
    )


def _judge_page(page: Page, params: StrategyParams) -> tuple[bool, JudgePrefilterReason]:
    primary_md = _page_markdown((element.type, element.text) for element in page.primary_elements)
    secondary_md = _page_markdown(
        (element.type, element.text) for element in page.secondary_elements
    )
    if not primary_md.strip() or not secondary_md.strip():
        return False, "missing-transcription"
    primary_norm, secondary_norm = page_norm(primary_md), page_norm(secondary_md)
    if not primary_norm or not secondary_norm:
        return False, "no-comparable-text"
    if page_ratio(primary_norm, secondary_norm) < params.max_ratio:
        return True, "divergent"
    return False, "agree"


def _run_judge_prefilter(
    request: FusionCompareRequest, params: StrategyParams
) -> JudgePrefilterResult:
    pages: list[JudgePrefilterPage] = []
    for page in request.pages:
        should_judge, reason = _judge_page(page, params)
        pages.append(
            JudgePrefilterPage(
                page_number=page.page_number, should_judge=should_judge, reason=reason
            )
        )

    return JudgePrefilterResult(
        contract=CONTRACT,
        operation="judge_prefilter",
        strategy=_published_strategy(request),
        binding=_binding(request),
        pages=tuple(pages),
    )


def compare_fusion(request: FusionCompareRequest) -> FusionCompareResult:
    """Execute one discriminated fusion-comparison operation purely."""
    params = require_supported_strategy(request.strategy)
    if request.operation == "skeleton_order":
        return _run_skeleton_order(request, params)
    if request.operation == "table_select":
        return _run_table_select(request, params)
    if request.operation == "rescue_omitted":
        return _run_rescue_omitted(request, params)
    if request.operation == "judge_prefilter":
        return _run_judge_prefilter(request, params)
    raise InvalidInputError(
        f"unsupported fusion-compare operation: {request.operation!r}",
        reason="unknown_operation",
        operation=request.operation,
    )


__all__ = [
    "COMPOSITION",
    "CONTRACT",
    "DOCSTRUCT_PIN",
    "DOCSTRUCT_VERSION",
    "MAX_ELEMENTS_PER_SIDE",
    "MAX_EXECUTION_SECONDS",
    "MAX_JSON_DEPTH",
    "MAX_NAME_LENGTH",
    "MAX_PAGES",
    "MAX_REQUEST_BYTES",
    "PROVIDER_VERSION",
    "RESCUABLE_TYPES",
    "STRATEGY_PARAMS",
    "STRATEGY_VERSIONS",
    "STRUCTURE_PARENTS",
    "Binding",
    "BoundingBox",
    "Context",
    "Element",
    "ElementType",
    "FusionCompareRequest",
    "FusionCompareRequestAdapter",
    "FusionCompareResult",
    "FusionCompareResultAdapter",
    "FusionDTO",
    "FusionVersions",
    "Id",
    "InvalidReason",
    "JudgePrefilterPage",
    "JudgePrefilterReason",
    "JudgePrefilterResult",
    "Page",
    "PageSize",
    "RescueInsertion",
    "RescueOmittedResult",
    "RescuePageResult",
    "SkeletonOrderPage",
    "SkeletonOrderResult",
    "SkeletonOrderStatus",
    "StrategyParams",
    "TableAst",
    "TableCell",
    "TableRow",
    "TableSelectItem",
    "TableSelectReason",
    "TableSelectResult",
    "compare_fusion",
    "invalid_reason_for",
    "pages_digest",
    "require_docstruct_pin",
    "require_supported_strategy",
    "strategy_version",
    "validation_details",
]
