# PDDL Integration

## Why publish PDDL?

OpenAPI and MCP describe invocation and discovery. PDDL adds formal
composition semantics: preconditions, effects, state transitions and goal
reachability. The Toolbox publishes no costs.

A useful mental model is:

``` text
OpenAPI = syntactic service contract
MCP     = agent/tool interaction contract
PDDL    = semantic composition contract
```

## Ownership

The Toolbox does **not** own planning.

| Planning element                  | Owner                          |
|-----------------------------------|--------------------------------|
| Capability predicates/actions     | Toolbox                        |
| Technical capability availability | Toolbox observation            |
| Agent workflow actions            | Agentic Core                   |
| Goal                              | Agentic Core                   |
| Semantic world state              | Agentic Core                   |
| Effective `domain.pddl`           | Agentic Core / Domain Composer |
| `problem.pddl`                    | Agentic Core                   |
| Planner invocation                | Agentic Core                   |
| Plan execution decisions          | Agentic Core                   |

## Toolbox publication

The Toolbox exposes, behind the API key:

| Route | Answer |
|-------|--------|
| `GET /v1/planning/domain` | `text/plain`: one domain with an action for the latest version of each capability (`registry.latest()`) |
| `GET /v1/planning/capabilities/{id}?version=N` | `text/plain`: the action of one capability; without `version`, its latest version |
| `GET /v1/planning/predicates` | JSON list of the predicates of every registered version (`registry.manifests()`) |

The same content is available as MCP resources:

``` text
acessilia://planning/domain
acessilia://planning/predicates
acessilia://planning/capabilities/{id}
```

### Dialect

The domain is **propositional**:

- every predicate has arity zero, such as `(text_available)`;
- every action has `:parameters ()`, and the domain declares no `:types`
  and only `:requirements :strips`;
- `semantics.requires` are the preconditions and `semantics.produces` the
  positive effects, exactly as the manifest declares them;
- a comment before each action names the capability and version it comes
  from (`; capability document.ocr.page@1`).

A predicate says that something holds in the one world the planner reasons
about. It does not bind a document or any other object, so this domain
cannot describe two documents, pages or artifacts independently, and it
does not record that a run happened or what it produced. Tying predicates
to objects would need a typed contract and a new version of these routes.

`execution.deterministic: false` changes nothing in the domain. A
non-deterministic capability is rendered with the effects it declares,
which say what it may produce, not that a run produced them. Every effect is
unconditional in the domain, so for such a capability the effect is a
projection for planning: a plan that relies on it says nothing about whether
an execution achieved it, which only an observation of the result can tell.

### Manifests without planning meaning

`semantics: {requires: [], produces: [...]}` is an action without
preconditions (`dataset.list@1` is one). A manifest that **omits**
`semantics`, or declares no effect in `produces`, has no planning meaning.
The Toolbox does not invent predicates for it: the planning routes fail
closed instead of publishing a partial domain.

Each route checks only the manifests it renders. The domain reads the
latest version of each capability (`registry.latest()`); the predicate list
reads every registered version (`registry.manifests()`); the single action
reads the one version asked for.

| Situation | Domain | Predicates | Single action |
|-----------|--------|------------|---------------|
| Every registered version representable | `200` | `200` | `200` |
| A **latest** version without planning meaning | `422` | `422` | `422` for that version; `200` for the others |
| Only an **older** version without planning meaning | `200` | `422` | `422` for that version (`?version=`); `200` for the others |
| Unknown capability or version | — | — | `404` `capability_not_found` |

The `422` body is the usual `ErrorResponse`:

``` json
{
  "code": "planning_not_representable",
  "message": "capabilities without a PDDL representation: example.capability@1 (semantics_missing)",
  "details": {
    "capabilities": [
      {"capability": "example.capability@1", "reason": "semantics_missing"}
    ]
  }
}
```

The reasons are `semantics_missing` (the field is absent) and `no_effects`
(`produces` is empty). Over MCP, reading the resource raises the same error;
its message names the capabilities, since MCP does not carry `details`.

## Example action

``` lisp
  ; capability document.ocr.page@1
  (:action document-ocr-page
    :parameters ()
    :precondition (and (image_readable))
    :effect (and (page_transcribed)))
```

The action states what the capability requires and produces. It does not
decide whether OCR should be used, nor promise that a run transcribes the
page.

## Intended use by the Agentic Core (future design)

The rest of this page describes how a planner **could** use these routes.
It is design, not an existing integration: the Agentic Core does not call
the planning routes today; it plans over its own domain and reads
`/v1/capabilities` and `/v1/providers`.

### Effective domain

The Agentic Core may combine Toolbox fragments with an agent domain:

``` text
Toolbox Capability Domain
          +
Agent-specific Domain
          |
    Domain Composer
          |
     domain.pddl
```

Agent actions may include review, reflection, approval, escalation, or
human review. These do not belong in the Toolbox capability model unless
they are themselves external deterministic tools.

### Problem generation

A planner would build `problem.pddl` from observed facts and the
desired goal. Against the Toolbox domain it would use the same arity-zero
predicates and no objects:

``` lisp
(define (problem transcribe-page)
  (:domain acessilia-toolbox-fragment)
  (:init
    (image_readable))
  (:goal
    (and
      (page_transcribed))))
```

Facts may originate from Toolbox inspection capabilities, but the
Agentic Core decides which facts enter its semantic state.

### Plan binding

Each PDDL action would map unambiguously to a capability identifier, as
in this sketch (no such binding file exists):

``` yaml
planning:
  action: document-structure-extract
execution:
  capability: document.structure.extract
```

The action name is the capability ID with dots replaced by hyphens; the
comment before the action keeps the version.

An executor would translate a plan step into a Toolbox invocation, and
would still have to observe the result before treating an effect as true.

## What must not enter PDDL

Avoid encoding low-level infrastructure details such as ports,
credentials, bucket names, raw RAM percentages, HTTP retry counters, or
container IDs. Convert relevant infrastructure observations into stable
planning predicates only when they materially affect planning.

## Pipeline memory

Reusable pipelines belong to the Agentic Core or a workflow/pipeline
registry controlled by it. PDDL may generate or validate pipelines; the
Toolbox must not autonomously learn and select workflows.
