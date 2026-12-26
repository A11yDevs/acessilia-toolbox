# #255 internal asynchronous lifecycle evidence

[Brazilian Portuguese](255-async-evidence.pt-br.md)

Date: 2026-12-07. Release 0.3.0 / G07, **local operational evidence only**.
Base: `db44fae7b1faff23b40a19a9b14a7bbd9d7a80e2` (`develop`, after #257/#258/#259).
The delivery's exact HEAD, base and observed CI run are recorded in its ACP
implementation-report. No complete G07/G08 acceptance is claimed.

## Implemented boundary

`api.durable_dispatcher.DurableDispatcher` provides an explicitly constructed,
internal Python submission/worker path for the `math.recognize@1` interface.
Neither importing it nor creating the REST application starts a worker. There is
no public `:submit` route, startup hook, broker or Core/SDK dependency. The public
OpenAPI, legacy schemas and `artifact/latex@1` are unchanged; `observe` remains the
deployment default. The selected provider is a deterministic test double, not a
production provider/model choice or evidence of real remote inference.

> Superseded target: this evidence covers the `@1` slice as delivered. The dispatcher
> was later retargeted to `math.recognize@2` (#322, step 1); see
> [the durable operations store](durable-operations-store.md#73-execution-recovery-and-compatibility).

Submission verifies bounded immutable input before durable admission and seals
the executor's effective capability/provider bindings. Matching retained
submissions observe the same record without reopening input. Workers acquire
eligible rows directly, filtering out other capabilities/versions and
request-owned uploads. The same store and common execution/terminal helper serve
identified synchronous calls and internal asynchronous work. Both directions of
cross-mode replay are exercised with immutable artifact input.

The host explicitly owns `await dispatcher.run(stop)` or `await
dispatcher.run_once()`. It supplies the existing durable store, executor and
physical concurrency ceiling; pass the REST application's `execution_slots` when
sharing its process. A dispatcher executes one command at a time. The durable
physical budget is shared across dispatcher/store connections, including
`POSSIBLY_ACTIVE` attempts. Polling defaults to 100 ms, leases to 30 s and renewal
to 5 s; stop drains acquired work and renewal instead of cancelling the operation.
No production concurrency or retention policy is approved by these test settings.

The recovered sealed binding must match the executor configuration before any
provider entry. A mismatch is retained as a configuration failure. No provider
retry follows a delivery failure, invalid result, cancellation or changed binding.
Crash recovery permits only the existing store's repeatability, attempt and
physical-termination checks. Lease/deadline expiry alone releases no physical
capacity. An expired lease also rejects a terminal commit before reconciliation.
Renewal spans input recovery, inference, result publication and terminal commit.

Asynchronous success retains the **unchanged execution envelope** as a JSON
artifact, verifies its identity/readback and output artifacts, then commits the
reference and output protections atomically with the terminal decision. There is
no transient inline fallback. Input is bounded at 200 MiB; retained envelope and
aggregate output verification at 64 MiB; a synchronous result is kept inline up to
64 KiB and by reference above it. Artifact collectors must consult `protected_artifact_ids()` and preserve
input ownership during verification/admission and output publication/commit;
concurrent external deletion ignoring this ownership is unsupported. A verified
reference is not a transaction with an independently managed artifact collector.

Existing authenticated status, result and cancellation REST endpoints recover the
outcome. Replay verifies the stored digest, size and operation binding and never
calls the provider or resolves today's defaults. Damaged/missing storage does not
authorize re-execution. Started artifact writes may remain after cancellation;
the conditional terminal decision withholds success, as required by ADR-0035.
Exceptions do not prove upstream termination. A successful provider return is
physical-stop evidence even if a later cancellation checkpoint, output validation,
version check or storage write fails; other uncertain attempts require independent
evidence/reconciliation. A failure proven to happen *before* provider entry (input
preparation, sealed-binding drift, or a pre-entry cancellation checkpoint) is
different: the executor records it on the attempt and the dispatcher confirms `provider_not_entered`, releasing the physical slot instead of stalling
acquisition permanently. This proves that no execution call started, not that no
request reached the provider: pre-entry adapter hooks (request validation,
reported-version probes) may contact a live endpoint. A cancellation, timeout or error raised
inside the provider call is never marked and keeps its reservation.

## Seven mandatory #735 scenarios

**Executed** means observed local Toolbox behavior. **Prepared** means a reusable
operational stimulus exists. **Blocked** identifies a missing external decision,
component or qualification; it is not a passing integrated test.

| #735 scenario | Executed Toolbox evidence | Prepared / blocked integrated evidence |
| --- | --- | --- |
| Publish, lose response, recover/redeliver | Separate processes submit, execute and discard the response; a fresh application recovers identical retained content through REST. A filesystem witness records exactly one provider entry. | Prepared retained operation/result correlation. Blocked: actual Core/SDK delivery and real selected remote provider. |
| Independent restarts and worker loss | Three fresh child processes; acquisition followed by `os._exit(137)`; reopened store preserves authority, command and possibly-active reservation. Replacement is suppressed until explicit no-upstream/exit evidence, then generation 2 completes. Another test holds the old provider active while replacement competes and receives no slot. | Prepared operational restart procedure. Blocked: Core restart, supported native SQLite and target persistence-service/host qualification. The injected crash occurs before provider entry; remote work surviving worker death needs independent termination evidence. |
| Before/during/after logical application | Terminal operational arbitration/retrieval remains separate from logical effects. | Prepared stable correlation and retained result for failpoint injection. Blocked: Core #640's logical persistence and atomic decision/effect/progress tests; no local logical-commit substitute. |
| Duplicate, late and obsolete observations | Concurrent duplicate submission, both cross-mode directions, scoped retrieval and stale-generation/expired-lease terminal attempts cannot execute or overwrite a retained result. Expired result returns 410; late completion after marker deletion returns 404. | Prepared duplicate/stale operational outcomes. Blocked: Core target/context-revision acceptance and logical effect deduplication. Forgotten opaque IDs cannot be recognized on a new submission. |
| Cancellation versus publication | Barriers after the result write cover cancellation-first and success-first order. Cancellation withholds success while the physical artifact survives; acknowledged cancellation does not free an active slot. Queued cancellation survives recreation. | Prepared existing cancellation outcome. Blocked: Core/SDK consumer stopping and real remote publication integration. |
| Admission/concurrency saturation | Pending ceiling 2 and physical ceiling 1; extra admission refused, control lookup succeeds while inference is blocked, pending work subsequently drains. Persistence outage suspends dispatch; recovery does not duplicate provider entry. | Prepared bounded local stimulus. Blocked: agreed deployment limits, real persistence outage/saturation and integrated viability measurements. |
| Observation/failure changes valid next action | Internal typed `fixture_no_recognition` is retained/redelivered separately from invalid LaTeX, cancellation and availability; no implicit execution retry. | Prepared internal no-match stimulus only. Blocked: final public no-recognition mapping, capability/provider/version and Core #640's valid bounded replan or explicit no-alternative outcome. No replan is claimed. |

`tests/unit/test_durable_async_lifecycle.py` contains the assertions; its fixture
uses the published math interface and strict output validator. The no-match
exception is deliberately a **test-only internal type/code**, not a new public
wire contract. No empty LaTeX is reported as conforming success.

## Retention and pending decisions

Preserve the ratified [single-host record, decision 4](https://github.com/A11yDevs/acessilia/blob/c5f75142383c1b9c0ce7a62aa76cb4a7fa34d298/docs/adr/candidate/HUMAN-RATIFICATION.md):
deduplication is window-bounded, IDs remain opaque and automatic replay after
expiry is prohibited. UUIDv7/watermarks and server-side post-marker late-ID
rejection are deferred. Results expire without changing historical terminal
state. While a marker exists, replay cannot resurrect its result. After deletion,
lookup/late completion returns 404 and a dispatcher has no eligible row; **a new
submission of that forgotten opaque ID cannot be distinguished from new work**.
Consumers must prohibit that submission under the same or a fresh ID. These tests
do not claim perpetual server rejection or Core logical acceptance.

The existing defaults remain configurable (result 86,400 s, marker 604,800 s,
artifact grace 300 s). Tests use 60/300/15 s and explicit test-clock boundaries;
these numbers establish no agreed cross-component recovery window. Core #639,
#640 and the maintainer must approve dependency/restore horizons separately.

The candidate [REST submission surface](https://github.com/A11yDevs/acessilia/blob/c5f75142383c1b9c0ce7a62aa76cb4a7fa34d298/docs/adr/candidate/package/rest-operational-contract.md)
remains **pending**, owned by Toolbox contract owners / maintainer with Core
#632/#639 interoperability review. The pin in Draft Core #1083 is candidate
provenance, not public-contract adoption. A later authorized route can delegate
to this factored internal path. Real provider/no-recognition selection, integrated
Core persistence/replanning, rollout/rollback qualification and release acceptance
remain blocked/pending under #255/#735. No merge, deployment, issue closure,
default durability or `enforce` activation is included.

## Local validation

Existing cached Python 3.12.13 and Toolbox dependencies were reused through
`PYTHONPATH`; no packages were installed. One pytest worker, no Docker/Compose,
full suite or heavyweight qualification. Equivalent portable commands (interpreter
and environment paths omitted) are:

```sh
python -m pytest tests/unit/test_durable_async_lifecycle.py \
  tests/unit/test_durable_operations_store.py \
  tests/unit/test_durable_operations_w1_regressions.py \
  tests/unit/test_durable_identity_and_targeted_acquire.py \
  tests/unit/test_durable_remote_lifetime.py tests/unit/test_durable_rest_wiring.py \
  tests/unit/test_artifact_publication_cancellation.py \
  tests/unit/test_output_validation.py tests/unit/test_published_contract.py \
  tests/unit/test_architecture.py tests/integration/test_rest_api.py -q --tb=short
```

Observed: **242 passed, 24.00 s**, no skips, before the final additional active-old-
provider case; production source is unchanged by that test-only extension. The
final lifecycle rerun observed **20 passed, 7.15 s**, no skips. Static checks,
exact delivery SHA and CI status are recorded in the ACP report. Scoped Ruff and
mypy cover the six affected source modules;
`git diff --check` checks whitespace. The published-contract and architecture
tests are included above. Existing deprecation warnings do not represent skips.

Correction round (review RV-01/RV-02, at a later HEAD than the figures above): a
failure proven to happen before provider entry now releases the physical
reservation, with regression tests that a queued command still runs afterwards
and that a failure raised inside the provider call keeps its reservation. The
lifecycle suite then observed **22 passed**, and a broader focused selection
(the same modules plus executor, operations, cancellation-authority and guard
suites) **297 passed** with two failures that also fail on the unmodified
previous HEAD in this environment
(`test_committed_openapi_document_matches_the_app` and
`test_provenance_and_cache_bind_input_versions_and_repeat_the_same_observations`).
The SQLite version below is per interpreter environment (RV-02).

**Native qualification blocked:** the SQLite library loaded by the CPython
3.12.13 environment used for this local run is **3.50.4** (another interpreter
installed on the same host bundles a newer one, so this is an environment
observation, not a host-wide fact). Existing unit fixtures, including explicit
setup inside the independent test processes, simulate only the supported-version
observation on that environment.
Actual file transactions/process exits are exercised, but this is **not** evidence
of the required native SQLite >=3.51.3, target storage durability, live provider,
isolated clean installation or cross-service integration. The production startup
guard is unchanged and still refuses this native library. Existing #258/#259
container evidence is historical, not a rerun on this delivery. Host reboot,
power loss, storage loss and multi-host HA remain **NOT DEMONSTRATED**.

Test sensitivity: provider-entry counts and a forbidden volatile-registry sentinel
detect hidden re-execution/fallback. Publication barriers observe physical objects
separately from the terminal result. The exact lease-boundary assertion would
fail without the new expiry guard (static counterfactual; no mutation experiment
was executed). Core effect uniqueness requires Core evidence and is not inferred
from these operational counts.
