# Bounded structural repair (`document.structure.repair@1`)

Provider `docstruct-structure` (`1.0.0`, `transport: in_process`) executes
bounded, deterministic Docstruct structural detection and repair operations
under a single contract discriminated by `operation`:

- `repair_headings` (`docstruct.sections.repair_heading_levels`,
  `docstruct.sections.find_heading_gaps`): computes repaired sequential
  heading levels, demotes secondary `title` elements to `heading`, and reports
  `gaps_before`.
- `extract_line_numbers` (`docstruct.fusion.line_numbers.extract_line_numbers`):
  extracts marginal verse line numbers from text blocks and reports cleaned
  text plus extracted numbers per block.
- `chunk_verse` (`docstruct.fusion.verse.verse_blocks`, including
  `split_box_rows`): splits verse or record-list blocks into bounded chunks
  with proportional bounding boxes.
- `join_tail` (`docstruct.fusion.tailjoin.page_number_position`, `tailjoin3`,
  `join_tail`): plans per-page trailing short-block joins (headers, footers,
  page numbers) with atomic target validation across all pages.
- `xycut_order` (`docstruct.fusion.xycut.xycut_order`): computes per-page
  XY-cut reading order over normalized bounding boxes, verifying that
  `ordered_ids` is an exact permutation of the received ids per page.
- `detect_heading_gaps` (`docstruct.sections.find_heading_gaps`): standalone
  heading-gap detection for post-layout/post-splice fallback paths where F1a
  `bootstrap_facts` do not correlate.

All operations are pure and stateless: `dry_run=true` runs the exact same
engine as `dry_run=false` without mutating any state, so callers (such as Core
detectors and application handlers) share one engine without duplicating
`docstruct`.

This is the Toolbox-only phase (phase 1) of
[Acessilia #1119](https://github.com/A11yDevs/acessilia/issues/1119) (C-04 of
the accepted F2/F3 design for #804), following accepted
[ADR-0032](https://github.com/A11yDevs/acessilia/blob/develop/docs/adr/0032-toolbox-runtime-library-placement.md).
Core retains obligation planning, target discovery, `is_slide_heading`
exclusion, manifest mutation, and adoption; Core migration is a separate later
phase and out of scope here.

## Request and response

Send a UTF-8 JSON body to
`POST /v1/capabilities/document.structure.repair:execute`, with
`provider=docstruct-structure`, `version=1`, and the existing Bearer
authentication. There are no execution parameters.

- Input schema:
  [`artifact/structure-repair-request@1`](../schemas/structure-repair-request@1.json)
- Output schema:
  [`artifact/structure-repair-result@1`](../schemas/structure-repair-result@1.json)

Every request shares the envelope `{contract: "structure-repair@1", operation, dry_run}`
plus the operation-specific fields. Every response returns the common envelope
`{contract, operation, dry_run, binding, changed}` plus the discriminated
operation payload:

- `repair_headings`: `updates` (`[{id, new_level, demote_title_to_heading, changed}]`),
  `gaps_before` (`[{element_id, previous_level, current_level}]`).
- `extract_line_numbers`: `results` (`[{id, input_fingerprint, changed, text, line_numbers}]`).
- `chunk_verse`: `splits` (`[{id, input_fingerprint, chunks: [{text, line_count, bbox}]}]`).
- `join_tail`: `page_plans` (`[{page_number, position, changed, survivor_id, removed_ids, joined_text, before_count, after_count}]`).
- `xycut_order`: `page_orders` (`[{page_number, changed, ordered_ids}]`).
- `detect_heading_gaps`: `heading_gaps` (`[{element_id, previous_level, current_level}]`).

Schemas and catalogue artifacts are generated from the strict Pydantic DTOs and
manifests:

```bash
python scripts/export_structure_repair_schemas.py
python scripts/export_structure_repair_schemas.py --check
python scripts/derive_providers_config.py --check
python scripts/export_contract.py --check
```

## Invariants, limits and errors

- **Limits:** at most **5,000 blocks/headings/items** (globally across pages
  for multi-page operations), ids of **1–256 characters**, and **8,388,608
  bytes** (8 MiB) for the serialized request. Duplicate JSON keys, non-finite
  numbers (`NaN`/`Infinity`), unpaired UTF-16 surrogates, and unknown object
  properties (`additionalProperties: false`) are rejected before execution.
- **Exact permutation (`xycut_order`):** every page's `ordered_ids` is verified
  to be an exact permutation of the received item ids; any violation fails with
  `provider_output_invalid` (502).
- **Atomic target validation (`join_tail`):** the `survivor_id` and every
  `removed_ids` entry on every page must belong to that page's `target_ids`. If any page violates this
  invariant, the entire request fails atomically with `invalid_input` (400,
  `details.reason = "tailjoin_target_mismatch"`) and produces no partial plan.
- **`dry_run` parity:** `dry_run=true` and `dry_run=false` execute the exact
  same pure engine without side effects; `dry_run` is echoed in the response
  envelope and included in `binding.request_fingerprint`.
- **Provenance and cache invalidation (ADR-0032 item 6):**
  `reported_versions()` includes `provider`, `runtime`, `docstruct`, and
  `composition`; `ExtractionResult.reported_components` carries `runtime`,
  `docstruct`, and `composition` only (the provider version is reported
  separately as `ExtractionResult.version`), so upgrading
  `docstruct` or the provider invalidates cached entries and is recorded in
  execution provenance and `binding.versions`.
- **Error taxonomy:** reuses the existing Toolbox error taxonomy exclusively —
  `invalid_input` (400), `upload_too_large` (413), `unsupported_media_type`
  (415), `provider_execution_failed` (502), `provider_output_invalid` (502),
  `provider_timeout` (504).
