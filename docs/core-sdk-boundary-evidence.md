# Focal Core/SDK–Toolbox HTTP evidence

Contract reference: `c5f75142383c1b9c0ce7a62aa76cb4a7fa34d298`.
Draft/Proposed, ADR-0040 `observe`; no merge, deployment or gate activation.

## Final Core #1086 repin (RV-07)

The remote HEAD of `marceloakira/core-reconcile-1084-1085` was confirmed as
`00a4da21ba64c1d7abf6889633dc4a9b9d77ace8` on 2026-12-06. Both
`sdk-output-contract` and `core-durable-boundary` pin that exact revision.
The delta from `bb73aa7db38d79e257192ce8293e636a5a06d9e2` changes only
`tests/test_api.py`; production code and contract reference remain unchanged.

Final qualification requires a new green CI run on the Toolbox HEAD carrying
this pin. It reruns SDK output recovery over HTTP, the integrated Core durable
HTTP test and all six cancellation scenario groups below, and rejects skipped
tests. The exact Core and Toolbox revisions are printed by the boundary job.
Results from earlier Toolbox or Core commits do **not** qualify this final pin;
the previous local results below are historical evidence only.

## Previous cancellation qualification (historical Core revision)

The previous qualification used Toolbox's server-side fix `e5560a7`, with the
current checkout mounted read-only into the existing qualified runtime image.
`test_core_cancellation_boundary.py` runs six scenario groups over real TCP:

| Scenario | Observed result |
| --- | --- |
| A/B isolation | Independent persisted authorities contain identical operation/task IDs; cancel locates A, mutates only A, and sends no POST to B. Missing/wrong task, authentication and missing/mismatched Expected-Authority refuse before changing persisted state. |
| A → B after discovery | Discovery confirms A; the gateway routes the subsequent POST to B. B returns 409 before mutation; both databases remain byte-for-byte equal at the row level. Neither SDK nor Core retries/fails over that POST. |
| Response correlation | A canonical response read from B, or one for another operation ID, is rejected by the real SDK and Core caller. The original journal binding survives. |
| Inconclusive evidence | Actual 401, scoped 404, delayed TCP response, malformed JSON and UNKNOWN authority each produce an inconclusive failure; Core records `unresolved`, never terminal completion. No secondary mutation follows. |
| Positive canonical evidence | Actual cancellation responses `running` + `terminal=false` + `cancel_requested=true`, and `reconciling` with possibly-active physical work, are accepted as acknowledgement while Core retains `cancel_requested`. `finished` + `terminal=true` + drained physical evidence records finished. No task echo is added to the contract. |
| Fresh Core process / no rebinding | Submission intent is persisted by one interpreter; another starts with an empty registry. Configuring only B refuses without mutation or rebinding; restoring access to A recovers the same operation ID and original authority. |

Historical local result: **6 passed, no skips**, 121.61 seconds, using the then-pinned
Core source and actual SQLite 3.54.1. Focused server-side authority/scope and CI-pin
regressions: **21 passed**. Runs are serialized with `test-heavy`; there is one
pytest driver and the container is capped at two CPUs. CI executes all six
groups alongside the existing actual execution/journal/restart test, prints
the exact checkout SHAs, and rejects skipped tests.
After making the timeout gateway explicitly return without forwarding and
adding the missing-Expected-Authority TCP refusal, the two affected groups
and the existing integrated execution test passed again: **3 passed**, 71.00
seconds, no skips, on the final source tree.

These are real Core journal/SDK/cancellation caller processes and real Toolbox
REST/durable stores. A test-only HTTP gateway injects explicit routing and
response faults. Lifecycle setup uses the actual store's admission, fenced
acquisition, completion, physical termination evidence and reconciliation
methods; it does not simulate an external running provider. The existing
integrated execution test separately covers actual deterministic provider
execution. Snapshots of both `operations` and `execution_attempts` establish
mutation and physical-accounting effects. Unit regressions also assert the
server's mutation entry point is not called on preflight refusals. The REST
dependency binds the authenticated store and checks Expected-Authority; inside
the store transaction, immutable task scope is checked before the
`cancel_requested_at` update.

No production API/schema or unilateral contract change is introduced. This
remains focal qualification, not the full F0–F11 matrix or host reboot/power
loss/external-provider qualification. Draft and `observe` remain unchanged.

## CI absence and correction

The original heads of #258 (`f165bb9`) and #259 (`bb4af1f`) had zero
`pull_request` workflow runs. `.github/workflows/ci.yml` accepted only PRs whose
base was `main`, `develop` or `release/**`, excluding both stacked bases.
Removing only the PR base filter runs the existing jobs on stacked Draft PRs;
push/release restrictions and every existing assertion/skip check remain.
A regression prevents reintroducing PR base/path exclusions.

#258 CI passed at `2eb37b88fcfa2b306327fec671315ea988669c7c`:
<https://github.com/A11yDevs/acessilia-toolbox/actions/runs/47665325499>.
The real-host SQLite regression now asserts rejection on an actually
below-floor engine instead of skipping that branch; it still requires a live
source ID on a qualified engine. It does not pretend an old engine is qualified.

Running #259's formerly absent CI exposed two stale direct-handler fixtures
(missing request state / response object) and an OpenAPI 413 description
dependent on the Python/FastAPI HTTP-status phrase. Fixtures now pass the real
handler inputs and retain their cancellation/event-loop assertions. The
published 413 description is explicit and stable; snapshot comparison remains.
The tests job now installs the existing production `uv.lock` with hash
verification instead of resolving fresh dependencies: the unbounded install
had selected FastAPI 0.165.2/Pydantic 2.14.4, whose generated upload schema
differs from the locked production versions. No test or assertion is removed.
The clean Core checkout is read-only; fixture data/log/temp paths are supplied
before importing its actual settings, rather than relying on local directories.

## Earlier integrated qualification (historical Core revision)

`tests/cross_project/test_core_durable_boundary.py` uses the actual Core-owned
SQLite journal, `remote_operation`, SDK transport and durable Toolbox REST over
TCP. Core runs in fresh interpreters against source pinned to
`19474f2ced6f98b7fb2b6517b27e8fa3c62006a3` (#1086). A deterministic provider
fixture makes executions and physical occupancy observable; it is not a
qualification of a real external provider or the complete Core pipeline.
No SQLite version, journal, authority or HTTP response is mocked.

Local command (serialized, one test driver, container capped at two CPUs):

```sh
ACESSILIA_CORE_ROOT=/path/to/acessilia \
TOOLBOX_DURABLE_TEST_IMAGE=toolbox-identity-255:local \
test-heavy /path/to/toolbox-venv/bin/python -m pytest \
  tests/cross_project/test_core_durable_boundary.py -q -s \
  --junitxml=/tmp/core-boundary-results.xml
```

Result: **1 passed, no skips**, 43.39 seconds. Both services use actual stdlib
SQLite 3.54.1; Core reports source ID
`2026-10-16 14:45:20 555e07ef33f69a0957d24d8e555b702464a131d6f1607f4c3c1e4551e8e6ca76`.
CI builds the qualified production image and pins the companion Core SHA;
the new job prints exact source revisions and rejects skipped tests.

Observed assertions:

- Authenticated discovery confirms the store-issued identity.
- Input is staged without operation headers, then execution references that
  immutable artifact. At HTTP ingress an independent connection reads Core's
  persisted identity, submission timestamp and matching SDK attempt ID.
- A successful response confirms authority. A fresh Core process reuses the
  operation ID and replays the result without another provider execution.
- When Core's wait times out, its journal remains `unresolved` while Toolbox's
  provider is physically `active`. Another operation gets HTTP 503 and cannot
  consume that occupied slot. Actual provider completion drains the slot;
  a fresh Core process resumes the same ID and retained result.
- Across both logical operations the provider executes exactly twice; replay
  and timeout recovery add no executions.
- A stopped-service independent file restore changes the store identity.
  At the same URL seen by Core, real discovery returns a mismatch and the SDK
  raises substitution before execution; the original journal binding survives.

The two SQLite databases live in a disposable Docker **local volume**, shared
by processes in the same kernel. An initial Docker Desktop host bind mount
showed divergent WAL views between processes and was rejected as a qualifying
filesystem. Only control files/source/artifacts use host binds. Test volumes
and containers are removed in fixture cleanup. This introduces no production
runtime, service or infrastructure.

## Accepted path, rollout and limitations

Core verification is explicitly opt-in and defaults off until the deployed
Toolbox identity surface exists. In the opted-in extraction pilot, upload is
input staging outside recoverable operations; execution uses an immutable
artifact on one deployment. Missing/incompatible storage, staging failure or
an independent secondary cannot silently fall back to direct file submission.
Text normalization retains its bounded inline input. Identified upload is
refused by #259; asynchronous dispatch and reference-only result replay are
not supported. Inline replay retains the 64 KiB/retention limits.

Integrate Toolbox #257 → #258 → #259. Core #1086 contains the current #1084
foundation (`7f75e23a` is an ancestor), supersedes #1084 and #1085, and should be
integrated once. Existing PRs remain open Drafts. Deploy Toolbox code first
with durable admission still off for legacy traffic; deploy Core with
verification off; qualify both SQLite processes and coordinate activation of
the durable pilot and verified callers. Never activate verification against
an absent identity surface or send legacy identified uploads into that pilot.

RV-03 is addressed by this rollout/configuration contract and endpoint-absent
caller regressions. RV-05's real 409 substitution diagnostic and RV-06's SDK
debug logging are fixed. RV-04 remains a known availability limit: verified
routing does not search a secondary after a primary mismatch/probe failure;
configure the bound deployment first. Refusal never silently dispatches to an
independent authority.

This is focal evidence, **not F0–F11 qualification**. Host reboot/power loss,
real provider behavior, async execution, reference-only replay, post-marker
late-ID enforcement and release/default activation remain unqualified.
