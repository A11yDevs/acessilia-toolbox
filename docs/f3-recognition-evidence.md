# F3 preparation: math/table recognition evidence and region fixtures

This is the Toolbox slice-F3 preparation for
[Core #804](https://github.com/A11yDevs/acessilia/issues/804) ("Multimodal and
math"), under the integrated plan in
[Core #735](https://github.com/A11yDevs/acessilia/issues/735) and the
reconciliation in [Core #1068](https://github.com/A11yDevs/acessilia/issues/1068).
The Toolbox base is develop `ffd523ab7c96a270ae346674516b8a36b34c443f`.

`acessilia_toolbox.operations.recognition_evidence` exposes **internal Python
entry points** only: `plan_region`, `build_math_recognition_evidence` and
`build_table_recognition_evidence`. No REST, MCP, provider, capability,
executor or public output schema is registered or changed. `math.recognize@1`
and `table.recognize@1` are unmodified, already-published, synchronous
capabilities; this module does not call either provider, does not select a
provider or version, and does not wire into the durable async lifecycle
(Toolbox PR #261, paused — untouched by this increment). This increment does
not complete F3; F4's canonical preparation (Toolbox #256) still owns the
`payload.py`/`formula_conversions.py`/`canonical_builder.py` shared-adapter
boundary, which is not changed here.

## Scope: evidence, not commitment

MG-03 of #804 asks the Toolbox to "qualify math outputs for the actual
provider and version" and to "distinguish a recognized expression, legitimate
absence, invalid output, unavailability and cancellation", while keeping PL-02
commitment ([Core #640](https://github.com/A11yDevs/acessilia/issues/640)) a
Core decision. This module builds the evidence boundary:

| Outcome | How it is represented | Reused from |
| --- | --- | --- |
| Recognized | `RecognitionEvidence(outcome="recognized", result=<validated document>)` | New: binds the existing `latex@1`/`table-candidates@1` schemas to a region/crop target |
| Legitimate absence | `RecognitionEvidence(outcome="legitimate_absence", result=None)` | New: the [Toolbox #118](https://github.com/A11yDevs/acessilia-toolbox/issues/118) "no formula in this image" case, never schema-validated |
| Invalid output | `ProviderOutputInvalidError` | Existing Toolbox error ([Toolbox #117](https://github.com/A11yDevs/acessilia-toolbox/issues/117)); raised when a "found" document fails its published schema |
| Unavailability | `ProviderUnavailableError` | Existing Toolbox error; this module does not call a provider, so it never raises this itself — a real provider adapter does |
| Cancellation | `OperationCancelledError`, via `ensure_not_cancelled` | Existing Toolbox cooperative-cancellation primitive (`core.operations`) |

Recognition evidence is deliberately **not** a durable-operation result: no
`operation_id` is retained, no cache write happens, and
`_build_evidence` *enforces* that `ExecutionProvenance.provider`/
`provider_version` carry its explicit placeholder (`candidate-pending-approval`
/ `pending-approval`), rejecting any other value, so nothing here implies a
durable logical commitment or a provider/version selection. `math.recognize@1`
"via `formula-recognizer`" remains, as stated in #735, the Core's preliminary
candidate for its own asynchronous-qualification decision (DN-06); that
decision and the real provider wiring are explicitly out of this increment's
scope.

`_build_evidence` also checks `ExecutionProvenance.capability`/
`capability_version` against the capability, following the same convention the
existing producer uses in `core.result_builder`/`core.execution_cache`: the
bare capability id (`math.recognize`, `table.recognize`) plus
`capability_version` (`1`), not the `@1`-suffixed key `RecognitionEvidence`'s
own `capability` field uses for display.

`ExecutionProvenance.cache_hit` is reused, unmodified, to let a caller
distinguish a cache hit from fresh recognition, which #735 lists as part of
"actual remote recognition" evidence. Distinguishing a crop-only execution or
a vision fallback from genuine remote recognition is provider-specific and is
deferred to the real async qualification; it is listed under known
limitations below.

## Region/crop target, revision and provenance

```json
{
  "document_id": "caller-document-id",
  "revision": "caller-context-r1",
  "page": 3,
  "bbox": [10.0, 20.0, 220.0, 120.0],
  "media_type": "image/png",
  "scale": 2.0,
  "input_digest": "sha256:<digest of the region's image bytes>"
}
```

`RegionTarget` binds a page region/crop to the document revision it was taken
from, with `bbox` validated as finite, non-negative and correctly ordered
(`left < right`, `top < bottom`) at construction. `plan_region(target,
image_bytes)` then validates the target before any recognition evidence is
built, per MG-03's requirement to separate validating `scale` from
interpreting PNG/JPEG bytes:

- `validate_scale` checks the requested transform scale alone (bounded to
  `[0.1, 8.0]`), independent of the image bytes.
- `validate_region_image_bytes` checks only the declared format's magic
  header, independent of the scale — a full decode remains the provider's job
  once a real recognition call is authorized and wired.
- `fingerprint_bytes(image_bytes) == target.input_digest` binds the plan to
  the exact bytes the caller claims, using the existing
  `core.fingerprint` helper (unchanged).

A mismatch in any of these raises the existing `pydantic.ValidationError`
(bbox/media type, at `RegionTarget` construction), `InvalidInputError` or
`UnsupportedMediaTypeError`, never a new error type. Because `RegionTarget`
and `plan_region` are capability-agnostic and accept the union of recognition
image formats (`image/png`, `image/jpeg`, `image/tiff`), `_build_evidence`
validates `plan.target.media_type` against the consuming capability's declared
`input.media_types` before building evidence: `math.recognize@1` accepts PNG,
JPEG and TIFF, whereas `table.recognize@1` accepts only PNG and JPEG and
refuses `image/tiff` with `UnsupportedMediaTypeError`. `RecognitionEvidence`
itself enforces both invariants — that `outcome="recognized"` always carries a
non-null `result` while `outcome="legitimate_absence"` never does, and that
`target.media_type` is accepted by `capability` — at direct construction as
well.

## Fixtures

`tests/fixtures/recognition_evidence/{regions,math,table}.json` are
independent, offline fixtures: tiny valid PNG, JPEG and TIFF byte samples, and
positive/negative cases for both `math.recognize@1` (`artifact/latex@1`) and
`table.recognize@1` (`artifact/table-candidates@1`) covering recognized,
legitimate absence and invalid output. The TIFF sample is accepted for
`math.recognize@1` and refused for `table.recognize@1` in unit tests.
`table.recognize@2`
([Toolbox #170](https://github.com/A11yDevs/acessilia-toolbox/issues/170)) is
a proposal, not implemented or fixtured here.

## Known limitations

- Distinguishing genuine remote recognition from a crop-only or vision-fallback
  path (per #735) is provider-specific and not covered; this module only binds
  whatever `found`/`document` a caller already obtained.
- `unavailable` is documented, not exercised end to end, because no provider
  is called here: `ProviderUnavailableError` is reused unmodified, but no code
  path in this module raises it.
- No durable operation submission, worker, recovery or cache write is
  included; see Toolbox #255/PR #261 (paused, untouched) for that scope.
- `image.page.orient@1`'s own outcome taxonomy (orientation detected vs.
  unavailable vs. cancelled) is not covered; MG-03's "image" scope addressed
  here is the shared region/crop scale-and-byte-format validation that
  `math.recognize@1`/`table.recognize@1` both need, not a new image capability.

## Open decisions

- Whether/how a future public contract exposes `legitimate_absence` as a
  distinct response shape, versus the caller inferring it from an empty
  result, is a Core/Toolbox contract decision for #632/#908, not made here.
- The eventual durable-qualification capability choice (DN-06) and any
  complementary scenario remain pending Core approval, per #735/#1068.
- `table.recognize@2`'s provider-neutral contract (#170) is unaffected and
  unscheduled by this increment.
