# Canonical preparation and export composition, version 1

This is the first Toolbox [#256](https://github.com/A11yDevs/acessilia-toolbox/issues/256)
increment, based on `develop` at `db44fae7b1faff23b40a19a9b14a7bbd9d7a80e2`.
The [ACP implementation report](reports/256-acp-implementation-report.json) records
the implementation revision, local evidence, limitations and pending acceptance.
It published an integration contract and an internal synchronous composition,
`acessilia_toolbox.operations.canonical_export.compose`. TXT and HTML are now public
as [`document.export.canonical@1`](#capability-documentexportcanonical1). DOCX and
PDF/UA are public as version 2 of their own capabilities, under `canonical-export@2`
([canonical-render.md](canonical-render.md)), and the Pandoc AST versions retain their
contracts. The Core renders its TXT and HTML files through this capability since 0.3.71.

The accepted sources are Core
[ADR-0026](https://github.com/A11yDevs/acessilia/blob/f5ee6c730158d0244be738ac91a797dc280e01b1/docs/adr/0026-strict-canonical-export-gate.md)
and [ADR-0032](https://github.com/A11yDevs/acessilia/blob/f5ee6c730158d0244be738ac91a797dc280e01b1/docs/adr/0032-toolbox-runtime-library-placement.md).
Docstruct remains independent and pinned to its 0.6.8 wheel and SHA-256
`298e32b76d76e1b16f424d4d2660dbd21a3ac97308ed4681031fcabf2031b602`.
The runtime imports neither Core nor SDK. No Docstruct algorithm is copied.

## Capability `document.export.canonical@1`

Provider `docstruct-export` 1.0.0, in process. It runs the composition below for
`txt` and `html`, verifies it, and stores two artifacts: the rendered file and the
receipt. The deployment therefore needs an artifact store.

- Request: [`canonical-export-request@1`](../schemas/canonical-export-request@1.json),
  as `application/json`, with no execution parameters. Send it inline as `file`, or
  store it first and send its `artifact_id`; both take the same path and limit.
- Result: [`canonical-export-result@1`](../schemas/canonical-export-result@1.json):
  the `source` binding, `format`, `profile`, and one reference (`artifact_id`,
  `media_type`, `size_bytes`) for `artifact` and one for `receipt`.
- Receipt: [`canonical-export-receipt@1`](../schemas/canonical-export-receipt@1.json).
  `receipt.artifact_id` is the evidence digest, the SHA-256 of the receipt bytes.

Before delivering the file, the consumer checks that `source` (document, revision
and digest), `format` and `profile` are the ones it sent, and that the downloaded
bytes hash to `artifact.artifact_id`. The receipt carries the evidence behind them.

A request for `docx` or `pdf_ua` is `invalid_input` (400) with reason
`format_not_served`; execution parameters are `invalid_input` with reason
`parameters_not_accepted`; a request over the byte limit is `payload_too_large`
(413). The remaining refusals are in
[Errors and independent fixtures](#errors-and-independent-fixtures). A refused,
failed or cancelled request returns no result or reference and is not cached, and
there is no retry.

A request refused before rendering finishes stores nothing. After that, the result
JSON, the file and the receipt are written one after the other. If a write fails, or
the request is cancelled between writes, the ones already written stay in the store
without a reference in any result. They are not removed, because artifacts are
addressed by content and an identical one may belong to another result.

The envelope and the input digest are checked before the execution cache is read;
the canonical gate runs on a miss. The cache key covers every version the receipt
records: provider, Toolbox, Docstruct, `jsonschema` and the composition revision.

### Labels

`authorization.options.labels` localizes the text the HTML page adds to the document.
All three are required when `labels` is present:

| Label | Where it appears |
|---|---|
| `table_of_contents` | Heading and accessible name of the contents list |
| `image_description` | Summary of an image's long description |
| `table_region` | Accessible name of a table without a caption; `{number}` is its position |

`{number}` is the only placeholder accepted, and at most once. When `labels` is
omitted, the page carries Docstruct's English defaults (`Contents`, `Image
description`, `Table {number}`), whatever the document language, so a caller with
non-English documents must send them. Labels with any other format are refused.
There is no title label: the schema requires a title, so Docstruct's default title
is never rendered. TXT has no label option because the Core does not localize its
only label either, the prefix of a formula without speech.

### Object markers

`authorization.options.object_markers` encloses each picture, table and formula in a
paragraph before it and one after it, for example `[image]` and `[/image]`, in the four
formats. The caller sends the word of each type, all three required, already localized:

``` json
{"image": "image", "table": "table", "math": "formula"}
```

A word is plain text of up to 64 characters. Square brackets, `$`, `\` and control,
invisible or line-break characters are refused, because the marker is printed as an
ordinary paragraph, where `$x$` would become a formula. When the option is
omitted, nothing is marked and the file has the same bytes as before.

Markers are added after the profile's filter, so an object left out of the file has none.
The receipt keeps `normalized_document` without them, and records them as a transformation
(`docstruct.export.markers.wrap_object_markers`). A document in which a marker would repeat
the id of another block, such as one that is already marked, fails with
`canonical_audit_failed`. What the filter itself leaves behind, such as a link to a hidden
block, does not fail, with or without markers.

### Profile

The profile must equal the format. The Core's `profile_name` argument admits other
pairs, but at Core `0c61c1ce` every production caller passes the format's own profile
(`txt/txt`, `html/html`, `docx/docx`, `pdf_ua/pdf_ua`), so version 1 accepts no other.

### Size limits

A request is at most 96 MiB and a receipt at most 100 MiB. Earlier increments allowed
1 and 4 MiB, then 32 and 36 MiB. The limits do not change the bytes of any export, so
the composition revision stays `canonical-export/1.1.0`. Measured on 2026-12-23 with the documents the Core's builder produces from
extractions of `acessilia-dataset` cases 006 (42 slides, 37 pictures) and 036 (5 pages):

| Document | Request | Receipt | HTML | Time |
|---|---|---|---|---|
| 036, Docling | 0.05 MB | 0.05 MB | 0.02 MB | 0.1 s |
| 006, MinerU, no embedded pictures | 0.12 MB | 0.13 MB | 0.03 MB | 0.2 s |
| 006, every picture embedded as a 160 dpi PNG crop | 16.4 MB | 16.5 MB | 16.4 MB | 2.0 s |
| The same, with the document's `metadata` | 32.9 MB | 32.9 MB | 16.4 MB | 3.0 s |

The third row is an upper bound for that case: the Core embeds a picture
(`metadata.src`, a `data:` URI) only when it inspected the region or the page. In case
006 the raw tables and one code block had to be regularized first, because both the Core
and this gate refuse the unprocessed extraction. A receipt repeats the whole normalized
document, hence its extra 4 MiB for what normalization adds.

#### Fifty scanned pages

The Core accepts 50 pages by default, and may embed each one whole. Measured with
simulated scans, not real ones: an A4 page at 160 dpi as PNG, repeated 50 times.

| Page | Request, 50 pages | Fits |
|---|---|---|
| Gray or color, clean | 56 to 58 MiB | yes |
| Gray, with scanner noise | 115 MiB | no |
| Color, with scanner noise | 162 MiB | no |
| Color photograph over the whole page | 427 MiB | no, and above the 200 MiB upload limit |

The cases that do not fit need the pictures sent by artifact reference, which is another
version of the contract. They are refused with `413`.

#### Memory and concurrency

An HTML export peaks at about 6 to 7 times its request in memory, and TXT at about 4.
Requests above 16 MiB (`LARGE_REQUEST_BYTES`) are therefore served one at a time in each
API process. The turn starts before the body is read into memory and ends when the file
and the receipt are stored, or on a cache hit, an error or a cancellation. A request that
waits keeps only its upload on disk, and may be cancelled meanwhile.

Measured on 2026-12-24 over HTTP, with the filesystem store and the cache off. The figures
are the peak resident memory of the whole API process, which starts at about 100 MiB:

| Requests of 93 MiB, HTML | Peak | Slowest |
|---|---|---|
| One | 0.8 GiB | 6 s |
| Four, distinct, at the same time | 1.4 GiB | 21 s |
| Four, with a store 3 s slower for each file | 1.2 GiB | 46 s |

**Size the host for 2 GiB in each API process.** The highest peak measured was 1.4 GiB,
with one kind of document. The Compose files set no memory limit
for the Toolbox, and the turn is not shared between processes or replicas.

Smaller requests do not take a turn. A request that waits does hold one of the
process's execution slots (`TOOLBOX_MAX_CONCURRENT_EXECUTIONS`, 4 by default), so four
large exports leave no slot for a fifth request, which gets the usual retryable `503`.
The wait does not count as execution time. A request that waits longer than the
provider's timeout is refused with `503`, and may be retried. That refusal comes after the
Toolbox admitted the call, so the SDK does not send it again by itself: in the Core, a
new job fails if the export was its TXT or HTML, and the document must be submitted again.
It takes a queue of large exports longer than the timeout (60 s by default).

The document's top-level `metadata` holds a second copy of every page, plus workflow
data that must not leave the Core. No renderer reads it, and the schema does not require
it. **The Core should leave it out**, which halves the request.

### Code inside notes and warnings

A `note` or `warning` whose `metadata.content_type` is `code` keeps its whitespace in
TXT and is rendered in `<pre><code>` in HTML. This needs Docstruct 0.6.4 or
newer; 0.6.3 rendered a paragraph and could lose tabs.

### Content that looks misread

A table with rows of different widths and a code block without indentation are exported
as they were read, in the four formats. The receipt lists each finding under `warnings`,
and the caller tells the reader: the file itself carries no warning. Until Docstruct
0.6.4 both were audit blockers. A table without a body, or with a cell that is not text,
is still refused. In TXT, a table header has lines of its own when no row below it has a
cell under every column of it.

### Table captions

The caption of a table is exported in the four formats. DOCX and PDF/UA need Docstruct
0.6.6 or newer; earlier versions left it out of both, without a warning.

## Representation, ownership and compatibility

The Toolbox owns `canonical-export@1`, revision `canonical-export/1.1.0`. Revision
1.1.0 adds the optional HTML labels and raises the size limits; a request without
labels renders the same bytes as in 1.0.0. The optional [object markers](#object-markers)
came later without a new revision: they change no file of a request that omits them, and
the receipt of one that sends them names the option and the transformation. An older
Toolbox refuses the option as an unsupported envelope.
The [request schema](../schemas/canonical-export-request@1.json) and
[receipt schema](../schemas/canonical-export-receipt@1.json) are JSON Schema
2020-12. Their schema IDs carry `1.2.0`; breaking envelope changes require a new
major contract. Version 1 currently supports only the installed Docstruct 0.6.8
combination; an incompatible runtime fails explicitly. Provenance includes the
Toolbox distribution version, composition revision, Docstruct version, schema
identity/digest, normalization/audit algorithm revisions and validation engine.
The PR report identifies the implementing Git revision.

`representation` is `docstruct-canonical-mapping`. The complete document travels
inline. Plain text, Markdown builders, enrichment services, retained-input lookup
and artifact references as input remain later increments. A caller must not send
the Core workflow manifest, goals, obligations, journal or checkpoint state.

The request names a document ID, opaque source revision and input digest. The
document ID must equal the mapping's `id`. The revision belongs to the caller;
normalization does not invent a new application revision. Its output is identified
by source identity/revision plus normalized digest and algorithm revision. Both
input and normalized document survive in the linkage; they are not interchangeable.

The Core explicitly authorizes `profile`, `options.lang`, the optional
`options.labels` (HTML only) and `options.object_markers`, and `recovery: "none"`.
The supported format/profile pairs are `txt/txt`, `html/html`, `docx/docx` and
`pdf_ua/pdf_ua`. Language must equal the normalized document's language. Unknown
options, recovery policies and mismatched format/profile pairs fail. There is no
implicit profile fallback, degradation authority, provider failover or retry.
These are a deliberately limited supported subset, not a replacement for all
current Core export configuration. The Toolbox verifies the supplied authority;
authentication and the Core's policy decision remain with their existing owners.

## Gate and failure boundaries

After strict envelope validation and input-digest binding, the order is:

1. Docstruct's existing canonical sanitizer, on a private input snapshot.
2. Existing structural/accessibility audit; blockers keep precedence.
3. Strict validation of the **entire normalized mapping** with the unchanged
   packaged Docstruct schema and an injected `jsonschema.validate` engine.
4. Check source document identity against the normalized mapping, then verify
   authorized language/profile, apply Docstruct's existing profile filter and
   validate the resulting profile. Record the actual profile definition. Then add
   the [object markers](#object-markers), when requested.
5. Serialize TXT/HTML or build a Pandoc AST for DOCX/PDF/UA and render once.
6. Bind the receipt to the resulting bytes and return both to the caller.

A malformed custom block at the root or in nested sections, including technical
content filtered from TXT/DOCX/PDF, fails before AST construction or renderer
invocation. Existing duplicate-ID audit blockers win over schema/profile failures.
The sanitizer's existing numeric-table normalization and metadata extensions stay
accepted. Schema-version strings and extra canonical fields retain the schema's
actual constraints. No canonical schema fork or additional normalization is added.

**Known schema limit:** Docstruct 0.6.8 declares `block.children` as an array without
an item schema. Its arbitrary child values therefore are not schema-invalid, even
when they look like custom blocks. This increment preserves that ADR-0026 behavior
and tests it explicitly. A stronger recursive block contract needs a Docstruct-owned
schema change and explicit compatibility approval. It is a documented exclusion in 0.3.0,
to be restricted in 0.4.0 (A11yDevs/acessilia#1106, D2).
The gate is not a claim that all schema-permitted extensions have semantic coverage.

The post-filter profile check can reject a technical paragraph nested in a basic
block's `children` for TXT/DOCX/PDF-UA: the current filter handles section-level
blocks, while profile validation also walks block children. Focused tests exercise
that refusal as `canonical_profile_invalid` before AST/rendering. This witness
uses the unchanged schema and does not resolve the Docstruct-owned RV-01 condition.

The operation never creates directories, overwrites files, stores artifacts, caches
success, publishes downloads or registers tokens. Rejection returns no receipt or
artifact, and existing artifacts remain untouched. The registered adapter runs this
composition and its verification before the executor stores anything; existing
AST-only endpoints do not acquire a canonical validation claim from this change.

Requests are strict UTF-8 JSON, at most 96 MiB and depth 64. Duplicate object keys,
nonfinite numbers and unpaired surrogates fail. Receipts are limited to 100 MiB;
normalization amplification beyond that fails explicitly (see
[Size limits](#size-limits)).

## Evidence and artifact linkage

Digests are SHA-256 with `sha256:` prefix. JSON digests use sorted object keys,
compact separators, unescaped Unicode, finite values and UTF-8, without Unicode
normalization. This is the existing Toolbox Python JSON encoding, **not RFC 8785**.
Cross-language consumers must agree number serialization before rollout; current
fixtures avoid ambiguous numeric encodings. Byte artifacts and the receipt itself
are hashed exactly as transported, without parsing/reformatting.

The receipt carries the original source binding, full normalized mapping/digest,
schema identity/digest, algorithm provenance, requested authorization, effective
profile and warnings. Transformation records bind normalized to profiled content,
profiled to marked content when there are object markers, and, for binary formats, that content to the exact AST bytes sent to the
renderer. The final renderer provider/toolchain and artifact digest/media type/size
bind those observations to the produced artifact. `source_document` is omitted
from the transport AST; the receipt retains the canonical source separately.

`ExportComposition` contains immutable receipt/artifact bytes and an evidence digest.
Before publication or delivery, call `verify_composition(request_bytes, receipt_bytes,
artifact_bytes, expected_evidence_digest=retained_digest)`. The verifier reruns
preparation/profile/AST checks, compares the complete deterministic evidence and
checks artifact bytes. TXT/HTML bytes are also recomputed. An altered normalized
mapping, source revision, profile/options, schema/algorithm record, transformation,
renderer record or artifact fails. No alternate document or artifact is authorized
by a boolean verdict.

The expected digest must be retained from the trusted execution result. Reading it
from the candidate receipt or accepting a candidate's replacement digest defeats
the boundary. This is integrity and context binding, not a digital signature or
proof against a malicious executor. Retention/authenticated transport and logical
acceptance belong to the operational/Core owners. Verification currently requires
the same supported algorithm/runtime combination; no historical evidence replay
compatibility is claimed.

## Rendering, warnings and cancellation

TXT preserves the Core `render_txt` rule: join Docstruct lines with LF, strip the
result and encode UTF-8. Its fixture is a literal byte oracle available to #643.
HTML uses Docstruct's standalone HTML serializer, with the caller's
[labels](#labels) when given.

For DOCX/PDF/UA, `pandoc_renderer(configured_existing_adapter)` reuses
`PandocDocxProvider`/`PandocPdfUaProvider` directly, with the authorized language,
and requires one binary output with verified toolchain provenance. Existing typed
sidecar errors propagate. Tests mock the HTTP transport; magic-byte checks establish
only the binary envelope, not DOCX accessibility or PDF/UA conformance.

Audit warning templates and their structured identifier parameters are preserved,
bound to the full document in the receipt and left for Core localization. An optional existing
cancellation callback is checked at entry, after preparation/before AST, and after
rendering/before return. Its typed cancellation propagates; it cannot start a retry
or return success. This does not preempt a running synchronous sidecar call. There
is no publication within this function to race with cancellation.

## Errors and independent fixtures

All new errors derive from `ToolboxError` and use its existing payload shape.
Diagnostics contain fixed messages, audit templates or bounded schema paths and
keywords; they omit input values and verbose validation exception chains.

| Code | Status | Meaning |
|---|---|---|
| `canonical_input_invalid` | 422 | Unsupported/oversized/corrupt JSON, envelope or failed normalization |
| `canonical_audit_failed` | 422 | Structural blocker or an uninspectable mapping |
| `canonical_schema_invalid` | 422 | Normalized document violates the packaged schema |
| `canonical_profile_invalid` | 422 | Authorized language/profile check fails |
| `canonical_binding_mismatch` | 409 | Source, retained evidence or artifact linkage differs |
| `canonical_renderer_invalid` | 502 | Missing/incompatible renderer, runtime, provenance, bytes or oversized receipt |

There is no automatic repair/recompute on a binding refusal. New execution requires
an explicitly repaired/re-authorized request. Existing renderer timeout,
unavailability, input-rejection and cancellation codes remain unchanged.

[Fixtures](../tests/fixtures/canonical_export/v1/manifest.json) include complete
requests, a normalized mapping, exact TXT bytes, a sample receipt, expected refusal
codes/zero-side-effect expectations and checksums. The
[Docstruct schema snapshot](../contract/canonical-export@1/docstruct-schema.json)
is an exact JSON-value copy of the pinned package schema, solely for offline
consumers. Runtime validation always reads the installed package resource.

Run `python scripts/check_canonical_export_fixtures.py` with standard Python and
`jsonschema`; it imports no ecosystem runtime or provider. It checks schemas,
fixture hashes, input/normalized/evidence/artifact linkage and schema-negative
examples. The audit-negative duplicate-ID oracle is declared in the fixture and
exercised by focused operational tests; generic JSON Schema cannot detect it.

The [test-sensitivity follow-up report](reports/256-test-sensitivity-implementation-report.json)
records RV-02–RV-05 evidence from freshly composed receipt-schema checks in all four
formats, an isolated schema-valid source-identity mismatch, the post-filter profile
refusal and typed binary renderer guard failures without retries or successful
receipts. Controlled binary bytes establish contract behavior only; real renderer
and accessibility qualification remain separate.

The `positive/varied-*` fixtures broaden that corpus to one document exercising
nine of the pinned schema's eleven `docstruct` block types (heading, paragraph,
list, table, image with and without alt-text, code, math, quote and note),
pinned the same way as the original `positive/*` set. `details` and `warning`
are accepted by `compose` and render through the real Pandoc visitor but are
not yet exercised by this corpus. `tests/unit/test_canonical_export.py` replays it
through the real, registered `PandocDocxProvider`/`PandocPdfUaProvider`
classes over a mocked sidecar HTTP transport — the same convention PRs #262
and #263 use — and asserts the resulting Pandoc AST's block sequence, the
TXT byte oracle, an HTML structural oracle and the audit warnings (missing
table header, missing alt-text) stay bound to the receipt across all four
formats. This demonstrates renderer-input coverage and compatible output
structure/content/warnings per-format; it does not run the real Pandoc/TeX
Live sidecar and is not an accessibility conformance claim.

## Remaining decisions and acceptance

For TXT and HTML, the capability identity, provider, labels and size limits are decided
above. The digest encoding (#632/#908), the SDK bindings (#639), compatibility windows,
rollout/rollback and historical retained-input recovery remain open. Future
slices must add plain-text preparation, property revalidation, real
renderer/accessibility qualification and Core differential acceptance. The Core's benchmark
Markdown is not among them: it is being retired, not moved here. Core download
authorization, delivery policy, ZIP packaging and consumer migration remain with
their owners. Issue #255 and PR #261 are outside this increment.

**This contract has no recovery:** `authorization.recovery` stays `const: "none"` in both
`canonical-export@1` schemas. PDF/UA's authorized bounded recovery is in
[`canonical-export@2`](canonical-render.md#recovery-of-refused-formulas).
