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
8,000 characters and it is slow near that bound: see [Latency](#latency).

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
| With `collapse_repetition=true`: `description` plus every `scene_text` and `surrounding_text` entry | 8,000 characters in total |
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

The collapse is the known slow case. Its cost grows with the product of the
description's token count and the source token count, so doubling the input
roughly quadruples the time; 500 eight-character words cost about a second where
2,000 one-character tokens cost tens of seconds. The 8,000-character limit is
calibrated on that curve: at the limit a mixed input takes about 20 s, at 16,000
about a minute and at 32,000 about six minutes. A caller with longer input must
split it before asking for the collapse (a repetition that crosses a split is not
seen as one run), or send `false`.

Measured with docstruct 0.6.0 on one developer laptop that was also running other
work; the rows at the limit are two runs each. The expensive input is a
description that repeats a token its sources repeat at least as often:

| Total characters | Input | Collapse time |
|---|---|---|
| 8,000 (the limit) | description and one source entry, half each, one repeated word | about 1 s |
| 8,000 (the limit) | description and one source entry, half each, one-character tokens | 19.6 s and 20.9 s (13 s on a quieter host in an earlier round) |
| 8,000 (the limit) | 4,000 of description, 4,000 one-character source entries (slowest shape found) | 33.5 s and 47.2 s |
| 16,000 | half each, one-character tokens | about 1 min |
| 32,000 | half each, one-character tokens | about 6 min (344 s) |

The calibration bounds the order of magnitude, not the wall clock: the slowest
shape found passes the 30 s budget at the limit, and a slower or busier host
slows every row. Such a request still returns `provider_timeout` and no result,
because the deadline is checked after the collapse. Cancellation does not stop a
collapse already running.

Sentence removal and the residue are not bounded by the collapse limit; many
fragments against a very long description are also costly.
