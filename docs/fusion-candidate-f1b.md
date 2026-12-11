# Fusion candidate F1b: common mono/dual composition

This is the Toolbox-side preparation for
[Core #804](https://github.com/A11yDevs/acessilia/issues/804)'s F1b slice
("Mono/dual fusion"), following the merged F1a producer
[Toolbox PR #264](https://github.com/A11yDevs/acessilia-toolbox/pull/264) at
`ffd523ab7c96a270ae346674516b8a36b34c443f`. The Toolbox base is develop
`ffd523ab7c96a270ae346674516b8a36b34c443f`.

The [ACP implementation report](reports/804-f1b-acp-implementation-report.json)
records this revision's exact validation evidence and limitations.

`acessilia_toolbox.operations.fusion_candidate` exposes two **internal Python
entry points**, `compose_fusion_candidate` and `verify_fusion_candidate`,
unchanged since A11yDevs/acessilia-toolbox#266.

A later, separately authorized increment publishes this composition as the
minimal capability `document.fusion.candidate@1` (provider `docstruct-fusion`,
`transport: in_process`, the same registry and execution boundary every other
in-process provider uses — no new transport). The capability wraps
`compose_fusion_candidate` byte-for-byte: same request/result shapes, same
limits, same typed errors, same no-adoption property, now also reachable over
REST/MCP for callers that do not import Toolbox internals directly. There is
still no Core consumer for this contract (unlike F1a, which already has
merged Core PR #1104 to integrate against): `document.fusion.candidate@1`
exists in the catalogue, exactly as `document.text.guard_repetition@1` did
when it shipped ahead of its Core consumer (A11yDevs/acessilia-toolbox#194).
A separate authorized integration across Core's `toolbox_extractor`,
`pipeline/fusion`, `handlers/fusion` and the method catalog is required, and
is explicitly out of scope here. This increment does not complete F1b, adopt
fusion anywhere, or retire any existing Core local computation.

## Ownership and execution boundary

The composition calls the unchanged, hash-pinned Docstruct 0.6.0 fusion
library locally (`docstruct.fusion.payload.fuse_extraction_payloads`,
`docstruct.policy.FusionPolicy`), under accepted
[ADR-0032](https://github.com/A11yDevs/acessilia/blob/f5ee6c730158d0244be738ac91a797dc280e01b1/docs/adr/0032-toolbox-runtime-library-placement.md).
It performs no I/O, no page routing, and no adoption decision.

MG-02 of Core #804 requires separating *policy* (a Core decision) from
*technical calibration* (a Toolbox implementation detail). This composition
enforces that split structurally: the request carries only an opaque named
`strategy` (currently the single supported name `"default"`); Core never
sees or chooses an individual `FusionPolicy` field. Any other name is a
typed `fusion_candidate_strategy_unsupported` refusal before fusion runs.

Core retains: admission, page scope, the existing deterministic page-routing
behavior (`docstruct.fusion.payload.route_pages`/`apply_page_routes`, which
this composition does not call and does not change), authorized adoption of
a fusion candidate, and all logical manifest/source identities, goals,
observations and obligations. This composition never substitutes, mutates,
or replaces the primary (or already page-routed) result; it only produces a
candidate for a later, separately authorized consumption to evaluate.

## The three distinct outcomes

MG-02 asks this slice to distinguish the *primary or routed result*, the
*fused candidate*, and *adoption*:

- **Primary or routed result** — computed and owned entirely outside this
  composition (today, by Core/bootstrap's existing page-routing behavior,
  which this module neither calls nor changes). It stays authoritative.
- **Candidate** — this composition's only output. For `mode="mono"` it is a
  degenerate, explicitly degraded `status="single-source"` candidate: the
  primary artifact unchanged, with no comparative evidence (there is only
  one source). For `mode="dual"` it is `status="fused"`: the actual merged
  document from `fuse_extraction_payloads`, plus per-page `fusion_evidence`
  and `fusion_stats` describing each provider's actual contribution.
- **Adoption** — not part of this composition at all. There is no API here
  that substitutes the candidate for the primary result. MG-02 and MG-07
  require this: "Do not adopt fusion at bootstrap without explicit
  approval" and "Bootstrap computes fusion but has not adopted it."

Per-page degradation inside a successful dual fusion (one provider missing a
page the other has) is not a separate error: it shows up in that page's
`fusion_evidence` entry (e.g. `mineru_empty->docling`) while the candidate as
a whole still succeeds. Hard incompatibility — reserved for when the two
sources share **no** page at all and cannot be paired — is a typed refusal
instead (see below).

## Request and response

The input is bounded strict UTF-8 JSON bytes:

```json
{
  "contract": "fusion-candidate@1",
  "context": {
    "document_id": "caller-document-id",
    "revision": "caller-context-r1",
    "mode": "dual",
    "strategy": "default",
    "input_digest": "sha256:<digest of {primary, secondary}>"
  },
  "primary": {"provider": "docling", "structure": {"pages": [], "elements": []}},
  "secondary": {"provider": "mineru", "structure": {"pages": [], "elements": []}}
}
```

`primary`/`secondary.structure` use the same bounded `pages`/`elements`
shape as F1a's `bootstrap-facts@1`, validated the same way (unique element
ids, page/parent invariants, page membership). `mode="mono"` requires
`secondary` to be `null`; `mode="dual"` requires a `secondary` with a
**different** `provider` than `primary` (a source can never be fused with
itself). The caller supplies document/context identity; this operation does
not create a Core logical identity.

The result is immutable JSON bytes:

```json
{
  "contract": "fusion-candidate@1",
  "binding": {
    "request_fingerprint": "sha256:<request and execution versions>",
    "sources_digest": "sha256:<provider identities and content digests>",
    "candidate_digest": "sha256:<returned candidate>",
    "versions": {"composition": "fusion-candidate/1.0.0", "docstruct": "0.6.0"}
  },
  "mode": "dual",
  "sources": {
    "primary": {"provider": "docling", "digest": "sha256:..."},
    "secondary": {"provider": "mineru", "digest": "sha256:..."}
  },
  "candidate": {
    "status": "fused",
    "document": {"elements": [{"type": "paragraph", "text": "...", "reading_order": 1, "page": 0, "page_number": 1}]},
    "fusion_stats": {"...": 0},
    "fusion_evidence": {"pages": [{"page_number": 1, "stats": {"...": "..."}}]}
  }
}
```

`sources` publishes only provider identity and a content digest, not a copy
of either full input artifact, matching MG-02's "publish identities for
input artifacts, sources and configuration." Limits: request 8 MiB, response
16 MiB, JSON depth 32, 20,000 elements and 2,000 pages per source. Duplicate
keys, nonfinite numbers, unpaired surrogates, invalid structural
fields/references and duplicate ids refuse with `fusion_candidate_invalid`
or the more specific `fusion_candidate_source_corrupt` (422). Context/result
mismatches use `fusion_candidate_binding_mismatch` (409). Optional
cancellation checks run before each phase (parsing, after primary
validation, after secondary validation/fusion, before returning);
exceptions propagate uncaught, with no retry, secondary provider, or local
fallback — matching MG-06/MG-07's requirement that cancellation never
triggers an implicit alternative path, and that fusion code not swallow
cancellation behind a generic `ToolboxError` catch (Core #1003).

## Typed failures

| Error | Code | HTTP | Condition |
| --- | --- | --- | --- |
| `FusionError` | `fusion_candidate_invalid` | 422 | Malformed JSON/envelope, JSON depth above 32, request payload above 8 MiB (`MAX_BYTES`), response or retained result above 16 MiB (`MAX_RESULT_BYTES`), mono request carrying a secondary source, or an unsupported Docstruct runtime |
| `FusionSourceCorruptError` | `fusion_candidate_source_corrupt` | 422 | A source's structural payload is malformed, exceeds the 20,000-element or 2,000-page limit, or violates document invariants |
| `FusionSourceMissingError` | `fusion_candidate_source_missing` | 422 | `mode="dual"` declared but no secondary source supplied |
| `FusionSourceIncompatibleError` | `fusion_candidate_source_incompatible` | 422 | Same provider on both sides, or primary/secondary share no page to pair |
| `FusionStrategyUnsupportedError` | `fusion_candidate_strategy_unsupported` | 422 | An unapproved strategy name |
| `FusionBindingError` | `fusion_candidate_binding_mismatch` | 409 | Stale/forged cache linkage only |
| `UploadTooLargeError` *(REST / executor)* | `upload_too_large` | 413 | REST multipart upload exceeding `MAX_UPLOAD_BYTES` (200 MiB) or non-streaming payload exceeding the executor in-memory limit (`TOOLBOX_MAX_IN_MEMORY_INPUT_BYTES`, 64 MiB by default), rejected before reaching the provider (raw HTTP bodies above the 201 MiB `UploadLimitMiddleware` cap return bare `413` without a typed error code) |

Over-limit handling differs deliberately across the transport, executor, and
composition boundaries: raw HTTP bodies above `UploadLimitMiddleware`'s
201 MiB cap (`MAX_UPLOAD_BYTES + 1 MiB`) return bare HTTP `413`; multipart
uploads exceeding REST's `MAX_UPLOAD_BYTES` (200 MiB) or payloads exceeding
the executor's in-memory provider limit (`TOOLBOX_MAX_IN_MEMORY_INPUT_BYTES`,
64 MiB by default, because `docstruct-fusion` does not declare
`supports_streaming_input`) fail before provider invocation with
`upload_too_large` (`413`). Through REST and `CapabilityExecutor`, payloads
larger than 8 MiB (`MAX_BYTES`) and up to that in-memory limit (64 MiB by
default; or directly via `compose_fusion_candidate` for any payload above
8 MiB) are rejected by `compose_fusion_candidate` with
`fusion_candidate_invalid` (`422`). Serialized responses (and retained results
passed to `verify_fusion_candidate`) larger than 16 MiB (`MAX_RESULT_BYTES`)
likewise raise `fusion_candidate_invalid` (`422`). This contrasts with the text
capabilities (`docstruct-text`), which return `upload_too_large` (`413`) when
their own payload cap is exceeded.

An unsupported Docstruct runtime is a precondition failure on the request,
not a cache/identity mismatch, so it raises the base `FusionError` (422)
rather than `FusionBindingError` (409) -- matching F1a's
`bootstrap_facts._versions()`, which raises its own base
`BootstrapFactsError` for the identical condition. The two classes are
distinguished by an explicit test (`test_stale_runtime_version_is_refused`),
not only by `match=`.

Precedence is the exception: since
[#302](https://github.com/A11yDevs/acessilia-toolbox/issues/302) the request is
validated before execution, so `parse_fusion_candidate` runs the envelope,
digest, strategy and source-structure checks first and the runtime version
check runs afterwards, in `compose_parsed_fusion_candidate`. An invalid request
therefore keeps its own code even when the installed Docstruct is outside the
pin: the status stays `422` -- a corrupt source and an unsupported strategy are
`422`, as is the runtime refusal -- but the code can be the request's
(`fusion_candidate_source_corrupt`, `fusion_candidate_strategy_unsupported`)
rather than the runtime's (`fusion_candidate_invalid`). A caller must branch on
the code, not on the status alone. The one request-derived class outside that
family keeps its own status: a stale binding stays
`fusion_candidate_binding_mismatch` (409). See
[error precedence](capability-model.md#pre-cache-validation).

Each has a distinct code so a caller can tell cold-start failure modes
apart, per MG-07's "distinct recovery outcomes" requirement for missing,
corrupt and incompatible retained inputs.

## Cache, resume and correlation

`digest(value)` uses Toolbox's sorted-key, compact, finite UTF-8 JSON
encoding (not RFC 8785), matching F1a. The caller retains the result bytes
and their `fingerprint_bytes(result)` over a trusted execution channel.
`verify_fusion_candidate(result, request_payload=current_request,
trusted_result_digest=retained_digest)` is the warm-cache path: it checks
retained identity, current request/context/strategy linkage, source
identity/digests, and candidate-shape invariants, but **never re-runs
`fuse_extraction_payloads`**. A cold path is simply a fresh
`compose_fusion_candidate` call. Absent/corrupt/incompatible retained
results refuse; verification does not silently re-extract, choose an
alternative provider, or fall back locally. As with F1a, hashes establish
contextual integrity relative to the trusted retained digest; they are
**not** executor attestation and cannot authenticate a digest obtained from
the same untrusted response. The inner `sources_digest`/`candidate_digest`
fields only catch an internally **inconsistent** forgery -- content changed
without recomputing the matching inner digest, which is what the negative
tests exercise. A forger capable of recomputing every digest consistently
(outer and inner alike) defeats this exactly as it defeats the outer
`fingerprint_bytes(result)` check; the real security boundary is solely the
caller's independently retained `trusted_result_digest`, never a property of
the response's own internal cross-references.

There is no cache/checkpoint storage, operation registry, asynchronous
lifecycle, artifact publication or durable recovery implementation in this
module, consistent with F1a and with Toolbox #255's separate scope.

## Known limitation: repetition guard self-reference (#992)

[Core #992](https://github.com/A11yDevs/acessilia/issues/992) documents that
`docstruct`'s repetition guard treats each provider's own text as a valid
reference for itself, so a degenerate repetition loop that reaches the
delivered candidate -- whether because the pair-selection logic picked that
provider's text, or because the two sides' blocks were never paired at all
and both survive as separate unilateral blocks -- is never cut. This
composition calls the same unchanged `fuse_extraction_payloads`/
`merge_blocks` path, so it inherits that behavior unchanged. Fixtures
`dual-repetition-primary-only`, `dual-repetition-secondary-only` and
`dual-repetition-both` in `tests/fixtures/fusion_candidate/positive.json`
characterize today's actual result for representative inputs, each noting
the specific mechanism that let its loop through; they do not assert it is
correct. Per MG-07 invariant 8 ("parity with a known defect cannot
establish correctness"), fixing #992 is explicitly left to its own PR under
the Toolbox fusion migration (#735), not this slice.

## Validation

`tests/fixtures/fusion_candidate/{positive,negative}.json` are synthetic,
hand-authored fixtures covering: a mono single-source candidate; a
two-page dual fusion with auto text-pick; a partial page-overlap case
showing per-page degradation inside a still-successful dual candidate; and
the three #992 repetition-characterization cases above. `negative.json`
drives result-substitution binding tests analogous to F1a's. Direct unit
tests cover missing/corrupt/incompatible sources, same-provider rejection,
unsupported strategy, byte/depth/count limits, a stale Docstruct runtime,
cancellation ordering, and that warm-cache verification never reaches
`fuse_extraction_payloads`. No live provider or private corpus is claimed.

Unlike F1a, there is no merged Core consumer to differential-check against
yet, so no equivalent of `scripts/check_bootstrap_facts_core.py` is included
in this increment.

`tests/unit/test_fusion_candidate_capability.py` covers the capability layer
added on top of the unchanged composition: manifest validation, discovery
and registration against `providers-config.yaml`, successful mono and dual
composition through the real `CapabilityExecutor` (all positive fixtures) and
the REST facade (mono and dual cases, matching the direct-call fixtures
structurally as parsed JSON and verifying the exact document key set),
typed-error propagation unwrapped through both the provider boundary and REST,
and a schema-level check traversing every `$defs` object schema (outside the
documented open `stats`, `fusion_stats`, and `metadata` maps) to verify
`additionalProperties: false` and the absence of adoption-shaped optional or
required properties so no adoption field can ship unnoticed.
