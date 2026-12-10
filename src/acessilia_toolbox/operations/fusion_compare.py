"""Version-1 DTOs and pure Docstruct dual-source fusion-comparison operations.

``document.fusion.compare@1`` publishes four deterministic, pure dual-source
comparison operations under one contract discriminated by ``operation``
(A11yDevs/acessilia#1130, C-05 of the accepted F2/F3 design for #804;
ADR-0032). Per decision ``D-F2-3``, ``agreement_route`` is explicitly retired
and is **not** part of this capability.

- ``skeleton_order`` (:func:`docstruct.fusion.skeleton.skeleton_reading_order`,
  paired via :func:`docstruct.fusion.similarity.pair_block`): reorders a
  page's primary elements to follow the secondary provider's reading order
  (the MinerU skeleton) when enough elements pair across providers.
- ``table_select`` (:func:`docstruct.tables.ast.analyze_table_complexity`,
  :func:`docstruct.tables.ast.rows_from_table_ast`, paired via ``pair_block``):
  recommends which provider's table a page should keep (the Dr.DocBench
  rule), without adopting it.
- ``rescue_omitted`` (``pair_block``,
  :func:`docstruct.fusion.noise.is_legitimate_text`): finds secondary-only
  text blocks with no primary counterpart and suggests where to splice them
  back in.
- ``judge_prefilter`` (:func:`docstruct.fusion.judge.should_judge`): decides
  whether a page's primary/secondary text diverge enough to warrant a VLM
  pairwise judge (calibration only).

**No-adoption invariant:** every operation returns evidence and a
recommendation only. It never mutates, splices, replaces or ranks elements as
authoritative; Core owns adoption, ID generation, splice and replanning.

**Strategy is opaque and calibrated here, not in Core:** ``strategy`` is a
named, versioned bundle of technical thresholds (``min_iou``,
``min_text_ratio``, ``min_skeleton_match``, ``min_contained_text``). Core
passes the name only; it never sees or sets an individual threshold.

Because no operation mutates state, ``dry_run`` cannot change the outcome:
``dry_run=true`` (detection) and ``dry_run=false`` (application-time evidence)
run the exact same pure engine and return identical evidence. The flag is
accepted, echoed in the result envelope and included in
``binding.request_fingerprint`` so detection and application calls keep
separate cache entries, following ``document.structure.repair@1``.

**Degradation instead of failure:** a page whose secondary side is absent,
empty or unmatchable yields degraded evidence, never an error — an empty
``ordered_ids``-preserving ``insufficient_match`` order, a
``no-secondary-table`` recommendation, no insertions, or
``should_judge=false`` with a reason. Providers disagreeing is evidence to
report, not a request error.

**Output invariants verified before publishing (typed
``provider_output_invalid``, 502, no partial result):** ``skeleton_order``
``ordered_ids`` is an exact permutation of that page's primary ids;
``rescue_omitted`` anchors reference a primary id of the same page and a
``secondary_source_index`` that exists on that page and carries
``source_element_id``, strictly ordered; ``table_select``
``matched_secondary_index`` indexes a table of that page.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from importlib.metadata import version
from typing import Annotated, Any, Literal, Self

from docstruct.fusion.judge import should_judge as ds_should_judge
from docstruct.fusion.noise import is_legitimate_text as ds_is_legitimate_text
from docstruct.fusion.similarity import pair_block as ds_pair_block
from docstruct.fusion.skeleton import skeleton_reading_order as ds_skeleton_reading_order
from docstruct.tables.ast import analyze_table_complexity as ds_analyze_table_complexity
from docstruct.tables.ast import rows_from_table_ast as ds_rows_from_table_ast
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, field_validator, model_validator

from acessilia_toolbox import __version__ as toolbox_version
from acessilia_toolbox.core.errors import InvalidInputError, ProviderOutputInvalidError
from acessilia_toolbox.core.fingerprint import canonical_json, fingerprint_bytes
from acessilia_toolbox.operations.text_batch import MAX_ID_LENGTH, bounded_array

DOCSTRUCT_VERSION = version("acessilia-docstruct")
PROVIDER_VERSION = "1.1.0"

CONTRACT: Literal["fusion-compare@1"] = "fusion-compare@1"
MAX_ELEMENTS_PER_SIDE = 2_000
MAX_PAGES = 2_000
MAX_REQUEST_BYTES = 12 * 1024 * 1024
MAX_TEXT_LENGTH = MAX_REQUEST_BYTES
MAX_EXECUTION_SECONDS = 60.0

OperationName = Literal["skeleton_order", "table_select", "rescue_omitted", "judge_prefilter"]
CoordOrigin = Literal["TOPLEFT", "BOTTOMLEFT", "UNKNOWN"]
BBox4 = tuple[float, float, float, float]
TableSelectReason = Literal[
    "primary-has-spans",
    "no-secondary-table",
    "no-secondary-match",
    "secondary-table-empty",
    "preference-secondary",
]
JudgePrefilterReason = Literal["pages_diverge", "pages_agree", "empty_candidate"]

#: Named, versioned calibration bundles (OD-03): Core passes only the name.
STRATEGY_PARAMS: dict[str, dict[str, float | int]] = {
    "default": {
        "min_iou": 0.3,
        "min_text_ratio": 0.8,
        "min_skeleton_match": 0.5,
        "min_contained_text": 8,
    },
}
#: Independent of the name: recalibrating "default" bumps this, not the name,
#: so a calibration change still invalidates cached results (ADR-0032 item 6).
STRATEGY_VERSIONS: dict[str, str] = {"default": "1.0.0"}


def _check_utf8(value: str | None) -> str | None:
    if value is not None:
        value.encode("utf-8")
    return value


class FusionDTO(BaseModel):
    """Strict, immutable DTO with finite-number enforcement."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True, allow_inf_nan=False)


class FusionBoundingBox(FusionDTO):
    left: float
    top: float
    right: float
    bottom: float
    coord_origin: CoordOrigin = "TOPLEFT"

    def as_tuple(self) -> BBox4:
        return (self.left, self.top, self.right, self.bottom)


class StructuredElement(BaseModel):
    """A primary or secondary page element, already extracted by Core.

    Open by design (``additionalProperties: true``, per the accepted
    contract): Core may pass extra fields -- such as ``table_ast`` for
    ``table_select`` -- that other operations do not interpret.
    """

    model_config = ConfigDict(extra="allow", strict=True, frozen=True, allow_inf_nan=False)

    id: str = Field(min_length=1, max_length=MAX_ID_LENGTH)
    type: str = Field(min_length=1, max_length=64)
    text: str | None = Field(default=None, max_length=MAX_TEXT_LENGTH)
    reading_order: int = Field(ge=1)
    page_number: int = Field(ge=1)
    hierarchy_level: int = Field(default=0, ge=0)
    bbox: FusionBoundingBox | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)
    table_ast: dict[str, Any] | list[Any] | None = None

    @field_validator("id", "type", "text")
    @classmethod
    def valid_unicode(cls, value: str | None) -> str | None:
        return _check_utf8(value)


class FusionContext(FusionDTO):
    document_id: str = Field(min_length=1, max_length=256)
    revision: str = Field(min_length=1, max_length=256)
    primary_provider: str = Field(min_length=1, max_length=64)
    secondary_provider: str = Field(min_length=1, max_length=64)
    input_digest: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")


class FusionPage(FusionDTO):
    page_number: int = Field(ge=1)
    primary_size: int | None = Field(default=None, ge=0)
    secondary_size: int | None = Field(default=None, ge=0)
    primary_elements: tuple[StructuredElement, ...] = Field(max_length=MAX_ELEMENTS_PER_SIDE)
    secondary_elements: tuple[StructuredElement, ...] = Field(max_length=MAX_ELEMENTS_PER_SIDE)

    @field_validator("primary_elements", "secondary_elements", mode="before")
    @classmethod
    def freeze_elements(cls, value: object) -> object:
        return bounded_array(value, limit=MAX_ELEMENTS_PER_SIDE)


class FusionCompareRequest(FusionDTO):
    contract: Literal["fusion-compare@1"]
    operation: OperationName
    strategy: str = Field(min_length=1, max_length=64)
    #: Detection (``true``) versus application-time (``false``) evidence. No
    #: operation mutates state, so both values run the identical pure engine;
    #: the flag only separates the two call sites' cache entries.
    dry_run: bool = False
    context: FusionContext
    pages: tuple[FusionPage, ...] = Field(max_length=MAX_PAGES)

    @field_validator("pages", mode="before")
    @classmethod
    def freeze_pages(cls, value: object) -> object:
        return bounded_array(value, limit=MAX_PAGES)

    @field_validator("strategy")
    @classmethod
    def known_strategy(cls, value: str) -> str:
        if value not in STRATEGY_PARAMS:
            raise ValueError(f"unknown fusion-compare strategy: {value!r}")
        return value

    @model_validator(mode="after")
    def validate_pages(self) -> Self:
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

    def fingerprint(self) -> str:
        return fingerprint_bytes(canonical_json(self.model_dump(mode="json")).encode("utf-8"))


FusionCompareRequestAdapter: TypeAdapter[FusionCompareRequest] = TypeAdapter(FusionCompareRequest)


# ── Discriminated result models ──────────────────────────────────────────────


class Binding(FusionDTO):
    request_fingerprint: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    versions: dict[str, str]


class _BaseResult(FusionDTO):
    contract: Literal["fusion-compare@1"]
    operation: OperationName
    strategy: str
    dry_run: bool
    binding: Binding


class SkeletonOrderPageResult(FusionDTO):
    page_number: int = Field(ge=1)
    status: Literal["reordered", "confirmed", "insufficient_match"]
    ordered_ids: tuple[str, ...] = Field(max_length=MAX_ELEMENTS_PER_SIDE)
    matched_count: int = Field(ge=0)
    match_ratio: float = Field(ge=0.0, le=1.0)

    @field_validator("ordered_ids", mode="before")
    @classmethod
    def freeze_ordered_ids(cls, value: object) -> object:
        return bounded_array(value, limit=MAX_ELEMENTS_PER_SIDE)


class SkeletonOrderResult(_BaseResult):
    operation: Literal["skeleton_order"]
    pages: tuple[SkeletonOrderPageResult, ...] = Field(max_length=MAX_PAGES)

    @field_validator("pages", mode="before")
    @classmethod
    def freeze_pages(cls, value: object) -> object:
        return bounded_array(value, limit=MAX_PAGES)


class TableSelectItem(FusionDTO):
    primary_id: str = Field(min_length=1, max_length=MAX_ID_LENGTH)
    matched_secondary_index: int | None = Field(default=None, ge=0)
    primary_has_spans: bool
    secondary_empty: bool
    recommended_source: Literal["primary", "secondary"]
    reason: TableSelectReason


class TableSelectResult(_BaseResult):
    operation: Literal["table_select"]
    tables: tuple[TableSelectItem, ...] = Field(max_length=MAX_ELEMENTS_PER_SIDE)

    @field_validator("tables", mode="before")
    @classmethod
    def freeze_tables(cls, value: object) -> object:
        return bounded_array(value, limit=MAX_ELEMENTS_PER_SIDE)

    @model_validator(mode="after")
    def unique_primary_ids(self) -> Self:
        if len({item.primary_id for item in self.tables}) != len(self.tables):
            raise ValueError("primary_id values must be unique")
        return self


class RescueInsertion(FusionDTO):
    after_primary_id: str | None = Field(default=None, max_length=MAX_ID_LENGTH)
    secondary_source_index: int = Field(ge=0)
    source_element_id: str = Field(min_length=1, max_length=MAX_ID_LENGTH)


class RescuePageResult(FusionDTO):
    page_number: int = Field(ge=1)
    insertions: tuple[RescueInsertion, ...] = Field(max_length=MAX_ELEMENTS_PER_SIDE)

    @field_validator("insertions", mode="before")
    @classmethod
    def freeze_insertions(cls, value: object) -> object:
        return bounded_array(value, limit=MAX_ELEMENTS_PER_SIDE)


class RescueOmittedResult(_BaseResult):
    operation: Literal["rescue_omitted"]
    pages: tuple[RescuePageResult, ...] = Field(max_length=MAX_PAGES)

    @field_validator("pages", mode="before")
    @classmethod
    def freeze_pages(cls, value: object) -> object:
        return bounded_array(value, limit=MAX_PAGES)


class JudgePrefilterPageResult(FusionDTO):
    page_number: int = Field(ge=1)
    should_judge: bool
    reason: JudgePrefilterReason


class JudgePrefilterResult(_BaseResult):
    operation: Literal["judge_prefilter"]
    pages: tuple[JudgePrefilterPageResult, ...] = Field(max_length=MAX_PAGES)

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
    return Binding(
        request_fingerprint=request.fingerprint(),
        versions={
            "docstruct": DOCSTRUCT_VERSION,
            "docstruct_fusion": PROVIDER_VERSION,
            "runtime": toolbox_version,
            "strategy": STRATEGY_VERSIONS[request.strategy],
        },
    )


def _sorted_by_reading_order(
    elements: Sequence[StructuredElement],
) -> tuple[StructuredElement, ...]:
    return tuple(sorted(elements, key=lambda element: element.reading_order))


def _pair_indices(
    sources: Sequence[StructuredElement],
    candidates: Sequence[StructuredElement],
    *,
    min_iou: float,
    min_text_ratio: float,
) -> dict[int, int]:
    """Greedily pair each ``sources`` element to its best free ``candidates`` index."""
    candidate_boxes = [c.bbox.as_tuple() if c.bbox is not None else None for c in candidates]
    candidate_texts = [c.text or "" for c in candidates]
    used: set[int] = set()
    pairs: dict[int, int] = {}
    for index, element in enumerate(sources):
        box = element.bbox.as_tuple() if element.bbox is not None else None
        match = ds_pair_block(
            box,
            element.text or "",
            candidate_boxes,
            candidate_texts,
            used,
            min_iou=min_iou,
            min_text_ratio=min_text_ratio,
        )
        if match is not None:
            used.add(match)
            pairs[index] = match
    return pairs


def _verify_order_permutation(
    page_number: int, ordered_ids: Sequence[str], primary_ids: Sequence[str]
) -> None:
    """Reject an order that is not an exact permutation of the page's primary ids."""
    if len(ordered_ids) != len(primary_ids) or set(ordered_ids) != set(primary_ids):
        raise ProviderOutputInvalidError(
            "skeleton_order output is not a permutation of the page's primary ids",
            page_number=page_number,
        )


def _verify_rescue_anchors(page: FusionPage, insertions: Sequence[RescueInsertion]) -> None:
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
                "rescue_omitted insertions are not strictly ordered by source index",
                page_number=page.page_number,
            )
        previous_index = insertion.secondary_source_index


def _verify_table_selection(page: FusionPage, items: Sequence[TableSelectItem]) -> None:
    """Reject a selection that points at an element the page does not carry."""
    secondary = page.secondary_elements
    for item in items:
        if item.primary_id not in {element.id for element in page.primary_elements}:
            raise ProviderOutputInvalidError(
                "table_select primary_id is not a primary id of its page",
                page_number=page.page_number,
            )
        index = item.matched_secondary_index
        if index is None:
            continue
        if not 0 <= index < len(secondary) or secondary[index].type != "table":
            raise ProviderOutputInvalidError(
                "table_select matched_secondary_index is not a table of its page",
                page_number=page.page_number,
            )
        if item.recommended_source == "secondary" and item.secondary_empty:
            raise ProviderOutputInvalidError(
                "table_select recommends an empty secondary table",
                page_number=page.page_number,
            )


def _run_skeleton_order(
    request: FusionCompareRequest, params: Mapping[str, float | int]
) -> SkeletonOrderResult:
    pages: list[SkeletonOrderPageResult] = []
    for page in request.pages:
        primary_sorted = _sorted_by_reading_order(page.primary_elements)
        secondary_sorted = _sorted_by_reading_order(page.secondary_elements)
        pairs = _pair_indices(
            primary_sorted,
            secondary_sorted,
            min_iou=params["min_iou"],
            min_text_ratio=params["min_text_ratio"],
        )
        count = len(primary_sorted)
        matched_count = len(pairs)
        match_ratio = (matched_count / count) if count else 0.0
        original_ids = tuple(element.id for element in primary_sorted)

        if count <= 1:
            pages.append(
                SkeletonOrderPageResult(
                    page_number=page.page_number,
                    status="confirmed",
                    ordered_ids=original_ids,
                    matched_count=matched_count,
                    match_ratio=match_ratio,
                )
            )
            continue

        order = ds_skeleton_reading_order(
            count, pairs, min_match_ratio=params["min_skeleton_match"]
        )
        if order is None:
            pages.append(
                SkeletonOrderPageResult(
                    page_number=page.page_number,
                    status="insufficient_match",
                    ordered_ids=original_ids,
                    matched_count=matched_count,
                    match_ratio=match_ratio,
                )
            )
            continue

        ordered_ids = tuple(primary_sorted[index].id for index in order)
        _verify_order_permutation(page.page_number, ordered_ids, original_ids)
        pages.append(
            SkeletonOrderPageResult(
                page_number=page.page_number,
                status="reordered" if ordered_ids != original_ids else "confirmed",
                ordered_ids=ordered_ids,
                matched_count=matched_count,
                match_ratio=match_ratio,
            )
        )

    return SkeletonOrderResult(
        contract=CONTRACT,
        operation="skeleton_order",
        strategy=request.strategy,
        dry_run=request.dry_run,
        binding=_binding(request),
        pages=tuple(pages),
    )


def _table_is_empty(table_ast: object) -> bool:
    rows = ds_rows_from_table_ast(table_ast)
    return not any(any(cell for cell in row) for row in rows)


def _run_table_select(
    request: FusionCompareRequest, params: Mapping[str, float | int]
) -> TableSelectResult:
    tables: list[TableSelectItem] = []
    for page in request.pages:
        secondary_table_positions = [
            index
            for index, element in enumerate(page.secondary_elements)
            if element.type == "table"
        ]
        candidate_boxes = [
            element.bbox.as_tuple()
            if (element.type == "table" and element.bbox is not None)
            else None
            for element in page.secondary_elements
        ]
        candidate_texts = [
            (element.text or "") if element.type == "table" else ""
            for element in page.secondary_elements
        ]
        used: set[int] = set()
        page_tables: list[TableSelectItem] = []

        for primary in page.primary_elements:
            if primary.type != "table":
                continue
            box = primary.bbox.as_tuple() if primary.bbox is not None else None
            matched = ds_pair_block(
                box,
                primary.text or "",
                candidate_boxes,
                candidate_texts,
                used,
                min_iou=params["min_iou"],
                min_text_ratio=params["min_text_ratio"],
            )
            primary_has_spans = (
                ds_analyze_table_complexity(primary.table_ast).has_spans
                if primary.table_ast is not None
                else False
            )

            recommended_source: Literal["primary", "secondary"]
            reason: TableSelectReason
            secondary_empty: bool

            if matched is None:
                secondary_empty = False
                recommended_source = "primary"
                reason = (
                    "no-secondary-table" if not secondary_table_positions else "no-secondary-match"
                )
            else:
                used.add(matched)
                matched_secondary = page.secondary_elements[matched]
                secondary_empty = _table_is_empty(matched_secondary.table_ast)
                if secondary_empty:
                    recommended_source, reason = "primary", "secondary-table-empty"
                elif primary_has_spans:
                    recommended_source, reason = "primary", "primary-has-spans"
                else:
                    recommended_source, reason = "secondary", "preference-secondary"

            page_tables.append(
                TableSelectItem(
                    primary_id=primary.id,
                    matched_secondary_index=matched,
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
        strategy=request.strategy,
        dry_run=request.dry_run,
        binding=_binding(request),
        tables=tuple(tables),
    )


def _run_rescue_omitted(
    request: FusionCompareRequest, params: Mapping[str, float | int]
) -> RescueOmittedResult:
    min_contained_text = int(params["min_contained_text"])
    pages: list[RescuePageResult] = []

    for page in request.pages:
        primary_sorted = _sorted_by_reading_order(page.primary_elements)
        secondary_sorted = _sorted_by_reading_order(page.secondary_elements)
        original_index_by_id = {
            element.id: index for index, element in enumerate(page.secondary_elements)
        }
        pairs = _pair_indices(
            secondary_sorted,
            primary_sorted,
            min_iou=params["min_iou"],
            min_text_ratio=params["min_text_ratio"],
        )

        insertions: list[RescueInsertion] = []
        last_matched_primary_id: str | None = None
        for secondary_index, secondary_element in enumerate(secondary_sorted):
            matched_primary_index = pairs.get(secondary_index)
            if matched_primary_index is not None:
                last_matched_primary_id = primary_sorted[matched_primary_index].id
                continue

            text = (secondary_element.text or "").strip()
            if len(text) < min_contained_text or not ds_is_legitimate_text(secondary_element.text):
                continue

            insertions.append(
                RescueInsertion(
                    after_primary_id=last_matched_primary_id,
                    secondary_source_index=original_index_by_id[secondary_element.id],
                    source_element_id=secondary_element.id,
                )
            )

        _verify_rescue_anchors(page, insertions)
        pages.append(RescuePageResult(page_number=page.page_number, insertions=tuple(insertions)))

    return RescueOmittedResult(
        contract=CONTRACT,
        operation="rescue_omitted",
        strategy=request.strategy,
        dry_run=request.dry_run,
        binding=_binding(request),
        pages=tuple(pages),
    )


def _run_judge_prefilter(
    request: FusionCompareRequest, params: Mapping[str, float | int]
) -> JudgePrefilterResult:
    pages: list[JudgePrefilterPageResult] = []
    for page in request.pages:
        primary_sorted = _sorted_by_reading_order(page.primary_elements)
        secondary_sorted = _sorted_by_reading_order(page.secondary_elements)
        primary_text = " ".join(element.text for element in primary_sorted if element.text)
        secondary_text = " ".join(element.text for element in secondary_sorted if element.text)

        should: bool
        reason: JudgePrefilterReason
        if not primary_text.strip() or not secondary_text.strip():
            should, reason = False, "empty_candidate"
        elif ds_should_judge(primary_text, secondary_text):
            should, reason = True, "pages_diverge"
        else:
            should, reason = False, "pages_agree"

        pages.append(
            JudgePrefilterPageResult(
                page_number=page.page_number, should_judge=should, reason=reason
            )
        )

    return JudgePrefilterResult(
        contract=CONTRACT,
        operation="judge_prefilter",
        strategy=request.strategy,
        dry_run=request.dry_run,
        binding=_binding(request),
        pages=tuple(pages),
    )


def compare_fusion(request: FusionCompareRequest) -> FusionCompareResult:
    """Execute one discriminated fusion-comparison operation purely."""
    params = STRATEGY_PARAMS[request.strategy]
    if request.operation == "skeleton_order":
        return _run_skeleton_order(request, params)
    if request.operation == "table_select":
        return _run_table_select(request, params)
    if request.operation == "rescue_omitted":
        return _run_rescue_omitted(request, params)
    if request.operation == "judge_prefilter":
        return _run_judge_prefilter(request, params)
    raise InvalidInputError(f"unsupported fusion-compare operation: {request.operation!r}")


__all__ = [
    "CONTRACT",
    "DOCSTRUCT_VERSION",
    "MAX_ELEMENTS_PER_SIDE",
    "MAX_EXECUTION_SECONDS",
    "MAX_PAGES",
    "MAX_REQUEST_BYTES",
    "PROVIDER_VERSION",
    "STRATEGY_PARAMS",
    "STRATEGY_VERSIONS",
    "BBox4",
    "Binding",
    "FusionBoundingBox",
    "FusionCompareRequest",
    "FusionCompareRequestAdapter",
    "FusionCompareResult",
    "FusionCompareResultAdapter",
    "FusionContext",
    "FusionDTO",
    "FusionPage",
    "JudgePrefilterPageResult",
    "JudgePrefilterReason",
    "JudgePrefilterResult",
    "RescueInsertion",
    "RescueOmittedResult",
    "RescuePageResult",
    "SkeletonOrderPageResult",
    "SkeletonOrderResult",
    "StructuredElement",
    "TableSelectItem",
    "TableSelectReason",
    "TableSelectResult",
    "compare_fusion",
]
