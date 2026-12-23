# `document.structure.arrange@1`

Arranges an extracted document structure in one deterministic call, in process
and without any model (provider `docstruct-arrange` 1.0.0). It is the Toolbox
half of the initial structure migration of
[acessilia#804](https://github.com/A11yDevs/acessilia/issues/804) (G02/G03):
after the extraction, the core no longer computes anything about the document.

- Request: [`structure-arrange-request@1`](../schemas/structure-arrange-request@1.json)
- Result: [`structure-arrange-result@1`](../schemas/structure-arrange-result@1.json)
- Media type: `application/json`. No execution parameters.

## Steps

Always in this order. Because everything happens in one call, the facts describe
the document after routing and layout
([acessilia#1106](https://github.com/A11yDevs/acessilia/issues/1106), D1).

| # | Step | When |
| --- | --- | --- |
| 1 | Pages routed to the secondary provider replace the primary's (`docstruct.fusion.payload.route_pages`) | `page_routing` is not `null` |
| 2 | Usable element ids and page membership (`normalize_element_ids`) | always |
| 3 | The equation number leaves the formula for `metadata.equation_number`; `metadata.latex_markup` records that the label was LaTeX | always |
| 4 | An element read across slides is split into one per slide | `presentation` is not `null` |
| 5 | Reading order refined and renumbered from 1 | `refine_reading_order` is `true` |
| 6 | Slide structure: deck title, one heading per slide, visual slides, figure labels | `presentation` is not `null` |
| 7 | Facts about the final result | always |

Steps 5 and 7 share their implementation with the private
[bootstrap facts](bootstrap-facts-f1a.md) composition.

## Request

Every property shown is required, `null` included; element fields follow the
structured-document model, and an element's `id` may be missing, `null` or empty.

```json
{
  "contract": "structure-arrange@1",
  "structure": {"pages": [], "elements": []},
  "page_routing": {
    "secondary_provider": "mineru",
    "secondary": {"pages": [], "elements": []},
    "page_evidence": [{"page_number": 1, "stats": {"route": "mineru"}}]
  },
  "refine_reading_order": true,
  "presentation": {
    "visual_coverage": 0.5,
    "fold_figure_labels": true,
    "file_stem": "lecture",
    "texts": {
      "heading": "Slide {number} of {total}",
      "heading_with_title": "Slide {number} of {total}: {title}"
    }
  }
}
```

- `page_evidence` is the `fusion_evidence.pages` of the comparison. A page whose
  `stats.route` is `"mineru"` goes to the secondary provider, whatever its name:
  that is the name docstruct gives the decision.
- `visual_coverage` and `fold_figure_labels` are the caller's options and have no
  default here. The other slide thresholds are part of the composition.
- `file_stem` is the file name without its extension. It titles the deck when
  the first slide has no title, so an empty or blank value is refused.
- `texts` are already translated. Only `{number}`, `{total}` and `{title}` are
  accepted, each at most once and without conversion or format specification.
  Both must carry `{number}`, so that no two slides get the same heading, and
  `heading_with_title` must also carry `{title}`.

## Result

- `document`: the final `pages` and `elements`.
- `counts`: pages, elements and elements by type.
- `facts.reading_order`: every element id in reading order.
  `facts.heading_gaps`: headings whose level breaks the hierarchy, slide
  headings included.
- `page_routing` (`null` when not requested): `routed_pages`; `missing_pages`,
  which were routed but have no secondary element and stay with the primary;
  `replaced_primary_pages`, the primary's elements as received; and
  `page_evidence` with `stats.applied` on each routed page.
- `binding`: `input_digest` over the request without `contract`, exactly as
  received; `document_digest` over `document`; `request_fingerprint`; and the
  `versions` of the composition, provider and docstruct. Digests use the
  Toolbox's canonical JSON (sorted keys, compact, UTF-8).

The result carries no observation, obligation or goal, and no manifest identity.
Deciding what the document needs stays with the caller, which must check
`input_digest` before adopting the result.

## Limits and errors

| Limit | Value |
| --- | --- |
| Request | 16 MiB |
| Pages, per structure | 2,000 |
| Elements, per structure | 20,000 |
| Elements on one slide | 4,000 |
| JSON depth | 32 |
| Execution | 30 s |

Measured on real extractions (sizes in UTF-8 JSON, time on one development
machine, request parsing included):

| Input | Request | Result | Time |
| --- | --- | --- | --- |
| `036`, 5 pages, two providers | 92 KiB | 80 KiB | 0.03 s |
| `006`, 42 slides, Docling, presentation | 804 KiB | 180 KiB | 0.12 s |
| `006`, 42 slides, two providers | 961 KiB | 860 KiB | 0.13 s |
| `002`, 369 pages, MinerU | 3.0 MiB | 3.1 MiB | 0.4 s |
| `002`, 369 pages, sent as both providers | 6.0 MiB | 4.7 MiB | 1.0 s |

`002` is the largest document of acessilia-dataset; it was extracted in nine
parts, and its two-provider row repeats the MinerU structure on both sides. The
request limit leaves about 2.6 times that size. The worst synthetic inputs took
5.1 s (20,000 elements on one page) and 4.5 s (4,000 on one slide).

| Condition | Code | HTTP |
| --- | --- | --- |
| Malformed JSON, unknown or invalid field, broken references, unsupported template | `invalid_input` | 400 |
| More than 4,000 elements on a slide (`reason: slide_too_large`) | `invalid_input` | 400 |
| An input id equal to one the slide structure assigns (`reason: reserved_element_id`) | `invalid_input` | 400 |
| Request over the byte limit | `upload_too_large` | 413 |
| Another media type | `unsupported_media_type` | 415 |
| Time budget exceeded | `provider_timeout` | 504 |
| Another docstruct release installed | `provider_unavailable` | 503 |

There is no partial result and no fallback.

## Differences from the core

The slide rules and their thresholds moved unchanged from the core's
`manifest/slides.py`. `tests/fixtures/structure_arrange/core_oracle.json` holds
72 inputs and results recorded from the core at `0c61c1ce` while its own slide
and manifest tests ran, and the result must equal every one of them. Two
differences are deliberate:

- **A reference to a removed parent is cleared.** Docling files the text inside a
  picture under that picture. When a visual slide or a merge removes the picture,
  the core left `parent_id` pointing to nothing, and refused the same manifest
  when it reloaded it from a checkpoint. This happens in case `006` extracted by
  Docling. `parent_id` becomes `null` here; nothing else differs.
- **An element id that is not a string is refused.** The core replaced it.
  `document.structure.extract@1` never returns one.

Changing a threshold or the order of the steps requires a new composition
version, which enters the execution cache key.
