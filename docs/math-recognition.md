# Math recognition (`math.recognize@2`)

`math.recognize@2` recognizes the mathematical expression in one image supplied
by artifact reference and reports it as an **outcome** with ranked candidates,
the separated equation number and the provenance that produced them. It is a
new version of the published `math.recognize@1`, not a change to it: version 1
keeps its three providers, its 300-second hint and its `artifact/latex@1`
result unchanged, and every client that still asks for it gets exactly what it
got before.

This is the Toolbox phase of
[Acessilia #1131](https://github.com/A11yDevs/acessilia/issues/1131) (C-08,
PR-B) of the accepted F2/F3 design for `#804`, following
[ADR-0032](https://github.com/A11yDevs/acessilia/blob/develop/docs/adr/0032-toolbox-runtime-library-placement.md)
for the shared algorithms,
[ADR-0035](https://github.com/A11yDevs/acessilia/blob/develop/docs/adr/0035-cancellation.md)
for cancellation and
[ADR-0040](https://github.com/A11yDevs/acessilia/blob/develop/docs/adr/0040-provider-output-validation.md)
for invalid output. Core migration is a separate later phase and out of scope
here.

## Request

Send the image to `POST /v1/capabilities/math.recognize:execute` with
`provider=rapid-latex-ocr` or `provider=pp-formulanet`, and `version=2`. Pin
`version`: a call without it resolves to the highest published version, which is now `2`, and a client
written against `artifact/latex@1` must keep asking for `version=1` (the Core
SDK always sends the contract version it was compiled against). The image
travels **by reference**: pass the `artifact_id` of a stored artifact,
ordinarily the one `pdf.render@3` returned, and the Toolbox reads it from its
own store. Do not download the render and re-upload it, and do not put image
bytes in an inline document — this version does not take one. An ordinary
multipart upload is still accepted and resolved to bytes by the execution
envelope.

The operation parameters are a closed JSON object; an unknown name is a `400`,
never ignored:

| Parameter | Type | Default | Meaning |
|---|---|---|---|
| `region_target` | object | none | The region the crop was taken from: `document_id`, `revision`, `page`, `bbox` (four finite, ordered page-unit coordinates), `scale` and `input_digest` (`sha256:<64 hex>`). Required in full when present; every field is validated. |
| `text_layer_hint` | string | none | The text-layer reading of the same region, when the caller has one. It is compared against each candidate; it is never substituted for the recognition. |
| `separate_equation_number` | boolean | `true` | Separate a trailing equation number from the reading into `equation_number.label` and `equation_number.stripped_latex`. |
| `auto_rotate` | boolean | `false` | The shared image preprocessing switch of the executor: query `image.page.orient` and rotate the crop before recognition, binding the decision into the cache key. |

`region_target.input_digest` is echoed, not verified. Deciding whether that
digest is still current for the named document revision is the caller's
correlation (`#1131` §4.4); this capability does not pretend to make it.

- Input schema: `artifact/binary@1` — raw image bytes described by the
  manifest's media types (`image/png`, `image/jpeg`, `image/tiff`); the
  descriptor is not a JSON document.
- Output schema:
  [`artifact/math-recognition-result@2`](../schemas/math-recognition-result@2.json)

## Result

```json
{
  "contract": "math-recognition@2",
  "outcome": "recognized | legitimate_absence",
  "target": {"document_id": "...", "revision": "...", "page": 3,
             "bbox": [10.0, 20.0, 210.0, 80.0], "media_type": "image/png",
             "scale": 2.0, "input_digest": "sha256:..."},
  "candidates": [{"latex": "x + y", "confidence": 0.94,
                  "text_layer_agreement": 1.0}],
  "equation_number": {"label": "1", "stripped_latex": "x + y"},
  "provenance": {"capability": "math.recognize", "capability_version": 2,
                 "provider": "rapid-latex-ocr", "provider_version": "0.1.0",
                 "docstruct_version": "0.6.0", "cache_hit": false,
                 "recognition_mode": "remote_ocr"}
}
```

Nothing in that document is invented:

- `target` appears **only** when `region_target` was supplied, and its values
  are the ones the caller sent plus the media type that was actually
  recognized.
- `candidates` are ranked by decreasing confidence. `confidence` is the
  provider's own score, or `null` when it reports none — the rapid-latex-ocr
  model reports none, and the field is not filled with a substitute.
- `text_layer_agreement` is the similarity between the candidate's visible
  symbols and `text_layer_hint`, from 0 to 1, computed with the shared
  `docstruct` comparison. It is `null` when no hint was sent or when either
  side has no visible symbol: the absence of an observation, never a
  fabricated disagreement. **Whether an agreement is high enough to accept the
  reading is the caller's threshold, not the Toolbox's**: the migrated Core
  handler keeps `FORMULA_TEXT_AGREEMENT_MIN` and the acceptance decision.
- `equation_number.label` is the number itself, without the `\tag{}` or the
  parentheses it was separated from; `stripped_latex` is the reading without
  it. Both are empty for `legitimate_absence`, and `label` is empty for a
  reading with no separable number or when separation was declined.
- `provenance.provider_version` is the version the provider reported at
  `/version`, with the configured descriptor version only as fallback. Nothing
  is hard-coded.
- `provenance.recognition_mode` is `remote_ocr` when a recognition provider
  read the image, and `cache_only` when the execution cache served the stored
  document. `cache_hit` and that mode are written by the cache layer, so a
  served document never claims it was newly recognized. `crop_only` and
  `vlm_fallback` are the caller's own execution evidence and never appear in a
  Toolbox result (`#1131` §3.3, risk R10).

## Outcomes

| Outcome | Candidates | Meaning |
|---|---|---|
| `recognized` | at least one | The region holds a formula and the candidates read it. |
| `legitimate_absence` | none | The recognition provider stated that the region holds no formula. This is a **success**, answered with HTTP `200` (A11yDevs/acessilia-toolbox#118). |

`legitimate_absence` is emitted **only** when the recognition provider makes
that statement explicitly, as `outcome: "legitimate_absence"` in its response.
An empty or missing LaTeX **without** that statement is invalid provider output
(`502 provider_output_invalid`, ADR-0040), never an inferred absence: a
provider that could not read a formula and a region that holds none are
different results, and nothing here decides between them by guessing.

### Known limitation: the shipped sidecars do not state absence

The `rapid-latex-ocr` sidecar in this repository
([`docker/math-ocr/server.py`](../docker/math-ocr/server.py)) answers `/predict`
with `latex`, `elapse` and `bbox` only, and its model exposes no token
probability. It makes no explicit statement for a formula-free crop, and a
crop it cannot read is not distinguishable from a crop that holds nothing.

Consequently, in a deployment using that sidecar:

- a formula-free region reaches the Toolbox as empty LaTeX and is refused with
  `502 provider_output_invalid`;
- `legitimate_absence` is unreachable, so Toolbox #118 stays materially open
  even though the contract publishes the outcome.

The `pp-formulanet` sidecar
([`docker/pp-formulanet/server.py`](../docker/pp-formulanet/server.py)) does not
state absence either. It answers `422 no_formula_recognized` when its model
returns no LaTeX, which has the same ambiguity, so the Toolbox reports
`502 provider_execution_failed` and never a `legitimate_absence`.

This publication deliberately does **not** guess: it maps only an explicit
provider statement and never treats an empty reading as absence. Closing the
gap belongs to the sidecar's `/predict` contract, which must carry the
explicit outcome; until it does, a caller sees `502` for a formula-free region
and must not read that as an empty formula.

## Errors

| Situation | Answer |
|---|---|
| Unknown parameter, invalid `region_target`, malformed parameter type | `400 invalid_input` |
| Media type outside `image/png`, `image/jpeg`, `image/tiff` | `415 unsupported_media_type` |
| Provider output this contract cannot interpret (empty LaTeX without the explicit statement, a contradiction between statement and content, a non-finite or out-of-range confidence) | `502 provider_output_invalid` |
| Provider reached and failed | `502 provider_execution_failed` |
| Provider unavailable | `503 provider_unavailable` |
| Operation cancelled | `409 operation_cancelled`, terminal |

Cancellation is terminal and never triggers a VLM fallback in this service
(ADR-0035); the published status is `409` with the `operation_cancelled` code,
never `499`.

## Provider and cache identity

This version is bound to two providers, both with descriptor version `0.1`:

- `rapid-latex-ocr`, whose timeout is `60` seconds, the same number as the
  version's timeout hint.
- `pp-formulanet`, whose timeout is `300` seconds, above the hint: it is a
  heavier model on CPU.

**Choose the client timeout by provider, not from the hint.**
`timeout_hint_seconds` is one number per capability version, and `60` does not
cover every provider bound here. Wait longer than the selected provider's
`timeout_seconds` in the deployment's provider configuration, with a margin:
above `60` seconds for `rapid-latex-ocr` and above `300` for `pp-formulanet` as
shipped. `GET /v1/providers` publishes each registered provider's
`timeout_seconds`. A client that gives up earlier can abandon a valid
execution.

`pp-formulanet` was added after the first publication, which bound
`rapid-latex-ocr` alone (#312), so that both can be compared under one contract
(A11yDevs/acessilia#1068). That addition changes no default.

Version 1 keeps its three providers
(`rapid-latex-ocr`, `docling-math`, `pp-formulanet`) and its own selection
unchanged. The provider registry's flat `capabilities` list is registration,
not selection policy, so a caller names the provider for this version
explicitly. `docling-math`, which version 2 does not bind, refuses it loudly
instead of returning a reading that does not fulfil the contract: it answers a
page of formulas rather than a region, so it returns `502
provider_execution_failed` naming the provider and the version.

The cache key binds the effective input, the parameters, the provider version,
its reported components and the shared `docstruct` version that ranks the
candidates and separates the equation number. Version 1 keeps exactly the
components it published, so its cache entries are untouched. `recognition_mode`
and `cache_hit` are provenance, not cache identity.

## Try it

```bash
parameters='{"region_target": {"document_id": "doc-1", "revision": "rev-7",
  "page": 3, "bbox": [10, 20, 210, 80], "scale": 2.0,
  "input_digest": "sha256:0000000000000000000000000000000000000000000000000000000000000000"}}'

curl -sS -X POST "http://localhost:8002/v1/capabilities/math.recognize:execute" \
  -H "Authorization: Bearer $TOOLBOX_API_KEY" \
  -F "artifact_id=$RENDERED_ARTIFACT_ID" \
  -F "version=2" \
  -F "provider=rapid-latex-ocr" \
  -F "parameters=$parameters"
```

Keep the provider key versioned: Core selects `math.recognize@2` through its own
`toolbox_math_recognize_v2_provider` setting, default
`rapid-latex-ocr`, while `toolbox_math_recognize_provider` remains the version 1
setting, so changing the default for one version never changes the other
(`#1131` §3.1).
