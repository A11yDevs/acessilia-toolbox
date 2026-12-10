# Dual-source fusion comparison (`document.fusion.compare@1`)

Provider `docstruct-fusion` (`1.1.0`, `transport: in_process`) executes four
deterministic dual-source fusion-comparison operations under a single contract
discriminated by `operation`:

- `skeleton_order` (`docstruct.fusion.skeleton.skeleton_reading_order`, paired
  with `docstruct.fusion.similarity.pair_block`): reorders a page's primary
  elements to follow the secondary provider's reading order (the MinerU
  skeleton) when enough elements pair across providers.
- `table_select` (`docstruct.tables.ast.analyze_table_complexity`,
  `docstruct.tables.ast.rows_from_table_ast`, paired with `pair_block`):
  recommends which provider's table a page should keep (the Dr.DocBench rule).
- `rescue_omitted` (`pair_block`, `docstruct.fusion.noise.is_legitimate_text`):
  finds secondary-only text blocks with no primary counterpart and suggests
  where to splice them back in.
- `judge_prefilter` (`docstruct.fusion.judge.should_judge`): decides whether a
  page's primary/secondary text diverge enough to warrant a VLM pairwise judge
  (calibration only).

Per decision `D-F2-3` of the accepted F2/F3 design for
[Acessilia #804](https://github.com/A11yDevs/acessilia/issues/804),
`agreement_route` is explicitly retired and is **not** part of this capability.

This is the Toolbox-only phase (phase 1) of
[Acessilia #1130](https://github.com/A11yDevs/acessilia/issues/1130) (C-05 of
the accepted F2/F3 design), following accepted
[ADR-0032](https://github.com/A11yDevs/acessilia/blob/develop/docs/adr/0032-toolbox-runtime-library-placement.md)
and the merged `document.structure.repair@1` precedent (C-04). Core retains
obligation planning, the calibrated-pair guard, adoption, ID generation,
splice, reading-order renumbering and replanning; the Core migration is a
separate later phase and out of scope here.

## No-adoption invariant

The capability **never modifies or replaces elements**. Every operation returns
evidence and a recommendation only:

- `skeleton_order`: Core decides whether to apply the proposed order based on
  `status`.
- `table_select`: Core applies adoption of a secondary table on its own, and
  owns the `inline_math_stale` bookkeeping that follows.
- `rescue_omitted`: Core instantiates the rescued elements, generates unique
  ids, splices at the returned anchors and replans the resulting needs.
- `judge_prefilter`: Core schedules the VLM pairwise judge when
  `should_judge=true`.

## Request and response

Send a UTF-8 JSON body to
`POST /v1/capabilities/document.fusion.compare:execute`, with
`provider=docstruct-fusion`, `version=1`, and the existing Bearer
authentication. There are no execution parameters.

- Input schema:
  [`artifact/fusion-compare-request@1`](../schemas/fusion-compare-request@1.json)
- Output schema:
  [`artifact/fusion-compare-result@1`](../schemas/fusion-compare-result@1.json)

Every request shares the envelope
`{contract: "fusion-compare@1", operation, strategy, dry_run, context, pages}`:

- `operation` selects exactly one of the four operations (a single value, not
  an array).
- `strategy` is an **opaque** name (currently only `"default"`). The technical
  thresholds behind it (`min_iou=0.3`, `min_text_ratio=0.8`,
  `min_skeleton_match=0.5`, `min_contained_text=8`) are calibrated in the
  Toolbox under a versioned strategy; Core never sees or sets an individual
  threshold (OD-03).
- `context` carries `document_id`, `revision`, `primary_provider`,
  `secondary_provider` and `input_digest` (`sha256:…`).
- `pages[]` carries `page_number`, optional `primary_size`/`secondary_size`
  and the `primary_elements`/`secondary_elements` already extracted by Core.
  Elements are open by design (`additionalProperties: true`): Core may pass
  extra fields such as `table_ast` that other operations do not interpret.

Every response returns the common envelope
`{contract, operation, strategy, dry_run, binding}` plus the discriminated
operation payload:

- `skeleton_order`: `pages[]` with `status`
  (`reordered` | `confirmed` | `insufficient_match`), `ordered_ids`,
  `matched_count`, `match_ratio`.
- `table_select`: `tables[]` with `primary_id`, `matched_secondary_index` (or
  `null`), `primary_has_spans`, `secondary_empty`, `recommended_source`
  (`primary` | `secondary`) and `reason`
  (`primary-has-spans`, `no-secondary-table`, `no-secondary-match`,
  `secondary-table-empty`, `preference-secondary`).
- `rescue_omitted`: `pages[]` with `insertions[]` containing
  `after_primary_id` (or `null`), `secondary_source_index` and
  `source_element_id`.
- `judge_prefilter`: `pages[]` with `should_judge` and `reason`
  (`pages_diverge`, `pages_agree`, `empty_candidate`).

`binding.request_fingerprint` is the canonical-JSON digest of the whole request
(including `dry_run`); `binding.versions` carries `docstruct`,
`docstruct_fusion`, `runtime` and `strategy`.

## Index and anchor semantics

- `table_select.matched_secondary_index` indexes that page's
  `secondary_elements` **as received**, so a page whose first element is a
  paragraph and whose second is the matching table reports `1`. It is `null`
  when no secondary table matched.
- `rescue_omitted.after_primary_id` is a primary element id of the **same
  page**, or `null` when no paired primary element precedes the insertion in
  the secondary reading order. `secondary_source_index` likewise indexes that
  page's `secondary_elements` as received, and insertions are strictly ordered
  by it. Core generates the rescued element's own id; the capability never
  invents one.

## `dry_run`: detection versus application

No operation mutates state, so `dry_run` cannot change the outcome:
`dry_run=true` (detection) and `dry_run=false` (application-time evidence) run
the exact same pure engine and return identical evidence. The flag is echoed in
the result envelope and included in `binding.request_fingerprint`, so detection
and application calls keep separate cache entries — the same semantics
`document.structure.repair@1` publishes.

## Degradation

A page whose secondary side is absent, empty or unmatchable yields degraded
evidence, never an error. Providers disagreeing is evidence to report, not a
request error:

- `skeleton_order` keeps the received order and reports
  `status=insufficient_match` (fewer than `min_skeleton_match` pairs) with
  `matched_count`/`match_ratio`. A page with at most one primary element needs
  no reordering and reports `confirmed`; an empty page reports `confirmed` with
  an empty `ordered_ids` and `match_ratio=0.0`.
- `table_select` reports `recommended_source=primary` with
  `no-secondary-table`, `no-secondary-match` or `secondary-table-empty`.
- `rescue_omitted` reports no insertions for a page with no legitimate
  secondary-only text.
- `judge_prefilter` reports `should_judge=false` with a reason instead of
  escalating an empty candidate.

## Invariants, limits and errors

- **Limits:** at most **2,000** elements per side (per page and in total),
  **2,000** pages, ids of **1–256 characters**, and **12,582,912 bytes**
  (12 MiB) for the serialized request. Duplicate JSON keys, non-finite numbers
  (`NaN`/`Infinity`), unpaired UTF-16 surrogates, duplicate `page_number`
  values, duplicate element ids, an unknown `strategy` and unknown object
  properties (`additionalProperties: false`) are rejected before execution.
- **Output invariants verified before publishing** (any violation fails with
  `provider_output_invalid`, 502, and publishes no partial result):
  `skeleton_order.ordered_ids` is an exact permutation of that page's primary
  ids; every `rescue_omitted` anchor resolves on its own page and its
  `source_element_id` matches `secondary_source_index`; every
  `table_select.matched_secondary_index` points at a table of its page and is
  never used to recommend an empty secondary table.
- **Provenance and cache invalidation (ADR-0032 item 6):**
  `reported_versions()` reports `provider`, `runtime`, `docstruct` and
  `strategy`; `ExtractionResult.reported_components` carries `runtime`,
  `docstruct` and `strategy` (the provider version is reported separately as
  `ExtractionResult.version`), so upgrading Docstruct, the provider or a
  strategy calibration invalidates cached entries and is recorded in execution
  provenance and `binding.versions`.
- **Error taxonomy:** reuses the existing Toolbox error taxonomy exclusively —
  `invalid_input` (400), `upload_too_large` (413),
  `unsupported_media_type` (415), `provider_execution_failed` (502),
  `provider_output_invalid` (502), `provider_timeout` (504). Cancellation is
  handled generically by `CapabilityExecutor` (`operation_cancelled`), with no
  per-capability boundary: the contract is all-or-nothing and adopts no partial
  result.

## Regenerating the artefacts

Schemas and catalogue artefacts are generated from the strict Pydantic DTOs and
manifests:

```bash
python scripts/export_fusion_compare_schemas.py
python scripts/export_fusion_compare_schemas.py --check
python scripts/derive_providers_config.py --check
python scripts/export_contract.py --check
```
