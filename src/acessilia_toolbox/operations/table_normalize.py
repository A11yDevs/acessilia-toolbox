"""DTOs and the four operations of ``document.table.normalize``, versions 1 and 2.

C-10 phase 1 (A11yDevs/acessilia#1135) composes the pure docstruct table
functions and returns evidence; which table to keep, replace or review stays
with the caller:

- ``assess_garble``: structured content, column count, garble reason and
  whether the element text parses to a table.
- ``backfill_from_text``: the table the element text parses to, if any.
- ``normalize_structured``: a canonical table AST from structured cell rows, or
  a received AST normalized, with the optional linearizability check. Rows with
  every cell marked as a header keep only the leading ones as headers.
- ``compare_reread``: the metrics of a candidate rereading of a misread table.

A table is limited to 1,000 summed column spans per row and 100,000 logical
grid cells (rows times columns of the normalized grid), checked before any
projection or text parsing: ``normalize_structured`` reports
``table_limits_exceeded``, the other operations reject the request.

Version 2 is additive and leaves version 1 untouched: the same four operations
and result shape, with two corrections. First, the logical grid counts the
complete row-span extent, including the virtual rows a trailing ``rowspan``
still implies after the last supplied row of a section, so a sparse table that
version 1 accepted can be over the limit here; that extent is never counted as
materialized cells. Second, ``assess_garble`` is limited by the explicit AST
cell records the batch materializes (``MAX_BATCH_MATERIALIZED_CELLS``), a cost
bound the logical grid and the 8 MiB request limit cannot express: 500 small
tables are 500,000 records while each table stays far below 100,000 grid cells.
Span-implied grid positions are not materialized cells, and the batch ceiling
is scoped to ``assess_garble``; the other operations are not covered until
measured. The value is provisional.

See ``docs/table-normalize.md``.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from typing import Annotated, Any, Literal, cast

from docstruct.tables.ast import (
    linearize_table_for_text,
    normalize_table_ast,
    raw_rows_from_table_ast,
    table_ast_column_count,
    table_ast_from_rows,
)
from docstruct.tables.garble import table_garble_reason
from docstruct.tables.structured import (
    table_ast_from_structured_rows,
    table_ast_has_structured_content,
)
from docstruct.tables.text_rows import rows_from_visual_table_text
from pydantic import Field, TypeAdapter, model_validator
from pydantic.config import ConfigDict
from pydantic.json_schema import SkipJsonSchema

from acessilia_toolbox.core.errors import InvalidInputError
from acessilia_toolbox.core.fingerprint import fingerprint_bytes
from acessilia_toolbox.operations.docstruct_envelope import (
    Digest,
    EnvelopeDTO,
    Id,
    OmittableDTO,
    array,
    binding_values,
    omitted,
)

COMPOSITION = "table-normalize/1.0.0"
#: 1.0.1: a reading marked as header in every cell gets data cells (A11yDevs/acessilia#1330).
PROVIDER_VERSION = "1.0.1"
CONTRACT: Literal["table-normalize@1"] = "table-normalize@1"
CONTRACT_V2: Literal["table-normalize@2"] = "table-normalize@2"

MAX_TABLES = 500
MAX_ROWS = 10_000
MAX_ROW_CELLS = 1_000
MAX_NOTES = 1_000
MAX_NOTE_LENGTH = 10_000
MAX_CELL_TEXT = 100_000
MAX_TABLE_TEXT = 1_000_000
MAX_ROWSPAN = 10_000
MAX_COLSPAN = 1_000
MAX_ROW_COLSPAN = 1_000
MAX_GRID_CELLS = 100_000
#: Explicit AST cell records one ``assess_garble`` batch of version 2 may carry.
#: Provisional: the host factor is not calibrated and the representative D12
#: measurement is outstanding (A11yDevs/acessilia#1135).
MAX_BATCH_MATERIALIZED_CELLS = 100_000

_TABLE_WORD = re.compile(r"\w{2,}")
_SECTIONS = ("header", "body", "footer")
_SEPARATOR_PART = re.compile(r":?-{2,}:?")

Scope = Literal["none", "row", "col", "rowgroup", "colgroup"]
GarbleReason = Literal["collapsed_rows", "duplicated_cells"]
ErrorReason = Literal["empty_table", "no_text", "not_linearizable", "table_limits_exceeded"]

Rowspan = Annotated[int, Field(ge=1, le=MAX_ROWSPAN)]
Colspan = Annotated[int, Field(ge=1, le=MAX_COLSPAN)]
Count = Annotated[int, Field(ge=0)]
Ratio = Annotated[float, Field(ge=0, le=1)]
CellText = Annotated[str, Field(max_length=MAX_CELL_TEXT)]
Caption = Annotated[str, Field(max_length=MAX_NOTE_LENGTH)]
Notes = Annotated[
    tuple[Annotated[str, Field(max_length=MAX_NOTE_LENGTH)], ...],
    Field(max_length=MAX_NOTES),
    array(MAX_NOTES),
]


# -- Request table trees ------------------------------------------------------


class CellMetadata(EnvelopeDTO):
    column_index: Annotated[int, Field(ge=0, le=999)]


class AstCell(OmittableDTO):
    text: CellText
    header: bool | SkipJsonSchema[None] = omitted()
    scope: Scope | SkipJsonSchema[None] = omitted()
    rowspan: Rowspan | SkipJsonSchema[None] = omitted()
    colspan: Colspan | SkipJsonSchema[None] = omitted()
    metadata: CellMetadata | SkipJsonSchema[None] = omitted()


class AstRow(EnvelopeDTO):
    cells: Annotated[
        tuple[AstCell, ...], Field(max_length=MAX_ROW_CELLS), array(MAX_ROW_CELLS)
    ]


AstSection = Annotated[tuple[AstRow, ...], Field(max_length=MAX_ROWS), array(MAX_ROWS)]


class AstMetadata(EnvelopeDTO):
    warnings: Notes


class TableAst(OmittableDTO):
    caption: Caption | SkipJsonSchema[None] = omitted()
    header: AstSection | SkipJsonSchema[None] = omitted()
    body: AstSection | SkipJsonSchema[None] = omitted()
    footer: AstSection | SkipJsonSchema[None] = omitted()
    metadata: AstMetadata | SkipJsonSchema[None] = omitted()


class StructuredCell(EnvelopeDTO):
    text: CellText
    header: bool
    scope: Scope
    rowspan: Rowspan
    colspan: Colspan


class StructuredRow(EnvelopeDTO):
    cells: Annotated[
        tuple[StructuredCell, ...],
        Field(min_length=1, max_length=MAX_ROW_CELLS),
        array(MAX_ROW_CELLS),
    ]


# -- Requests -----------------------------------------------------------------


class GarbleTarget(EnvelopeDTO):
    id: Id
    text: Annotated[str, Field(max_length=MAX_TABLE_TEXT)] | None
    table_ast: TableAst | None


class AssessGarbleRequest(EnvelopeDTO):
    contract: Literal["table-normalize@1"]
    operation: Literal["assess_garble"]
    placeholder_text: Annotated[str, Field(min_length=1, max_length=256)]
    tables: Annotated[
        tuple[GarbleTarget, ...],
        Field(min_length=1, max_length=MAX_TABLES),
        array(MAX_TABLES),
    ]

    @model_validator(mode="after")
    def unique_ids(self) -> AssessGarbleRequest:
        if len({table.id for table in self.tables}) != len(self.tables):
            raise ValueError("table ids must be unique")
        return self


class BackfillFromTextRequest(EnvelopeDTO):
    contract: Literal["table-normalize@1"]
    operation: Literal["backfill_from_text"]
    id: Id
    text: Annotated[str, Field(max_length=MAX_TABLE_TEXT)]


def _require_one_source(schema: dict[str, Any]) -> None:
    schema["oneOf"] = [{"required": ["structured_rows"]}, {"required": ["table_ast"]}]


class NormalizeStructuredRequest(OmittableDTO):
    model_config = ConfigDict(json_schema_extra=_require_one_source)

    contract: Literal["table-normalize@1"]
    operation: Literal["normalize_structured"]
    id: Id
    structured_rows: Annotated[
            tuple[StructuredRow, ...],
            Field(min_length=1, max_length=MAX_ROWS),
            array(MAX_ROWS),
        ] | SkipJsonSchema[None] = omitted()
    table_ast: TableAst | SkipJsonSchema[None] = omitted()
    caption: Caption | None
    notes: Notes
    warnings: Notes
    verify_linearizable: bool

    @model_validator(mode="after")
    def one_source(self) -> NormalizeStructuredRequest:
        if (self.structured_rows is None) == (self.table_ast is None):
            raise ValueError("exactly one of structured_rows and table_ast is required")
        if self.table_ast is not None and (
            self.caption is not None or self.notes or self.warnings
        ):
            raise ValueError("a table_ast source carries its own caption, notes and warnings")
        return self


CandidateRow = Annotated[
    tuple[CellText, ...], Field(max_length=MAX_ROW_CELLS), array(MAX_ROW_CELLS)
]


class CompareRereadRequest(EnvelopeDTO):
    contract: Literal["table-normalize@1"]
    operation: Literal["compare_reread"]
    id: Id
    misread_ast: TableAst
    candidate_rows: Annotated[
        tuple[CandidateRow, ...], Field(max_length=MAX_ROWS), array(MAX_ROWS)
    ]


_Request = (
    AssessGarbleRequest
    | BackfillFromTextRequest
    | NormalizeStructuredRequest
    | CompareRereadRequest
)
TableNormalizeRequestAdapter: TypeAdapter[_Request] = TypeAdapter(
    Annotated[_Request, Field(discriminator="operation")]
)


# -- Results ------------------------------------------------------------------


class Versions(EnvelopeDTO):
    composition: Literal["table-normalize/1.0.0"]
    provider: Annotated[str, Field(min_length=1)]
    docstruct: Annotated[str, Field(min_length=1)]


class Binding(EnvelopeDTO):
    request_fingerprint: Digest
    input_digest: Digest
    versions: Versions


class OutputCell(OmittableDTO):
    text: str
    header: bool | SkipJsonSchema[None] = omitted()
    scope: Scope | SkipJsonSchema[None] = omitted()
    rowspan: Rowspan | SkipJsonSchema[None] = omitted()
    colspan: Colspan | SkipJsonSchema[None] = omitted()
    metadata: CellMetadata | SkipJsonSchema[None] = omitted()


class OutputRow(EnvelopeDTO):
    cells: Annotated[tuple[OutputCell, ...], array()]


OutputSection = Annotated[tuple[OutputRow, ...], array()]


class OutputMetadata(EnvelopeDTO):
    warnings: Annotated[tuple[str, ...], array()]


class OutputTableAst(OmittableDTO):
    caption: str | SkipJsonSchema[None] = omitted()
    header: OutputSection | SkipJsonSchema[None] = omitted()
    body: Annotated[tuple[OutputRow, ...], Field(min_length=1), array()]
    footer: OutputSection | SkipJsonSchema[None] = omitted()
    metadata: OutputMetadata | SkipJsonSchema[None] = omitted()


class _BaseResult(EnvelopeDTO):
    contract: Literal["table-normalize@1"]
    binding: Binding


class GarbleAssessment(EnvelopeDTO):
    id: Id
    has_structured_content: bool
    column_count: Count
    garble_reason: GarbleReason | None
    can_backfill_from_text: bool


class AssessGarbleResult(_BaseResult):
    operation: Literal["assess_garble"]
    tables: Annotated[tuple[GarbleAssessment, ...], Field(max_length=MAX_TABLES), array()]


class BackfillResult(_BaseResult):
    operation: Literal["backfill_from_text"]
    id: Id
    input_fingerprint: Digest
    backfilled: bool
    table_ast: OutputTableAst | None
    row_count: Count
    column_count: Count
    has_header: bool


class NormalizeResult(_BaseResult):
    operation: Literal["normalize_structured"]
    id: Id
    valid: bool
    linearizable: bool | None
    table_ast: OutputTableAst | None
    row_count: Count
    column_count: Count
    error_reason: ErrorReason | None


class CompareResult(_BaseResult):
    operation: Literal["compare_reread"]
    id: Id
    candidate_garble_reason: GarbleReason | None
    misread_columns: Count
    candidate_columns: Count
    shared_word_ratio: Ratio
    kept_word_ratio: Ratio
    candidate_has_text: bool


_Result = AssessGarbleResult | BackfillResult | NormalizeResult | CompareResult
TableNormalizeResultAdapter: TypeAdapter[_Result] = TypeAdapter(
    Annotated[_Result, Field(discriminator="operation")]
)


# -- Limits -------------------------------------------------------------------


def _placement_over_limits(
    sections: Iterable[Sequence[Mapping[str, Any]]], *, virtual_rows: bool = False
) -> bool:
    """Place spans as docstruct does and stop at the first row over a limit.

    A hostile span combination therefore never builds a huge grid. With
    ``virtual_rows`` the rows a trailing ``rowspan`` still implies after the last
    supplied row of a section are part of the extent too, as version 2 defines
    the logical grid; docstruct projects each section on its own, so a span
    never crosses a section boundary.
    """
    rows = columns = 0
    for section in sections:
        carried: dict[int, int] = {}
        for row in section:
            cells = row.get("cells") or []
            if sum(cell.get("colspan", 1) for cell in cells) > MAX_ROW_COLSPAN:
                return True
            occupied = set(carried)
            following = {column: left - 1 for column, left in carried.items() if left > 1}
            cursor = 0
            for cell in cells:
                colspan = cell.get("colspan", 1)
                rowspan = cell.get("rowspan", 1)
                while (
                    taken := next(
                        (
                            column
                            for column in range(cursor + colspan - 1, cursor - 1, -1)
                            if column in occupied
                        ),
                        None,
                    )
                ) is not None:
                    cursor = taken + 1
                for column in range(cursor, cursor + colspan):
                    occupied.add(column)
                    if rowspan > 1:
                        following[column] = rowspan - 1
                cursor += colspan
            if occupied:
                rows += 1
                columns = max(columns, max(occupied) + 1)
                if rows * columns > MAX_GRID_CELLS:
                    return True
            carried = following
        if virtual_rows and carried:
            rows += max(carried.values())
            columns = max(columns, max(carried) + 1)
            if rows * columns > MAX_GRID_CELLS:
                return True
    return False


def exceeds_grid_limits(
    table_ast: Mapping[str, Any], *, virtual_rows: bool = False
) -> bool:
    """Whether a table is over the limits, without projecting it.

    The logical grid is rows times columns. It is counted on the normalized
    placement (rows without cells dropped, as docstruct normalizes them) and on
    the AST as received, where such a row under a row span still takes columns.
    ``virtual_rows`` is the version-2 extent: rows implied by a trailing
    ``rowspan`` are counted, and are never materialized cells.
    """
    received = [table_ast.get(name) or [] for name in _SECTIONS]
    normalized = [[row for row in section if row.get("cells")] for section in received]
    return _placement_over_limits(normalized, virtual_rows=virtual_rows) or (
        normalized != received
        and _placement_over_limits(received, virtual_rows=virtual_rows)
    )


def _delimited_grid_cells(lines: Sequence[str], delimiter: str) -> int:
    """Grid cells docstruct's parser would build from ``lines`` with ``delimiter``."""
    rows = columns = 0
    for line in lines:
        if delimiter not in line or (delimiter != "|" and "|" in line):
            continue
        if delimiter == "|":
            line = line.strip("|")
            parts = line.replace(" ", "")
            if parts and all(_SEPARATOR_PART.fullmatch(part) for part in parts.split("|")):
                continue
        width = sum(1 for part in line.split(delimiter) if part.strip())
        if width >= 2:
            rows += 1
            columns = max(columns, width)
    return rows * columns


def text_grid_cells(text: str | None) -> int:
    """Grid cells of the table ``text`` parses to, counted without parsing it.

    Follows the delimiter precedence of docstruct's ``rows_from_visual_table_text``
    and keeps no cell, so an oversized text is refused before the table is built.
    """
    lines = [line.strip() for line in (text or "").strip().splitlines()]
    for delimiter in ("|", "\t"):
        if (cells := _delimited_grid_cells(lines, delimiter)) >= 4:
            return cells
    cells = max(_delimited_grid_cells(lines, delimiter) for delimiter in (";", ","))
    return cells if cells >= 4 else 0


def _too_large() -> InvalidInputError:
    return InvalidInputError(
        "table exceeds the cell limits",
        reason="limit_exceeded",
        max_cells=MAX_GRID_CELLS,
        max_row_colspan=MAX_ROW_COLSPAN,
    )


def _check_rows_grid(rows: Sequence[Sequence[object]]) -> None:
    widths = [len(row) for row in rows if row]
    if len(widths) * max(widths, default=0) > MAX_GRID_CELLS:
        raise _too_large()


# -- Execution ----------------------------------------------------------------


def _rows_from_text(text: str | None) -> list[list[str]]:
    return rows_from_visual_table_text((text or "").strip())


def _assess_garble(
    request: AssessGarbleRequest,
    raw: Mapping[str, Any],
    binding: Binding,
    check_deadline: Callable[[], None],
    *,
    virtual_rows: bool = False,
) -> AssessGarbleResult:
    # Every table is bounded before docstruct sees any of them.
    for target, source in zip(request.tables, raw["tables"], strict=True):
        check_deadline()
        ast = source["table_ast"]
        if (ast is not None and exceeds_grid_limits(ast, virtual_rows=virtual_rows)) or (
            text_grid_cells(target.text) > MAX_GRID_CELLS
        ):
            raise _too_large()
    assessments: list[GarbleAssessment] = []
    for target, source in zip(request.tables, raw["tables"], strict=True):
        check_deadline()
        ast = source["table_ast"]
        structured = table_ast_has_structured_content(
            ast, placeholder=request.placeholder_text
        )
        reason = table_garble_reason(raw_rows_from_table_ast(ast)) if structured else None
        rows = _rows_from_text(target.text)
        assessments.append(
            GarbleAssessment(
                id=target.id,
                has_structured_content=structured,
                column_count=table_ast_column_count(ast) if structured else 0,
                garble_reason=reason,
                can_backfill_from_text=bool(rows) and table_ast_from_rows(rows) is not None,
            )
        )
    return AssessGarbleResult(
        contract=CONTRACT,
        operation="assess_garble",
        binding=binding,
        tables=tuple(assessments),
    )


def _backfill_from_text(request: BackfillFromTextRequest, binding: Binding) -> BackfillResult:
    if text_grid_cells(request.text) > MAX_GRID_CELLS:
        raise _too_large()
    rows = _rows_from_text(request.text)
    ast = table_ast_from_rows(rows) if rows else None
    if ast is None:
        rows = []
    return BackfillResult(
        contract=CONTRACT,
        operation="backfill_from_text",
        binding=binding,
        id=request.id,
        input_fingerprint=fingerprint_bytes(request.text.encode("utf-8")),
        backfilled=ast is not None,
        table_ast=None if ast is None else OutputTableAst.model_validate(ast),
        row_count=len(rows),
        column_count=max((len(row) for row in rows), default=0),
        has_header=bool(rows) and len(rows[0]) >= 2,
    )


def _is_linearizable(ast: Mapping[str, Any]) -> bool:
    try:
        linearize_table_for_text({"table_ast": ast})
    except (TypeError, ValueError, AttributeError):
        return False
    return True


def _is_numeric(text: str) -> bool:
    """A value such as ``34.97``, ``-3`` or ``75 %``: digits and no letter."""
    return any(char.isdigit() for char in text) and not any(char.isalpha() for char in text)


def _header_row_count(rows: Sequence[StructuredRow]) -> int:
    """How many leading rows head the columns of a table marked as header throughout.

    The first row, the rows its cells reach by ``rowspan``, and the row under a
    ``colspan`` when it has no number, as subheaders do. One row is always left
    for the body.
    """
    count = 1
    index = 0
    while index < count:
        cells = rows[index].cells
        count = max(count, index + max(cell.rowspan for cell in cells))
        below = index + 1
        if (
            below == count
            and below < len(rows)
            and any(cell.colspan > 1 for cell in cells)
            and not any(_is_numeric(cell.text) for cell in rows[below].cells)
        ):
            count += 1
        if count >= len(rows):
            return len(rows) - 1
        index += 1
    return count


def _rows_with_data(rows: Sequence[StructuredRow]) -> list[tuple[StructuredCell, ...]]:
    """The cells of a reading, corrected when every one is marked as a header.

    Such a reading says nothing about which cells are data, and a screen reader
    would announce values as the headers of other values
    (A11yDevs/acessilia#1330). The leading rows of :func:`_header_row_count` head
    their columns and every other cell is data. A reading with one data cell,
    or with a single row, is taken as it came.
    """
    received = [row.cells for row in rows]
    if len(rows) < 2 or any(
        not cell.header and cell.scope == "none" for cells in received for cell in cells
    ):
        return received
    headers = _header_row_count(rows)
    return [
        tuple(
            cell.model_copy(
                update={
                    "header": index < headers,
                    "scope": (
                        "none"
                        if index >= headers
                        else "colgroup" if cell.colspan > 1 else "col"
                    ),
                }
            )
            for cell in cells
        )
        for index, cells in enumerate(received)
    ]


def _normalize_structured(
    request: NormalizeStructuredRequest,
    raw: Mapping[str, Any],
    binding: Binding,
    check_deadline: Callable[[], None],
    *,
    virtual_rows: bool = False,
) -> NormalizeResult:
    structured = request.structured_rows is not None
    ast: dict[str, Any]
    if request.structured_rows is not None:
        ast = table_ast_from_structured_rows(
            _rows_with_data(request.structured_rows),
            caption=request.caption,
            notes=request.notes,
            warnings=request.warnings,
        )
    else:
        ast = raw["table_ast"]

    def result(
        *,
        linearizable: bool | None,
        error_reason: ErrorReason | None,
        table: dict[str, Any] | None = None,
        row_count: int = 0,
    ) -> NormalizeResult:
        return NormalizeResult(
            contract=CONTRACT,
            operation="normalize_structured",
            binding=binding,
            id=request.id,
            valid=table is not None,
            linearizable=linearizable,
            table_ast=None if table is None else OutputTableAst.model_validate(table),
            row_count=row_count,
            column_count=0 if table is None else table_ast_column_count(table),
            error_reason=error_reason,
        )

    verify = request.verify_linearizable
    if exceeds_grid_limits(ast, virtual_rows=virtual_rows):
        return result(
            linearizable=False if verify else None, error_reason="table_limits_exceeded"
        )
    check_deadline()
    # Judged on the AST as received (or built), independently of ``valid``.
    linearizable = _is_linearizable(ast) if verify else None

    table: dict[str, Any] | None = ast
    if not structured:
        table = normalize_table_ast(ast)
        if table is None:
            return result(linearizable=linearizable, error_reason="empty_table")
        rows = raw_rows_from_table_ast(table)
        if not any(value.strip() for row in rows for value in row):
            return result(linearizable=linearizable, error_reason="no_text")
        row_count = len(rows)
    else:
        row_count = len(request.structured_rows or ())
    return result(
        linearizable=linearizable,
        error_reason="not_linearizable" if linearizable is False else None,
        table=table,
        row_count=row_count,
    )


def _words(rows: Iterable[Iterable[str]]) -> set[str]:
    return {word for row in rows for cell in row for word in _TABLE_WORD.findall(cell.casefold())}


def _ratio(numerator: int, denominator: int) -> float:
    """``numerator / denominator`` truncated to six decimals, in integer arithmetic."""
    return (numerator * 1_000_000 // denominator) / 1_000_000


def _compare_reread(
    request: CompareRereadRequest,
    raw: Mapping[str, Any],
    binding: Binding,
    *,
    virtual_rows: bool = False,
) -> CompareResult:
    candidate: list[list[str]] = raw["candidate_rows"]
    _check_rows_grid(candidate)
    if exceeds_grid_limits(raw["misread_ast"], virtual_rows=virtual_rows):
        raise _too_large()
    misread = raw_rows_from_table_ast(raw["misread_ast"])
    candidate_words = _words(candidate)
    misread_words = _words(misread)
    shared = len(candidate_words & misread_words)
    return CompareResult(
        contract=CONTRACT,
        operation="compare_reread",
        binding=binding,
        id=request.id,
        candidate_garble_reason=table_garble_reason(candidate),
        misread_columns=max((len(row) for row in misread), default=0),
        candidate_columns=max((len(row) for row in candidate), default=0),
        shared_word_ratio=_ratio(shared, len(candidate_words)) if candidate_words else 0.0,
        kept_word_ratio=_ratio(shared, len(misread_words)) if misread_words else 1.0,
        candidate_has_text=bool(candidate_words),
    )


def run_table_normalize(
    request: _Request, raw: Mapping[str, Any], check_deadline: Callable[[], None]
) -> _Result:
    """Execute one validated table operation; ``raw`` is the request as received."""
    binding = Binding.model_validate(binding_values(raw, COMPOSITION, provider=PROVIDER_VERSION))
    if isinstance(request, AssessGarbleRequest):
        return _assess_garble(request, raw, binding, check_deadline)
    if isinstance(request, BackfillFromTextRequest):
        return _backfill_from_text(request, binding)
    if isinstance(request, NormalizeStructuredRequest):
        return _normalize_structured(request, raw, binding, check_deadline)
    if isinstance(request, CompareRereadRequest):
        return _compare_reread(request, raw, binding)
    raise InvalidInputError("unsupported table-normalize operation")


# -- Version 2 ----------------------------------------------------------------
#
# ``document.table.normalize@2`` publishes the four operations of version 1
# with the same request and result shape, and adds one rule to
# ``assess_garble``: the batch ceiling over materialized AST cells. The
# versions are separate contracts, so version 1 keeps its own DTOs, adapters and
# execution untouched, and every version-2 class below only restates the
# ``contract`` member it publishes. The ``assignment`` ignores are the price of
# that restatement: pydantic narrows the field, mypy compares it with the
# version-1 literal it inherits.


class AssessGarbleRequestV2(AssessGarbleRequest):
    contract: Literal["table-normalize@2"]  # type: ignore[assignment]


class BackfillFromTextRequestV2(BackfillFromTextRequest):
    contract: Literal["table-normalize@2"]  # type: ignore[assignment]


class NormalizeStructuredRequestV2(NormalizeStructuredRequest):
    contract: Literal["table-normalize@2"]  # type: ignore[assignment]


class CompareRereadRequestV2(CompareRereadRequest):
    contract: Literal["table-normalize@2"]  # type: ignore[assignment]


_RequestV2 = (
    AssessGarbleRequestV2
    | BackfillFromTextRequestV2
    | NormalizeStructuredRequestV2
    | CompareRereadRequestV2
)
TableNormalizeV2RequestAdapter: TypeAdapter[_RequestV2] = TypeAdapter(
    Annotated[_RequestV2, Field(discriminator="operation")]
)


class AssessGarbleResultV2(AssessGarbleResult):
    contract: Literal["table-normalize@2"]  # type: ignore[assignment]


class BackfillResultV2(BackfillResult):
    contract: Literal["table-normalize@2"]  # type: ignore[assignment]


class NormalizeResultV2(NormalizeResult):
    contract: Literal["table-normalize@2"]  # type: ignore[assignment]


class CompareResultV2(CompareResult):
    contract: Literal["table-normalize@2"]  # type: ignore[assignment]


_ResultV2 = AssessGarbleResultV2 | BackfillResultV2 | NormalizeResultV2 | CompareResultV2
TableNormalizeV2ResultAdapter: TypeAdapter[_ResultV2] = TypeAdapter(
    Annotated[_ResultV2, Field(discriminator="operation")]
)


def batch_materialized_cells(tables: Iterable[Mapping[str, Any]]) -> int:
    """Explicit AST cell records of an ``assess_garble`` batch.

    One cell object counts once, whatever its ``rowspan`` or ``colspan``: the
    virtual grid positions a span occupies are not materialized records. A
    table with no AST contributes nothing; a text-only table is bounded by the
    request size and the per-table grid limit instead.
    """
    total = 0
    for table in tables:
        ast = table.get("table_ast")
        if ast is None:
            continue
        for name in _SECTIONS:
            for row in ast.get(name) or ():
                total += len(row.get("cells") or ())
    return total


def _batch_too_large(materialized: int) -> InvalidInputError:
    return InvalidInputError(
        f"assess_garble batch has {materialized} materialized cells; "
        f"the limit is {MAX_BATCH_MATERIALIZED_CELLS}",
        reason="batch_materialized_cells_exceeded",
        max_materialized_cells=MAX_BATCH_MATERIALIZED_CELLS,
        materialized_cells=materialized,
    )


def _as_v2(result: _Result) -> _ResultV2:
    """A version-1 result validated as the version-2 contract of its operation.

    Both versions publish the same result shape; only the ``contract`` member
    differs, so the unchanged operations are carried over by validation rather
    than by a second copy of each of them.
    """
    return TableNormalizeV2ResultAdapter.validate_python(
        {**result.model_dump(mode="json"), "contract": CONTRACT_V2}
    )


def _assess_garble_v2(
    request: AssessGarbleRequestV2,
    raw: Mapping[str, Any],
    binding: Binding,
    check_deadline: Callable[[], None],
) -> AssessGarbleResultV2:
    # The aggregate bound is decided before the per-table grid checks and
    # before docstruct reads any table.
    materialized = batch_materialized_cells(raw["tables"])
    if materialized > MAX_BATCH_MATERIALIZED_CELLS:
        raise _batch_too_large(materialized)
    result = _assess_garble(request, raw, binding, check_deadline, virtual_rows=True)
    return cast("AssessGarbleResultV2", _as_v2(result))


def run_table_normalize_v2(
    request: _RequestV2, raw: Mapping[str, Any], check_deadline: Callable[[], None]
) -> _ResultV2:
    """Execute one validated version-2 table operation; ``raw`` is the request as received.

    The grid checks use the version-2 logical extent (virtual rows included);
    the batch ceiling is version 2's own rule for ``assess_garble``. The binding
    is the version-1 one: ``composition`` names the provider composition that
    serves both versions, and the request itself (including its ``contract``)
    is what separates their cache identities.
    """
    binding = Binding.model_validate(binding_values(raw, COMPOSITION, provider=PROVIDER_VERSION))
    if isinstance(request, AssessGarbleRequestV2):
        return _assess_garble_v2(request, raw, binding, check_deadline)
    if isinstance(request, BackfillFromTextRequestV2):
        return _as_v2(_backfill_from_text(request, binding))
    if isinstance(request, NormalizeStructuredRequestV2):
        return _as_v2(
            _normalize_structured(request, raw, binding, check_deadline, virtual_rows=True)
        )
    return _as_v2(_compare_reread(request, raw, binding, virtual_rows=True))


__all__ = [
    "COMPOSITION",
    "CONTRACT",
    "CONTRACT_V2",
    "MAX_BATCH_MATERIALIZED_CELLS",
    "MAX_GRID_CELLS",
    "MAX_ROW_COLSPAN",
    "MAX_TABLES",
    "PROVIDER_VERSION",
    "AssessGarbleRequest",
    "AssessGarbleRequestV2",
    "AssessGarbleResult",
    "AssessGarbleResultV2",
    "BackfillFromTextRequest",
    "BackfillFromTextRequestV2",
    "BackfillResult",
    "BackfillResultV2",
    "CompareRereadRequest",
    "CompareRereadRequestV2",
    "CompareResult",
    "CompareResultV2",
    "NormalizeResult",
    "NormalizeResultV2",
    "NormalizeStructuredRequest",
    "NormalizeStructuredRequestV2",
    "TableNormalizeRequestAdapter",
    "TableNormalizeResultAdapter",
    "TableNormalizeV2RequestAdapter",
    "TableNormalizeV2ResultAdapter",
    "batch_materialized_cells",
    "exceeds_grid_limits",
    "run_table_normalize",
    "run_table_normalize_v2",
    "text_grid_cells",
]
