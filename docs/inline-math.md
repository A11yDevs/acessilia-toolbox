# Inline math marking (`document.math.mark_inline@1`)

Provider `docstruct-math` (in process, `1.0.0`) finds the inline math of a
typeset PDF in its text layer and writes it back into the text of the elements
that carry it, as `$latex$`. The algorithms are Docstruct's own, under
[ADR-0032](https://github.com/A11yDevs/acessilia/blob/develop/docs/adr/0032-toolbox-runtime-library-placement.md):

- [`document.text.spans`](text-spans.md) extracts the text layer with PyMuPDF
  (ADR 0032: the capability reuses that provider's extraction, it does not
  hold one of its own);
- `docstruct.text.inline_math` places an element's spans by its boxes
  (`detect_inline_math_by_page`), finds each run of math from its fonts and
  baselines (`detect_inline_math`), gives a table's runs to the cell whose text
  holds them (`assign_runs_to_cells`) and writes them back where both character
  sequences align (`splice_inline_math`).

A typeset PDF keeps no trace of the `$…$` its author wrote, but its glyphs do:
TeX sets variables in a math italic font (`CMMI`), symbols in `CMSY`, a
blackboard `R` in `MSBM`, and scripts at a smaller size on a raised or lowered
baseline. `s(t) = t³` reaches the text as `s ( t ) = t 3`; this capability
turns it back into `$s(t) = t^{3}$` where the caller's own text still carries
the same characters. No raw spans cross the boundary.

This is the Toolbox-only phase (PR-D) of
[Acessilia #1132](https://github.com/A11yDevs/acessilia/issues/1132) (C-09 of
the accepted F2/F3 design for #804), against the ratified addendum revision R6
(`design-proposals/core-804-c08-c09-implementation-addendum.md`, section 5).
The Core migration (inline-math-marker and table enrichment) is PR-E and is
out of scope here.

## Request

`POST /v1/capabilities/document.math.mark_inline:execute` takes the stored PDF
as the standard execute envelope's primary input — `artifact_id` (or a file
upload) — plus the closed operation parameter object. There is no
`source_artifact_id` parameter: the envelope resolves the reference to bytes,
filename and media type before the provider is invoked, and the provider never
reads the artifact store.

```bash
curl -X POST "http://localhost:8002/v1/capabilities/document.math.mark_inline:execute" \
  -H "Authorization: Bearer $TOOLBOX_API_KEY" \
  -F "artifact_id=sha256:…" \
  -F 'parameters={
        "contract": "inline-math@1",
        "pages": [1, 2],
        "policy": "fonts",
        "elements": [
          {"id": "p1", "type": "paragraph", "text": "s(t)",
           "input_fingerprint": "sha256:…",
           "placements": [{"page_number": 1, "bbox": [10, 40, 210, 80]}]}
        ],
        "overlay_candidates": [
          {"id": "o1", "page_number": 1, "bbox": [8, 38, 34, 54],
           "text": "s(t)", "input_fingerprint": "sha256:…"}
        ]
      }'
```

The parameter object is published as a JSON Schema,
[`inline-math-request@1.json`](../schemas/inline-math-request@1.json)
(`urn:a11y-devs:schema:inline-math-request:1.0.0`), and is closed
(`additionalProperties: false`). It is the *parameter* contract: the
capability's own input schema stays `artifact/document@1`, the PDF the
execute envelope resolves.

| Parameter | Meaning |
|---|---|
| `contract` | `"inline-math@1"` |
| `pages` | 1-based pages to process. Required on the execute route; at most 200, the page count `document.text.spans` reads in one call. |
| `policy` | `"fonts"` (default) detects math from the fonts and baselines; `"off"` processes no span, preserves the existing text and never opens the source, so an unreadable layer is not an error under it. |
| `elements` | Up to 2000 elements: `id`, `type` (`paragraph`, `heading`, `table`, `list_item`, `caption`, `footnote`, `other`), the caller's `input_fingerprint`, `text`, `table_ast` and `placements` (`page_number`, `bbox`). |
| `overlay_candidates` | Up to 2000 overlay regions (picture or formula regions) that may host inline math: `id`, `page_number`, `bbox`, `text`, `input_fingerprint`. |
| `coord_origin` / `spans_by_page` | Test-only fixture route: the page map of a captured `text-spans@1` output, with `coord_origin="TOPLEFT"`. The execute route refuses both keys. |

The effective binary input is capped at 12 MiB. The limit and the parameter
contract are decided **before** the execution cache is read
(`execution.pre_cache_validation`), so a warm entry cannot answer a request the
current contract rejects; an oversized PDF is `payload_too_large` (413), this
capability's own limit, never the deployment's `upload_too_large`.

## Response

`artifact/inline-math-result@1`
([schema](../schemas/inline-math-result@1.json)):

```json
{
  "contract": "inline-math@1",
  "binding": {
    "request_fingerprint": "sha256:…",
    "versions": {
      "docstruct": "0.6.0", "docstruct_math": "0.6.0",
      "pymupdf": "1.28.2", "runtime": "0.2.0",
      "span_source_digest": "sha256:…"
    }
  },
  "status": "marked",
  "stats": {"elements": 1, "marked": 1, "unmatched": 0},
  "results": [
    {"id": "p1", "input_fingerprint": "sha256:…", "changed": true,
     "text": "$s(t)$", "table_ast": null,
     "matched_runs": 1, "unmatched_runs": 0}
  ],
  "claimed_overlays": [
    {"overlay_id": "o1", "host_id": "p1", "outcome": "inline-math",
     "input_fingerprint": "sha256:…"}
  ]
}
```

- `status` is `"marked"` or `"spans_unavailable"`.
- `stats.elements` counts the elements processed; `stats.marked` and
  `stats.unmatched` total the runs written and the runs left out, matching the
  per-element `matched_runs`/`unmatched_runs`.
- `results[].text` and `results[].table_ast` are the element's final values,
  and `changed` says whether they differ from the request. A run is written
  only where its folded characters align with the element's own text; a run
  that does not align is counted in `unmatched_runs` and the text is left
  untouched.
- `results[].input_fingerprint` and `claimed_overlays[].input_fingerprint` are
  the caller's own values, echoed verbatim: the capability never recomputes
  consumer identity, and correlated staleness stays the caller's decision.
- `claimed_overlays` lists the overlay candidates a written run lies in, with
  the element that hosts the run. An overlay no written run reaches is not
  claimed.
- `binding.versions.span_source_digest` is the canonical digest of the PDF bytes — the
  same digest content addressing derives the `artifact_id` from, so identical
  bytes keep one identity and different bytes cannot. On the fixture route it
  is the digest of the canonical `spans_by_page` payload. The digest enters
  the cache identity, together with `docstruct`, `docstruct_math`, `pymupdf`
  and the request fingerprint.
- `docstruct_math` repeats the `acessilia-docstruct` distribution version:
  `docstruct.text.inline_math` publishes no version of its own.

## Table cells

An element of `type="table"` with a `table_ast` (the shape Docstruct
publishes: `header`, `body` and `footer` rows, each with `cells`, and an
optional `caption`) receives its marks inside the cells. Cells carry no boxes,
so each run goes to the cell whose text holds it, a cell that is exactly the
run first; a run no single cell takes is left out rather than guessed. The
table's structure is untouched, only cell text changes.

## `spans_unavailable`

`status="spans_unavailable"` is a successful degradation, HTTP 200 with
`stats.marked=0` and nothing marked. It is returned **only** after the source
was read successfully and the requested pages carry no usable text spans at
all — a scanned image, or a vector-only page.

A rotated page is a different case: its spans exist but are in the unrotated
space an element's box may not be in, so the extraction places no line for it
and the answer is `marked` with nothing marked, not `spans_unavailable`.

An unresolved artifact reference is the execute envelope's `404`
`artifact_not_found`, raised before this capability runs; a corrupt PDF is
`invalid_input` (400); a provider or extraction failure stays its own error.
None of them is ever reported as `spans_unavailable`.

## Errors

| Status | Code | When |
|---|---|---|
| 400 | `invalid_input` | The parameter object breaks its contract: a missing `pages`, a fixture field on the execute route, an unknown key, a malformed `bbox`, or (with `policy="fonts"`) a PDF that cannot be opened. |
| 404 | `artifact_not_found` | The `artifact_id` names no stored content. Raised by the execute envelope, never by the provider. |
| 409 | `operation_cancelled` | The operation was cancelled. Terminal: no fallback runs. |
| 413 | `payload_too_large` | The PDF exceeds the published 12 MiB ceiling. |
| 415 | `unsupported_media_type` | Anything other than `application/pdf`. |
| 502 | `provider_output_invalid` | The result left the published contract. |
| 503 | `provider_unavailable` | PyMuPDF is not installed in the deployment. |
| 504 | `provider_timeout` | The call exceeded its budget (30 s hint, descriptor timeout). |

## Testing note

`tests/unit/test_inline_math.py` covers the R6 section 5.5 matrix over the real
manifests, executor, provider registry and adapter.

The parity case runs both span sources over
[`tests/fixtures/inline-math/inline-math.pdf`](../tests/fixtures/inline-math/inline-math.pdf),
a minimal document typeset by TeX whose source sits next to it, so the marked
runs come from a real math layer: `$s(t) = t^{3}$` comes back as `$s(t)=t^3$`
and `$h \neq 0$` as `$h\neq0$`, with the negation slash composed from `CMSY`.
Both routes receive the identical elements and overlay, and everything except
the source-specific binding must match byte for byte; a second case moves a
captured span out of its element box on the fixture side only and asserts the
two routes then disagree, so the parity assertion cannot pass trivially.

What remains open for the Core migration (PR-E) is the capture of the
production reference document, not the parity mechanism: this repository holds
no such capture and none is synthesized here.
