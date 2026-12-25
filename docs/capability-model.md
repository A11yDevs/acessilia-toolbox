# Capability Model

## Overview

The Acessilia Toolbox exposes **capabilities** — declarative operations that
agents or users can invoke. Each capability is implemented by an external
**provider**, running in its own process. The toolbox never embeds ML runtimes
or heavy provider libraries; it communicates with them over HTTP (or S3/Redis)
and normalizes the result into a canonical format.

```
┌─────────────────────────────────────────────────┐
│               Acessilia Toolbox                  │
│                                                   │
│  capabilities/*.yaml  ──►  CapabilityRegistry    │
│  providers-config.yaml ──►  ProviderRegistry      │
│                            ADAPTERS (Python)      │
│                                                   │
│  REST / MCP / CLI                                 │
└──────┬────────────────────────────────────────────┘
       │ HTTP / S3 / Redis / in-process
       ▼
┌─────────────┐  ┌────────┐  ┌────────┐  ┌──────────────────────┐
│ docling-serve│  │ MinIO  │  │ Valkey │  │ mineru-serve (opt.)  │
└─────────────┘  └────────┘  └────────┘  └──────────────────────┘
                                         ┌──────────────────────┐
                                         │ audiveris-serve(opt.)│
                                         └──────────────────────┘
        ← external providers (docling, MinerU, Audiveris) and
          in-process pure providers (pure-chem, homr, …)
```

---

## 1. How the architecture works

### Three layers

| Layer | What it defines | Where it lives |
|---|---|---|
| **Capability** | The *what* (contract) | `capabilities/*.yaml` |
| **Provider** | The *who* (endpoint + transport) | `providers-config.yaml` |
| **Adapter** | The *how* (Python code) | `src/acessilia_toolbox/providers/` |

### Startup flow

1. `CapabilityRegistry.from_directory()` reads all `*.yaml` from `capabilities/`
2. `ProviderRegistry.from_file()` reads `providers-config.yaml` and resolves `${VAR}`
3. Each provider is matched to a Python adapter registered in `ADAPTERS`
4. `CapabilityExecutor` orchestrates: validate → resolve provider → invoke adapter → normalize → cache → return

### Naming

Use stable hierarchical identifiers:

``` text
document.structure.extract
artifact.store
artifact.retrieve
speech.synthesize
```

Provider names **must not** be embedded in capability IDs.

---

## 2. Capability contract (`capabilities/*.yaml`)

```yaml
# capabilities/document.structure.extract.yaml
id: document.structure.extract
version: 1
description: >-
  Extract the logical and visual structure of a document and normalize it into
  the canonical Acessilia structured document.

input:
  schema: artifact/document@1
  media_types:
    - application/pdf
    - image/png
    - image/jpeg
    - image/tiff

output:
  schema: artifact/structured-document@1
  media_types:
    - application/json
  by_reference: false    # binary stored in the artifact store, returned by id?

execution:
  deterministic: true    # same input → same output?
  idempotent: true       # no effect beyond the first execution if repeated?
  cacheable: true        # may be stored in cache?
  timeout_hint_seconds: 600  # expected duration; a hint, not the client's timeout
  pre_cache_validation: false  # request body checked before the cache is read?

semantics:
  requires:
    - document_available
  produces:
    - structured
    - has_ast
    - text_available

providers:
  - id: docling           # must exist in providers-config.yaml
    version: "1.32+"
```

---

## 3. Provider contract (`providers-config.yaml`)

```yaml
providers:
  - id: docling
    version: "1.32"
    transport: http       # http | s3 | redis
    endpoint: ${DOCLING_SERVE_URL}
    health_path: /health
    timeout_seconds: 600
    capabilities:
      - document.structure.extract
    media_types:
      - application/pdf
```

### Provider versions

Since #190 (`acessilia_toolbox/catalogue.py`), the provider versions are
checked when the catalogue is built. The REST app, the MCP server, the CLI
(`execute` and `dataset`), the snapshot recorder and the contract export all
check them. The listing commands do not, so they can still inspect a broken
configuration. An inconsistent configuration does not start: the
`configuration_error` names every disagreement.

Gateway mode also checks registered fixed adapter identities at startup. It
uses no capability manifests, so this check does not validate manifest version
constraints or query a remote VLM. It does not construct adapters or create an
executor, artifact store or cache.

- **Constraint grammar** of a manifest binding (`providers[].version`):
  - `1.32+` is a dotted numeric minimum;
  - `1.0.0` is a dotted numeric exact version, compared numerically (`1.0` equals `1.0.0`);
  - `1.2b` is a literal exact version, compared as text.

  Anything else (`>=1.0`, `1.0++`, `1..0`, `1.0b+`, an empty string) is a malformed constraint. It is reported whether or not the provider is registered.
- **Descriptors must state their version.** A registered provider must satisfy its binding. A descriptor without `version` (`unknown`) cannot. This is a behaviour change: a custom provider file that omitted the version of a pinned provider no longer starts.
- **Fixed implementations.** An adapter that reports a fixed version in the
  provenance (`implemented_version`) only accepts that exact descriptor text:
  `1.0` and `1.0.0` satisfy the same numeric constraint but are different
  published identities. The text-batch providers, `pure-text`, `pure-code`,
  `pure-accessibility`, `pure-chem`, `pure-media-inspect` and `homr` declare it.
  Custom files use `1.0.0` for the four pure text/code/accessibility/chemistry
  adapters, `1.1.0` for media inspection and `0.1.0` for homr.
  These identify adapter implementations; `HOMR_ADAPTER_VERSION` (`0.1.0`)
  stays distinct from the optional `homr` engine/model identity (#224),
  which `HomrProvider.versions()` reports separately under `homr.engine`
  (installed distribution metadata) and `homr.model` (memoized SHA-256
  digest of local checkpoints inside the installed `homr` package root, or
  `unknown`/`unavailable` without starting inference or downloading
  weights). Directory scanning is a conservative local approximation
  (`homr` exposes no static checkpoint manifest API): any inaccessible
  package root, enumeration error, symlinked subdirectory or weight file,
  or mid-read file mutation aborts to `unknown` so a partial digest is
  never published, and an unverified engine or model identity bypasses
  cache reuse and writes.
  All registered adapters declare an explicit `version_policy` (`fixed`,
  `verified`, or `declared`) so the executor never guesses reliability from
  arbitrary strings.
  All providers remain available; lifecycle/deprecation decisions remain #108.
  Follow the [deployment migration checklist](production-deployment.md#fixed-adapter-identity-migration)
  before promoting an image with this policy, including externally mounted files.
- **Runtime version verification and reliability policies (#210).**
  The executor distinguishes three identities: the **declared** version in
  `providers-config.yaml`, the **queried** version read from the adapter's
  existing version probe before cache lookup, and the **reported** version
  returned by the execution result. Startup never requires remote sidecars
  to be reachable and adds no new probes.
  - **Reliability classes:**
    - `fixed`: in-process adapters with `implemented_version` (`pure-*`,
      `docstruct-*`, `homr`).
    - `verified`: adapters that probe a live remote service or installed
      runtime via `reported_versions()` (`docling*`, `mineru*`, `audiveris`,
      `nougat`, `math-speech`, `pandoc-pdf-ua`, `pandoc-docx`, `verapdf`,
      `rapid-latex-ocr`, `pp-formulanet`, `teleocr`, `rapidocr-orient`,
      `edge-tts`, `piper-tts`). For `math.convert` with
      `direction=mathml-to-latex`, `MathSpeechProvider` runs in-process
      and reports `MATHML_TO_LATEX_VERSION` independently of the remote
      sidecar. For `piper-tts`, synthesis response headers
      (`X-Piper-Version`, `X-Piper-Engine`) are authoritative post-execution
      evidence compared canonically against `/version`'s `piper` and
      `engine` fields while `effective_options` binds the resolved voice and
      language into the cache key. For `rapidocr-orient`, direct
      `image.page.orient` executions probe `/version` live (uncached) before
      and after inference, while optional `auto_rotate` preprocessing retains
      TTL-memoized `versions()` so transient `/version` outages do not churn
      primary extractor caches.
    - `declared`: explicit operational policy for adapters whose backend
      interface exposes no verifiable runtime digest (`qwen3-vl-8b` /
      OpenAI-compatible VLM weights pinned by operator config, `pymupdf-pdf`,
      and `dataset-*`). Declared versions are explicitly tagged in the cache
      key (`version_trust="declared"`) and never silently presented as live
      remote verification; surfacing `version_trust` in the public
      `ExecutionProvenance` schema remains tracked in `#210` for Core/SDK
      coordination.
  - **Pre- and post-execution enforcement:** when a reliable version is
    obtained, the executor checks it against all manifest constraints for
    that provider before reading the cache and again after execution before
    caching or returning, refusing violations with `ProviderExecutionError`
    (`502`) and malformed programmatic constraints with `ConfigurationError`.
  - **Mid-flight version or component drift:** if a remote provider's
    version or any adapter's reported component/model versions (e.g.,
    Docling packages, TeleOCR `model_revision`, `homr` checkpoints, or
    Piper headers) change between pre-execution query and execution result,
    incompatible versions are refused and compatible changes skip writing
    under the pre-execution cache key while recording the post-execution
    component versions in `ExecutionProvenance.model_versions`.
  - **Unavailable or unknown probes:** when a live probe fails, returns
    stale-after-failure data (e.g., `rapidocr-orient`), or yields a blank,
    non-string, or sentinel (`unknown`/`unavailable`/`none`) value, cache
    reads and writes are bypassed and both `ExecutionProvenance.provider_version`
    and normalized `document.extractor.version` (including the stored JSON
    artifact) record `unknown` rather than presenting `descriptor.version`
    as proof. Note that during a sidecar outage this intentionally turns
    potential cache hits into live provider errors (`503`) rather than
    serving unverified cached results.
  - **Cache domain separation and rolling-deployment limits:** cache keys
    include `version_trust` (and `provider_options` for Docling/MinerU),
    isolating new verified entries from legacy pre-#210 entries (leaving old
    entries orphaned on upgrade), and `read_cached()` validates restored
    provenance versions and component versions before serving a hit. For
    sidecars queried via a separate `/version` endpoint after inference
    (such as Docling), consistency under rolling deployments or load
    balancers remains best effort until endpoints attach version metadata
    directly to inference responses.
- **Unregistered and undeclared providers.**
  - A binding whose provider is not registered, such as an optional sidecar that is off, is not checked.
  - A registered provider that implements a capability its manifest does not declare stays executable and listed, by design (`providers` versus `declared_providers`). No constraint applies to it.
- **Binding semantics and remaining limits (#210).**
  - Bindings in `ProviderRegistry.resolve()` and `contract/toolbox-contract.json`
    are **per capability id**, not per capability version, while the static
    catalogue check validates every registered provider against every
    manifest version that declares it (so incompatible constraints across
    two versions of one capability cannot share one provider descriptor).
    Whether bindings should become per capability version or constrain
    undeclared providers remains tracked in #210.
  - `contract/toolbox-contract.json` publishes provider ids, not provider
    versions or constraints (contract publication requires coordinated
    SDK/Core evolution in #210). The check guarantees only that the
    contract is never exported from an inconsistent configuration.
  - Consumers keep validating the versions they pin; the Acessilia SDK checks the provenance.

---

## 4. How to add a new capability

Simply create a YAML file in `capabilities/`. **No Python code required.**

### Example: speech synthesis capability

```yaml
# capabilities/speech.synthesize.yaml
id: speech.synthesize
version: 1
description: >-
  Convert structured document text into accessible speech audio.

input:
  schema: artifact/text@1
  media_types:
    - application/json

output:
  schema: artifact/audio@1
  media_types:
    - audio/mpeg

execution:
  deterministic: false
  idempotent: false
  cacheable: true
  timeout_hint_seconds: 120

semantics:
  requires:
    - structured
    - text_available
  produces:
    - audio_available

providers:
  - id: tts-service
```

The toolbox now exposes the capability via REST (`GET /v1/capabilities/speech.synthesize`)
and MCP. Trying to execute it without a provider returns a clear error:
"no provider implements speech.synthesize".

### Regenerate the published contract

Adding, versioning or removing a capability or a provider changes the
contract that consumers check against. Regenerate it in the same pull request:

```bash
python scripts/export_contract.py
```

It rewrites `contract/toolbox-contract.json` from `capabilities/` and
`providers-config.yaml`. In each capability entry, `providers` lists the
providers registered for the capability id, not for a specific version.

#### Published binding data

Each capability entry also carries the version's `input`, `output` and
`execution` blocks, with the public field names (`schema`) and every default
filled in. `GET /v1/capabilities`, `GET /v1/capabilities/{id}` and the MCP
resource `acessilia://capabilities` publish the same blocks, from the same
projection (`CapabilityManifest.binding_data`), and
`tests/unit/test_binding_data.py` checks that the three agree for every
version. In the REST catalogue, the older flat fields keep their meaning:
`media_types` is the **input** media types, and `input_schema`,
`output_schema`, `deterministic` and `cacheable` repeat the blocks.

What each field promises:

| Field | Promise |
|---|---|
| `execution.idempotent` | Repeating the same operation has no effect beyond the first execution. It is neither determinism nor cacheability: `dataset.sync` is idempotent, not deterministic and not cacheable. Publishing it implements no deduplication and no exactly-once execution. |
| `execution.deterministic` | The same logical input, parameters, provider implementation and effective configuration give the same logical output. Request ids, timestamps and durations are operational provenance, outside this promise. |
| `execution.cacheable` | The Toolbox may reuse a previous successful result with the same execution cache key. This permission does not imply determinism. |
| `execution.timeout_hint_seconds` | The expected duration. A hint for clients, not a timeout they must use. |
| `execution.pre_cache_validation` | The request body has a contract that every provider of the version validates before the execution cache is read, so a cached result is never returned for a request the current contract rejects. Omitting it publishes `false`, which promises nothing about when the body is checked: a warm entry may answer a request the current contract would reject. See [Pre-cache validation](#pre-cache-validation). |
| `output.by_reference` | The result is a binary in the artifact store, returned by id. |
| `output.media_types` | For a by-reference output, the media types of the referenced binary (`pdf.render@2`: `image/png`). |

Execution flags describe the public capability across its supported providers,
not the behavior of a preferred deployment. Authors must use the weakest
guarantee that all supported implementations and accepted inputs can keep.
Idempotency concerns repeated effects, not identical returned bytes: producing
another immutable result is distinct from repeating a user-facing workflow or
another semantic side effect. The flags neither authorize retries nor implement
deduplication; Core and SDK own recovery decisions.

The execution cache key includes capability id/version, provider id/version,
the effective input fingerprint, parameters, component/model versions, filename,
media type, language and preprocessing. It is distinct from
[operation identity](operation-identity.md), which binds retries and includes
`no_cache`. On cacheable capabilities, `no_cache` skips execution-cache reads;
a successful execution still writes its result. It does not disable adapter
caches or force an uncached upstream response.

`execution.cacheable` governs the executor cache only. DatasetAdapter separately
keeps five-minute metadata entries for `list`, `describe`, `list_splits` and
`list_items`; `get_item` has no adapter metadata cache. Optional artifact
mirroring can reuse a stored reference for seven days. These TTL policies do
not establish determinism or a consistent snapshot across queries to a moving
revision. They remain unchanged here, including when `no_cache` is true.

Decisions for artifact, dataset and audio capabilities (#197):

- `artifact.store@1` keeps `(deterministic=true, idempotent=true, cacheable=false)`.
  Since #145, the identifier is the content digest; repeated bytes do not mint
  unrelated ids. Storage availability, first-writer metadata and operational
  provenance remain outside content identity. A cache hit cannot substitute for
  ensuring that the content is stored now.
- `artifact.retrieve@1` keeps `(true, true, false)`. The content digest identifies
  immutable bytes, but each read must check the store's present availability.
  The dedicated artifact routes execute storage operations directly; the
  manifest does not add a byte cache to those routes.
- `dataset.list@1` and `dataset.describe@1` keep `(true, true, false)`. Both
  GitHub and Hugging Face build them from local dataset definitions, including
  a requested revision override, without querying mutable remote content.
  Their guarantee assumes unchanged effective local configuration.
- `dataset.get_item@1`, `dataset.list_splits@1`, `dataset.list_items@1` and
  `dataset.get_artifact@1` use `(false, true, false)`. Their accepted revision
  may be a moving branch or the dataset default, so the same query can return
  different counts, listings, item references or artifact bytes. An executor
  cache entry must not freeze those lookups. Even an explicit immutable revision
  uses this capability-wide policy;
  #141/PR #155 separately implements immutable Dataset reference resolution.
- `audio.synthesize@1` changes to `(false, true, true)`. The capability accepts
  neural synthesis implementations without a byte-reproducibility guarantee.
  Reusing one successful synthesis is permitted, and `no_cache` bypasses reads
  when a caller needs a fresh attempt. Outputs still travel as artifact
  references, and cache reuse still checks referenced artifact availability.
- `timeout_hint_seconds` remains an unpinned tuning hint in the execution-flag
  table. The binding-data tests still check that its actual value is published
  consistently in the static contract, REST and MCP. Changing it does not change
  determinism, idempotency, cache permission or a client's deadline.

These compatible v1 corrections make advertised guarantees match existing
implementations; they add no input requirement or result-shape change. The
manifest, generated contract and pinned flag table change together; consumers
must refresh their contract snapshot. The Core/SDK currently use idempotency
for retry/failover and do not use these determinism/cacheability flags to make
planning or cache decisions; idempotency remains unchanged. Clients requiring
the previous stronger guarantees must migrate to an explicitly enforced
contract before relying on them; retaining an old flag does not make a moving
revision or neural implementation reproducible. Performance can change when
executor reuse is removed. In particular, previously cached
`dataset.get_item` successes are bypassed by the executor's `cacheable=false`
check, including entries written before this correction.

The cross-component decision, v1 compatibility rationale and coordinated
consumer snapshot migration are recorded in
[ADR-0039](https://github.com/A11yDevs/acessilia/blob/48f5150948b5b6c852c064ccc4bf26ee172564e4/docs/adr/0039-capability-execution-guarantees.md).
Its companion Core PR and this Toolbox PR must be reviewed together before
integration/release; the consumer snapshot is captured from the final immutable
Toolbox commit rather than inferred from a green idempotency-only checker.

The contract's `schema_refs` lists every schema reference the manifests and
dedicated dataset route bindings use, input and output, with what it points at:

| `status` | Meaning |
|---|---|
| `published` | `file` names the JSON Schema in `schemas/`. |
| `descriptor` | How the data travels, not a JSON document: raw bytes, an uploaded file, request parameters. |
| `external` | A JSON format defined outside the Toolbox (Pandoc's AST). |
| `unpublished` | A JSON document the Toolbox produces or reads whose schema is not written yet. |

The non-published references are classified in
`src/acessilia_toolbox/core/schema_refs.py`, each with its reason.
`tests/unit/test_capability_registry.py` fails when a reference has neither a
file nor a classification, and when a classified one gains a file or is no
longer used, so the `unpublished` list only shrinks.
`tests/unit/test_published_contract.py` fails while
the file is stale. The file is attached to every release, and the Acessilia
core's CI checks its SDK registry against it
([A11yDevs/acessilia#186](https://github.com/A11yDevs/acessilia/issues/186)).

---

## 5. How to add a new provider

### 5.1 Register in `providers-config.yaml`

```yaml
  - id: tts-service
    version: "1.0"
    transport: http
    endpoint: ${TTS_SERVICE_URL}
    health_path: /health
    timeout_seconds: 120
    capabilities:
      - speech.synthesize
    media_types:
      - application/json
```

### 5.2 Write the adapter

Every registered adapter must satisfy the `ProviderAdapter` byte-input contract.
The following example is a byte-only adapter for a version-1 capability. It
leaves `supports_streaming_input` unset, so the executor materializes stream
inputs within its configured memory limit before calling `execute`:

```python
# src/acessilia_toolbox/providers/tts.py
"""TTS service adapter."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime
from time import perf_counter
from typing import Any

import httpx

from acessilia_toolbox.core.errors import (
    ProviderExecutionError,
    ProviderUnavailableError,
)
from acessilia_toolbox.core.provider import ProviderDescriptor, ProviderHealth


class TTSAdapter:
    def __init__(self, descriptor: ProviderDescriptor) -> None:
        self.descriptor = descriptor
        self.base_url = (descriptor.endpoint or "").rstrip("/")

    def execute(
        self,
        capability_id: str,
        payload: bytes,
        *,
        filename: str,
        media_type: str,
        parameters: Mapping[str, Any] | None = None,
    ) -> Any:
        started_at = datetime.now(UTC)
        started_clock = perf_counter()

        try:
            with httpx.Client(
                base_url=self.base_url, timeout=self.descriptor.timeout_seconds
            ) as client:
                response = client.post(
                    "/v1/synthesize",
                    content=payload,
                    headers={"Content-Type": media_type},
                )
                response.raise_for_status()
        except httpx.RequestError as exc:
            raise ProviderUnavailableError(
                f"TTS service unreachable: {exc}", provider=self.descriptor.id
            ) from exc

        return response.content

    def versions(self) -> dict[str, str]:
        with httpx.Client(base_url=self.base_url, timeout=10.0) as client:
            resp = client.get("/version")
            resp.raise_for_status()
            return {"provider": resp.json().get("version", "unknown")}

    def health(self) -> ProviderHealth:
        checked_at = datetime.now(UTC)
        try:
            with httpx.Client(base_url=self.base_url, timeout=10.0) as client:
                resp = client.get(self.descriptor.health_path)
                resp.raise_for_status()
                return ProviderHealth(
                    provider=self.descriptor.id,
                    healthy=True,
                    version=resp.json().get("version"),
                    checked_at=checked_at,
                )
        except Exception as exc:
            return ProviderHealth(
                provider=self.descriptor.id,
                healthy=False,
                detail=f"{type(exc).__name__}: {exc}",
                checked_at=checked_at,
            )
```

#### Optional streaming and capability-version support

The protocols in `core.provider` describe the supported execution signatures:

| Protocol | `payload` accepted by `execute` | Extra keyword |
|---|---|---|
| `ProviderAdapter` | `bytes` | None |
| `StreamingProviderAdapter` | `bytes \| BinaryIO` | None |
| `VersionedProviderAdapter` | `bytes` | `capability_version: int = 1` |
| `VersionedStreamingProviderAdapter` | `bytes \| BinaryIO` | `capability_version: int = 1` |

Streaming support is additive: every adapter must still accept `bytes`.
Declare `supports_streaming_input = True` only when `execute` actually handles
both representations. Retained streams remain caller-owned and must not be
closed by the adapter. If the implementation needs complete bytes, leave the
flag unset or `False` and use the executor's bounded materialization rather
than reading the stream without a limit inside the adapter. The limit is
configured by `TOOLBOX_MAX_IN_MEMORY_INPUT_BYTES` (64 MiB by default).

Adapters registered for capability versions above 1 must accept the optional
`capability_version` keyword and implement those versions. The dispatcher passes
the selected manifest version explicitly only when it exceeds 1; version-1
calls omit the keyword. An adapter supporting both extensions must implement
the combined signature in `VersionedStreamingProviderAdapter`.

These protocols are structural: adapters do not need to inherit from them.
Only the legacy `ProviderAdapter` supports runtime `isinstance` checks, which
verify member presence rather than signatures. Optional extension protocols
are for static checking; runtime dispatch uses the streaming flag and selected
manifest rather than protocol checks.

When registering an adapter, add its factory to the appropriate typed tuples in
`tests/typing/provider_adapters.py`. The default `mypy` command checks their
signatures, while `tests/unit/test_provider_adapter_contracts.py` checks that
the classification covers `ADAPTERS`, including inherited streaming flags and
factory wrappers. See the [developer workflow](dev-workflow.md).

#### Pre-cache validation

A cache hit never reaches the provider. A rule that only the adapter's request
parser knows (a size or depth limit, a strict request DTO) must therefore be
applied before the cache is read, or a warm entry is served for a request the
contract rejects.

A capability declares that coverage mandatory with
`execution.pre_cache_validation: true`. An adapter provides it by implementing
`PreCacheValidatingAdapter` from `core.provider`:

- `pre_cache_validated`, the `(capability id, version)` pairs it validates;
- `validate_request(...)`, which parses the bytes once and returns a
  `ValidatedRequest`, or raises the capability's typed client error;
- `execute_validated(request)`, which runs the parsed request.

The executor calls `validate_request` after resolving the provider and before it
fingerprints the input, probes provider versions or touches the cache. On a miss
it calls `execute_validated` with the returned value, so the body is not parsed
again; `execute` remains for direct callers and must go through the same two
steps. It runs for `no_cache` requests too. Validation belongs to the selected
provider: providers whose request contracts differ validate differently, so the
same input can be accepted by one and refused by another.

Only rules of the request contract belong in the validator. Rules that come from
a provider's configuration or runtime stay in execution; moving one to the
validator changes what clients may send and needs a compatibility analysis.

Because the validator runs first, the error it raises wins over a fault the
provider only detects afterwards. A client error wins when `validate_request`
can reach its verdict from the request and the Toolbox's own contract code
alone. A runtime or configuration fault detected by the provider adapter is
checked afterwards, in `execute_validated`, so it surfaces only for requests
that passed validation, unless the validation verdict itself depends on the
faulty component, in which case the fault wins. Gates the executor runs before
the validator are unchanged.

The visible consequence: on a deployment whose provider dependency is unusable,
a request that is itself invalid is still judged as such. For
`document.fusion.compare@1` an invalid body against a Docstruct release outside
the pin is the request's `invalid_input` (400) or `upload_too_large` (413), and
only a valid request is `provider_unavailable` (503); see
[fusion compare](fusion-compare.md). `document.fusion.candidate@1` keeps `422`
either way, but the code can be the request's rather than the runtime's; see
[fusion candidate](fusion-candidate-f1b.md).

Validators receive bytes, and streaming is no veto. `supports_streaming_input`
describes the transport an adapter offers, not a property of a capability
version, so a streaming adapter may declare a pre-cache validator for a specific
`(capability, version)` pair, a byte ceiling for it with
`pre_cache_input_ceiling`, or both. There is no class-wide streaming-plus-validator
refusal: the executor no longer answers that combination with
`configuration_error`, and
[A11yDevs/acessilia-toolbox#306](https://github.com/A11yDevs/acessilia-toolbox/issues/306),
which tracked refusing it at startup, is superseded by the per-pair model.

The executor materializes the payload only for the declared pair, and always
before the cache is read: under this contract a streaming adapter's input is read
into memory only for a pair that declares a validator or a ceiling of its own, so
the transport and the effective accepted input of its other registrations are
untouched and the versions that keep streaming stay bounded by the deployment
upload cap. One
provider can therefore serve versions that stream alongside one whose contract
must be decided before the cache. A pair with a declared byte ceiling is bounded
by it instead: above it the refusal is `payload_too_large` (the capability's
limit) at any size, which stays distinct from the deployment's
`upload_too_large`. Without a declared ceiling the in-memory budget
`TOOLBOX_MAX_IN_MEMORY_INPUT_BYTES` applies.

A binary-content contract can also declare a `filename` keyword on
`validate_request`; the executor then passes the request's filename, which is
not part of the body and is needed when the result reports it
(`pdf.render@3`). A validator without that keyword keeps the published call and
never receives it.

An adapter whose requests need much more memory than their size can also define
`admission(capability_id, version, input_bytes, check)`, a context manager from
which it may refuse a request or make it wait. The executor enters it before the
body is read into memory and leaves it once the result is stored, on a cache hit,
an error and a cancellation too. An adapter that waits calls `check()` meanwhile,
which raises once the operation is cancelled. `document.export.canonical@1` uses
it for its [large requests](canonical-export.md#memory-and-concurrency).

An `execute_validated` that makes several calls to its runtime can declare a
`check_cancelled` keyword. The executor passes a function that raises once the
operation is cancelled. The adapter calls it only between its calls, so a
cancellation raised there also proves that no execution is still running.
[`document.export.pdf_ua@2`](canonical-render.md#recovery-of-refused-formulas) uses it.

The configuration is refused at startup when a declared capability has a
configured provider whose adapter registers no validator, or when a cacheable
capability takes an `artifact/<name>-request@N` input without declaring the
flag. The executor refuses the same gap at run time for adapters built by other
factories. Every cacheable capability is also classified in
`tests/unit/test_pre_cache_validation.py`, so a new one fails the tests until
someone decides.

A rejection logs `pre_cache_validation_rejected` on
`acessilia_toolbox.core.executor` with the capability id and version, provider,
reason code and operation id, never the input.

### 5.2b Members only the cache can answer

A cached result is served from the stored document, so a member of the published
result that only the cache can answer truthfully would otherwise be replayed
with the value the provider wrote for the execution that produced the entry.
`math.recognize@2` publishes exactly two such members:
`provenance.cache_hit` and `provenance.recognition_mode`. The provider asserts
`remote_ocr` for a recognition it ran; a served entry is `cache_only`.

The knowledge stays with the adapter that serves the pair. It declares
`cache_hit_document_fields`, a `{(capability id, version): members}` map read the
same defensive way as `pre_cache_input_ceiling`, so no capability is special-cased
in the executor and an adapter serving several versions only changes the ones that
publish such a member:

```python
cache_hit_document_fields = {
    ("math.recognize", 2): {
        "provenance": {"cache_hit": True, "recognition_mode": "cache_only"},
    },
}
```

The declaration names members, never creates them: the stored document must
already carry every declared path, otherwise the adapter and the published schema
disagree and the request fails as a configuration error instead of serving a
misstated result. The rewrite applies to the served copy only — the stored entry
keeps the values of the execution that produced it, so the same entry can answer
a later hit unchanged.

### 5.3 Register the adapter in the `ADAPTERS` dict

```python
# providers/__init__.py
from acessilia_toolbox.providers.tts import TTSAdapter

ADAPTERS = {
    "docling": DoclingProvider,
    "tts-service": TTSAdapter,     # ← new adapter
}
```

---

## 6. How to add provider dependencies

### If the adapter only uses `httpx` (already in core)

Nothing to do. `httpx` is a mandatory dependency.

### If a specific client library is needed

1. Declare the optional extra in `pyproject.toml`:

```toml
[project.optional-dependencies]
tts = ["elevenlabs>=1.0"]
```

2. Use **lazy import** in the adapter (explained in section 7).

3. To use in a Docker image, create a derived image:

```dockerfile
# Dockerfile.tts
FROM acessilia-toolbox:latest
RUN pip install --no-cache-dir "acessilia-toolbox[tts]"
```

```bash
docker build -t acessilia-toolbox-tts -f Dockerfile.tts .
```

---

## 7. Lazy import and `ConfigurationError` handling

### What is lazy import

Instead of importing at the top of the module (which would fail if the library
is not installed), the import is done **inside the method**:

```python
# ❌ Top-level import — crashes the entire startup
import boto3

# ✅ Lazy import — fails only when the code path is actually used
def __init__(self, descriptor):
    try:
        import boto3
    except ImportError as exc:
        raise ConfigurationError(
            "S3 storage requires the 'storage' extra: "
            "pip install 'acessilia-toolbox[storage]'",
            provider=descriptor.id,
        ) from exc
```

### How the toolbox handles it at startup

In `app.py`, `_store_from()` and `_cache_from()` wrap the calls in
`try/except`:

```python
def _store_from(providers):
    descriptor = candidates[0]
    try:
        store = _create_store(descriptor)
    except ConfigurationError as exc:          # ← catches missing extra
        LOG.warning("artifact store disabled: %s", exc)
        return None                            # ← proceeds without store
    return store
```

**Behavior:**
- If `boto3` is not installed → logs `WARNING` → `app.state.store = None`
- If `redis` is not installed → logs `WARNING` → `app.state.cache = None`
- The toolbox starts **without store/cache**, other capabilities work fine
- Error only happens **at execution time** when the absent resource is actually used

### Why lazy import is better than a plugin system

| Approach | Complexity | Overhead |
|---|---|---|
| Lazy import + extras | Minimal | Zero |
| Plugin folder with dynamic discovery | Medium | Loading framework |
| Plugin registry with entry points | High | importlib.metadata + versioning |

For the toolbox, lazy import is the right choice because:
- Dependencies are **HTTP/protocol clients**, not heavy runtimes
- The number of extras is small and known at build time
- The separation is already declarative via `pyproject.toml`

---

## 8. When a Docker image rebuild is needed

| What changes | Rebuild required? |
|---|---|
| New `capabilities/*.yaml` | **No** — mount as volume |
| `providers-config.yaml` (new endpoint) | **No** — mount as volume |
| New Python adapter | **Yes** — new code |
| `pyproject.toml` — new optional extra | **Yes** — new pip dependency |
| Environment variable only | **No** — `--env-file` or `-e` |
| Schema `schemas/*.json` | **No** — mount as volume |

### Example: mount everything mutable without rebuild

```bash
docker run -d --name acessilia-toolbox \
  -p 8002:8002 \
  --network acessilia-toolbox_default \
  -v ./capabilities:/app/capabilities \
  -v ./providers-config.yaml:/app/providers-config.yaml \
  -v ./schemas:/app/schemas \
  -v ./src:/app/src \
  --env-file .env \
  acessilia-toolbox:latest
```

This allows adding capabilities, providers and even Python code without
rebuilding the image — the source code is mounted directly in the container.

---

## 9. How to manage capabilities and providers

### Via REST API

```bash
# List capabilities
curl http://localhost:8002/v1/capabilities

# Capability detail
curl http://localhost:8002/v1/capabilities/document.structure.extract

# List providers
curl http://localhost:8002/v1/providers

# Provider detail
curl http://localhost:8002/v1/providers/docling

# Provider health check
curl http://localhost:8002/v1/providers/docling/health

# PDDL domain (planning)
curl http://localhost:8002/v1/planning/domain

# Execute a capability
curl -X POST http://localhost:8002/v1/capabilities/document.structure.extract:execute \
  -F "file=@documento.pdf" \
  -F "language=pt-BR"
```

### Via CLI

```bash
# List capabilities
acessilia-toolbox capabilities

# List providers with health check
acessilia-toolbox providers --health

# JSON output for processing
acessilia-toolbox capabilities --json | python3 -m json.tool
```

### Via MCP

The MCP server (`scripts/mcp_server.py`) exposes each capability as a
tool that AI agents can invoke through the MCP protocol.

### Update configuration without rebuild

Since capabilities and providers are defined in YAML, any text editor
suffices. Mount the files as volumes in the container (section 8) and restart:

```bash
docker restart acessilia-toolbox
```

If you want a runtime reload endpoint without restart, add to `app.py`:

```python
@app.post("/v1/reload")
def reload(request: Request):
    config_path = Path(os.getenv("TOOLBOX_PROVIDERS_CONFIG", "providers-config.yaml"))
    caps_dir = Path(os.getenv("TOOLBOX_CAPABILITIES_DIR", "capabilities"))
    request.app.state.capabilities = CapabilityRegistry.from_directory(caps_dir)
    request.app.state.providers = ProviderRegistry.from_file(config_path)
    request.app.state.executor = CapabilityExecutor(...)
    return {"status": "reloaded"}
```

---

## 10. Complete example: adding TTS from scratch

```
1. Create capabilities/speech.synthesize.yaml       (YAML only)
2. Add tts-service provider in providers-config.yaml  (YAML only)
3. Create src/acessilia_toolbox/providers/tts.py      (Python adapter)
4. Register in providers/__init__.py                   (1 line)
```

```bash
# If using mounted volumes:
docker restart acessilia-toolbox

# Verify:
curl http://localhost:8002/v1/capabilities/speech.synthesize

# Test provider health:
curl http://localhost:8002/v1/providers/tts-service/health
```

---

## 11. Testing capabilities and providers

The test suite follows a **three-layer** pattern, mirroring the architecture:

| Layer | What it tests | Real provider? |
|---|---|---|
| **Unit** | Registry, executor, cache key, schemas | No (stubs) |
| **Integration** | REST endpoints, artifact API | No (stubs) |
| **Contract** | Provider conformance to contract | Yes |

### Contract tests for store (MinIO/S3)

```bash
# Requires MinIO running (docker compose up -d)
export $(grep -v '^#' .env | xargs)
poetry run pytest tests/contract/test_artifact_store.py -v
```

Covers: round-trip, content-addressable identity, metadata, idempotency,
missing artifact error, `ArtifactRef` portability.

### Contract tests for cache (Valkey/Redis)

```bash
# Requires Valkey running (docker compose up -d)
export $(grep -v '^#' .env | xargs)
poetry run pytest tests/contract/test_cache.py -v
```

Covers: round-trip, key prefix, TTL, cache miss, graceful degradation,
cache key derivation, prefix isolation.

### Behavior when the provider is offline

Tests use `pytest.skip()` to silently skip — the fast suite never fails for
missing containers:

```python
@pytest.fixture(scope="session")
def live_store(store_descriptor):
    store = create_artifact_store(store_descriptor)
    if not isinstance(store, S3ArtifactStore):
        pytest.skip("factory did not return an S3 store")
    try:
        store._client.list_buckets()
    except Exception as exc:
        pytest.skip(f"MinIO unreachable: {exc}")
    return store
```

### Expected results

```
# Container running
17 passed in 0.69s

# Container offline
17 skipped in 0.01s
```

### Appendix: mandatory vs. optional dependencies

```
pip install .                        # core: pydantic, httpx, jsonschema, PyYAML
pip install .[api]                   # + fastapi, uvicorn, python-multipart
pip install .[storage]               # + boto3 (MinIO/S3)
pip install .[cache]                 # + redis (Valkey)
pip install .[pdf]                   # + pymupdf (pdf.split, pdf.render, document.text.spans)
pip install .[media]                 # + Pillow (media.inspect image payloads)
pip install .[music]                 # + homr (music.omr in-process)
pip install .[dev]                   # + pytest, ruff, mypy, all extras above
```

The official image (`acessilia-toolbox:latest`) installs only `.[api]` — ~200 MB.
To add storage or cache, create a derived image (section 6).
