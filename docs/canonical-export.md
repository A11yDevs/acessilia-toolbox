# Canonical preparation and export composition, version 1

This is the first Toolbox [#256](https://github.com/A11yDevs/acessilia-toolbox/issues/256)
increment, based on `develop` at `db44fae7b1faff23b40a19a9b14a7bbd9d7a80e2`.
The [ACP implementation report](reports/256-acp-implementation-report.json) records
the implementation revision, local evidence, limitations and pending acceptance.
It publishes an integration contract and an **internal synchronous composition**,
`acessilia_toolbox.operations.canonical_export.compose`. No new REST/MCP capability
is registered and existing Pandoc AST capabilities retain their contracts. This
increment does not activate a Core consumer or establish full issue acceptance.

The accepted sources are Core
[ADR-0026](https://github.com/A11yDevs/acessilia/blob/f5ee6c730158d0244be738ac91a797dc280e01b1/docs/adr/0026-strict-canonical-export-gate.md)
and [ADR-0032](https://github.com/A11yDevs/acessilia/blob/f5ee6c730158d0244be738ac91a797dc280e01b1/docs/adr/0032-toolbox-runtime-library-placement.md).
Docstruct remains independent and pinned to its existing 0.6.0 wheel and SHA-256
`b63b809bfc1d7b1dd7072273c5dd829b00843332017415d68d6ca962ab5b4120`.
The runtime imports neither Core nor SDK. No Docstruct algorithm is copied.

## Representation, ownership and compatibility

The Toolbox owns `canonical-export@1`, revision `canonical-export/1.0.0`.
The [request schema](../schemas/canonical-export-request@1.json) and
[receipt schema](../schemas/canonical-export-receipt@1.json) are JSON Schema
2020-12. Their schema IDs carry `1.0.0`; breaking envelope changes require a new
major contract. Version 1 currently supports only the installed Docstruct 0.6.0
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

The Core explicitly authorizes `profile`, `options.lang` and `recovery: "none"`.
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
   validate the resulting profile. Record the actual profile definition.
5. Serialize TXT/HTML or build a Pandoc AST for DOCX/PDF/UA and render once.
6. Bind the receipt to the resulting bytes and return both to the caller.

A malformed custom block at the root or in nested sections, including technical
content filtered from TXT/DOCX/PDF, fails before AST construction or renderer
invocation. Existing duplicate-ID audit blockers win over schema/profile failures.
The sanitizer's existing numeric-table normalization and metadata extensions stay
accepted. Schema-version strings and extra canonical fields retain the schema's
actual constraints. No canonical schema fork or additional normalization is added.

**Known schema limit:** Docstruct 0.6.0 declares `block.children` as an array without
an item schema. Its arbitrary child values therefore are not schema-invalid, even
when they look like custom blocks. This increment preserves that ADR-0026 behavior
and tests it explicitly. A stronger recursive block contract needs a Docstruct-owned
schema change and explicit compatibility approval; this is an open acceptance gap.
The gate is not a claim that all schema-permitted extensions have semantic coverage.

The post-filter profile check can reject a technical paragraph nested in a basic
block's `children` for TXT/DOCX/PDF-UA: the current filter handles section-level
blocks, while profile validation also walks block children. Focused tests exercise
that refusal as `canonical_profile_invalid` before AST/rendering. This witness
uses the unchanged schema and does not resolve the Docstruct-owned RV-01 condition.

The operation never creates directories, overwrites files, stores artifacts, caches
success, publishes downloads or registers tokens. Rejection returns no receipt or
artifact, and existing artifacts remain untouched. A future registered adapter must
run this composition and its verification before any executor publication; existing
AST-only endpoints do not acquire a canonical validation claim from this change.

Requests are strict UTF-8 JSON, at most 1 MiB and depth 64. Duplicate object keys,
nonfinite numbers and unpaired surrogates fail. Receipts are limited to 4 MiB;
normalization amplification beyond that fails explicitly. Binary output limits
and execution budgets still require agreement before public activation.

## Evidence and artifact linkage

Digests are SHA-256 with `sha256:` prefix. JSON digests use sorted object keys,
compact separators, unescaped Unicode, finite values and UTF-8, without Unicode
normalization. This is the existing Toolbox Python JSON encoding, **not RFC 8785**.
Cross-language consumers must agree number serialization before rollout; current
fixtures avoid ambiguous numeric encodings. Byte artifacts and the receipt itself
are hashed exactly as transported, without parsing/reformatting.

The receipt carries the original source binding, full normalized mapping/digest,
schema identity/digest, algorithm provenance, requested authorization, effective
profile and warnings. Transformation records bind normalized to profiled content
and, for binary formats, profiled content to the exact AST bytes sent to the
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
HTML uses Docstruct's standalone HTML serializer. The current label defaults remain
Docstruct defaults; localized formula/HTML label options are not yet exposed.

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

Agree the envelope/revision model and digest encoding with #632/#908 and compatible
SDK bindings with #639 before public activation. Capability identity/granularity,
provider constraints, localization options, size/budget limits, schema-child policy,
compatibility windows, rollout/rollback and historical retained-input recovery remain
open. Future slices must add plain-text preparation, PDF/UA authorized bounded
recovery and property revalidation, scientific DRBench Markdown's separate historical
bypass, real renderer/accessibility qualification and Core differential acceptance.
No scientific Markdown oracle is routed through this public gate. Core download
authorization, delivery policy, ZIP packaging and consumer migration remain with
their owners. Issue #255 and PR #261 are outside this increment.

**PDF/UA authorized bounded recovery is explicitly deferred, not implemented, by
this increment.** `authorization.recovery` stays `const: "none"` in both
`canonical-export@1` schemas and the receipt's `transformations` array stays
`maxItems: 2`; binding Core's existing math-degradation recovery (see Core
[`libs/core/src/acessilia_core/export/pandoc_exporter.py`](https://github.com/A11yDevs/acessilia/blob/235f9caf378d59a8d528b0a68e59f1f55cb739bc/libs/core/src/acessilia_core/export/pandoc_exporter.py)
at `235f9caf378d59a8d528b0a68e59f1f55cb739bc`, where `_render_pdf_ua` delegates
on `ToolboxInvalidInput` to `_recover_pdf_ua_math`, a bounded bisection using
`degrade_math_to_text` with default budget `_MAX_MATH_BISECT_ATTEMPTS = 8`)
into this gate's evidence needs a backward-compatible `canonical-export@1`
revision bump (a new `recovery` enum value and a wider `transformations` bound)
and maintainer authorization, since it changes a contract already consumed by
#262/#263's fixtures. Real renderer/accessibility qualification against the
actual `pdf-ua-render` sidecar (built only via
`docker/pdf-ua-render.Dockerfile`, a heavy local operation) is likewise
deferred to a separately authorized increment; this PR's evidence uses the same
mocked-transport convention as PRs #262 and #263, not a running sidecar.
