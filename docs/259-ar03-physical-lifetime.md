# #259 AR-03: logical outcome versus physical termination

Correction of the P1 finding against initial Draft HEAD
`48c2da7677c15fac573d4bf36df159df78eeeda3`, on the existing #259 branch.
Contract reference remains `c5f75142383c1b9c0ce7a62aa76cb4a7fa34d298`.
No public state, error code, schema or default activation changes are introduced.

## Resulting behavior

`complete_attempt()` commits the fenced **logical** outcome, including cancellation
precedence, and separately leaves any unconfirmed physical attempt `POSSIBLY_ACTIVE`.
It no longer manufactures `COMPLETED`, `worker_completed` or a physical finish timestamp
from the fact that the Python caller returned or raised. Existing independently confirmed
attempts remain confirmed when their logical outcome is committed later.

The REST exception path can therefore retain `504 provider_timeout`,
`503 provider_unavailable` or winning `409 operation_cancelled` without claiming that
remote computation stopped. Replaying those retained outcomes starts no provider.
Local request/thread resources can drain while the independent durable physical reservation
remains charged. Durable acquisition now uses the same configured
`TOOLBOX_MAX_CONCURRENT_EXECUTIONS` limit, and refuses queued work at the physical budget
without executing it. Live artifact protection and terminal-marker retention also respect
possibly-active terminal attempts.

Physical release requires the existing explicit confirmation APIs and valid evidence.
REST separately confirms an actual successful synchronous result after logical arbitration;
the exception path never takes that branch. A local supervisor can provide evidence for
its own joined computation. An HTTP client's timeout, connection loss or process exit is
not proof of termination of an independent remote provider. Lease/deadline expiry and
ordinary reconciliation alone do not free the reservation.

## Executed checks

- **20 passed**: durable store, W1 recovery and the new remote lifetime regression module.
- **202 passed, 1 expected skip** across the additional 203-case REST, identity, guard,
  Docling, output-validation, completion and publication-cancellation selection, counting
  its final isolated rerun. The first selection had one request-double failure: its
  `SimpleNamespace` lacked the per-request `state` already used by #259. Adding that field
  preserved all assertions, and the affected test then passed independently; the other
  successful cases were not unnecessarily rerun.
- Scoped Ruff passed for changed source and tests; mypy passed for the four affected
  source modules (`--follow-imports=silent`); `git diff --check` passed.

Core DO-03 regression command (single pytest worker):

```sh
.venv/bin/pytest \
  tests/unit/test_durable_remote_lifetime.py \
  tests/unit/test_durable_operations_store.py \
  tests/unit/test_durable_operations_w1_regressions.py -q --tb=short
```

The four new boundary cases use an actual TCP HTTP server whose handler remains active
after the client times out or loses its connection, with and without cancellation winning.
They call the real `DoclingMathProvider._convert` transport/error normalization through the
REST execution path. Assertions cover persisted `POSSIBLY_ACTIVE`, absent termination
evidence/timestamp, reopen, elapsed deadlines, cancellation, artifact/marker retention,
same-ID replay, refusal of a different operation at physical limit one, invalid deadline
evidence, and release only after the test supervisor actually releases and joins the remote
computation. A subsequent operation can then acquire capacity. Local confirmation before
logical failure and generation fencing remain covered separately.

These host tests reuse the existing older-host SQLite-version observation fixture; they
are real HTTP lifetime tests, not new native SQLite/Docker qualification. The actual SQLite
qualification remains the separate initial #258/#259 evidence. No heavy suite, Docker build,
manual CI workflow, merge or release gate was run for AR-03. Remote CI status for the pushed
HEAD is reported separately in the worker delivery; no CI success is inferred from local tests.

## Conservative limits

Exceptional executor paths without independently supplied proof retain capacity even when
a particular local implementation may already have stopped. Such providers/supervisors
must submit valid scoped evidence; the generic REST layer does not infer it from exception
classes. Since #376 one case has that proof: an adapter whose execution request never got a
connection, or whose package is not installed, notes it on the attempt, and the slot is released.
Since #378 a final answer to every execution request, an error included, is proof too. This can deliberately
reduce availability until reconciliation supplies real proof.
Previously persisted false `worker_completed` rows from the buggy Draft are not automatically
rewritten; existing stores require an operational audit before production use. The initial
pilot's async-dispatch, result-reference and host-reboot/power-loss limitations are unchanged.
