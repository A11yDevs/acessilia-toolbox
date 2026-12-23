# Dual-source fusion comparison (`document.fusion.compare@1`)

Provider `docstruct-fusion` (`1.1.1`, `transport: in_process`) executes four
deterministic dual-source fusion-comparison operations under a single contract
discriminated by `operation`:

- `skeleton_order` (`docstruct.fusion.skeleton.skeleton_reading_order`, paired
  with `docstruct.fusion.similarity.pair_block`): the page's primary elements
  follow the secondary provider's own reading order (the MinerU skeleton) when
  enough of them pair.
- `table_select` (`docstruct.tables.ast.analyze_table_complexity`, paired with
  `pair_block`): which provider's table each primary table should keep (the
  Dr.DocBench rule).
- `rescue_omitted` (`pair_block`,
  `docstruct.fusion.noise.is_legitimate_text`,
  `docstruct.fusion.similarity.is_duplicate`): secondary-only text blocks the
  page the manifest carries does not contain, with the anchor each one is
  spliced after.
- `judge_prefilter` (`docstruct.fusion.page_select.page_norm` and `ratio`):
  whether a page's two transcriptions diverge enough to warrant the VLM
  pairwise judge (calibration only).

Per decision `D-F2-3` of the accepted F2/F3 design for
[Acessilia #804](https://github.com/A11yDevs/acessilia/issues/804),
`agreement_route` is retired and is **not** part of this capability.

This is the Toolbox-only phase (phase 1) of
[Acessilia #1130](https://github.com/A11yDevs/acessilia/issues/1130), published
against the corrected phase-1 contract
`core-804-c05-phase1-contract-correction.md` sections 1 to 9 (decisions A1–A4
approved 2026-12-10), following accepted
[ADR-0032](https://github.com/A11yDevs/acessilia/blob/develop/docs/adr/0032-toolbox-runtime-library-placement.md).
Core retains obligation planning, the calibrated-pair guard, adoption, ID
generation, splice, reading-order renumbering and replanning; the Core
migration is a separate later phase and out of scope here.

## No-adoption invariant and roles

The capability **never modifies or replaces elements**. Every operation returns
evidence and a recommendation only; Core decides and applies:

- `skeleton_order`: Core applies the proposed order according to `status`.
- `table_select`: Core adopts a secondary table itself, and owns the
  `inline_math_stale` bookkeeping that follows.
- `rescue_omitted`: Core instantiates the rescued elements, generates unique
  ids, splices them at the returned anchors and replans the resulting needs.
- `judge_prefilter`: Core schedules the VLM pairwise judge when
  `should_judge=true`.

`primary_elements` is the page **as the manifest carries it**, the page the
result applies to; `secondary_elements` is the other transcription, used to
compare or to recover from. `context.primary_provider` and
`secondary_provider` are provenance only — the capability never decides a
direction from them (A4).

| Operation | `primary_elements` | `secondary_elements` |
|---|---|---|
| `skeleton_order` | the obligation's target elements on the page | the secondary extraction's page |
| `table_select` | the manifest page, with all its tables | the secondary extraction's page |
| `rescue_omitted` | the manifest page (page-routed) | the primary rows it replaced |
| `judge_prefilter` | the complete manifest page | the other transcription |

## Request and response

Send a UTF-8 JSON body to
`POST /v1/capabilities/document.fusion.compare:execute`, with
`provider=docstruct-fusion`, `version=1`, and the existing Bearer
authentication. There are no execution parameters.

- Input schema:
  [`artifact/fusion-compare-request@1`](../schemas/fusion-compare-request@1.json)
- Output schema:
  [`artifact/fusion-compare-result@1`](../schemas/fusion-compare-result@1.json)

Every request is the envelope
`{contract: "fusion-compare@1", operation, strategy, context, pages}`:

- `operation` selects exactly one of the four operations (a single value, never
  an array).
- `strategy` is an **opaque** name; currently only `"default"` exists. The
  thresholds behind it (`min_iou=0.3`, `min_text_ratio=0.8`,
  `min_skeleton_match=0.5`, `min_contained_text=8`, `max_ratio=0.97`) are
  calibrated in the Toolbox under a versioned strategy, so Core never sees or
  sets an individual threshold (OD-03). Any other name is `invalid_input`
  (400, `reason="strategy_unsupported"`).
- `context` carries `document_id`, `revision`, `primary_provider`,
  `secondary_provider` and `input_digest`.
- `pages[]` carries `page_number`, optional `primary_size`/`secondary_size`
  (`{width, height}` in page units) and the two element arrays **in reading
  order**.

### Element projection (A1)

An element is a strict projection of exactly what the four operations read —
`additionalProperties: false`, no `reading_order`, no per-element
`page_number`, no `provenance`, `hierarchy_level` or `metadata`:

| Field | Required | Meaning |
|---|---|---|
| `id` | yes | 1–256 characters; the result references it |
| `type` | yes | the manifest element type (`title`, `heading`, `paragraph`, `list_item`, `table`, `picture`, `formula`, `code`, `caption`, `footnote`, `page_header`, `page_footer`, `checkbox`, `key_value`, `form`, `group`, `unknown`) |
| `text` | yes | nullable; the block text |
| `parent_id` | no | nullable; the containing element |
| `bbox` | no | nullable; `{left, top, right, bottom, coord_origin}` in page units |
| `table_ast` | no | nullable; only on `type: "table"` |

The array order **is** the reading order: the caller sends the page already
ordered, and an element belongs to the page that carries it. `bbox` is
normalized with `OrientedBox.page_fractions` against that side's page size, so
the pairing works across providers that disagree on units and on the y origin;
without a page size the pairing falls back to text, as it does today.

`table_ast` is the canonical Docstruct table AST, typed down to cells and
spans: `{caption?, header?, body, footer?}` with rows of
`{text, header?, scope?, rowspan?, colspan?}` cells. Only `rowspan`/`colspan`
change a decision. A `table_ast` on a non-table element is `invalid_input`.

### Response

Every response is one **flat** object — never an envelope combined with a
payload branch through `allOf` — with the common fields
`{contract, operation, strategy, binding}` plus the discriminated payload:

- `skeleton_order`: `pages[]` with `page_number`, `status`
  (`reordered` | `confirmed` | `insufficient_match`), `ordered_ids`,
  `matched_count`, `match_ratio`.
- `table_select`: `tables[]` with `page_number`, `primary_id`,
  `matched_secondary_index` (or `null`), `primary_has_spans`,
  `secondary_empty`, `recommended_source` (`primary` | `secondary`) and
  `reason` (`primary-has-spans`, `no-secondary-table`, `no-secondary-match`,
  `secondary-table-empty`, `preference-secondary`).
- `rescue_omitted`: `pages[]` with `insertions[]` containing
  `after_primary_id` (or `null`), `secondary_source_index` and
  `source_element_id`.
- `judge_prefilter`: `pages[]` with `page_number`, `should_judge` and `reason`.

There is one `pages[]` entry per request page, in request order. `tables[]`
instead holds one entry per primary `type: "table"` element, in page and
reading order, and its `page_number` disambiguates the index (A2).

## Index and anchor semantics

- `table_select.matched_secondary_index` is a 0-based index into that page's
  `secondary_elements` — the **complete** array, not the filtered list of
  tables. A page whose first element is a paragraph and whose second is the
  matching table reports `1`. It is `null` when no secondary table matched.
- `rescue_omitted.after_primary_id` is a primary element id of the **same
  page**, or `null` for "before the first element of the page".
  `secondary_source_index` likewise indexes that page's `secondary_elements`,
  insertions follow donor order, and `source_element_id` equals
  `secondary_elements[secondary_source_index].id`. Core generates the rescued
  element's own id; the capability never invents one.

### `rescue_omitted` deduplication

Before returning insertions, the operation groups eligible secondary donors
by normalized text using a dictionary. Unicode text is case-folded and
whitespace is collapsed. Only donors with the same normalized text can be
duplicates.

- For deduplication, each donor's original bounding box is validated before
  normalization. Its declared origin must be `TOPLEFT` or `BOTTOMLEFT`, and
  `OrientedBox.top_down()` must produce positive width and height. This applies
  independently to the current donor and every previously scheduled donor.
  `BOTTOMLEFT` boxes are checked after the y-axis is reflected into the
  top-down frame; for example, a valid bottom-left box has `top > bottom` in
  its original coordinates. An inverted or zero-area box, or a box with an
  unknown origin, contributes no geometry to deduplication even if
  normalization could make its coordinates coincide with a valid box.
- When both donors have valid original geometry and usable normalized
  bounding boxes, they are duplicates when their intersection over union
  (IoU) is at least `params.min_iou` (`0.3` for the current strategy). The
  comparison also treats an IoU within an absolute tolerance of `1e-15` as
  equal to the threshold (`rel_tol=0`). This accounts for floating-point
  results such as `0.29999999999999993` for a mathematical IoU of `0.3`, while
  leaving values farther below the threshold distinct. Donors in distinct
  regions remain separate insertions even when their text is identical.
- When `secondary_size` is absent, donors are duplicates only if their original
  bounding boxes are valid, exactly equal, and share the same known coordinate
  origin (`TOPLEFT` or `BOTTOMLEFT`).
- Without sufficient geometric evidence, donors are preserved. This includes
  invalid, degenerate or unknown-origin boxes, and identical text without
  bounding boxes, even when donors are consecutive.

Deduplication records only selected donors and operates independently on each
page.

The operation preserves donor reading order among retained insertions. The
anchor of a later donor continues to follow the most recent matched primary
element, and deduplication does not reorder surviving donors.

`test_rescue_omitted_preserves_inverted_box_matching_valid_box_with_page_size`
covers `TOPLEFT` and `BOTTOMLEFT` donors whose normalized coordinates coincide
but whose inverted geometry must be preserved. The parametrized
`test_rescue_omitted_iou_threshold_is_inclusive_after_normalization` covers
IoU below `0.3` (preserve both), exactly `0.3` before normalization (deduplicate
despite the floating-point result just below the threshold), and above `0.3`
(deduplicate).

## `judge_prefilter` reasons (A3)

| `reason` | `should_judge` | Condition |
|---|---|---|
| `divergent` | `true` | normalized similarity `ratio < 0.97` |
| `agree` | `false` | `ratio >= 0.97` |
| `no-comparable-text` | `false` | the normalized page text is empty on one side (markup only) |
| `missing-transcription` | `false` | the page markdown is empty on one side |

The page markdown is the one the page router looks for: table cells wrapped in
`<table>…</table>`, formulas in `$$…$$`, everything else as its own stripped
text block, blocks joined by a blank line.

## Binding, digest and cache identity

`binding` carries `request_fingerprint`, `input_digest` and `versions`:

- `input_digest` echoes `context.input_digest`, which is
  `sha256:` + SHA-256 of the canonical JSON of the `pages` value **exactly as
  sent** — no default filled in. The Toolbox recomputes it and refuses a
  divergence with `invalid_input` (400, `reason="input_digest_mismatch"`)
  before doing any work.
- `request_fingerprint` is the canonical digest of `{request, versions}`.
- `versions` is `{composition: "fusion-compare/1.0.0", docstruct, provider,
  strategy}` with `strategy` as `"<name>/<revision>"` (`"default/1"`). The
  runtime version belongs to execution provenance, not to `binding`.

The generic cache key already covers the capability, the provider version, the
request bytes and `provider.versions()`; the strategy **name** travels in the
bytes and its **revision** enters `versions()`, so recalibrating `default`
invalidates cached entries. `docstruct-fusion` reports `provider`, `runtime`,
`docstruct`, `composition` (the candidate's), `fusion_compare_composition` and
`fusion_compare_strategy`; one provider serves both capabilities, so the extra
keys invalidate `document.fusion.candidate@1`'s cache once, without changing
its schema or binding.

## Degradation

A page whose secondary side is absent, empty or unmatchable yields degraded
evidence, never an error. Providers disagreeing is evidence to report, not a
request error:

- `skeleton_order` keeps the received order with `status="insufficient_match"`
  (fewer than two elements, or fewer than `min_skeleton_match` pairs) and
  reports `matched_count`/`match_ratio`; `match_ratio` is
  `matched_count / len(primary_elements)`, or `0` for an empty page.
- `table_select` recommends `primary` with `no-secondary-table`,
  `no-secondary-match` or `secondary-table-empty`. With a single table on each
  side and no position to compare them by, the two are the same table.
- `rescue_omitted` reports no insertions for a page whose text already carries
  every legitimate block.
- `judge_prefilter` reports `should_judge=false` with a reason instead of
  escalating an empty candidate.

## Limits

| Limit | Value |
|---|---|
| Request | 12 MiB (12 × 1024 × 1024 bytes); over it, `upload_too_large` (413) |
| Primary elements, summed over the pages | 2,000 |
| Secondary elements, summed over the pages | 2,000 |
| Pages | 1 to 2,000 |
| JSON depth | 32 |
| `id` / provider / strategy | 256 / 64 / 64 characters |
| Duplicates | JSON keys, `page_number` and element ids (per side) rejected |
| Execution parameters | none |

Duplicate JSON keys, non-finite numbers (`NaN`/`Infinity`), unpaired UTF-16
surrogates, unknown object properties and an empty `pages` array are rejected
before execution.

## Invariants and errors

- **Verified before publishing** — any violation fails with
  `provider_output_invalid` (502) and publishes no partial result:
  `skeleton_order.ordered_ids` is an exact permutation of that page's primary
  ids (and equal to the input order when `insufficient_match`);
  `table_select.recommended_source == "secondary"` if and only if
  `reason == "preference-secondary"`, and `secondary_empty` is `false` without
  a pairing; every `rescue_omitted` anchor resolves on its own page, its
  `source_element_id` matches `secondary_source_index`, and insertions follow
  donor order.
- **Error taxonomy** (existing classes only):

| Condition | Error |
|---|---|
| invalid JSON, duplicate key, non-finite number, depth, schema violation, element/page/depth/length limit exceeded, unknown operation or strategy, digest divergence, duplicate `id`/page, `table_ast` outside a table, `parameters` present | `invalid_input` (400), with `reason` in the details |
| serialized request over 12 MiB | `upload_too_large` (413), `max_bytes` in the details |
| media type other than `application/json` | `unsupported_media_type` (415) |
| internal result outside the published schema | `provider_output_invalid` (502) |
| Docstruct outside the pin | `provider_unavailable` (503) |
| unexpected failure in the operation | `provider_execution_failed` (502) |
| execution budget (60 s) exceeded | `provider_timeout` (504) |
| cancellation | `operation_cancelled` (409) |

Precedence: the request is judged before the deployment is. `validate_request`
parses, bounds, strictly decodes and digest-checks the body with Toolbox code
and never calls Docstruct, so a request defect wins over the pin refusal — with
a Docstruct release outside the pin an invalid request is still `invalid_input`
(400) or `upload_too_large` (413), and only a request that passes validation is
`provider_unavailable` (503). See
[error precedence](capability-model.md#pre-cache-validation).

Every `invalid_input` carries a stable `reason` in its details, so a consumer can
branch without parsing messages:

| `reason` | Raised when |
|---|---|
| `malformed_json` | the body is not UTF-8 JSON, or carries an unpaired surrogate |
| `duplicate_json_key` | a JSON object repeats a key |
| `non_finite_number` | a number is `NaN` or `Infinity` |
| `json_too_deep` | the JSON nesting exceeds depth 32 |
| `limit_exceeded` | more than 2,000 elements per side, more than 2,000 pages, or a value over its length cap |
| `schema_violation` | any other shape violation: type, enum, missing or extra property, too short a value |
| `unknown_operation` | `operation` is not one of the four published values |
| `duplicate_page_number` | two entries share a `page_number` |
| `duplicate_element_id` | two elements of the same side share an `id` |
| `table_ast_outside_table` | `table_ast` on an element that is not a `table` |
| `strategy_unsupported` | `strategy` is not a calibrated name |
| `input_digest_mismatch` | `context.input_digest` does not match the `pages` sent |
| `parameters_not_accepted` | execution parameters were supplied |

A serialized request over 12 MiB is `upload_too_large` (413) with `max_bytes` in
the details, like the sibling in-process capabilities: the caller's recovery is to
split the batch, not to correct the payload. The capability applies that ceiling
itself, before decoding the JSON; the server-wide limits sit far above it
(`api/rest.py` caps uploads at 200 MiB and the body-limit middleware at that plus
one megabyte) and answer 413 the same way. A request that fits the ceiling and is
structurally or semantically invalid remains `invalid_input` (400) with its
reason. Cancellation is generic in `CapabilityExecutor`; the contract is
all-or-nothing and adopts no partial result.

## Published schema representation

The published JSON Schemas are generated from the strict Pydantic DTOs
(`scripts/export_fusion_compare_schemas.py`), so they cannot drift from the
runtime validation. Compared with the literal JSON of the approved proposal they
differ only in representation, never in what they accept:
`type: [T, "null"]` is written `anyOf [{type: T}, {type: null}]`, optional
fields carry `default` and every property carries a `title` annotation, and
item models appear as `$defs` entries (`SkeletonOrderPage`, `TableSelectItem`,
`RescueInsertion`, `JudgePrefilterPage`, `FusionVersions`) instead of inline
objects. `tests/unit/test_fusion_compare.py` pins each structural fact of
sections 1 to 9 — property names, required sets, enums, `const`s, limits and
`additionalProperties: false` — so a drift fails a test.

## Regenerating the artefacts

```bash
python scripts/export_fusion_compare_schemas.py
python scripts/export_fusion_compare_schemas.py --check
python scripts/derive_providers_config.py --check
python scripts/export_contract.py --check
```
