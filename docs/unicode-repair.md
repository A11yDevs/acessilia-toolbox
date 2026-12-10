# Bounded Unicode repair (`document.text.repair_unicode@1`)

Provider `docstruct-text` (since `1.1.0`) executes the pinned Docstruct
`unicode_repair`/`negation_overlay` algorithms over a bounded, page-aware
batch of elements. It wraps two pure Docstruct libraries:

- `docstruct.text.unicode_repair`: legacy TeX-extraction artifacts (NFD
  combining runs, dotless `i`, spacing diacritics, the crase and split
  ligatures) in prose, heading and table-cell text.
- `docstruct.text.negation_overlay`: a detached `≠`-style slash glyph
  reattached to the relation it negates in a host element's text or table
  cell, purely from the overlay's and host's boxes.

`mode="detect"` only aggregates document-level evidence across the batch: no
overlay is resolved and no element's `text`/`table_ast` changes, matching the
report-only `LEGACY_UNICODE_REPAIR=detect` behavior of the Acessilia Core's
own handler (`pipeline/handlers/unicode_repair.py`). `mode="repair"` resolves
detached negation-overlay slashes into their host first, then rewrites
eligible prose/heading/table targets in place using the (possibly
overlay-composed) text. A formula host whose text already carries LaTeX
markup is left untouched (`host-is-latex`): recomposing a recognized
formula's markup is not this capability's job. An element flagged
`overlay_already_resolved` is skipped for overlay resolution, so a caller
retrying the same batch (a plan retry) is idempotent.

This is the Toolbox-only phase of
[Acessilia #1118](https://github.com/A11yDevs/acessilia/issues/1118) (C-03 of
the accepted F2/F3 design for #804), following accepted
[ADR-0032](https://github.com/A11yDevs/acessilia/blob/develop/docs/adr/0032-toolbox-runtime-library-placement.md).
The Core retains target discovery, obligation state, policy thresholds and
acceptance; the Core migration (`detectors/text.py`,
`handlers/unicode_repair.py`) is a separate, later phase and is out of scope
here.

## Request and response

Send a UTF-8 JSON body to
`POST /v1/capabilities/document.text.repair_unicode:execute`, with
`provider=docstruct-text`, `version=1`, and the existing Bearer
authentication. There are no execution parameters. Input schema:
[`artifact/unicode-repair-request@1`](../schemas/unicode-repair-request@1.json).

```json
{
  "contract": "unicode-repair@1",
  "mode": "repair",
  "language": "pt",
  "policy": {
    "standalone_spacing_min": 5,
    "allow_standalone_override": null,
    "overlay_host_tolerance": 1.5
  },
  "elements": [
    {"id": "p1", "block_type": "prose", "page_number": 1, "text": "café"}
  ]
}
```

The output has `contract`, `mode`, a `binding` (the request fingerprint and
component versions, including `docstruct`), `document_evidence` (document-wide
detection counters and whether the standalone-spacing threshold was applied),
`overlays` (per detached-overlay resolution: `composed`, `host-is-latex`,
`ambiguous`/`ambiguous-host`, `no-candidate`/`no-host`, with the `host_id`
when one was found), and `results` (one observation per input element, in
request order: `input_fingerprint`, `edited`, `text`, `table_ast`, `rules`,
`edits`, `needs_review`, `confidence`, `negation_overlays_composed`). Output
schema:
[`artifact/unicode-repair-result@1`](../schemas/unicode-repair-result@1.json).

- Only `prose`, `heading` and `table` elements are ever rewritten directly;
  `formula` and `other` elements are never direct repair targets, though a
  `formula` or any other element may still host a composed negation overlay.
  Table cells and the caption are repaired under the library's own `"prose"`
  context, mirroring the Core's `_apply_unicode_repair_to_element`.
- `policy.allow_standalone_override` lets a caller force the standalone
  spacing-diacritics allowance on or off; `null` derives it from
  `document_evidence.spacing_word_internal >= policy.standalone_spacing_min`,
  evaluated once for the whole batch (matching the Core's document-wide
  threshold, not a per-element one).
- `input_fingerprint` is `sha256:` plus the hex digest of UTF-8 canonical JSON
  of the original element; duplicate element ids are rejected before any
  transformation.
- Validated element/result/overlay collections are immutable tuple snapshots
  internally; the original request elements are never mutated, even when a
  negation overlay is composed into a shared table host.

Schemas are generated from the strict Pydantic operational DTOs:

```bash
python scripts/export_unicode_repair_schemas.py
python scripts/export_unicode_repair_schemas.py --check
python scripts/export_contract.py
python scripts/derive_providers_config.py --check
```

## Limits and lifecycle

- At most **2,000 elements**, ids of **1–256 characters**, and
  **8,388,608 bytes** for the entire serialized request. The adapter checks
  the byte limit before JSON decoding; element count/id length are model
  checks after parsing.
- `table_ast` nests at most **64 object/array containers** on any path, the
  `table_ast` object itself being level 1; an empty innermost container
  counts. Deeper input is rejected during request validation with
  `invalid_input` (400), reason `depth`, in both modes, before the algorithm
  runs.
- That rejection is not repeated on a cache hit, because the depth check lives
  in the request DTO the adapter parses only after the executor has read the
  cache. The ordering is latent, not a live exposure: with the provider version
  in the cache key, an entry written before `1.1.1` that carries an over-deep
  payload is never read again, and a `1.1.1` entry can only be written after
  this validation accepts the payload. Making capability input validation
  precede cache reuse is tracked in
  [#302](https://github.com/A11yDevs/acessilia-toolbox/issues/302).
- Provider `docstruct-text` is `1.1.1`. The provider version is part of the
  cache key, so the bump is a cache identity change: results written by any
  build before the bump are unreachable, and a repeat request is recomputed and
  then rejected. One provider serves both capabilities, so the bump also orphans
  warm entries for `document.text.normalize@1`; that is harmless, only wider
  than the immediate need, and needs no cache flush.
- The adapter parsing/computation budget/hint is **5 seconds**, or a lower
  provider timeout, following the same budget/admission model as
  `document.text.normalize@1`.
- Repeating the **same input** is deterministic and has no document/workflow
  side effects: `mode="detect"` never mutates, and `mode="repair"` is
  idempotent on retry for any element already flagged
  `overlay_already_resolved`.
- Provenance records the original payload fingerprint, exact
  capability/provider version, Toolbox runtime and the Docstruct version;
  `docstruct` also enters the existing execution cache key (ADR-0032 item 6),
  so a Docstruct upgrade invalidates a previously cached result for the same
  input.
- Validation failures use `invalid_input` (400), byte overflow
  `upload_too_large` (413), wrong media `unsupported_media_type` (415), and
  an unsupported adapter identity/version or algorithm failure
  `provider_execution_failed` (502). No partial batch is published on an
  adapter failure.

## Migration order and evidence

Merge the contract/provider before publishing a Toolbox image and switching
the Core. The Core integration (a separate, later phase) must bind this
version, preserve old behavior/checkpoints, reject stale/malformed responses
and retain explicit remote failure; an older Toolbox remains a
version/capability failure, without a local computational fallback.

Provider tests exercise the real dispatch/executor/REST path, the detection
and repair algorithms, overlay resolution (text host, table-cell host,
ambiguous/no host, latex-formula host), batch boundaries, input rejection,
cache invalidation on a Docstruct version change, and cancellation before
storage/cache. Full Core differential and checkpoint evidence belongs to the
consumer integration; this provider PR alone does not migrate the method.
