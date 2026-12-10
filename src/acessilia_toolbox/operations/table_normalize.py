"""Version-1 DTOs and the four operations of ``document.table.normalize@1``.

C-10 phase 1 (A11yDevs/acessilia#1135) composes the pure docstruct table
functions and returns evidence; which table to keep, replace or review stays
with the caller:

- ``assess_garble``: structured content, column count, garble reason and
  whether the element text parses to a table.
- ``backfill_from_text``: the table the element text parses to, if any.
- ``normalize_structured``: a canonical table AST from structured cell rows, or
  a received AST normalized, with the optional linearizability check.
- ``compare_reread``: the metrics of a candidate rereading of a misread table.

A table is limited to 1,000 summed column spans per row and 100,000 logical
grid cells, checked before any projection: ``normalize_structured`` reports
``table_limits_exceeded``, the other operations reject the request.

See ``docs/table-normalize.md``.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from typing import Annotated, Any, Literal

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
CONTRACT: Literal["table-normalize@1"] = "table-normalize@1"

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

_TABLE_WORD = re.compile(r"\w{2,}")
_SECTIONS = ("header", "body", "footer")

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


def exceeds_grid_limits(table_ast: Mapping[str, Any]) -> bool:
    """Whether a table's logical grid is over the limits, without projecting it.

    Places spans as docstruct does, section by section, but stops at the first
    row over a limit, so a hostile span combination never builds a huge grid.
    """
    total = 0
    for name in _SECTIONS:
        carried: dict[int, int] = {}
        for row in table_ast.get(name) or []:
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
            total += max(occupied, default=-1) + 1
            if total > MAX_GRID_CELLS:
                return True
            carried = following
    return False


def _too_large() -> InvalidInputError:
    return InvalidInputError(
        "table exceeds the cell limits",
        max_cells=MAX_GRID_CELLS,
        max_row_colspan=MAX_ROW_COLSPAN,
    )


def _check_cell_count(rows: Iterable[Sequence[object]]) -> None:
    if sum(len(row) for row in rows) > MAX_GRID_CELLS:
        raise _too_large()


# -- Execution ----------------------------------------------------------------


def _rows_from_text(text: str | None) -> list[list[str]]:
    return rows_from_visual_table_text((text or "").strip())


def _assess_garble(
    request: AssessGarbleRequest,
    raw: Mapping[str, Any],
    binding: Binding,
    check_deadline: Callable[[], None],
) -> AssessGarbleResult:
    assessments: list[GarbleAssessment] = []
    for target, source in zip(request.tables, raw["tables"], strict=True):
        check_deadline()
        ast = source["table_ast"]
        if ast is not None and exceeds_grid_limits(ast):
            raise _too_large()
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
    rows = _rows_from_text(request.text)
    _check_cell_count(rows)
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


def _normalize_structured(
    request: NormalizeStructuredRequest,
    raw: Mapping[str, Any],
    binding: Binding,
    check_deadline: Callable[[], None],
) -> NormalizeResult:
    structured = request.structured_rows is not None
    ast: dict[str, Any]
    if request.structured_rows is not None:
        ast = table_ast_from_structured_rows(
            [row.cells for row in request.structured_rows],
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
    if exceeds_grid_limits(ast):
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
    request: CompareRereadRequest, raw: Mapping[str, Any], binding: Binding
) -> CompareResult:
    candidate: list[list[str]] = raw["candidate_rows"]
    _check_cell_count(candidate)
    _check_cell_count(
        row["cells"] for name in _SECTIONS for row in raw["misread_ast"].get(name, [])
    )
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
    binding = Binding.model_validate(binding_values(raw, COMPOSITION))
    if isinstance(request, AssessGarbleRequest):
        return _assess_garble(request, raw, binding, check_deadline)
    if isinstance(request, BackfillFromTextRequest):
        return _backfill_from_text(request, binding)
    if isinstance(request, NormalizeStructuredRequest):
        return _normalize_structured(request, raw, binding, check_deadline)
    if isinstance(request, CompareRereadRequest):
        return _compare_reread(request, raw, binding)
    raise InvalidInputError("unsupported table-normalize operation")


__all__ = [
    "COMPOSITION",
    "CONTRACT",
    "MAX_GRID_CELLS",
    "MAX_ROW_COLSPAN",
    "MAX_TABLES",
    "AssessGarbleRequest",
    "AssessGarbleResult",
    "BackfillFromTextRequest",
    "BackfillResult",
    "CompareRereadRequest",
    "CompareResult",
    "NormalizeResult",
    "NormalizeStructuredRequest",
    "TableNormalizeRequestAdapter",
    "TableNormalizeResultAdapter",
    "exceeds_grid_limits",
    "run_table_normalize",
]
