# Project Constitution

[Brazilian Portuguese](constitution.pt-br.md)

- **Amendment versions:** A01–A03@1; DN-04@1.
- **Ratification:** A01–A03@1 on 2026-12-06 and DN-04@1 on 2026-12-26, explicitly ratified by the maintainer.
- **Scope of DN-04@1:** every profile, for release 0.3.0.
- **Scope of A01–A03@1:** the explicitly adopted, versioned, opt-in pilot profile described in
  Core [ADR-0041 (ratified source)](https://github.com/A11yDevs/acessilia/blob/45e6992a79db3063c864f1c1e18e1fa9522cea67/docs/adr/0041-pilot-logical-commitment.md)
  ([integration PR #1096](https://github.com/A11yDevs/acessilia/pull/1096)).
  Statelessness regarding workflow, planning, agent sessions and semantic decisions,
  Core logical and agentic sovereignty, and executor substitutability remain
  architectural invariants. The concrete persistence and topology exception is
  limited to that pilot; it does not rewrite other profiles.

The original clauses remain below. Dated A01–A03 addenda clarify their application
within the pilot and preserve their history. Operational persistence requires an
explicitly adopted versioned contract declaring its scope, authority, bounded
retention, recovery guarantees and failure domain. Persistence mechanisms remain
technology-independent architectural choices; SQLite is selected only for this
pilot, not as a permanent requirement. The Core application's persistence and the
Toolbox operational persistence have independent databases, volumes and authorities.
**Single-host is the persistence boundary of each component separately**; it
requires neither Core/Toolbox co-location nor shared databases, volumes or
authorities. It does not guarantee survival of host or disk loss.

Compatible stateless replicas and horizontal scalability remain architectural
objectives. Core [ADR-0006 v2 (ratified source)](https://github.com/A11yDevs/acessilia/blob/63d8d3e592f3c6a93e7a4e4aab3ae90db2327443/docs/adr/0006-availability-and-failover.md)
is the canonical availability/failover decision; A04–A05 belong there,
separately from A01–A03 here, with the pilot reconciliation in ADR-0041. These
amendments authorize no implementation, deployment or gate activation and claim
no implemented or qualified availability guarantee.

Canonical navigation (mutable): [ADR-0041 integration branch](https://github.com/A11yDevs/acessilia/blob/marceloakira/adr-pilot-logical-commitment/docs/adr/0041-pilot-logical-commitment.md)
and [ADR-0006](https://github.com/A11yDevs/acessilia/blob/develop/docs/adr/0006-availability-and-failover.md).
The immutable provenance snapshots above identify the ratified sources, including
ADR-0006 v2's A04–A05; they do not require tracking latest HEADs or reciprocal
repinning.

## Identity

**Name:** Acessilia Toolbox  
**Purpose:** Stateless, composable exposure of versioned operational
capabilities to agentic systems.  
**Primary interfaces:** REST and MCP.  
**Planning interoperability:** PDDL capability semantics.

### A01 — Identity addendum (A01–A03@1; ratified 2026-12-06)

> Stateless exposure means that workflow, planning, agent-session state and
> semantic decisions remain exclusively with the Agentic Core. Executors are
> substitutable. A deployment may retain bounded authoritative operational
> records independently of a particular executor instance; those records do not
> transfer logical consumption or commitment authority from the Core.

Applicability: architectural invariant; concrete persistence and topology are
limited to the explicitly adopted pilot profile and the component boundaries
specified above (ADR-0041, A01).

### DN-04 — Primary transport addendum (DN-04@1; ratified 2026-12-26)

> REST is the primary supported transport for 0.3.0. It preserves
> authentication, versioned capability binding, artifact references, operation
> identity, cancellation and typed errors. MCP remains an available interface
> derived from the same capabilities. MCP over HTTP, and full parity between the
> two, are an evolution that does not block the release.

Applicability: clarifies "Primary interfaces" above. It removes no interface and
changes no contract. Sources: determination DN-04 of
[Core #1068](https://github.com/A11yDevs/acessilia/issues/1068) and the
disposition of Core
[ADR-0027](https://github.com/A11yDevs/acessilia/blob/develop/docs/adr/0027-mcp-core-toolbox-contract.md),
which stays Proposed until 2027-03-31.

## Objective

Operational interfaces are predictable and versioned; their outputs need not
be deterministic. Each capability publishes its output determinism separately
from idempotency and permission to cache successful results.

Provide a small, replaceable boundary between agentic intelligence and
deterministic infrastructure. Heavy or specialized services must be
independently deployable, loadable, unloadable, replaceable, and
scalable without creating direct dependencies in the Toolbox Core or
Agentic Core.

## Principles

### 1. Agent sovereignty

The Agentic Core owns goals, reasoning, strategy, workflow composition,
planning, reflection, and semantic decisions.

**Rule:** *The Toolbox executes actions; the Agentic Core chooses
actions.*

### 2. Stateless Toolbox Core

The Toolbox shall not persist workflow, session, semantic, planning, or
decision state. Restarting a Toolbox instance must not destroy
authoritative application state.

Permitted ephemeral state includes connection pools, short-lived health
caches, metrics buffers, and circuit-breaker state.

#### A02 — Principle 2 addendum (A01–A03@1; ratified 2026-12-06)

> “Decision state” here means agent/logical semantic decision state, not
> operational admission, execution ownership, cancellation arbitration or terminal
> result. Executor-instance state remains ephemeral. Authoritative operational
> persistence belongs to the deployment's qualified persistence boundary and must
> survive executor replacement within its declared failure domain. Retained
> records do not make the Toolbox owner of workflow, planning or logical effects.

Applicability: statelessness and substitutability remain invariants; the pilot
qualifies process replacement on each component's own single-host persistence
boundary, not host/disk-loss survival (ADR-0041, A02).

### 3. Capability before provider

Public contracts should use stable capability identifiers such as:

- `document.ocr`
- `document.structure.extract`
- `document.convert`
- `math.recognize`
- `accessibility.mark`
- `artifact.store`

Provider names such as Docling, MinerU, Pandoc, or MinIO are
implementation choices.

### 4. Provider isolation

The core must not import heavy provider libraries. Providers should
normally be remote services, subprocess adapters, plugins with strict
boundaries, or independently deployable containers.

### 5. No hidden semantic routing

The Toolbox may perform technical routing among equivalent replicas,
retries, health-based failover, or cache lookup. Semantic choices that
affect quality, meaning, workflow, or accessibility strategy remain
under agent control.

### 6. External state ownership

- Agent/workflow state → Agentic Core or its persistence layer.
- Artifact state → object storage such as MinIO/S3/filesystem.
- Operational cache/locks → external services such as Valkey/Redis when
  needed.
- Toolbox → stateless facade and execution boundary.

#### A03 — Principle 6 addendum (A01–A03@1; ratified 2026-12-06)

> Agent/workflow state and logical decisions/effects/progress belong to the Core
> or its persistence layer. Authoritative operational admission, command binding,
> execution, cancellation and result/payload-reference-digest records belong to
> the Toolbox deployment's operational persistence, with limited retention.
> Artifacts remain in their owner store; cache/locks are not authoritative results.
> The pilot selects SQLite for Core and Toolbox in independent databases and
> authorities. No executor may acquire Core semantic authority through this store.

Applicability: ownership separation is invariant; SQLite single-host is the
bounded pilot technology/topology, not a permanent architectural requirement.
Each component retains its own persistence boundary; neither co-location nor
shared databases, volumes or authorities are required (ADR-0041, A03).

### 7. Multiple interfaces, one capability contract

REST, MCP, documentation, validation schemas, and PDDL should derive
from the same normalized capability metadata whenever practical.

### 8. PDDL describes; it does not control

The Toolbox may publish PDDL fragments describing capability
preconditions and effects. It shall not define agent goals or construct
`problem.pddl`.

### 9. Reproducibility and provenance

Execution results should carry enough provenance to identify input
fingerprints, capability version, provider, provider version,
parameters, and generated artifacts.

### 10. Accessibility by design

Documentation, APIs, error messages, artifacts, and generated interfaces
should follow accessibility best practices. Complex diagrams must have
textual explanations.

### 11. Secure handling of untrusted artifacts

Uploads are untrusted input. File identification, limits, sandboxing,
scanning where appropriate, and least-privilege provider execution
should be supported.

### 12. Evolution through versioned contracts

Capability schemas and artifact contracts must be versioned. Breaking
changes require explicit major-version transitions.

## Ecosystem principles and decisions

The Toolbox is one of four components, with the Acessilia core, the SDK
(`acessilia-sdk`) and docstruct (`acessilia-docstruct`). Their shared
principles, P1–P9, are in the core's
[constitution, section 7](https://github.com/A11yDevs/acessilia/blob/develop/docs/constitution.md#7-ecosystem-architecture-principles), and the decisions that cross
component boundaries are recorded as ADRs in the core's
[docs/adr](https://github.com/A11yDevs/acessilia/blob/develop/docs/adr/README.md), which is their single source of truth. ADRs
about the Toolbox's own internals may live in this repository and link to
them instead of restating them.

How the ecosystem principles meet the principles above:

| Ecosystem principle | In the Toolbox | Decision |
|---|---|---|
| P1, P2 — one owner per functionality, separation of responsibilities | The Toolbox executes operational capabilities; the core plans and decides (principles 1 and 5). Pure structural algorithms are taken from docstruct, not copied. | [ADR-0002](https://github.com/A11yDevs/acessilia/blob/develop/docs/adr/0002-component-responsibilities.md) |
| P3 — directional dependencies | The Toolbox depends on docstruct only; it imports neither `acessilia_sdk` nor the core. | [ADR-0002](https://github.com/A11yDevs/acessilia/blob/develop/docs/adr/0002-component-responsibilities.md) |
| P4 — lightweight core, remote execution | Operations that need heavy dependencies or specialized infrastructure run here, behind capabilities; the core keeps no local fallback (principle 4). | [ADR-0003](https://github.com/A11yDevs/acessilia/blob/develop/docs/adr/0003-remote-only-operational-capabilities.md) |
| P5 — reference-oriented processing | Artifacts stay in object storage and travel as references (principle 6). The Toolbox owns the `ArtifactRef` contract. | [ADR-0015](https://github.com/A11yDevs/acessilia/blob/develop/docs/adr/0015-artifact-reference-v1.md) (`artifact/reference@1`), superseding [ADR-0005](https://github.com/A11yDevs/acessilia/blob/develop/docs/adr/0005-artifact-references.md) |
| P6 — reliability without operational duplication | Availability comes from stateless replicas sharing storage (principles 2 and 5), and sidecar images are built and published by the `Sidecars` workflow, never by hand on a server. | [ADR-0006](https://github.com/A11yDevs/acessilia/blob/develop/docs/adr/0006-availability-and-failover.md) |
| P7 — one source of truth per contract | The Toolbox owns the operational contracts (capabilities, `ArtifactRef`, jobs) and publishes them versioned (principles 7 and 12). The document's semantic model comes from docstruct; `artifact/structured-document@1` is derived from it. | [ADR-0004](https://github.com/A11yDevs/acessilia/blob/develop/docs/adr/0004-single-source-of-truth-for-contracts.md), [ADR-0007](https://github.com/A11yDevs/acessilia/blob/develop/docs/adr/0007-manifest-model-and-mathml-conversion.md) |
| P8 — incremental evolution | Small, verifiable changes; architectural and behavioural changes are not mixed. | — |
| P9 — traceability and contract compatibility | Results carry provenance (principle 9); contracts change only through new versions (principle 12). | — |

Capability-specific decisions recorded there include
[ADR-0008](https://github.com/A11yDevs/acessilia/blob/develop/docs/adr/0008-math-capabilities-on-mathjax-and-mathcat.md)
(`math.convert` and `math.verbalize` on MathJax and MathCAT).

## Language and contribution conventions

### English-first, with Brazilian Portuguese as the official secondary language

English is the mandatory, authoritative language of the project. All source
code — identifiers, comments, docstrings, and log messages — as well as
Markdown documentation, issues, pull requests, and commit messages must be
written in English.

Brazilian Portuguese (pt-BR) is the official secondary language. Producing
pt-BR documentation is desirable for all documentation. Every `*.pt-br.md`
mirror must be updated in the same pull request whenever its English source
changes, and the English version is authoritative in case of divergence.

### Internationalization

Translation and support for other languages is an important secondary goal,
aimed at a broad and inclusive audience. Localized content in other languages
is welcome but never blocks a merge.

User-facing content — Telegram messages, rendered output, and prompts for AI
models — must be localized according to the user's locale, covering English
and Brazilian Portuguese and extending to other languages as the
internationalization effort grows.

Educational materials are a priority domain for internationalization: they
should be produced in the audience's language whenever possible, with English
and Brazilian Portuguese as the primary supported languages.

### Contribution rules

- Mandatory type hints for Python code where Python is used.
- Conventional Commits are recommended.
- Tests and documentation accompany behavior changes.
- Documentation published as a `*.pt-br.md` mirror must have a sibling English
  source; the mirror is never the only copy.

## Amendment history

- **Historical baseline:** the previously unversioned constitution at
  [2c5e2885](https://github.com/A11yDevs/acessilia-toolbox/blob/2c5e2885655b245556861dacc4ed4a93933b40d0/docs/constitution.md).
  Its original clauses are preserved above.
- **A01–A03@1 — 2026-12-06:** maintainer explicitly ratified the Identity and
  principles 2/6 addenda from Core ADR-0041, with single-host scoped to each
  component's independent persistence boundary. Added the complete pt-BR mirror.
  A04–A05 belong to the canonical Core ADR-0006; no implementation or rollout is
  authorized by this record.
- **DN-04@1 — 2026-12-26:** maintainer explicitly ratified the primary transport
  addendum ([#TBNUM](https://github.com/A11yDevs/acessilia-toolbox/pull/TBNUM)),
  which formalizes determination DN-04 of Core #1068. The original "Primary
  interfaces" clause is preserved. No interface, contract or code changes.
