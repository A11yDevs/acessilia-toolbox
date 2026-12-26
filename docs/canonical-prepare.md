# `document.canonical.prepare@1`

Turns the accepted elements of a document into its pages and its canonical
document in one deterministic call, in process and without any model (provider
`docstruct-canonical` 1.0.0). It is the Toolbox half of the canonical assembly
migration of [acessilia#804](https://github.com/A11yDevs/acessilia/issues/804)
(task 12B of AEP-0002).

- Request: [`canonical-prepare-request@1`](../schemas/canonical-prepare-request@1.json)
- Result: [`canonical-prepare-result@1`](../schemas/canonical-prepare-result@1.json)
- Media type: `application/json`. No execution parameters.

## Two calls

The capability calls no other capability. The caller converts the formulas in
between:

1. The first request carries the structure and an empty `conversions`. The result
   already has the whole document, and `math.expressions` says what each formula
   still lacks.
2. The caller sends each missing `latex` to `math.convert@1` and
   `math.verbalize@1`, with `math.variables` as context.
3. The second request is the same one with `conversions`. A conversion that was
   refused or unavailable is left out, and stays listed in `missing`.

A document without formulas needs only the first call.

## Request

Every property is required unless said otherwise, and an unknown one is refused.

- `source`: `document_id`, `revision` and the `digest` of `structure`, which is
  computed again here and refused when it differs.
- `structure`, in one of three representations:
  - `elements`: `pages` and `elements` as the structured-document model has them.
  - `pages`: the `pages` of an earlier result, with optional plain `text`. The
    document is built from them without assembling again.
  - `text`: plain text, with paragraphs broken across lines joined first.
- `document`: `default_title`, `language`, `verbosity`, `audience` and
  `source_name`, which is a file name and never a path.
- `texts`: the sentences the assembly may add, already translated. `letterhead`
  carries `{lines}` and `scene_text` carries `{fragments}`, exactly once.
- `conversions`: `display`, `latex` and `mathml`, `speech` or both, at most one
  entry per formula and mode. The speech is used as sent, label included.
- `recorded_conversions`: the variables each existing conversion was made under.

### Element metadata

`element.metadata` is a closed list: the keys the composition reads, in
`ElementMetadata` of
[`canonical_prepare.py`](../src/acessilia_toolbox/operations/canonical_prepare.py).
Any other key is refused, so the keys that hold image bytes, crops, local paths
and error details cannot be sent. The caller keeps them and puts them back by
`manifest_element_id`.

The same holds inside the values that are returned as received:

- `table_ast` is the tree `document.table.normalize@1` answers with, closed at
  every level: table, row, cell and their `metadata`. The caller sends only
  these properties. The block's own `table_ast` follows the same shape.
- `source_ref` is a reference into the extraction, such as `#/texts/12`, or
  `/texts/12` in a block. A file path, a URL or a data URI is refused.
- `vision_failure_reason` and the `role` and `reason` of `visual_text_ownership`
  are codes such as `model_failed`, never a message.

The other strings are text, labels or identifiers, such as `text`, `raw_label`,
table cells, captions and warnings, callout titles, `artifact_nature` and the ids.
They are returned as sent and their content is not inspected, so the caller must
not put a path or an error message in them.

`negation_overlay` and `media_inspection` travel reduced to the fact that is
read, and never come back in a block.

## Result

- `document`: valid under Docstruct's canonical schema, without `metadata`,
  `technical_warnings` and `audit`, which the caller adds.
- `pages`: the assembled pages, before any conversion and so equal in both calls.
  `null` for the other two representations.
- `math.variables`: the letters the whole document uses as variables.
  `math.expressions`: each displayed formula, and each inline span once per
  document, with the `latex` to convert and what is `missing`.
- `recorded_conversions`: whether the variables change the LaTeX each one was
  made from. The caller decides whether to convert again.
- `omitted`: every element without a block, and why.
- `merged_lists`: the items each list block was made of.
- `minimal_section`: the document had no text and got one generated section.
- `binding`: `input_digest` over the request without `contract`, `result_digest`
  over the result without `binding`, `request_fingerprint` and `versions`.

Every element is in a block, in `omitted` or in `merged_lists`. This is checked
before answering, and a lost element is an error.

| `omitted.reason` | The element |
| --- | --- |
| `blank_page` | marks a page without content |
| `uninspected_page` | marks a page the extractor left without structure or text |
| `negation_overlay` | is the slash drawn over a symbol |
| `page_number` | is the printed page number |
| `letterhead_member` | was read into the letterhead |
| `scene_text` | was read into the picture it lies in |
| `empty_list_item` | is a list item without recoverable text |
| `consumed_by_list` | was used to complete a list |
| `table_caption` | is the caption of a table on the same page, now in `table_ast.caption` |
| `not_on_a_page` | is listed by no page, such as a Docling group |

`omitted` does not mean lost: `letterhead_member`, `scene_text`, `consumed_by_list` and
`table_caption` say that the text is now in another block. For `table_caption` it is
`table_ast.caption` of the table block whose `id` is the element's own `parent_id`. The
caption moves only when that link exists and the table has no other caption. A caption the
table already has counts as the same one only when the texts are equal, spaces at the ends
aside; anything less certain stays a paragraph, since a wrong title is worse than a loose one.

## Limits and errors

| Limit | Value |
| --- | --- |
| Request | 16 MiB |
| Pages | 2,000 |
| Elements | 20,000 |
| Expressions | 50,000 |
| Pictures times elements, on one page | 4,000,000 |
| JSON depth | 32 |
| Execution | 30 s |

Worst synthetic inputs, on one development machine: 6.2 s for 20,000 paragraphs
on one page, 5.6 s for 20,000 elements on 2,000 pages and 10.5 s for 200 pictures
among 19,800 paragraphs on one page. A real 599-element document takes 0.2 s.

| Condition | Code | HTTP |
| --- | --- | --- |
| Unknown or invalid field (`fields`: where the first five are, never their values) | `invalid_input` | 400 |
| Malformed JSON, broken references, unsupported template | `invalid_input` | 400 |
| `structure` differs from its digest (`reason: source_digest_mismatch`) | `invalid_input` | 400 |
| A conversion no expression uses (`reason: unused_conversion`) | `invalid_input` | 400 |
| Too many expressions (`reason: too_many_expressions`) | `invalid_input` | 400 |
| Too many pictures and elements on one page (`reason: page_too_dense`) | `invalid_input` | 400 |
| Request over the byte limit | `upload_too_large` | 413 |
| Another media type | `unsupported_media_type` | 415 |
| An element lost, or a document outside the schema | `provider_output_invalid` | 502 |
| Time budget exceeded | `provider_timeout` | 504 |
| Another docstruct release installed | `provider_unavailable` | 503 |

There is no partial result and no fallback.

## Differences from the core

The rules moved unchanged. `tests/fixtures/canonical_prepare/core_oracle.json`
holds 181 inputs and results recorded from the core at `0086bf04` (acessilia#1258) while its own tests
ran, and the result must equal every one of them, before and after the
conversions. Two inputs the core accepted are refused: a `reading_order` below 1
and a page that lists an unknown element.

Changing a rule requires a new composition version, which enters the execution
cache key.
