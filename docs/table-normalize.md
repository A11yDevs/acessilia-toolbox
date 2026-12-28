# `document.table.normalize`

Deterministic table evidence composed from docstruct, in process (provider
`docstruct-tables` 1.0.1). It never replaces a table or decides a review
(A11yDevs/acessilia#1135, phase 1).

Two versions are published. `@1` is unchanged; `@2` adds the `assess_garble`
batch ceiling described in [Version 2](#version-2). A request and its result
name their version in `contract`, and a client that names no version receives
the latest one, `@2`.

| Version | Request | Result |
|---|---|---|
| `@1` | [`table-normalize-request@1`](../schemas/table-normalize-request@1.json) | [`table-normalize-result@1`](../schemas/table-normalize-result@1.json) |
| `@2` | [`table-normalize-request@2`](../schemas/table-normalize-request@2.json) | [`table-normalize-result@2`](../schemas/table-normalize-result@2.json) |

Media type: `application/json`. No execution parameters.

Each request is one closed object discriminated by `operation`. Every property
is required except those of the `TableAst` tree and the two sources of
`normalize_structured`; an absent property is omitted, never `null`.

## `assess_garble`

A batch of 1 to 500 tables (`id`, `text`, `table_ast`), answered in request
order:

- `has_structured_content`: real cells, not blank and not only
  `placeholder_text`.
- `column_count` and `garble_reason` (`collapsed_rows`, `duplicated_cells`):
  only for structured content; otherwise `0` and `null`.
- `can_backfill_from_text`: `text` parses to a table, whatever the current AST.

## `backfill_from_text`

Parses `text` as a pipe, tab, semicolon or comma table. `input_fingerprint` is
the SHA-256 of the UTF-8 bytes of `text` as sent. Without a table:
`backfilled=false`, `table_ast=null`, zero counts. `has_header` means the first
row has two or more cells.

## `normalize_structured`

Exactly one source:

- `structured_rows`: builds the AST with leading header rows, `notes` as
  full-width footer rows and `warnings` in metadata. Empty cells do not
  invalidate it. `row_count` counts input rows.
  When **every** cell is marked as a header (`header` or a `scope`) and there are two
  rows or more, the marks do not tell headers from data, and they are corrected
  (A11yDevs/acessilia#1330). The first row heads the columns, with `scope`
  `colgroup` for a cell with `colspan` and `col` for the others. So do the rows its
  cells reach by `rowspan`, and the row under a `colspan` when none of its cells is a
  number. Every other cell becomes data, the first column included, and at least one
  row stays in the body. A reading with one data cell, or one row, is not changed.
- `table_ast`: normalizes the received AST. `caption` must be `null` and
  `notes` and `warnings` empty. `row_count` counts rows of the result.

| `error_reason` | `valid` | Meaning |
|---|---|---|
| `null` | `true` | |
| `not_linearizable` | `true` | The AST is returned but cannot be linearized to text. |
| `empty_table` | `false` | No `body`. |
| `no_text` | `false` | No cell has text. |
| `table_limits_exceeded` | `false` | The grid is over the limits; nothing is projected. |

When `valid` is `false`, `table_ast` is `null` and the counts are `0`.
`linearizable` is `null` when `verify_linearizable` is `false`. It judges the AST
as received (or built), independently of `valid`: a header-only AST is
`linearizable=true` with `empty_table`.

## `compare_reread`

Metrics of `candidate_rows` against `misread_ast`:
`candidate_garble_reason`, `misread_columns` and `candidate_columns` (cells per
row, not logical width), `candidate_has_text`, and two ratios over the sets of
casefolded words of two or more characters:

- `shared_word_ratio` = common / candidate words, `0.0` without candidate words.
- `kept_word_ratio` = common / misread words, `1.0` without misread words.

Both are truncated (not rounded) to six decimals, so 2/3 is `0.666666` and a
`< threshold` decision is preserved for thresholds of up to six places. The
caller owns the precedence and the thresholds.

## Version 2

`document.table.normalize@2` keeps the four operations, their request and
result shape and every version-1 limit, with two corrections from the
maintainer disposition of 2026-12-11
([A11yDevs/acessilia#1135 comment 7629816965](https://github.com/A11yDevs/acessilia/issues/1135#issuecomment-7629816965)).

### The logical grid is the complete span extent

Columns implied by `colspan` and rows implied by `rowspan` count, including
the virtual rows a trailing `rowspan` still occupies after the last supplied
row of a section, and empty rows covered by a span. Version 1 stops counting at
the last supplied row, so a sparse table it accepted can be over the limit
here. Spans are projected per section, as docstruct does, so a span does not
cross a section boundary. This extent is never counted as materialized cells
or against the 30 s CPU budget: a single cell with `colspan: 1000` and
`rowspan: 100` is a 100,000-cell grid and one materialized cell.

### `assess_garble` also has a batch ceiling

**100,000 materialized AST cells per batch.** A batch over it is one
`400 invalid_input` with
`details.reason = "batch_materialized_cells_exceeded"`,
`details.max_materialized_cells` and `details.materialized_cells`. No table is
assessed and no result is partial.

A materialized cell is an explicit cell object the request carries, in
`header`, `body` or `footer` of a `table_ast`: one record per cell, whatever its
`rowspan` or `colspan`. Grid positions implied only by spans are not
materialized cells, and a table with no `table_ast` (text only) contributes
none. The ceiling is aggregate: 101 tables of 1,000 cells are 101,000 records
even though every table stays far below the 100,000-cell logical grid. That is
the cost the grid and the request size cannot express.

The batch ceiling is checked before the per-table grid limits and before
docstruct reads any table. It is not applied to `backfill_from_text`,
`normalize_structured` or `compare_reread`: those operations are not covered
until each is measured, and they keep their current behavior. The per-table
grid correction above does apply to all four.

**The 100,000 value is provisional.** The host factor is not calibrated and the
representative D12 measurement is still outstanding, so the value may be
revised in a later version. It is not a byte limit: the 8 MiB request limit
stays a transport limit, never a cost proxy.

Version 1 is untouched. Because `@2` is the latest version of the capability, a
client that names no version now receives `@2` and must send
`contract: table-normalize@2`; a client pinned to version 1 keeps its behavior.

## Binding

As in [`document.visual.context@1`](visual-context.md#binding), with
`composition` `table-normalize/1.0.0`.

## Limits and errors

| Limit | Value |
|---|---|
| Request | 8 MiB |
| Tables per `assess_garble` | 500 |
| Cells per table, on the logical grid | 100,000 |
| Materialized AST cells per `assess_garble` batch (`@2`) | 100,000 (provisional) |
| Summed `colspan` of a row | 1,000 |
| `rowspan` / `colspan` | 10,000 / 1,000 |
| Execution budget | 30 s |

The cell limit always counts the **logical grid: rows times columns** of the
normalized table, columns being its widest row with `colspan` and carried
`rowspan` applied. It is not the number of cells sent: one row of 1,000 cells
above 100 rows of one cell is 1,100 cells but a grid of 101,000. A row that
occupies no column is not counted. An AST row with no cells under a `rowspan` is
dropped by normalization yet occupies columns as received, so both placements
are checked and the larger one decides. The maintainer ratified this reading of
the 100,000 cell limit, and its application to every operation below, on
2026-12-10. In `@2` the extent is the complete one described in
[Version 2](#the-logical-grid-is-the-complete-span-extent): the virtual rows a
trailing `rowspan` implies are counted too.

| Operation | What is counted | When | Over the limit |
|---|---|---|---|
| `assess_garble` | each `table_ast`, and the table each `text` would parse to | before any table of the batch is read | the whole request is `invalid_input` |
| `backfill_from_text` | the table `text` would parse to | before parsing | `invalid_input` |
| `normalize_structured` | the received AST, or the one built from `structured_rows` (footer rows from `notes` included) | before any projection | result with `error_reason=table_limits_exceeded` |
| `compare_reread` | `candidate_rows` and `misread_ast` | before any projection | `invalid_input` |

`@2` adds the aggregate `assess_garble` batch ceiling above on top of these
per-table checks; the other operations are not covered by it.

The row `colspan` limit applies to every AST above. The rejections carry
`details.reason` = `limit_exceeded`. A text is counted line by line with the
delimiter precedence of the parser, without building the table. Drop a table
over the limits before batching it into `assess_garble`.

The budget is checked between the tables of a batch and after execution.
docstruct's functions cannot be interrupted, so it is not a latency guarantee.

The other errors are those of
[`document.visual.context@1`](visual-context.md#limits-and-errors). No result is
ever partial.
