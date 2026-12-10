# Architecture

[Brazilian Portuguese](architecture.pt-br.md)

## Overview

Acessilia Toolbox generalizes the original Acessilia Structure
Extractor's dependency-isolation model. The former project isolated
Docling and exposed a canonical Processing Manifest; the Toolbox expands
that idea into a generic deterministic capability layer.

The key boundary is **intelligence versus tools**, not AI versus non-AI.
A deterministic PDDL planner still performs strategic plan selection and
therefore belongs to the Agentic Core. A deterministic converter or
extractor belongs behind the Toolbox.

## Responsibilities

### Agentic Core

Owns:

- user intent and goals;
- semantic world state;
- `problem.pddl`;
- agent-specific PDDL domain knowledge;
- PDDL planner invocation;
- plan-and-execute;
- reflection and human-in-the-loop decisions;
- pipeline construction and memory;
- strategic provider selection.

### Toolbox

Owns:

- capability discovery;
- normalized execution contracts;
- REST and MCP exposure;
- provider adapters;
- technical health information;
- technical retries/timeouts;
- artifact transport by reference;
- cache access;
- optional provider lifecycle commands when explicitly requested;
- publication of capability PDDL semantics.

### Providers

Examples include docling-serve, MinerU, OCR engines, Pandoc,
mathematical conversion/rendering tools, MinIO, cache services, speech
services, and accessibility validators.

Providers own their implementation-specific dependencies.

## Shared algorithms (docstruct)

The Toolbox depends on one library from the core repository:
[`acessilia-docstruct`](https://github.com/A11yDevs/acessilia/tree/develop/libs/docstruct),
pure document-structure algorithms (table AST, fusion, reading order) with no
dependencies of its own. The normalization builder uses it for table ASTs.

| Layer | Package | May depend on |
|---|---|---|
| 0 | `acessilia-docstruct` | nothing |
| 1 | Toolbox (this repository) | docstruct |
| 2 | `acessilia-sdk` (core repository) | the Toolbox's published contract — capability ids, versions, schemas — never this package |
| 3 | Agentic core | SDK, docstruct |

- **Dependencies point down only.** The Toolbox never imports the core
  (`acessilia_core`, legacy `backend`/`frontend`) or `acessilia_sdk`;
  `tests/unit/test_architecture.py` checks static imports and recognized literal
  `__import__`/`import_module` calls (aliases, `name=` and literal `getattr`).
  Computed import targets and arbitrary indirection are outside this AST guard;
  it is not a runtime sandbox. Clients reach it over REST/MCP.
- **Shared algorithms live in docstruct, not here.** A copy diverges: the
  table normalization this repository used to carry dropped empty cells
  (shifting columns) and could not read Docling's grid format, both fixed in
  docstruct long before.
- **Bounded operational runtime.** Internal `acessilia_toolbox.operations`
  composes local algorithms under versioned capability contracts, following
  [ADR-0032](https://github.com/A11yDevs/acessilia/blob/develop/docs/adr/0032-toolbox-runtime-library-placement.md).
  Its slices are [text normalization](text-normalization.md) and the
  [repetition guard](text-repetition-guard.md); Core goals, obligations and
  semantic decisions do not enter this package.
- **No planning policy.** docstruct holds none, and neither does the Toolbox:
  structured documents carry observations, never obligations, methods or costs
  (`obligations` is always empty; the field stays, without a `deprecated` mark,
  because schema 1.1.0 was published with it).
- **Document invariants from docstruct.** The structured document's
  document part (pages, elements, provenance, boxes) is checked against
  `docstruct.manifest`: its invariants run in the model's validator, and
  `tests/unit/test_structured_document_contract.py` compares the published
  schema with `docstruct.manifest.field_specs`. Since docstruct 0.5.4 this also
  rejects duplicate element IDs inside a page, element/provenance references
  to missing pages when page descriptors exist, and parent/source-reference
  mismatches. Element-only fragments, unlisted elements and parents without a
  source reference retain their existing acceptance. No invariant is copied
  into the Toolbox, and the published wire fields remain unchanged.
- **Shared contract cases.** Since docstruct 0.5.5, the contract test's
  rejected and accepted documents are docstruct's catalog
  (`docstruct.manifest_cases`), which the core and the SDK run against their
  own models too (acessilia#470, criterion 4). Each case is applied to every
  recorded snapshot it fits (two elements, the first listed on a page with a
  provenance entry) and to docstruct's example document, and the model must
  reject it for docstruct's reason: a field finding at the same location, the
  unknown field the case added at its location, or docstruct's invariant
  message.
- **Truthful provider versions.** A manifest's provider constraint
  (`"1.0.0+"`) must hold for the configured descriptor, and an adapter that
  reports a fixed implementation version only accepts that version
  (`acessilia_toolbox/catalogue.py`, #190). `create_app` and the contract
  export refuse an inconsistent catalogue.
- **Pinned by hash.** docstruct is installed from the wheel of a
  `docstruct-vX.Y.Z` GitHub Release of the core, pinned by URL and `#sha256=`.
  See [Updating docstruct](dev-workflow.md#6-updating-docstruct).

## Statelessness

A Toolbox request must contain, or reference, everything needed for
execution. Persistent state belongs outside the Toolbox.

``` text
Agentic state     -> Agentic Core persistence
Artifact state    -> MinIO / S3 / filesystem
Operational state -> Valkey / Redis / queue (optional)
Toolbox process   -> ephemeral only
```

This permits horizontal scaling and replacement of Toolbox instances.

## Runtime topology

**Implemented behavior.** The full API and gateway mode use the same image
with different factories. Each versioned Compose deployment declares one API
instance. The replica topology below is an infrastructure reference from
[ADR-0006](https://github.com/A11yDevs/acessilia/blob/develop/docs/adr/0006-availability-and-failover.md),
not a replica deployment supplied by these Compose files.

``` mermaid
flowchart LR
    Core[Agentic Core or SDK]
    subgraph Environment[Production or staging environment]
      subgraph API[Full API process]
        Executor[Capability executor and adapters]
        Relay[VLM chat relay]
      end
      Sidecars[Independent provider processes]
      Store[(Artifact storage)]
      Cache[(Optional Valkey cache)]
      Executor --> Sidecars
      Executor --> Store
      Executor --> Cache
    end
    External[External services: Edge TTS, GitHub, Hugging Face]
    Executor -->|Edge TTS / datasets| External
    subgraph ModelHost[Model host]
      Gateway[Gateway process with VLM limiter]
      Llama[llama-server process]
      Gateway --> Llama
    end
    Core -->|Capability request| Executor
    Core -->|Chat request| Relay
    Executor -->|VLM capability| Gateway
    Relay --> Gateway
```

**Text alternative:** A capability request enters the full API, whose executor
calls an adapter and either a provider process or an in-process implementation.
The executor accesses artifact storage and an optional cache. In-process
adapters may still call external services: `edge-tts` reaches Microsoft's cloud
service, and dataset adapters reach GitHub or Hugging Face. Chat requests use
the API's asynchronous VLM relay. In the central-gateway configuration, both
VLM capability calls and chat calls reach a separate gateway process on the
model host, which calls llama-server. Production and staging have independent
API processes and local limits; sharing one gateway joins only their traffic
through that gateway's provider limiter.

### Processes and execution paths

- [Full API factory](../src/acessilia_toolbox/api/app.py): catalogue, executor,
  artifact store, optional cache, REST routes and VLM routes.
- [Gateway factory](../src/acessilia_toolbox/api/gateway_app.py): liveness and
  VLM chat/health routes only. VLM routes are authenticated by default;
  `TOOLBOX_ALLOW_UNAUTHENTICATED=1` is the explicit local-development opt-out,
  and `/v1/health` is public. It has no capability executor, artifact store,
  execution cache or job queue; it does not expose `/v1/ready`.
- **Capability path:** REST request → executor → adapter → provider.
  Synchronous work runs in the request's threadpool call, through
  [run_blocking](../src/acessilia_toolbox/api/blocking.py) where stream/slot
  ownership must survive coroutine cancellation.
- **Chat path:** request → asynchronous relay → configured VLM endpoint;
  the configured central-gateway example adds gateway → llama-server.

There are no queue workers. Threadpool threads, Uvicorn worker processes and
sidecar processes are different resources. The [image command](../Dockerfile)
starts one Uvicorn process without `--workers`; process-local limits and
operation identities would be independent in additional processes.

### Limits and ownership

| Resource | Scope and behavior | Source |
|---|---|---|
| `TOOLBOX_MAX_CONCURRENT_EXECUTIONS` | Default 4, minimum 1, per full API process. Admits owner requests on `POST /v1/capabilities/{id}:execute`, `POST /v1/artifacts` and every dedicated `/v1/datasets/*` request; exhaustion returns 503 without waiting. Dataset routes remain outside the named-operation registry. VLM chat, CLI and MCP are outside this admission limit. Identical named retries join asynchronously without another provider slot, after verifying their supplied input. | [app.py](../src/acessilia_toolbox/api/app.py), [rest.py](../src/acessilia_toolbox/api/rest.py) |
| Threadpool | Runs synchronous provider/storage work, including HTTP waits. The admission semaphore does not configure its size. Multipart parsing/spooling and retry input preparation are not a host memory budget. | [blocking.py](../src/acessilia_toolbox/api/blocking.py), [rest.py](../src/acessilia_toolbox/api/rest.py) |
| VLM `max_concurrency` | One semaphore per provider id in a process, shared by its adapter instances and chat routes. Different providers, processes and replicas have independent semaphores. Chat slot waits use `slot_wait_seconds`; synchronous capability calls wait on the semaphore without that acquisition deadline. | [openai_vlm.py](../src/acessilia_toolbox/providers/openai_vlm.py), [vlm_gateway.py](../src/acessilia_toolbox/api/vlm_gateway.py) |
| Central gateway | Coordinates environments only when all their model traffic uses the same gateway process and provider id. Adding another gateway creates another local limiter. | [gateway runbook](../deploy/vlm-gateway/README.md) |
| Operation registry | Process-local named execution/retry/cancellation state. It is neither a durable queue nor distributed idempotency; route a retry or cancellation to its owner process. Dedicated `/v1/datasets/*` routes are admission-controlled but bypass this registry by design. Terminal retention, waiters and preparation budgets remain #182. | [operations.py](../src/acessilia_toolbox/core/operations.py) |
| Host resources | No aggregate host RAM/VRAM budget is enforced by these semaphores. Container limits are another layer; adding replicas increases aggregate concurrency. | [production Compose](../docker-compose.production.yml), [production deployment](production-deployment.md) |

### Provider ids and real processes

Registration in [providers-config.yaml](../providers-config.yaml) describes
bindings; it does not prove that a service is reachable or a package installed.
Deployments may override endpoints. Group ids by the configured endpoint:

| Process or service | Adapters or role |
|---|---|
| docling-serve | `docling`, `docling-layout`, `docling-ocr`, `docling-math`, `docling-chem` share the Docling endpoint. |
| MinerU | `mineru`, `mineru-layout`, `mineru-ocr` share the MinerU endpoint. |
| PDF/UA render sidecar | `pandoc-pdf-ua` and `pandoc-docx` share its endpoint. |
| Central VLM gateway and llama-server | `qwen3-vl-8b` capability calls and the chat relay use the configured gateway; the gateway owns its connection to the model server. |
| Independent sidecars | PP-FormulaNet, RapidLaTeXOCR, RapidOCR orientation, math-speech, veraPDF, Piper, optional Audiveris/Nougat and TeleOCR when configured have their own endpoints/processes. |
| In-process adapters | `pymupdf-pdf`, `pure-media-inspect`, text/normalization adapters (`docstruct-repetition`, `docstruct-text`, `pure-text`, `pure-code`, `pure-chem`, `pure-accessibility`), optional `homr`, and dataset adapters (`dataset-github`, `dataset-huggingface`) run in the API process. `edge-tts` is also in-process but calls Microsoft's cloud service; its conditional four-worker executor is a separate thread pool when an event loop is already running. `math-speech` also performs reverse conversion locally, despite its HTTP transport descriptor. |
| Infrastructure | MinIO/S3 stores artifacts; optional Valkey/Redis stores execution/provider caches. Neither is a queue worker. |

**Configured device examples:** staging selects Docling's CPU image and the
CPU MinerU build; production defaults `MINERU_DEVICE_MODE` to `cpu`
([staging Compose](../docker-compose.staging.yml),
[production Compose](../docker-compose.production.yml)). PP-FormulaNet is
[fixed to CPU](../docker/pp-formulanet/server.py). Optional Nougat's image
installs CPU-only PyTorch; its `torch.cuda.is_available()` branch is legacy and
inactive in that image
([Dockerfile](../docker/nougat-cpu.Dockerfile)). A uniform explicit device
contract, GPU overrides and provenance are #148; they are not implemented by
the topology diagram.

### Liveness and readiness

| Check | Coverage | Source |
|---|---|---|
| `GET /v1/health` | Process liveness only, in both factories. | [rest.py](../src/acessilia_toolbox/api/rest.py) |
| `GET /v1/ready` | Structural catalogue, the provider selected by `TOOLBOX_READY_PROVIDER` (default `docling`), and effective storage write availability. Does not probe every sidecar, VLM or Valkey. | [rest.py](../src/acessilia_toolbox/api/rest.py) |
| `GET /v1/vlm/health` | Configured VLM providers; other providers do not count. Available in both factories. | [vlm_gateway.py](../src/acessilia_toolbox/api/vlm_gateway.py) |
| Compose healthcheck | Uses `/v1/health`. Production's API startup dependency is the successful MinIO initializer, not every sidecar. | [production Compose](../docker-compose.production.yml) |

The readiness defect described in #149 has been fixed: a failed primary plus
`fallback_mode=disabled` is not write-ready merely because the secondary can
be read. Storage readiness checks the effective write policy and caches its
answer for five seconds
([storage.py](../src/acessilia_toolbox/providers/storage.py)). A successful
probe is a recent observation, not a guarantee that the next upload succeeds.

### Configured timeouts and cancellation

These are examples from versioned configuration; environment overrides can
change them independently:

| Configuration | VLM slots | Chat slot wait | HTTP timeout | Source |
|---|---|---|---|---|
| Central gateway | 2 | 1800 s | 600 s | [gateway provider file](../deploy/vlm-gateway/providers-config.yaml) |
| Production API runtime | 4 local | 120 s | 2700 s | [runtime.env.example](../deploy/production/runtime.env.example), [production Compose](../docker-compose.production.yml) |

HTTPX's read timeout bounds a wait for the next response chunk, not the whole
generation: a progressing stream can outlast that value. The chat relay closes
its upstream connection and releases its slot on disconnect/cancellation
([vlm_gateway.py](../src/acessilia_toolbox/api/vlm_gateway.py)).

Named REST operations support cooperative cancellation at executor/publication
checkpoints. They cannot forcibly stop an already-running synchronous provider
call. Dedicated `/v1/datasets/*` routes are admission-controlled but are not
named operations and do not join retries or support cancellation through this
registry. Request cleanup waits for
blocking work to release owned streams and slots; shared artifacts/cache values
are not deleted because of cancellation. A capability thread waiting for VLM
capacity keeps its admission slot until that blocking call returns, even after
the caller disconnects; without an acquisition deadline, a saturated VLM can
delay unrelated capabilities (#244). This is distinct from the chat relay's
immediate upstream connection cleanup and from durable job cancellation. See
[API operations](api.md) and
[operations.py](../src/acessilia_toolbox/core/operations.py).

### Replicas and shared infrastructure

**Reference topology:** compatible API replicas behind a balancer, shared
artifact storage and a shared cache, as specified by ADR-0006. The versioned
Compose files supply one API instance, not that balancer/replica deployment.

Sharing must be configured. A named filesystem volume is not shared across
hosts merely because it has the same name. If S3 cannot be configured, the
[factory](../src/acessilia_toolbox/api/app.py) may select filesystem storage as
the primary; replicas then need a genuinely shared mount.

`TOOLBOX_ARTIFACT_FALLBACK_MODE` controls outage writes: `disabled` forbids
fallback writes, `local` permits a backup without claiming cross-replica access,
and `shared` declares infrastructure-provided access from all replicas. It does
not create or verify the shared mount. Existing read/search behavior is
separate from write policy ([storage.py](../src/acessilia_toolbox/providers/storage.py)).

Valkey shares cached results only when replicas use the same service, database
and key prefix ([cache.py](../src/acessilia_toolbox/providers/cache.py)). Without
usable cache configuration the executor uses `NullCache`.
Neither a shared cache nor extra replicas distribute local semaphores,
operation identities or in-flight execution deduplication. Artifact ids do not
imply availability in an independent deployment
([Core ADR-0013](https://github.com/A11yDevs/acessilia/blob/develop/docs/adr/0013-source-files-for-independent-toolboxes.md));
the [production deployment](production-deployment.md) runbook covers storage
operations.

See also the [API](api.md), [architecture diagrams](uml/architecture.md),
[production runbook](production-deployment.md) and
[gateway runbook](../deploy/vlm-gateway/README.md). Provider lifecycle/status
(#108/#137), explicit devices (#148) and memory budgets (#182) update this
topology when delivered; they are separate work.

## Capability model

The public abstraction is:

``` text
Capability
  -> semantic contract
  -> one or more Providers
  -> REST/MCP bindings
  -> optional PDDL semantics
```

A capability describes *what can be done*. A provider describes *how it
is implemented*.

Example:

``` yaml
id: document.structure.extract
version: 1
input:
  type: artifact/document
output:
  type: artifact/structured-document
semantics:
  requires: [text_available]
  produces: [structured, has_ast]
providers:
  - docling
  - mineru
```

## Provider selection boundary

The Toolbox may automatically choose among technically equivalent
replicas. It should not silently choose between semantically meaningful
alternatives.

The caller may specify:

``` json
{
  "capability": "document.structure.extract",
  "provider": "docling"
}
```

or explicitly delegate:

``` json
{
  "capability": "document.structure.extract",
  "provider": "auto"
}
```

`auto` must have a documented policy.

## PDDL boundary

Conceptually, planning uses three inputs:

1.  **Toolbox Capability Domain** — PDDL fragments generated from
    capability semantics.
2.  **Agent Domain** — workflow and agent-specific actions/rules.
3.  **Problem** — current objects, observed state, constraints, and
    goal.

The Agentic Core composes (1) and (2) into the effective `domain.pddl`.
It generates `problem.pddl`. The planner remains controlled by the
Agentic Core.

``` text
Toolbox capability fragments + Agent domain
                    |
              Domain Composer
                    |
               domain.pddl

Observed state + Agent goal
                    |
              Problem Builder
                    |
              problem.pddl

domain.pddl + problem.pddl -> Planner -> Plan -> Agent Executor -> Toolbox
```

## Artifact flow

Large payloads should be passed by reference when possible:

``` text
Upload -> object.store -> artifact_id
Agent -> capability.execute(artifact_id)
Provider -> output
Toolbox -> object.store(output) -> output_artifact_id
```

A content fingerprint such as SHA-256 can support deduplication,
provenance, and deterministic caching.

## Relationship to the former Structure Extractor

Compatible ideas retained:

- isolation of heavy dependencies;
- independent service scalability;
- backend abstraction;
- REST/MCP intent;
- canonical, versioned contracts;
- snapshot/integration testing;
- Docling through docling-serve as an external provider.

Changed ideas:

- the Toolbox is generic rather than extraction-specific;
- no Docling-specific object is a core contract;
- Processing Manifest becomes one possible artifact/schema rather than
  the Toolbox's sole contract;
- providers are capabilities rather than hard-coded extractor classes;
- persistent workflow state is explicitly outside the Toolbox;
- PDDL semantics may be published for composition while planning stays
  outside.
