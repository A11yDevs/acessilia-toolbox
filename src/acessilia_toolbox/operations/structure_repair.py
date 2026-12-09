"""Version-1 DTOs and bounded Docstruct structural-repair operations.

``document.structure.repair@1`` publishes six deterministic, pure structural
detection/repair operations under one discriminated contract (A11yDevs/acessilia
#1119, C-04 of the accepted F2/F3 design for #804; ADR-0032):

- ``repair_headings`` (:func:`docstruct.sections.repair_heading_levels`,
  :func:`docstruct.sections.find_heading_gaps`): compute repaired sequential
  heading levels, title demotions after the first heading, and ``gaps_before``.
- ``extract_line_numbers`` (:func:`docstruct.fusion.line_numbers.extract_line_numbers`):
  extract marginal verse line numbers from text blocks.
- ``chunk_verse`` (:func:`docstruct.fusion.verse.verse_blocks`, including
  :func:`docstruct.fusion.verse.split_box_rows`): split verse or record-list
  blocks into bounded chunks with proportional bounding boxes.
- ``join_tail`` (:func:`docstruct.fusion.tailjoin.page_number_position`,
  :func:`docstruct.fusion.tailjoin.tailjoin3`,
  :func:`docstruct.fusion.tailjoin.join_tail`): plan trailing short-block joins
  per page with atomic validation that the survivor id and every removed id
  belong to ``target_ids``.
- ``xycut_order`` (:func:`docstruct.fusion.xycut.xycut_order`): compute per-page
  XY-cut reading order over normalized bounding boxes, verifying that
  ``ordered_ids`` is an exact permutation of the received ids per page.
- ``detect_heading_gaps`` (:func:`docstruct.sections.find_heading_gaps`):
  standalone heading-gap detection for post-layout/post-splice fallback paths
  where F1a ``bootstrap_facts`` do not correlate.

All operations are pure and stateless: ``dry_run=True`` runs the exact same
engine as ``dry_run=False`` without side effects, allowing callers such as
Core detectors to share one implementation without duplicating ``docstruct``.
The caller owns workflow decisions, manifest mutations, and adoption.
"""

from __future__ import annotations

from collections import Counter
from importlib.metadata import version
from typing import Annotated, Literal, Self, cast

from docstruct.fusion.line_numbers import extract_line_numbers as ds_extract_line_numbers
from docstruct.fusion.tailjoin import (
    join_tail as ds_join_tail,
)
from docstruct.fusion.tailjoin import (
    page_number_position as ds_page_number_position,
)
from docstruct.fusion.tailjoin import (
    tailjoin3 as ds_tailjoin3,
)
from docstruct.fusion.types import DiffBlock
from docstruct.fusion.verse import verse_blocks as ds_verse_blocks
from docstruct.fusion.xycut import xycut_order as ds_xycut_order
from docstruct.sections import (
    find_heading_gaps as ds_find_heading_gaps,
)
from docstruct.sections import (
    repair_heading_levels as ds_repair_heading_levels,
)
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, field_validator, model_validator

from acessilia_toolbox.core.errors import InvalidInputError, ProviderOutputInvalidError
from acessilia_toolbox.core.fingerprint import canonical_json, fingerprint_bytes
from acessilia_toolbox.operations.text_batch import MAX_ID_LENGTH, bounded_array

DOCSTRUCT_VERSION = version("acessilia-docstruct")
PROVIDER_VERSION = "1.0.0"
COMPOSITION = "structure-repair/1.0.0"

CONTRACT: Literal["structure-repair@1"] = "structure-repair@1"
MAX_BLOCKS = 5_000
MAX_REQUEST_BYTES = 8 * 1024 * 1024
MAX_TEXT_LENGTH = MAX_REQUEST_BYTES
MAX_EXECUTION_SECONDS = 30.0

OperationName = Literal[
    "repair_headings",
    "extract_line_numbers",
    "chunk_verse",
    "join_tail",
    "xycut_order",
    "detect_heading_gaps",
]
CoordOrigin = Literal["TOPLEFT", "BOTTOMLEFT", "UNKNOWN"]
HeadingType = Literal["title", "heading"]
VerseKind = Literal["records", "all"]
TailPositionMode = Literal["auto", "none"]
TailMode = Literal["end", "num", "any"]
TailBotMode = Literal["keep", "hdr"]
TailPosition = Literal["top", "bot"]
BBox4 = tuple[float, float, float, float]


def _check_utf8(value: str | None) -> str | None:
    if value is not None:
        # JSON can escape unpaired surrogates, which have no UTF-8 identity.
        value.encode("utf-8")
    return value


def _freeze_bbox4(value: object) -> object:
    if isinstance(value, list):
        return tuple(value)
    return value


def _unique_item_ids(items: tuple[HeadingItem | BlockItem | XycutItem, ...], noun: str) -> None:
    if len({item.id for item in items}) != len(items):
        raise ValueError(f"{noun} ids must be unique")


class StructureDTO(BaseModel):
    """Strict, immutable DTO with finite-number enforcement."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True, allow_inf_nan=False)


class StructureBoundingBox(StructureDTO):
    left: float
    top: float
    right: float
    bottom: float
    coord_origin: CoordOrigin = "TOPLEFT"

    def as_tuple(self) -> BBox4:
        return (self.left, self.top, self.right, self.bottom)


class HeadingItem(StructureDTO):
    id: str = Field(min_length=1, max_length=MAX_ID_LENGTH)
    type: HeadingType
    hierarchy_level: int = Field(ge=0)

    @field_validator("id")
    @classmethod
    def valid_unicode(cls, value: str) -> str:
        _check_utf8(value)
        return value


class BlockItem(StructureDTO):
    id: str = Field(min_length=1, max_length=MAX_ID_LENGTH)
    type: str = Field(min_length=1, max_length=64)
    role: str | None = Field(default=None, max_length=64)
    text: str = Field(max_length=MAX_TEXT_LENGTH)
    bbox: StructureBoundingBox | None = None

    @field_validator("id", "type", "role", "text")
    @classmethod
    def valid_unicode(cls, value: str | None) -> str | None:
        return _check_utf8(value)

    def fingerprint(self) -> str:
        return fingerprint_bytes(canonical_json(self.model_dump(mode="json")).encode("utf-8"))

    def to_diff_block(self) -> DiffBlock:
        return DiffBlock(
            md=self.text,
            kind="text",
            box=self.bbox.as_tuple() if self.bbox is not None else None,
            text=self.text,
            type=self.type,
            role=self.role or None,
        )


class PageBlocks(StructureDTO):
    page_number: int = Field(ge=1)
    target_ids: tuple[Annotated[str, Field(min_length=1, max_length=MAX_ID_LENGTH)], ...] = Field(
        max_length=MAX_BLOCKS
    )
    blocks: tuple[BlockItem, ...] = Field(max_length=MAX_BLOCKS)

    @field_validator("target_ids", "blocks", mode="before")
    @classmethod
    def freeze_sequences(cls, value: object) -> object:
        return bounded_array(value, limit=MAX_BLOCKS)

    @field_validator("target_ids")
    @classmethod
    def validate_target_ids(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        for item in value:
            _check_utf8(item)
        if len(set(value)) != len(value):
            raise ValueError("target_ids must be unique per page")
        return value

    @field_validator("blocks")
    @classmethod
    def validate_blocks(cls, value: tuple[BlockItem, ...]) -> tuple[BlockItem, ...]:
        _unique_item_ids(value, "block")
        return value


class XycutItem(StructureDTO):
    id: str = Field(min_length=1, max_length=MAX_ID_LENGTH)
    bbox: BBox4

    @field_validator("id")
    @classmethod
    def valid_unicode(cls, value: str) -> str:
        _check_utf8(value)
        return value

    @field_validator("bbox", mode="before")
    @classmethod
    def freeze_bbox(cls, value: object) -> object:
        return _freeze_bbox4(value)


class PageItems(StructureDTO):
    page_number: int = Field(ge=1)
    items: tuple[XycutItem, ...] = Field(max_length=MAX_BLOCKS)

    @field_validator("items", mode="before")
    @classmethod
    def freeze_items(cls, value: object) -> object:
        return bounded_array(value, limit=MAX_BLOCKS)

    @field_validator("items")
    @classmethod
    def validate_items(cls, value: tuple[XycutItem, ...]) -> tuple[XycutItem, ...]:
        _unique_item_ids(value, "item")
        return value


# ── Discriminated request models ─────────────────────────────────────────────


class _BaseRequest(StructureDTO):
    contract: Literal["structure-repair@1"]
    dry_run: bool

    def fingerprint(self) -> str:
        return fingerprint_bytes(canonical_json(self.model_dump(mode="json")).encode("utf-8"))


class RepairHeadingsRequest(_BaseRequest):
    operation: Literal["repair_headings"]
    headings: tuple[HeadingItem, ...] = Field(max_length=MAX_BLOCKS)

    @field_validator("headings", mode="before")
    @classmethod
    def freeze_headings(cls, value: object) -> object:
        return bounded_array(value, limit=MAX_BLOCKS)

    @field_validator("headings")
    @classmethod
    def unique_heading_ids(cls, value: tuple[HeadingItem, ...]) -> tuple[HeadingItem, ...]:
        _unique_item_ids(value, "heading")
        return value


class ExtractLineNumbersRequest(_BaseRequest):
    operation: Literal["extract_line_numbers"]
    blocks: tuple[BlockItem, ...] = Field(max_length=MAX_BLOCKS)

    @field_validator("blocks", mode="before")
    @classmethod
    def freeze_blocks(cls, value: object) -> object:
        return bounded_array(value, limit=MAX_BLOCKS)

    @field_validator("blocks")
    @classmethod
    def unique_block_ids(cls, value: tuple[BlockItem, ...]) -> tuple[BlockItem, ...]:
        _unique_item_ids(value, "block")
        return value


class ChunkVerseRequest(_BaseRequest):
    operation: Literal["chunk_verse"]
    blocks: tuple[BlockItem, ...] = Field(max_length=MAX_BLOCKS)
    max_chars: int = Field(default=300, ge=100, le=5_000)
    kind: VerseKind

    @field_validator("blocks", mode="before")
    @classmethod
    def freeze_blocks(cls, value: object) -> object:
        return bounded_array(value, limit=MAX_BLOCKS)

    @field_validator("blocks")
    @classmethod
    def unique_block_ids(cls, value: tuple[BlockItem, ...]) -> tuple[BlockItem, ...]:
        _unique_item_ids(value, "block")
        return value


class JoinTailRequest(_BaseRequest):
    operation: Literal["join_tail"]
    pages: tuple[PageBlocks, ...] = Field(max_length=MAX_BLOCKS)
    position_mode: TailPositionMode
    mode: TailMode
    max_len: int = Field(default=50, ge=10, le=200)
    k: int = Field(default=3, ge=1, le=10)
    bot: TailBotMode

    @field_validator("pages", mode="before")
    @classmethod
    def freeze_pages(cls, value: object) -> object:
        return bounded_array(value, limit=MAX_BLOCKS)

    @model_validator(mode="after")
    def validate_pages(self) -> Self:
        if len({page.page_number for page in self.pages}) != len(self.pages):
            raise ValueError("page_number values must be unique")
        total_blocks = sum(len(page.blocks) for page in self.pages)
        if total_blocks > MAX_BLOCKS:
            raise ValueError(f"total blocks across pages exceeds {MAX_BLOCKS}")
        return self


class XycutOrderRequest(_BaseRequest):
    operation: Literal["xycut_order"]
    pages: tuple[PageItems, ...] = Field(max_length=MAX_BLOCKS)

    @field_validator("pages", mode="before")
    @classmethod
    def freeze_pages(cls, value: object) -> object:
        return bounded_array(value, limit=MAX_BLOCKS)

    @model_validator(mode="after")
    def validate_pages(self) -> Self:
        if len({page.page_number for page in self.pages}) != len(self.pages):
            raise ValueError("page_number values must be unique")
        total_items = sum(len(page.items) for page in self.pages)
        if total_items > MAX_BLOCKS:
            raise ValueError(f"total items across pages exceeds {MAX_BLOCKS}")
        return self


class DetectHeadingGapsRequest(_BaseRequest):
    operation: Literal["detect_heading_gaps"]
    headings: tuple[HeadingItem, ...] = Field(max_length=MAX_BLOCKS)

    @field_validator("headings", mode="before")
    @classmethod
    def freeze_headings(cls, value: object) -> object:
        return bounded_array(value, limit=MAX_BLOCKS)

    @field_validator("headings")
    @classmethod
    def unique_heading_ids(cls, value: tuple[HeadingItem, ...]) -> tuple[HeadingItem, ...]:
        _unique_item_ids(value, "heading")
        return value


StructureRepairRequest = Annotated[
    RepairHeadingsRequest
    | ExtractLineNumbersRequest
    | ChunkVerseRequest
    | JoinTailRequest
    | XycutOrderRequest
    | DetectHeadingGapsRequest,
    Field(discriminator="operation"),
]
StructureRepairRequestAdapter: TypeAdapter[StructureRepairRequest] = TypeAdapter(
    StructureRepairRequest
)


# ── Discriminated result models ──────────────────────────────────────────────


class Binding(StructureDTO):
    request_fingerprint: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    versions: dict[str, str]


class _BaseResult(StructureDTO):
    contract: Literal["structure-repair@1"]
    dry_run: bool
    binding: Binding
    changed: bool


class HeadingUpdate(StructureDTO):
    id: str = Field(min_length=1, max_length=MAX_ID_LENGTH)
    new_level: int = Field(ge=0)
    demote_title_to_heading: bool
    changed: bool


class HeadingGapItem(StructureDTO):
    element_id: str = Field(min_length=1, max_length=MAX_ID_LENGTH)
    previous_level: int = Field(ge=0)
    current_level: int = Field(ge=0)


class RepairHeadingsResult(_BaseResult):
    operation: Literal["repair_headings"]
    updates: tuple[HeadingUpdate, ...] = Field(max_length=MAX_BLOCKS)
    gaps_before: tuple[HeadingGapItem, ...] = Field(max_length=MAX_BLOCKS)

    @field_validator("updates", "gaps_before", mode="before")
    @classmethod
    def freeze_lists(cls, value: object) -> object:
        return bounded_array(value, limit=MAX_BLOCKS)

    @model_validator(mode="after")
    def consistent_ids(self) -> Self:
        if len({item.id for item in self.updates}) != len(self.updates):
            raise ValueError("update ids must be unique")
        return self


class LineNumbersBlockResult(StructureDTO):
    id: str = Field(min_length=1, max_length=MAX_ID_LENGTH)
    input_fingerprint: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    changed: bool
    text: str
    line_numbers: tuple[str, ...] = ()

    @field_validator("line_numbers", mode="before")
    @classmethod
    def freeze_line_numbers(cls, value: object) -> object:
        return tuple(value) if isinstance(value, list) else value


class ExtractLineNumbersResult(_BaseResult):
    operation: Literal["extract_line_numbers"]
    results: tuple[LineNumbersBlockResult, ...] = Field(max_length=MAX_BLOCKS)

    @field_validator("results", mode="before")
    @classmethod
    def freeze_results(cls, value: object) -> object:
        return bounded_array(value, limit=MAX_BLOCKS)

    @model_validator(mode="after")
    def consistent_ids(self) -> Self:
        if len({item.id for item in self.results}) != len(self.results):
            raise ValueError("result ids must be unique")
        return self


class VerseChunk(StructureDTO):
    text: str
    line_count: int = Field(ge=1)
    bbox: BBox4 | None = None

    @field_validator("bbox", mode="before")
    @classmethod
    def freeze_bbox(cls, value: object) -> object:
        return _freeze_bbox4(value)


class VerseSplit(StructureDTO):
    id: str = Field(min_length=1, max_length=MAX_ID_LENGTH)
    input_fingerprint: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    chunks: tuple[VerseChunk, ...] = Field(min_length=2)

    @field_validator("chunks", mode="before")
    @classmethod
    def freeze_chunks(cls, value: object) -> object:
        return tuple(value) if isinstance(value, list) else value


class ChunkVerseResult(_BaseResult):
    operation: Literal["chunk_verse"]
    splits: tuple[VerseSplit, ...] = Field(max_length=MAX_BLOCKS)

    @field_validator("splits", mode="before")
    @classmethod
    def freeze_splits(cls, value: object) -> object:
        return bounded_array(value, limit=MAX_BLOCKS)

    @model_validator(mode="after")
    def consistent_ids(self) -> Self:
        if len({item.id for item in self.splits}) != len(self.splits):
            raise ValueError("split ids must be unique")
        return self


class JoinTailPagePlan(StructureDTO):
    page_number: int = Field(ge=1)
    position: TailPosition | None
    changed: bool
    survivor_id: str | None
    removed_ids: tuple[str, ...] = ()
    joined_text: str | None
    before_count: int = Field(ge=0)
    after_count: int = Field(ge=0)

    @field_validator("removed_ids", mode="before")
    @classmethod
    def freeze_removed_ids(cls, value: object) -> object:
        return tuple(value) if isinstance(value, list) else value

    @model_validator(mode="after")
    def validate_plan(self) -> Self:
        if self.changed:
            if not self.survivor_id:
                raise ValueError("survivor_id is required when changed is true")
            if self.joined_text is None:
                raise ValueError("joined_text is required when changed is true")
            if not self.removed_ids:
                raise ValueError("removed_ids must be non-empty when changed is true")
            if len(set(self.removed_ids)) != len(self.removed_ids):
                raise ValueError("removed_ids must be unique")
            if self.survivor_id in self.removed_ids:
                raise ValueError("survivor_id must not appear in removed_ids")
            if self.after_count != self.before_count - len(self.removed_ids):
                raise ValueError("after_count must equal before_count - len(removed_ids)")
        else:
            if self.survivor_id is not None or self.joined_text is not None or self.removed_ids:
                raise ValueError("unchanged page plan must not carry join deltas")
            if self.after_count != self.before_count:
                raise ValueError("unchanged page plan must preserve block count")
        return self


class JoinTailResult(_BaseResult):
    operation: Literal["join_tail"]
    page_plans: tuple[JoinTailPagePlan, ...] = Field(max_length=MAX_BLOCKS)

    @field_validator("page_plans", mode="before")
    @classmethod
    def freeze_plans(cls, value: object) -> object:
        return bounded_array(value, limit=MAX_BLOCKS)


class XycutOrderPageResult(StructureDTO):
    page_number: int = Field(ge=1)
    changed: bool
    ordered_ids: tuple[str, ...] = Field(max_length=MAX_BLOCKS)

    @field_validator("ordered_ids", mode="before")
    @classmethod
    def freeze_ordered_ids(cls, value: object) -> object:
        return bounded_array(value, limit=MAX_BLOCKS)

    @model_validator(mode="after")
    def unique_ordered_ids(self) -> Self:
        if len(set(self.ordered_ids)) != len(self.ordered_ids):
            raise ValueError("ordered_ids must be unique per page")
        return self


class XycutOrderResult(_BaseResult):
    operation: Literal["xycut_order"]
    page_orders: tuple[XycutOrderPageResult, ...] = Field(max_length=MAX_BLOCKS)

    @field_validator("page_orders", mode="before")
    @classmethod
    def freeze_page_orders(cls, value: object) -> object:
        return bounded_array(value, limit=MAX_BLOCKS)


class DetectHeadingGapsResult(_BaseResult):
    operation: Literal["detect_heading_gaps"]
    heading_gaps: tuple[HeadingGapItem, ...] = Field(max_length=MAX_BLOCKS)

    @field_validator("heading_gaps", mode="before")
    @classmethod
    def freeze_heading_gaps(cls, value: object) -> object:
        return bounded_array(value, limit=MAX_BLOCKS)


StructureRepairResult = Annotated[
    RepairHeadingsResult
    | ExtractLineNumbersResult
    | ChunkVerseResult
    | JoinTailResult
    | XycutOrderResult
    | DetectHeadingGapsResult,
    Field(discriminator="operation"),
]
StructureRepairResultAdapter: TypeAdapter[StructureRepairResult] = TypeAdapter(
    StructureRepairResult
)


# ── Pure execution helpers ───────────────────────────────────────────────────


def _binding(request: _BaseRequest) -> Binding:
    return Binding(
        request_fingerprint=request.fingerprint(),
        versions={
            "composition": COMPOSITION,
            "provider": PROVIDER_VERSION,
            "docstruct": DOCSTRUCT_VERSION,
        },
    )


def _heading_gaps(headings: tuple[HeadingItem, ...]) -> tuple[HeadingGapItem, ...]:
    # Matches Core's _local_heading_gaps: a title has effective level 1.
    effective_levels = [1 if h.type == "title" else h.hierarchy_level for h in headings]
    gaps = ds_find_heading_gaps(effective_levels)
    return tuple(
        HeadingGapItem(
            element_id=headings[gap.index].id,
            previous_level=gap.previous_level,
            current_level=gap.current_level,
        )
        for gap in gaps
    )


def _run_repair_headings(request: RepairHeadingsRequest) -> RepairHeadingsResult:
    gaps_before = _heading_gaps(request.headings)
    repaired_levels = ds_repair_heading_levels(
        [heading.hierarchy_level for heading in request.headings]
    )
    updates: list[HeadingUpdate] = []
    for index, (heading, new_level) in enumerate(
        zip(request.headings, repaired_levels, strict=True)
    ):
        demote = index > 0 and heading.type == "title"
        item_changed = (new_level != heading.hierarchy_level) or demote
        updates.append(
            HeadingUpdate(
                id=heading.id,
                new_level=new_level,
                demote_title_to_heading=demote,
                changed=item_changed,
            )
        )
    return RepairHeadingsResult(
        contract=CONTRACT,
        operation="repair_headings",
        dry_run=request.dry_run,
        binding=_binding(request),
        changed=any(item.changed for item in updates),
        updates=tuple(updates),
        gaps_before=gaps_before,
    )


def _run_detect_heading_gaps(request: DetectHeadingGapsRequest) -> DetectHeadingGapsResult:
    gaps = _heading_gaps(request.headings)
    return DetectHeadingGapsResult(
        contract=CONTRACT,
        operation="detect_heading_gaps",
        dry_run=request.dry_run,
        binding=_binding(request),
        changed=bool(gaps),
        heading_gaps=gaps,
    )


def _run_extract_line_numbers(request: ExtractLineNumbersRequest) -> ExtractLineNumbersResult:
    results: list[LineNumbersBlockResult] = []
    for block in request.blocks:
        stats: Counter[str] = Counter()
        out = ds_extract_line_numbers([block.to_diff_block()], stats, "structure")
        source = out[0] if out else None
        numbers = tuple(item.text for item in out[1:] if item.type == "line_number" and item.text)
        if source is not None and source.verse_nums and numbers:
            results.append(
                LineNumbersBlockResult(
                    id=block.id,
                    input_fingerprint=block.fingerprint(),
                    changed=True,
                    text=source.md,
                    line_numbers=numbers,
                )
            )
        else:
            results.append(
                LineNumbersBlockResult(
                    id=block.id,
                    input_fingerprint=block.fingerprint(),
                    changed=False,
                    text=block.text,
                    line_numbers=(),
                )
            )
    return ExtractLineNumbersResult(
        contract=CONTRACT,
        operation="extract_line_numbers",
        dry_run=request.dry_run,
        binding=_binding(request),
        changed=any(item.changed for item in results),
        results=tuple(results),
    )


def _run_chunk_verse(request: ChunkVerseRequest) -> ChunkVerseResult:
    splits: list[VerseSplit] = []
    for block in request.blocks:
        stats: Counter[str] = Counter()
        out = ds_verse_blocks(
            [block.to_diff_block()],
            stats,
            "structure",
            request.max_chars,
            request.kind,
        )
        if len(out) <= 1:
            continue
        chunks = tuple(
            VerseChunk(
                text=part.md,
                line_count=part.md.count("\n") + 1,
                bbox=(
                    (
                        float(part.box[0]),
                        float(part.box[1]),
                        float(part.box[2]),
                        float(part.box[3]),
                    )
                    if part.box is not None
                    else None
                ),
            )
            for part in out
        )
        splits.append(
            VerseSplit(
                id=block.id,
                input_fingerprint=block.fingerprint(),
                chunks=chunks,
            )
        )
    return ChunkVerseResult(
        contract=CONTRACT,
        operation="chunk_verse",
        dry_run=request.dry_run,
        binding=_binding(request),
        changed=bool(splits),
        splits=tuple(splits),
    )


def _run_join_tail(request: JoinTailRequest) -> JoinTailResult:
    page_plans: list[JoinTailPagePlan] = []
    for page in request.pages:
        diff_blocks = [block.to_diff_block() for block in page.blocks]
        raw_position = (
            ds_page_number_position(diff_blocks) if request.position_mode == "auto" else None
        )
        position: TailPosition | None = None
        if raw_position in ("top", "bot"):
            position = cast(TailPosition, raw_position)
        texts = [block.text for block in page.blocks]
        if len(texts) < 2:
            page_plans.append(
                JoinTailPagePlan(
                    page_number=page.page_number,
                    position=position,
                    changed=False,
                    survivor_id=None,
                    removed_ids=(),
                    joined_text=None,
                    before_count=len(texts),
                    after_count=len(texts),
                )
            )
            continue

        if position is not None:
            merged = ds_tailjoin3(texts, position, request.max_len, request.k, request.bot)
        else:
            merged = ds_join_tail(texts, request.mode, request.max_len, request.k)

        if len(merged) >= len(texts):
            page_plans.append(
                JoinTailPagePlan(
                    page_number=page.page_number,
                    position=position,
                    changed=False,
                    survivor_id=None,
                    removed_ids=(),
                    joined_text=None,
                    before_count=len(texts),
                    after_count=len(texts),
                )
            )
            continue

        survivor = page.blocks[len(merged) - 1]
        removed = page.blocks[len(merged) :]
        removed_ids = tuple(block.id for block in removed)
        target_set = set(page.target_ids)
        unexpected = sorted(set(removed_ids) - target_set)
        survivor_outside = survivor.id not in target_set
        if unexpected or survivor_outside:
            mismatch_details: dict[str, object] = {
                "page_number": page.page_number,
                "survivor_id": survivor.id,
                "removed_ids": list(removed_ids),
                "unexpected_removed_ids": unexpected,
            }
            if survivor_outside:
                mismatch_details["unexpected_survivor_id"] = survivor.id
            raise InvalidInputError(
                f"join_tail survivor and removed ids on page {page.page_number} "
                "must all belong to target_ids",
                reason="tailjoin_target_mismatch",
                **mismatch_details,
            )

        page_plans.append(
            JoinTailPagePlan(
                page_number=page.page_number,
                position=position,
                changed=True,
                survivor_id=survivor.id,
                removed_ids=removed_ids,
                joined_text=merged[-1],
                before_count=len(texts),
                after_count=len(merged),
            )
        )

    return JoinTailResult(
        contract=CONTRACT,
        operation="join_tail",
        dry_run=request.dry_run,
        binding=_binding(request),
        changed=any(plan.changed for plan in page_plans),
        page_plans=tuple(page_plans),
    )


def _run_xycut_order(request: XycutOrderRequest) -> XycutOrderResult:
    page_orders: list[XycutOrderPageResult] = []
    for page in request.pages:
        input_ids = [item.id for item in page.items]
        if len(page.items) <= 1:
            page_orders.append(
                XycutOrderPageResult(
                    page_number=page.page_number,
                    changed=False,
                    ordered_ids=tuple(input_ids),
                )
            )
            continue

        order = ds_xycut_order([item.bbox for item in page.items])
        if len(order) != len(input_ids) or sorted(order) != list(range(len(input_ids))):
            raise ProviderOutputInvalidError(
                f"xycut_order did not return a valid permutation for page {page.page_number}"
            )
        ordered_ids = tuple(input_ids[index] for index in order)
        page_orders.append(
            XycutOrderPageResult(
                page_number=page.page_number,
                changed=list(ordered_ids) != input_ids,
                ordered_ids=ordered_ids,
            )
        )

    return XycutOrderResult(
        contract=CONTRACT,
        operation="xycut_order",
        dry_run=request.dry_run,
        binding=_binding(request),
        changed=any(page.changed for page in page_orders),
        page_orders=tuple(page_orders),
    )


def repair_structure(request: StructureRepairRequest) -> StructureRepairResult:
    """Execute one discriminated structural repair/detection operation purely."""
    if isinstance(request, RepairHeadingsRequest):
        return _run_repair_headings(request)
    if isinstance(request, ExtractLineNumbersRequest):
        return _run_extract_line_numbers(request)
    if isinstance(request, ChunkVerseRequest):
        return _run_chunk_verse(request)
    if isinstance(request, JoinTailRequest):
        return _run_join_tail(request)
    if isinstance(request, XycutOrderRequest):
        return _run_xycut_order(request)
    if isinstance(request, DetectHeadingGapsRequest):
        return _run_detect_heading_gaps(request)
    raise InvalidInputError(f"unsupported structure-repair operation: {request!r}")


__all__ = [
    "COMPOSITION",
    "CONTRACT",
    "DOCSTRUCT_VERSION",
    "MAX_BLOCKS",
    "MAX_EXECUTION_SECONDS",
    "MAX_REQUEST_BYTES",
    "PROVIDER_VERSION",
    "BBox4",
    "Binding",
    "BlockItem",
    "ChunkVerseRequest",
    "ChunkVerseResult",
    "DetectHeadingGapsRequest",
    "DetectHeadingGapsResult",
    "ExtractLineNumbersRequest",
    "ExtractLineNumbersResult",
    "HeadingGapItem",
    "HeadingItem",
    "HeadingUpdate",
    "JoinTailPagePlan",
    "JoinTailRequest",
    "JoinTailResult",
    "LineNumbersBlockResult",
    "PageBlocks",
    "PageItems",
    "RepairHeadingsRequest",
    "RepairHeadingsResult",
    "StructureBoundingBox",
    "StructureDTO",
    "StructureRepairRequest",
    "StructureRepairRequestAdapter",
    "StructureRepairResult",
    "StructureRepairResultAdapter",
    "VerseChunk",
    "VerseSplit",
    "XycutItem",
    "XycutOrderPageResult",
    "XycutOrderRequest",
    "XycutOrderResult",
    "repair_structure",
]
