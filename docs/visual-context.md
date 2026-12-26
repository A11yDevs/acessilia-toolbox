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
default; send `false` unless the collapse is needed. When any
entry of `scene_text` or `surrounding_text` is not empty (white space counts), its
input is bounded to 6,000 characters and it is slow near that bound. When every entry
is empty, only the 100,000 characters of `description` bound it. See
[Latency](#latency).

Collapsing is not idempotent over its own output: apply the result once and do
not send it again with `collapse_repetition=true`.

`scene_text_residue` follows docstruct's current behaviour, including the known
defect A11yDevs/acessilia#658 (a transcribed scene can drop a short fragment the
description does not carry). Fixing it changes `composition`, not the contract.

## `check_formula_reading`

What a vision model read of a formula, checked as `math.recognize@2` checks its own
reading. Input: `latex` and `text_layer`, the text the PDF holds for the formula, or
`null`.

| Field | Meaning |
|---|---|
| `latex` | The LaTeX without delimiters and without its equation number |
| `equation_number` | The number that was apart at the end, such as `2.1` for `\tag{2.1}` or `\qquad (2.1)`, or `null`. An ambiguous one stays in `latex`. |
| `text_layer_agreement` | From 0 to 1, how many visible symbols of `latex` and `text_layer` are the same. `null` without a text layer, without LaTeX, or when neither has a visible symbol. |

The number is taken out of `latex` only. When the text layer holds it too, its digits still
count and lower the score, most in a short formula: `x=y \tag{2.12}` scores 1.0 against
`x=y` and 0.67 against `x=y (2.12)`. `math.recognize@2` scores its readings the same way.
The score counts symbols, whatever their order: it is evidence, not proof that two formulas
are equal.

Whether the agreement is enough is the caller's decision. The operation was added without a
new `composition`, because it changes no other answer. An older Toolbox refuses it as
`invalid_input`.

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
| `latex` / `text_layer` | 100,000 characters each |
| With `collapse_repetition=true` and a non-empty entry in `scene_text` or `surrounding_text`: `description` plus every entry of both | 6,000 characters in total |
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

The 30 s budget is a **calibration, not a guarantee**: it is checked between
pages and pictures and between steps, and docstruct's functions cannot be
interrupted, so a call that has started runs to its end and the request only then
returns `provider_timeout`. The maintainer ratified on 2026-12-10 both this reading
of the approved 30 s execution limit for an uninterruptible call (`A7`, contract
sections 2.7 and 2.8) and the calibration framing below, including that the
boundary between 6,000 and 7,000 characters is not established by measurement. A
hard wall-clock guarantee is deferred future work: it would need an interruptible
or cheaper `collapse` in docstruct, or a bound on tokens instead of characters
since the cost follows token counts and not characters, and it is to be undertaken
only if a real consumer needs it.

### The worst case

The collapse is the slow case, and its cost grows with its two token counts. It is
only expensive when it *cannot* cut: the description repeats a token that one
source list repeats at least as often, so no candidate n-gram is collapsed and
every one of them pays a scan of the sources. Within a fixed character budget
that shape costs most when both sides hold as many tokens as possible, which means
one-character tokens, and when the description takes two thirds of the characters.
Measured at 6,000 characters, every other arrangement is cheaper:

| Arrangement of the same 6,000 characters | CPU (fastest / slowest sample) | Wall clock (same samples) |
|---|---|---|
| description one third (2,000 chars), sources 4,000 one-character `scene_text` entries | 6.38 / 10.72 s | 6.46 / 10.83 s |
| description half (3,000 chars), sources 3,000 one-character entries | 8.82 / 12.76 s | 8.96 / 12.87 s |
| **description two thirds (4,000 chars), sources 2,000 one-character entries** | **11.38 / 13.25 s** | **11.56 / 13.58 s** |
| description two thirds, the same sources in `surrounding_text` | 10.23 / 12.61 s | 10.40 / 12.70 s |
| description two thirds, sources split between `scene_text` and `surrounding_text` | the collapse cuts: 0.0065 / 0.0099 s per call | 0.0065 / 0.0116 s per call |
| description and one source entry, half each, eight-character words | 0.33 / 0.39 s | 0.33 / 0.39 s |

The last two rows say why the bound has to be on this shape: splitting the sources
between the two fields leaves no single list holding the run, so the collapse cuts
immediately, and eight-character words carry a quarter of the tokens for the same
characters. A single call of the split row is below the resolution of the two
clocks, so the harness times it as 200 calls and divides, which is where its
per-call figures come from.

### The curve

`python scripts/measure_collapse_cost.py` produces the table below with docstruct
0.6.0: one `collapse` call per sample, or a batch of 200 divided by its size where
a single call is below the resolution of the clocks, wall clock and CPU read around
the same interval, refs built as the operation builds them, rows interleaved so all
of them meet the same host conditions. CPU and wall are the fastest and the slowest sample of
each row, taken from the same run, so every wall value covers its own CPU value;
the ratio between the two was 1.00 to 1.08 over all samples above 0.05 s.

| Total characters | Description | Sources and refs | CPU (fastest / slowest) | Wall clock (same samples) |
|---|---|---|---|---|
| 4,000 | 2,666 chars, 1,333 one-character tokens | 1,334 one-character `scene_text` entries | 5.39 / 5.73 s | 5.65 / 6.18 s |
| 5,000 | 3,332 chars, 1,666 one-character tokens | 1,668 one-character `scene_text` entries | 8.98 / 9.17 s | 9.19 / 9.61 s |
| **6,000 (the limit)** | **4,000 chars, 2,000 one-character tokens** | **2,000 one-character `scene_text` entries** | **11.38 / 13.25 s** | **11.56 / 13.58 s** |
| 7,000 | 4,666 chars, 2,333 one-character tokens | 2,334 one-character `scene_text` entries | 13.12 / 18.59 s | 13.18 / 18.77 s |
| 8,000 | 5,332 chars, 2,666 one-character tokens | 2,668 one-character `scene_text` entries | 14.38 / 25.82 s | 14.42 / 26.14 s |

### How the limit is derived

The slowest sample at 6,000 characters takes 13.58 s of wall clock, well inside
the 30 s budget: the budget is 2.2 times that cost. Within that run the largest
spread the host showed between the fastest and the slowest sample of one row was
1.81 times, on the wall clock of the 8,000 row, so a repeat of the slowest 6,000
sample under the worst variation seen in the same run would take
13.58 x 1.81 = 24.6 s, still inside the budget. At 7,000 the same widening gives
34.0 s and at 8,000 47.3 s, both outside it. 6,000 is therefore the largest of the
levels measured in that run for which the slowest sample survives the run's own
variability. Where the boundary falls between 6,000 and 7,000 characters is not
resolved by these measurements, and the published value stays at 6,000 rather than
being moved on an interpolated figure. The spread grows with the level, which is
the other reason not to place the bound where the fastest sample merely looks
comfortable.

That derivation is a margin at one measured state, not a bound that any host keeps.
Run-to-run variability is larger than the within-run spread: with the same script,
the same rows and a busier machine, the slowest sample at 6,000 characters measured
18.22 s of wall clock instead of 13.58 s, and the same rows have also come out 10 to
45 percent faster than the table above. The absolute seconds are this host's on the
day of the run, and the 30 s calibration is what it is: the bound keeps the cost of
the shape finite and, on this host, inside the budget with margin, and a slower or
busier host can still return `provider_timeout`. Above the limit the cost keeps
growing: a half-and-half input of one-character tokens measured about a minute of
wall clock at 16,000 characters and 344 s at 32,000 in earlier rounds.

Such a request returns `provider_timeout` and no result, because the deadline is
checked after the collapse. Cancellation does not stop a collapse already running.

A caller with more input than the limit sends `false`. It must not drop sources it
needs, because they decide which repetition is legitimate, nor split the description: a
repetition that crosses a split is not seen as one run, and each part loses the white
space at its ends.

### A description without sources

The cost above is the scan of the sources, which each repeated n-gram pays. When
every entry of `scene_text` and `surrounding_text` is empty there is nothing to scan,
and the search for repetitions is close to linear, so the 6,000 bound does not apply and `description` keeps its
own, 100,000 characters. The last rows of `python scripts/measure_collapse_cost.py`
measure it at that size, with docstruct 0.6.8:

| 100,000 characters, no sources | Wall clock (fastest / slowest) |
|---|---|
| one loop of one token | 0.02 / 0.02 s |
| four copies of every token, one short of a cut | 0.18 / 0.18 s |
| one token of `<` | 3.29 / 3.30 s |

A single token of `<` is the slowest shape found, and it is not linear: the tag pattern
that normalizes a token scans to its end from every `<`, so its cost grows with the
square of the token.

The whole operation, from the request bytes to the result, without the cache, called
in one process on the same host:

| 100,000 characters, no sources | Alone (3 calls) | Slowest of 4 at once |
|---|---|---|
| one loop of one token | 0.04 s | 0.16 s |
| four copies of every token | 0.21 / 0.22 s | 0.95 s |
| distinct words | 0.06 / 0.07 s | 0.25 s |
| one token of `<` | 3.32 / 3.74 s | 15.2 s |

The calls share one interpreter, so concurrent ones add up: enough calls of the last
shape at once can exceed the 30 s budget and answer `provider_timeout`. As above, this
is a measurement on one host, not a guarantee.

Sentence removal and the residue are not bounded by the collapse limit; many
fragments against a very long description are also costly.
