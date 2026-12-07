# Provider output validation

The capability executor validates the published JSON document after provider
normalization and before artifact/cache writes or return. Restored execution-cache
documents pass the same boundary before storage verification or return. This
implements [#117](https://github.com/A11yDevs/acessilia-toolbox/issues/117), coordinated
with [Core/SDK PR #1044](https://github.com/A11yDevs/acessilia/pull/1044) (merged into
Core `develop` at `f5fab9d21ed0ebe6b302b711409fcaf6ae605a99`) and its
[ADR-0040](https://github.com/A11yDevs/acessilia/blob/f5fab9d21ed0ebe6b302b711409fcaf6ae605a99/docs/adr/0040-provider-output-validation.md).

## Rollout

`TOOLBOX_OUTPUT_VALIDATION` is read once when the executor is constructed:

| Mode | Invalid output that is representable as JSON |
|---|---|
| `observe` (deployment default) | Log the first safe failure and count it; preserve the published JSON value and existing publication/cache behavior. |
| `enforce` | Raise `502 provider_output_invalid` before publication, caching or success. |

The test suite defaults to enforce; explicit rollout tests exercise observe.
Deploy the SDK's code-aware error mapping before activating enforce. The SDK
recognizes the new code before generic 502/503 rules and raises
`ToolboxProviderOutputInvalid`, a `ToolboxContractViolation`. It does not retry,
change endpoint or resend an artifact/input for this failure. The Core retains
explicit recovery decisions. An older SDK can misclassify the new 502 as an
outage; enabling enforce before that SDK update is unsupported.

Output that cannot be represented as strict UTF-8 JSON cannot succeed even in
observe. Nonfinite numbers, invalid Unicode, unsupported objects, cycles and
duplicate keys created by encoding are refused before writes. Observe preserves
the previous internal-error HTTP 500 classification, so it does not accidentally
enable availability retries in old consumers; enforce uses the new typed error.

Restart the process after changing mode or installed schema files. Assess
representative outputs, including known degradations, before selecting enforce.
Empty counters after restart or checks against simulated sidecar responses are
not evidence that all production providers conform.

## Contracts and publication

Validators use each file's declared standard JSON Schema draft; unknown/missing
drafts and missing/malformed schemas produce `500 configuration_error`, not a
provider-output verdict. Validators do not fetch remote/file references.
`TOOLBOX_SCHEMAS_DIR` can override the directory; otherwise source checkouts use
their versioned `schemas/`, and installed wheels use their packaged schemas.
Schema metadata is cached with at most 128 directory/reference entries. Each
check gets its own validator instance; changing a contract means publishing a
versioned deployment, not mutating the cached schema in place.

Existing descriptor/external classifications in `core/schema_refs.py` remain
explicit exemptions. They count as `exempt`, never as schema-validated outputs;
the catalogue guard covers both input/output references and permits no new
unclassified missing schema. Dedicated artifact/Dataset transport DTO validation
keeps its existing ownership; this policy covers `CapabilityExecutor.execute`.

The checker encodes once and validates a private snapshot of the actual JSON
to be published. The response and stored JSON use that snapshot, so provider or
cache aliases cannot mutate it after validation. JSON arrays use their wire
representation, and Unicode is preserved without normalization. Validation adds
no content repair, invented coordinates, text removal or planning choice.

Existing operational DTO invariants are reused for structured documents, text
normalization and repetition-guard results. This catches cache corruption such
as a schema-valid `processed_count` that disagrees with its observations; it does
not duplicate those algorithms or introduce new semantic rules.

By-reference results validate their JSON description, not their binary bytes.
On an enforce refusal the executor publishes neither JSON nor binary artifacts
nor an execution-cache entry. Invalid restored documents fail explicitly without rerunning the provider
or mutating/deleting the old entry. To replace a bad entry after fixing its
producer, an explicit `no_cache` request skips the read and retains the existing
cache-write behavior. No shared object is deleted or rolled back. Existing
storage-outage and cooperative cancellation policies remain; cancellation
observed during checking takes precedence over an output refusal.

The outer cache envelope keeps its existing invalid-envelope miss/recompute
policy. This check closes the separate `document: Any` validation gap.

### OCR without a placeable box

`ocr-result@1` still requires exactly four coordinates. The Docling OCR adapter's
existing fallback preserves text with an empty box. Observe reports that mismatch
and preserves the text; enforce rejects the entire nonconforming result. Neither
the schema nor the adapter is silently changed to call those coordinates valid.
A representation that accepts unplaceable text as valid output requires a
separate versioned contract and coordinated consumers. Valid and degraded real
adapter responses are exercised through the executor in both modes.
That separate contract work is tracked in
[#238](https://github.com/A11yDevs/acessilia-toolbox/issues/238).

## Safe diagnostics and counters

Enforce errors identify capability/version, provider, schema, `fresh`/`cache`
source, validator keyword and a bounded instance path. Paths retain indices and
schema-declared property names; arbitrary object keys are redacted as `*`.
Messages/logs omit provider values, raw validation exception messages, credentials
and traceback chains. Missing/broken-schema diagnostics also use generic messages.

Authenticated `GET /v1/diagnostics/output-validation` exports
`toolbox_output_validation_total` as JSON counter points with these labels:

- capability/version key, resolved provider id and schema reference;
- `source`: `fresh` or `cache` (schema preparation errors use `fresh`);
- `outcome`: `valid`, `invalid`, `exempt` or `schema_error`.

Each point has a `count`; the envelope also reports the executor's mode. Labels
come from deployment metadata and fixed enums, not request identifiers, filenames,
payload values, error paths or exception messages. Updates are thread-safe.
Counters describe checks, not successful publications, and are process-local:
restart resets them and replicas must be collected separately. There is no new
metrics service, distributed state or promise about total process memory.

The validator APIs and offline registry behavior follow the upstream
[validation](https://python-jsonschema.readthedocs.io/en/stable/validate/) and
[schema referencing](https://python-jsonschema.readthedocs.io/en/stable/referencing/)
documentation; the mode, error and recovery policies above belong to the Toolbox.
