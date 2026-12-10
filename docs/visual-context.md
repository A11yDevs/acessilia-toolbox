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

The collapse is opt-in. `collapse_repetition` is required and has no schema
default; send `false` unless the collapse is needed. Its input is bounded to
6,000 characters and it is slow near that bound: see [Latency](#latency).

Collapsing is not idempotent over its own output: apply the result once and do
not send it again with `collapse_repetition=true`.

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
| With `collapse_repetition=true`: `description` plus every `scene_text` and `surrounding_text` entry | 6,000 characters in total |
| Execution budget | 30 s |

| Condition | Error |
|---|---|
| Invalid JSON or schema, duplicate key or id, non-finite number, lone surrogate, item limit, parameters | `invalid_input` (400) |
| Collapse input over its total | `invalid_input` (400), `details.reason` = `limit_exceeded` |
| Request over 8 MiB | `upload_too_large` (413) |
| Not `application/json` | `unsupported_media_type` (415) |
| Result off its schema / unexpected failure | `provider_output_invalid` / `provider_execution_failed` (502) |
| docstruct off the pinned release | `provider_unavailable` (503) |
| Time budget | `provider_timeout` (504) |
| Cancellation | `operation_cancelled` (409) |

No result is ever partial.

## Latency

The 30 s budget is **not** a latency guarantee. It is checked between pages and
pictures and between steps, and docstruct's functions cannot be interrupted: a
call that has started runs to its end, and only then does the request return
`provider_timeout`.

The collapse is the known slow case, and its cost grows with its two token
counts: doubling both the description and the source tokens roughly quadruples
the time. The expensive shape is a description that repeats a token its sources
repeat at least as often, so the collapse cuts nothing and every candidate
n-gram pays a scan of the sources; 500 eight-character words cost less than a
second where 2,000 one-character tokens cost seconds. A caller with more input
than the limit must split it before asking for the collapse (a repetition that
crosses a split is not seen as one run), or send `false`.

Measured with docstruct 0.6.0 on one developer laptop, two runs per row, with
that expensive shape: a description of one-character tokens and one-character
`scene_text` entries. CPU time is the reproducible figure; wall clock on the same
host ran from 1 to 3 times the CPU time depending on what else the machine was
doing.

| Total characters | CPU time | Wall clock observed |
|---|---|---|
| 4,000 | 4.6 to 4.8 s | 3.6 to 5.3 s |
| 5,000 | 6.6 to 7.2 s | 7.5 s, and 13.8 to 17.1 s while the host was loaded |
| **6,000 (the limit)** | **7.8 to 8.5 s** | **8.2 to 12.3 s** |
| 7,000 | 9.8 to 10.8 s | 10.1 to 11.6 s |
| 8,000 | 14.8 to 15.2 s | 12.0 to 19.3 s, and 33.5 to 47.2 s while the host was loaded |

The limit is 6,000 because it is the largest round value whose measured CPU time
(8.5 s) stays inside the 30 s budget at the worst wall-clock factor this host
showed (3.1 times, taken from the loaded 8,000 row). At 8,000 the same factor
puts the expensive shape at 47 s, over the budget, which is why 8,000 was not
kept. The calibration is still not a guarantee: beyond a wall-clock factor of
3.5, on a slower host or with a busier one, the expensive shape at the limit can
exceed 30 s.

Such a request returns `provider_timeout` and no result, because the deadline is
checked after the collapse. Cancellation does not stop a collapse already
running.

Above the limit the same family grows steeply: earlier rounds measured a
half-and-half input of one-character tokens at 16,000 characters at about a
minute of wall clock and at 32,000 at 344 s, consistent with the same quadratic
growth, so the bound is what keeps the cost finite for a caller that cannot
wait.

Sentence removal and the residue are not bounded by the collapse limit; many
fragments against a very long description are also costly.
