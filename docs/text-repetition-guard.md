# Bounded repetition guard (`document.text.guard_repetition@1`)

Brazilian Portuguese: [pt-BR version](text-repetition-guard.pt-br.md).

> **Deprecated ([#194](https://github.com/A11yDevs/acessilia-toolbox/issues/194)).**
> This capability has no known consumer in the Acessilia Core, which retired `rep-guard`
> instead of switching it to this capability
> ([A11yDevs/acessilia#986](https://github.com/A11yDevs/acessilia/issues/986)).
> In dual fusion, the Core's fusion already runs `guard_page` with the two
> providers' texts as references, and a reference-less guard on the
> delivered text failed the job or cut legitimate repetition. The capability
> stays published, unchanged, for rollback and for any external client; a
> later release removes it after checking for known consumers.
> When the fusion moves to the Toolbox, its guard belongs inside the fusion
> capability with the right references
> ([A11yDevs/acessilia#992](https://github.com/A11yDevs/acessilia/issues/992)),
> not in this reference-less contract.

Provider `docstruct-repetition` runs **one pass** of the pinned Docstruct
`guard_page` (`docstruct.fusion.repetition`) in the existing Toolbox process.
The guard cuts a degenerate generation loop down to one copy: an n-gram of up
to 12 normalized tokens repeated 5 or more times in a row. Normalized tokens
are compared without tags, punctuation or case. Spacing between the kept
tokens is preserved. A block (split on blank lines) whose stripped text starts
with `<table`, `$$` or `<` stays untouched.

Version 1 fixes the parameters of the Acessilia Core's `rep-guard` method:
`reps=5`, `max_n=12`, no reference sources and no blank-page detection. There
are no execution parameters.

This is the provider side of
[Acessilia #981](https://github.com/A11yDevs/acessilia/issues/981), the next
slice of [#804](https://github.com/A11yDevs/acessilia/issues/804) after
[`document.text.normalize@1`](text-normalization.md). The Core keeps target
discovery, obligation state, metadata updates and acceptance.

## Why a separate provider

`docstruct-repetition` is not a second capability of `docstruct-text`. Each
provider keeps its own version, and a consumer pins a provider version
exactly: adding a capability to `docstruct-text` would have required a new
version of a provider the Core already pins at `1.0.0`. Both providers share
one in-process adapter (`providers/docstruct_text.py`) and the operational
text-batch DTOs, so the request shape, limits, validation and error codes are
the same.

The Toolbox checks the versions when it builds its catalogue
([#190](https://github.com/A11yDevs/acessilia-toolbox/issues/190),
`acessilia_toolbox/catalogue.py`). A configured provider must satisfy the
manifest's `1.0.0+` constraint, and an in-process text-batch provider only
accepts the version its adapter implements and reports in the provenance.
An inconsistent configuration does not start. Consumers still pin and check
the provider version (the Acessilia SDK validates the provenance).

## Request and response

Send a UTF-8 JSON file to
`POST /v1/capabilities/document.text.guard_repetition:execute`, with multipart
`provider=docstruct-repetition`, `version=1`, and the existing Bearer
authentication. Input schema:
[`artifact/repetition-guard-request@1`](../schemas/repetition-guard-request@1.json).
The request is the same `{"targets": [{"id", "text"}]}` batch as
`document.text.normalize@1`.

`CapabilityResult.document` contains `results`, `processed_count`,
`changed_count` and `tokens_cut`. Each result has the corresponding `id`, the
guarded `text`, `input_fingerprint`, `processed` and `tokens_cut`. Output
schema:
[`artifact/repetition-guard-result@1`](../schemas/repetition-guard-result@1.json).

- There is exactly one result per target, in request order. Duplicate ids are
  rejected before any transformation.
- `null` and `""` are preserved, unprocessed and with no token cut. A target
  with `tokens_cut=0` returns its text unchanged.
- `changed_count` counts the targets that lost tokens, and `tokens_cut` sums
  them. A model validator keeps both consistent with the observations, and an
  unprocessed target cannot lose tokens.
- `input_fingerprint` is computed as for
  [normalization](text-normalization.md#request-and-response).
- To keep the old Core handler's behavior, apply a target's text and
  `metadata.repetition_guard = {"tokens_cut": n}` only when `tokens_cut > 0`.
  The method succeeds only when some target lost a token.

## Not idempotent

Without reference sources, a second pass can collapse a run that the first
pass created. For example, `a a a a a a b` repeated five times becomes
`a b a b a b a b a b`, which a second pass cuts to `a b`. The capability
therefore declares `idempotent: false`.

- A caller applies one result once.
- After a lost response, a caller retries the original request, never the
  returned text.
- A checkpoint never guards an accepted result again.

Repeating the same input stays deterministic and cacheable.

## Limits and lifecycle

The limits, the 5-second adapter budget, operation identity, cancellation,
provenance, caching and error codes are those of
[`document.text.normalize@1`](text-normalization.md#limits-repetition-and-lifecycle).
The error taxonomy and codes are shared; the human-readable messages name the
repetition guard (for example `invalid repetition-guard request`), so clients
should match on codes rather than messages.
Provenance records `docstruct` and `guard_page` at the pinned Docstruct
version, which also enter the cache key. Schemas are generated by
`scripts/export_text_batch_schemas.py`, which publishes both
text-batch contracts.

## History

The provider was published for the Core's `rep-guard` migration
(A11yDevs/acessilia#981). That migration was superseded when the Core found
that `rep-guard` itself was wrong and retired it (A11yDevs/acessilia#986). The
recorded Core handler outcomes stay in
`tests/fixtures/repetition-guard-legacy.json` as the contract's equivalence
evidence while the capability remains published.
