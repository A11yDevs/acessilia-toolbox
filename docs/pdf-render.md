# Page rendering (`pdf.render`)

> A Brazilian Portuguese translation is available in [pdf-render.pt-br.md](pdf-render.pt-br.md).

`pdf.render` turns one page of a document into a PNG image. The provider is
`pymupdf-pdf` (PyMuPDF, in-process). Three versions of the contract are
published side by side.

| | Version 1 | Version 2 | Version 3 (latest) |
|---|---|---|---|
| Inputs | PDF | PDF, PNG, JPEG | PDF, PNG, JPEG |
| Parameters | `page_number`, `dpi` | `page_number`, `dpi`, `max_side`, `clip` | those, plus `shrink_to`, or `raw_clip` with `clip_min_side` and `clip_policy`, and the render status |
| Result | `artifact/image@1`, PNG inline as base64 | `artifact/image@2`, PNG stored as an artifact (`by_reference`) | `artifact/image@3`: the same image fields plus `applied`, `no_op_reason`, `clip_used` and `binding`; PNG stored as an artifact (`by_reference`) |
| Selection | explicit `version=1` only | explicit `version=2` only | default when no version is given |

Versions 1 and 2 stay executable through REST (`version=1|2`) and the CLI
(`--capability-version 1|2`) while clients migrate, and neither is changed by
version 3. MCP tools, which take no version, and PDDL actions expose only
version 3. The catalogue flags version 3 with `latest: true` (see
[api.md](api.md#capability-versions)).

## Version 3

Version 3 is an additive revision: it keeps the version 2 request surface and
adds one transform group at a time plus the execution status of the result.
Clients that depend on the strict `artifact/image@2` document keep asking for
`version=2`.

### Parameters

| Name | Type | Default | Meaning |
|---|---|---|---|
| `page_number` | integer ≥ 1 | `1` | 1-based page. A PNG or JPEG input has exactly one page. |
| `dpi` | integer 1–600 | `150` | Resolution: the scale is `dpi / 72` pixels per page unit. |
| `max_side` | integer 16–10000 | none | Bound, in pixels, of the longest side of the output. When given with `dpi`, the smaller scale wins. |
| `clip` | object | whole page | Region to render, as in version 2. |
| `shrink_to` | number, 0 < `shrink_to` < 1 | none | Target scale, in pixels per page unit. The render uses it when it reduces the `dpi` scale. |
| `raw_clip` | object | none | Region to crop: `left`, `top`, `right`, `bottom` and an explicit `coord_origin` (`TOPLEFT` or `BOTTOMLEFT`). |
| `clip_min_side` | number ≥ 1 | `4` | Smallest side, in page units, the best-effort `raw_clip` crop keeps. |
| `clip_policy` | `"best_effort"` | `"best_effort"` | How an unusable `raw_clip` is handled: `best_effort` adjusts the region, never the rest of the page. |

The published `max_side` + `clip` combination stays valid and no transform
group is mandatory. Everything else is exclusive: `shrink_to` refuses
`raw_clip`, `max_side` and `clip`; `raw_clip` refuses `max_side` and `clip`.
Unknown parameter names are refused. Every refusal is a
`400 invalid_input`.

`page_number`, `dpi`, `max_side`, `clip`, page units, the rotated-page rule,
the clip semantics and the 20,000,000-pixel limit are exactly as in version 2
(below).

### `shrink_to`

`shrink_to` is a scale in pixels per page unit, and the render scale is
`min(dpi / 72, shrink_to)`. When `dpi / 72` is already within `shrink_to`,
nothing would be reduced, so **nothing is rendered**: the result is the no-op
branch and no image artifact is created. A `shrink_to` of `0.5` renders the
page at half of its natural (72 dpi) size; the no-op is reachable by asking for
a `dpi` whose scale is at or below the bound (for `shrink_to: 0.5`, any `dpi`
of 36 or less).

### `raw_clip` and `clip_policy: "best_effort"`

`raw_clip` crops without the version 2 `clip` normalization. The policy is
applied in this order: the corners are normalized, the box is converted to the
canonical top-left origin, it is intersected with the page and, when a side is
smaller than `clip_min_side`, it is grown around its centre up to that minimum
and shifted (never enlarged beyond the page) to stay on the page. A page
smaller than `clip_min_side` is its own best-effort crop.

The box is expressed in **page units of the effective page**: the origin is the
page's `CropBox` corner, so a page whose `CropBox` is inset inside its
`MediaBox` is described, clipped and reported in that frame, and coordinates
outside it are clamped to it rather than resolved on the `MediaBox`.

`clip_used` reports the accepted box back in the origin it was sent in.
Coordinates are page units carried through PyMuPDF's single-precision
rectangles, so a `BOTTOMLEFT` → `TOPLEFT` → `BOTTOMLEFT` round trip is exact to
that precision and not to `float64`; equal boxes are compared with a relative
tolerance of `1e-6`. The pixel canvas covers every pixel the accepted box
touches: at a scale of 1 the start edge is floored and the end edge is ceiled,
so a fractional region never loses a row or column.

A box that no adjustment can make renderable is refused with a single error,
`400 invalid_input` with `details.reason = "unusable_clip"` and no artifact:
a missing or non-finite coordinate, an unknown field or `coord_origin`, a box
with zero area, or a box that does not intersect the page. The whole page is
never rendered in its place, and this case is never a no-op.

### Result (`artifact/image@3`)

The result has one of two shapes.

**Applied** — a PNG was stored. It carries every `artifact/image@2` field with
its published meaning, plus:

| Field | Meaning |
|---|---|
| `applied` | `true` |
| `clip_used` | The `raw_clip` region actually accepted, in the coordinate system and `coord_origin` it was sent in. Present only when `raw_clip` was sent. |
| `binding` | `request_fingerprint` (the parameters and the versions that answered them), `input_digest` (the bytes rendered) and `versions` (composition, provider and runtime) |

**No-op** — nothing was rendered, so there is no image to retrieve. It carries
only `applied: false`, `no_op_reason` and `binding`:

| Field | Meaning |
|---|---|
| `applied` | `false` |
| `no_op_reason` | `"already_within_scale"`, the only successful no-op reason: the `dpi` scale is already within the `shrink_to` bound |
| `binding` | As above |

Do not fetch an artifact from the no-op branch: `artifact_id` and the image
metadata are absent by contract. `unusable_clip` is an error reason, never a
`no_op_reason`.

**Input limit:** version 3 accepts an effective binary payload of at most
32 MiB (33,554,432 bytes). The ceiling is inclusive and is checked **before**
the execution cache and the provider, so a warm entry cannot answer a request
the contract would refuse. Anything above it is `413` with the stable code
`payload_too_large` and `details.max_bytes`, at any size: the capability's own
ceiling is what governs a version 3 request, not the deployment's memory
budget. The deployment upload barrier stays `413 upload_too_large` and is not
replaced by it: an upload over the deployment cap is refused before any
capability sees it.

Reading the payload before the cache is scoped to **version 3 only**. The
provider serves several publications, and `pdf.split`, `pdf.render@1`,
`pdf.render@2` and `document.text.spans` keep streaming their input up to the
deployment upload cap; nothing about their transport or their accepted size
changes. Version 2 keeps `artifact/image@2` and never returns
`payload_too_large`.

Rendering stays deterministic and cacheable, and the cache key covers the
capability version, the input fingerprint and the parameters, as in version 2.

## Version 2

### Parameters

| Name | Type | Default | Meaning |
|---|---|---|---|
| `page_number` | integer ≥ 1 | `1` | 1-based page. A PNG or JPEG input has exactly one page. |
| `dpi` | integer 1–600 | `150` | Resolution: the scale is `dpi / 72` pixels per page unit. |
| `max_side` | integer 16–10000 | none | Bound, in pixels, of the longest side of the output. When given with `dpi`, the smaller scale wins. |
| `clip` | object | whole page | Region to render: `left`, `top`, `right`, `bottom` in page units, plus `origin` (`TOPLEFT`, the default, or `BOTTOMLEFT`). |

**Page units** are PDF points. For raster inputs they are the points PyMuPDF
derives from the image resolution: pixels at 72 dpi when the image declares
none. The response reports the page size in the same units.

**Rotated pages:** for a PDF page with `/Rotate`, page units are those of the
page **as rotated**, the way it is displayed. The `clip` (including the
`BOTTOMLEFT` conversion), the reported `page_width`/`page_height` and the PNG
all follow that space: a 200 × 100 page with `/Rotate 90` is 100 × 200.
Coordinates taken from the unrotated space (the `MediaBox`) clip the wrong
region.

**Clip semantics:**
- A `BOTTOMLEFT` box is converted to a top-left origin with the page height.
- Swapped corners are normalized.
- The box is intersected with the page.
- A box that does not intersect the page, or that leaves less than one unit
  in either direction, is refused.
- Unknown fields, non-numeric coordinates (numeric strings and booleans
  included), non-finite coordinates and other origins are refused.

**Limit:** a render above 20,000,000 pixels (width × height) is refused;
lower `dpi` or set `max_side`.

### Result (`artifact/image@2`)

The PNG is stored in the artifact store and fetched with
`GET /v1/artifacts/{artifact_id}`. The response `artifacts` list carries its
reference next to the JSON document. The document reports what was actually
applied:

| Field | Meaning |
|---|---|
| `artifact_id`, `media_type`, `size_bytes` | The stored PNG (`image/png`) |
| `page_number`, `page_count` | Page rendered and pages in the source |
| `page_width`, `page_height` | Page size in page units |
| `clip` | Region rendered, top-left origin, already intersected with the page (the whole page without a clip) |
| `scale`, `dpi` | Pixels per page unit, and `scale × 72` |
| `width_px`, `height_px` | PNG size in pixels |
| `source_media_type`, `source_filename` | The input |

Rendering is deterministic, idempotent and cacheable: the cache key covers the
capability version, the input fingerprint and the parameters.

## Version 1

Kept unchanged for compatibility: PDF input only, `page_number` and `dpi`, and
the PNG inline as `image_bytes_base64` (`artifact/image@1`). Request it with
`version=1`.
