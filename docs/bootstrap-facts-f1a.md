# Bootstrap facts F1a: private final-snapshot composition

This is the Toolbox producer preparation for
[Core #804](https://github.com/A11yDevs/acessilia/issues/804), following
[Core PR #1104](https://github.com/A11yDevs/acessilia/pull/1104), merged at
`bfeff85f5f78ed5e32cb54f799ab39b152d280f4`. The Toolbox base is develop
`5438573181f747e421bb681f48f0180e5904bc36`.

`acessilia_toolbox.operations.bootstrap_facts` exposes two **internal Python
entry points**, `compose_bootstrap_facts` and `verify_bootstrap_facts`. No REST,
MCP, provider, capability, executor, extraction parameter or public output schema
is registered or changed. A separate authorized integration and activation is
required. This increment does not complete F1a or retire Core's existing paths.

Its reading-order and heading-gap steps are also used by the public
[`document.structure.arrange@1`](structure-arrange.md), which runs routing, slide
structure and facts in one call. This private composition remains unpublished.

## Ownership and execution boundary

The composition calls the unchanged, hash-pinned Docstruct library locally. It was
first published with Docstruct 0.6.0, the version the examples below show; a result
names the version pinned when it was produced (`DOCSTRUCT_VERSION`, now 0.6.7):

| Fact | Algorithm | Result |
| --- | --- | --- |
| Structural identity | `fusion.payload.normalize_element_ids` | Usable unique element ids and checked page membership |
| Optional refined order | `geometry.order_reading_items` and `reading_role` | Every final element id exactly once; ranks start at 1; page membership follows the new order |
| Heading gaps | `sections.find_heading_gaps` | Final heading/title ids with previous/current levels, including an explicit empty list |

The Toolbox owns this bounded document computation under accepted
[ADR-0032](https://github.com/A11yDevs/acessilia/blob/bfeff85f5f78ed5e32cb54f799ab39b152d280f4/docs/adr/0032-toolbox-runtime-library-placement.md).
Core retains admission, page scope, route selection, fusion adoption, logical
manifest/source identities, goals, observations/obligations and costs. The
composition accepts only the structural `pages`/`elements` slice, never a complete
logical ProcessingManifest. It does not perform extraction, split slides,
structure presentations, choose routes, or adopt a fused candidate. The bootstrap
boundary in [#735](https://github.com/A11yDevs/acessilia/issues/735) and
[#1068](https://github.com/A11yDevs/acessilia/issues/1068) remains unchanged.
[ADR-0026](https://github.com/A11yDevs/acessilia/blob/bfeff85f5f78ed5e32cb54f799ab39b152d280f4/docs/adr/0026-strict-canonical-export-gate.md)'s
canonical export gate is separate and remains untouched.

## Request and response

The input is bounded strict UTF-8 JSON bytes:

```json
{
  "contract": "bootstrap-facts@1",
  "context": {
    "document_id": "caller-document-id",
    "revision": "caller-context-r1",
    "input_digest": "sha256:<digest of the complete structure below>",
    "stage": "final-elements",
    "page_routing": "not-requested",
    "presentation": "not-requested"
  },
  "refine_reading_order": false,
  "structure": {"pages": [], "elements": []}
}
```

The caller supplies document/context identity; this operation does not create a
Core logical identity. `page_routing` and `presentation` each require either
`not-requested` or `complete`. Pending work, an earlier stage, unknown options,
and a mismatched input digest refuse before document computation. These flags
are explicit caller assertions, not evidence that an upstream algorithm ran.
The caller must actually finish routing, slide splitting **and** presentation
structuring before constructing the request. In particular, presentation
structuring can insert/remove headings and pictures after splitting.

The result is immutable JSON bytes:

```json
{
  "contract": "bootstrap-facts@1",
  "binding": {
    "request_fingerprint": "sha256:<request and execution versions>",
    "structure_digest": "sha256:<returned document>",
    "versions": {"composition": "bootstrap-facts/1.0.0", "docstruct": "0.6.0"}
  },
  "document": {"pages": [], "elements": []},
  "bootstrap_facts": {
    "version": 1,
    "structural_identity": {"ids_normalized": true, "algorithm_version": "docstruct-0.6.0"},
    "heading_gaps": []
  }
}
```

For a nonempty request with `refine_reading_order=true`, facts also contain
`reading_order: {"element_ids": ["..."], "algorithm_version": "docstruct-0.6.0"}`.
The empty-document case omits reading order because Core's v1 reader rejects an
empty ordering list. Heading gaps are computed **after** the requested order is
applied; titles always contribute level 1, matching Core. The first provenance
box, including its coordinate origin, supplies geometry exactly as Core does.

Both structural output and facts must be consumed together. Replacing only the
facts while keeping the old document is invalid. Missing/non-string/empty ids
follow Docstruct's deterministic page-scoped normalization, including parent
remapping. Existing ids, content, metadata, provenance, and parent references are
preserved. Complete ids with inconsistent page membership refuse rather than
claiming normalization that Docstruct did not perform. The operation supports
empty/element-only fragments; page descriptors, when supplied, must list their
elements in the array's order. This is a deliberately narrow internal contract,
not a new restriction on existing public extraction responses.

Limits: request 4 MiB, response 8 MiB, JSON depth 32, 20,000 elements and 2,000
pages. Duplicate keys, nonfinite numbers, unpaired surrogates, invalid structural
fields/references and duplicate ids refuse with `bootstrap_facts_invalid` (422).
Context/result mismatches use `bootstrap_facts_binding_mismatch` (409). Diagnostics
exclude document values. Optional cancellation checks run before parsing, before
ordering, and before returning; exceptions propagate, with no retry or fallback.
They do not preempt a synchronous Docstruct call. Count limits are not a measured
latency guarantee.

## Cache, resume and correlation

`digest(value)` uses Toolbox's sorted-key, compact, finite UTF-8 JSON encoding,
without Unicode normalization. It is not RFC 8785. Request fingerprints include
the entire structural input, caller document/revision, stage/routing/presentation
flags, refined-order option, composition revision and Docstruct version. Content
or geometry changes invalidate results even if ids remain identical.

The caller retains the result bytes and their `fingerprint_bytes(result)` over a
trusted execution channel. `verify_bootstrap_facts(result,
request_payload=current_request, trusted_result_digest=retained_digest)` checks
that retained identity, current request/version linkage, output structure digest,
page/parent invariants, exact refined ordering, and known heading ids/levels.
It does not run normalization, reading-order or heading-gap algorithms. Unknown,
nonheading, duplicate or wrong-level heading targets refuse before projection.
Hashes ensure contextual integrity relative to the trusted retained digest;
they are not executor attestation and cannot authenticate a digest obtained from
the same untrusted response. Verification returns a fresh decoded mapping.

There is no cache/checkpoint storage, operation registry, asynchronous lifecycle,
artifact publication or durable recovery implementation in this module. A
caller decides retention and authorization for each logical consumption.
Absent/corrupt/incompatible retained results refuse; the composition does not
silently extract again, choose an alternative provider or fall back locally.

## Core review findings and activation prerequisites

The technical review
[#6225633444](https://github.com/A11yDevs/acessilia/pull/1104#pullrequestreview-6225633444)
and subsequent architectural review distinguish this preparation from activation:

| Finding | Producer disposition | Remaining consumer work |
| --- | --- | --- |
| RV-01: slide/routing mutations stale facts | Compute from final snapshots; bind all content/context; stale pre-split/pre-route fixtures refuse. Actual slide/routing differentials also run. | Core currently reads facts before layout mutations and forwards the primary facts through routing. Integrate this composition at the finalization seam, or invalidate and recompute facts there, before public activation. The current Core API does not call this private composition. |
| RV-02: dangling heading targets | Generated gaps refer to final heading ids; verifier rejects unknown/nonheading/duplicate/wrong-level targets. | The Core v1 parser alone is permissive and does not run this verifier. Wire equivalent correlation before projecting external facts; producer validation cannot secure arbitrary consumer inputs. |
| RV-03: incomplete differential oracle | Optional checker compares complete manifests in default/refined/finalized presentation/routed configurations with retired Core calls forbidden. | Qualify the activated extraction/SDK path and supported historical/provider corpus. |
| RV-04/RV-05: invalid ACP envelope/provenance | This delivery validates its own exact report payload against the shared protocol. | No retrospective edit of PR #1104's history is included. |
| RV-06: rescue recomputes heading gaps | Explicitly preserved residual Core F2 debt: `pipeline/handlers/rescue.py` calls `_derive_processing_needs` without facts. | Migrate and qualify rescue separately; no universal retirement claim. |

Further decisions: public capability/parameter and SDK binding; where routing
and presentation finalization execute; historical checkpoint compatibility and
rollback; supported providers/layout combinations and operational limits. These
require owner agreement and separate activation authority. F1b/F2 fusion
composition, paused Toolbox PR #261, issue/Project state changes and merges are
outside this delivery.

## Validation

`tests/fixtures/bootstrap_facts/{positive,negative}.json` are synthetic,
hand-authored independent identity/order/gap oracles. Focused tests cover default
and optional layouts, final split/routed snapshots, cache and file checkpoint
restore with retired calls forbidden, stale revisions/options/content, malformed
JSON/structures, cancellation and bounds. No live provider or private corpus is
claimed.

The optional `scripts/check_bootstrap_facts_core.py` accepts separately prepared
Core/SDK source paths and dependencies. It checks the Git blob identities of
the consumer builder/parser against the merged Core revision before importing
them. Run it in the Toolbox environment:

```sh
python scripts/check_bootstrap_facts_core.py \
  --core-source /path/to/pinned/core/src \
  --sdk-source /path/to/sdk/src \
  --core-dependencies /optional/core/site-packages
```

It compares complete manifests, including observations/obligations and summary,
against Core's local computation. The slide case runs Core's real split and
presentation passes first, then passes their final slice to this composition;
the routed case runs Docstruct's real page routing. Facts-present builds forbid
all three retired computations. This is an offline integration-seam check with
synthetic extraction envelopes, not a live public extraction/SDK rollout.
