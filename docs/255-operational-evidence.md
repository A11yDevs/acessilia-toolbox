# #255 operational identity and durable REST evidence

The later [internal asynchronous lifecycle evidence](255-async-evidence.md)
records the subsequent dispatcher and reference-replay slice, with its separate
qualification limits. The results below remain the historical synchronous pilot record.

Date: 2026-12-06. This is a Draft pilot report, not release/gate acceptance.
The source revisions below describe the initial Draft; the later AR-03 correction and its
independent validation are recorded in [the physical-lifetime report](259-ar03-physical-lifetime.md).
Contract: `A11yDevs/acessilia@c5f75142383c1b9c0ce7a62aa76cb4a7fa34d298`.
Dependency/base: [#258](https://github.com/A11yDevs/acessilia-toolbox/pull/258),
`f165bb9`, itself based on [#257](https://github.com/A11yDevs/acessilia-toolbox/pull/257).

## Implemented surface and decisions

- Generated opaque identity persisted in `store_metadata.authority_id`; schema-v2
  filesystem binding distinguishes independent physical copies. Restart/schema upgrade
  preserves the same store's authority. Configured identity only pins an existing store.
- New-file clone/restore rekeys records atomically; in-place independent restore requires
  the stopped-service `scripts/renew_restored_store_identity.py` procedure. Cancellation,
  retained outcomes and conservative possibly-active accounting survive rekeying.
- Authenticated discovery: `GET /v1/operations/authority` returns
  `{"contract_version":"operations.v1-candidate","authority_id":"tbx-..."}`
  and `X-Acessilia-Authority-Id`. Core should journal that ID, then send canonical request
  header `X-Acessilia-Expected-Authority-Id` on identified execute/query/result/cancel.
  Initial Draft spelling `X-Acessilia-Authority-Id-Expected` remains an alias; contradictory
  values are refused. Missing expected identity is not continuity proof.
- `GET /v1/operations/{id}` and `/result`, identified capability execution and cancellation
  use one pinned `DurableOperationStore` instance. The write transaction checks that bound
  store again. Unknown identity refuses admission without a positive authority header;
  auth failures disclose no identity. No volatile fallback is allowed for durable work.
- Lease renewal and conservative reconciliation support request-owned workers. Legacy
  unversioned sync conflicts retain `400 invalid_input`; negotiated candidate conflicts
  use `409 operation_conflict`. Cancel projections remain compatible. Existing executor
  publication boundaries and ADR-0040 `observe` default remain intact.
- Named `/v1/artifacts` uploads in durable deployments explicitly refuse before admission,
  rather than creating a separate volatile operation. Upload input without operation
  headers, then invoke a named capability with the immutable artifact reference.

See [the operational guide](durable-operations-store.md#7-rest-wiring-and-operational-identity)
and [generated OpenAPI](openapi.json). Vendored candidate schemas have
[recorded provenance](../tests/fixtures/durable_contract/README.md).

## Executed validation

Source revision `f23826b53450f3b0e8404b452bcc1f30cf0a9304` received the broad checks below.
The final source revision `b243eaedfe03468efb3f0cdd52fe0c8dce825305` adds only the named-upload
refusal, its tests and its documentation; the affected REST suites and real HTTP case were
then rerun. Later report-only commits do not change that source.

| Check | Observed result |
| --- | --- |
| Focused durable store/guard/recovery/identity/wiring, operation binding/completion/identity, publication cancellation and REST API suites | 203 passed, 1 expected host skip; 39.33 s. |
| `tests/unit/test_output_validation.py` | 49 passed; 7.15 s. |
| Six changed source modules under mypy (`--follow-imports=silent`) | Passed. |
| Scoped Ruff and `git diff --check` | Passed. |
| SQLite qualification + real HTTP process suites, serialized by `test-heavy` | 10 passed, no skips; 247.98 s. |
| Final named-upload guard: durable wiring + REST API suites | 52 passed; 6.08 s. |
| Final named-upload/auth/unknown-authority TCP HTTP case | Passed on final source; other four unchanged HTTP cases deselected. |

The host-only skip is
`test_require_supported_sqlite_version_real_host_reports_live_source_id`: the host's
actual SQLite is 3.50.4, below the supported floor. Unit fixtures may simulate the version
observation on that host; they are not native SQLite qualification evidence. The container
tests below use the real loaded library without version/runtime monkeypatches.

Native qualification command (one pytest worker; real images built sequentially):

```sh
TOOLBOX_RUN_SQLITE_IMAGE_QUALIFICATION=1 \
TOOLBOX_DURABLE_TEST_IMAGE=acessilia-toolbox:sqlite-qualification-test-qualified \
test-heavy .venv/bin/pytest \
  tests/integration/test_sqlite_wal_qualification.py \
  tests/integration/test_durable_http_process.py -q --tb=short
```

The image was built with the official #258 Dockerfile amalgamation/checksum/SONAME
replacement. This branch strengthens its build check to explicitly inspect both module
and SQL-engine versions; `assert`/Python optimization cannot bypass it. Qualified image:
`sha256:bd926f29a5c2e835399bd2022885c5cb6f9946239d616ddb31581dc1470ae44f`.
Observed module and engine: `3.54.1`; minimum: `3.51.3`; observed source ID:
`2026-10-16 14:45:20 555e07ef33f69a0957d24d8e555b702464a131d6f1607f4c3c1e4551e8e6ca76`.
The comparison image retains the genuine older library and is refused at guard/startup.
HTTP tests mount the tested source read-only and start actual Uvicorn processes over TCP.

Covered cases: response identity/body agreement; auth-before-disclosure; expected-authority
mismatch before execution; wrong-task non-disclosure; retained success and typed invalid
output after process recreation; build-metadata change without authority change; independent
DB clone/restore/replacement; explicit in-place restore identity renewal; actual SIGKILL
followed by persisted cancellation/reconciliation without another provider call; conservative
possibly-active physical accounting; unchanged `observe`; legacy and candidate conflicts;
and schema-checked status/result/versioned cancellation. A failing registry sentinel detects
accidental process-local fallback. Unit tests additionally exercise schema-v1 to v2 migration,
live-file replacement, filename binding, input-storage-independent replay and lease renewal.

## Pending qualification and limitations

- **Host reboot / power loss: NAO_DEMONSTRADO.** No target-host reboot/power-cut infrastructure
  was exercised. Process/container crash evidence is separate.
- Upgrade evidence covers schema migration and recreation with changed build diagnostics;
  two separately released production application/provider binaries were not deployed.
- Restoring identical bytes into the existing inode, or importing a pre-binding schema-v1
  clone, requires the documented independent-restore procedure. Bypassing it is not detected.
  A changed filesystem identity is conservatively an independent authority, even if an
  operator intended a migration. Local stable POSIX storage is required.
- Synchronous request-is-worker pilot only: no async `:submit`/background dispatcher, no
  automatic physical-termination evidence, no production provider inference qualification.
  Queued work requires a matching request; orphaned possibly-active attempts require evidence
  before safe retry. No independent preparation/joiner concurrency budget was introduced.
- REST replay is inline-only with the store's 64 KiB cap; result-by-reference replay remains
  pending. Retention maintenance remains explicit. Post-marker late-ID prevention is not
  implemented. A 404 does not authorize a new execution after an ambiguous submission.
- No full local suite, CI acceptance, Core/SDK integration, G05–G08 qualification, merge,
  release, default durability activation or default `enforce` activation was performed.
