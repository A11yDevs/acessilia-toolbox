# `document.visual.context@1`

Deterministic visual-text evidence composed from docstruct, in process
(provider `docstruct-visual` 1.0.0). It never mutates elements, calls a model or
decides what the caller adopts (A11yDevs/acessilia#1135, phase 1).

- Request: [`visual-context-request@1`](../schemas/visual-context-request@1.json)
- Result: [`visual-context-result@1`](../schemas/visual-context-result@1.json)
- Media type: `application/json`. No execution parameters.

Each request is one closed object discriminated by `operation`. Every property
is required; nullable ones are sent as `null`. There are no defaults.

## `analyze_ownership`

Input: `media_facts`, `pages` (sizes) and `elements`. The order of `elements` is
significant (the four-item neighbourhood and the first picture of a page), so
send the manifest order and do not sort it.

- `media_facts.scene_artifact` marks a standalone image.
- When `media_facts.document_artifact` and `artifact_nature` are set, pictures
  whose `metadata_flags.artifact_nature` is `null` take that nature.
- A box is normalized by the size of `pages[bbox.page_number]`. A missing page
  or a `null` or zero size leaves the element without a box.

Output:

- `ownership`: one item per non-picture element, in request order.
- `picture_contexts`: one item per picture, in request order. `scene_text` keeps
  order and repetitions; `surrounding_text` lists headers, captions, then
  neighbours, without duplicates, at most 6 items of 160 characters.

The context is docstruct's raw one. Dropping `surrounding_text` for slide or
injected pictures stays a caller policy. Every decision is local to a page, so a
document may be batched by whole pages without changing results.

## `deduplicate_description`

A fixed pipeline, in this order:

1. When `collapse_repetition` is `true`, degenerate repetition is collapsed: an
   n-gram of up to 12 tokens repeated 5 or more times is cut to the longest run
   that `scene_text` or `surrounding_text` themselves show (at least one copy).
   The result is stripped.
2. Sentences that only re-transcribe `surrounding_text` are removed.
3. `is_confirmed_logo` and `scene_text_residue` are computed over the new text.

| Field | Meaning |
|---|---|
| `repetition_collapsed` | `true` if and only if `collapse_repetition` was `true` **and** step 1 cut at least one token. Sentence removal never sets it. It is not a request field. |
| `deduplicated` | Step 2 changed the text, ignoring whitespace. |
| `is_confirmed_logo` | With `described=false` it means "not discarded by the text", not "confirmed". |
| `scene_text_residue` | The scene text the image must still carry beyond `text`. With `described=false`, all meaningful fragments. |

Collapsing is not idempotent over its own output: apply the result once and do
not send it again with `collapse_repetition=true`. A caller that wants only the
sentence removal sends `false`.

`scene_text_residue` follows docstruct's current behaviour, including the known
defect A11yDevs/acessilia#658 (a transcribed scene can drop a short fragment the
description does not carry). Fixing it changes `composition`, not the contract.

## Binding

- `input_digest`: SHA-256 of the canonical JSON of the request without
  `contract` and `operation`, over the values as sent (`100` and `100.0` differ).
- `request_fingerprint`: SHA-256 of the canonical JSON of
  `{"request": <request>, "versions": <versions>}`.
- `versions`: `composition` (`visual-context/1.0.0`), `provider`, `docstruct`.

Canonical JSON sorts keys, uses `,` and `:` without spaces and keeps non-ASCII
characters.

## Limits and errors

| Limit | Value |
|---|---|
| Request | 8 MiB |
| `pages` / `elements` | 2,000 / 20,000 |
| `scene_text` / `surrounding_text` / `mentioned_elements` | 5,000 / 64 / 1,000 items of 10,000 characters |
| `description` / element `text` | 100,000 / 1,000,000 characters |
| Execution | 30 s |

| Condition | Error |
|---|---|
| Invalid JSON or schema, duplicate key or id, non-finite number, lone surrogate, item limit, parameters | `invalid_input` (400) |
| Request over 8 MiB | `upload_too_large` (413) |
| Not `application/json` | `unsupported_media_type` (415) |
| Result off its schema / unexpected failure | `provider_output_invalid` / `provider_execution_failed` (502) |
| docstruct off the pinned release | `provider_unavailable` (503) |
| Time budget | `provider_timeout` (504) |
| Cancellation | `operation_cancelled` (409) |

No result is ever partial.

The 30 s budget is checked between pages and pictures and after execution.
docstruct's functions cannot be interrupted, so a request inside every limit can
still occupy a worker far past the budget before it returns `provider_timeout`.
The known case is `collapse_repetition=true` with a description that repeats a
word its sources repeat too: the cost grows with the product of both lengths
(about 17 s for 100 description tokens against a 100,000-token source). Many
fragments against a very long description are also costly. Send
`collapse_repetition=false` when the collapse is not needed, and treat this
capability as one for trusted callers until docstruct bounds that cost.
