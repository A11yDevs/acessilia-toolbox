# Architecture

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
