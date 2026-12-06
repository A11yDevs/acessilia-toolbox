# Durable Operational Store (SQLite WAL — Toolbox #255)

- **Scope:** Single-host pilot durable operational store (`0.3.0`), opt-in only.
- **Common contractual reference (pinned):** `A11yDevs/acessilia` branch
  `docs/adr-candidate-recoverable-identified-operations` (Draft PR `#1083`, including
  `HUMAN-RATIFICATION.md`), commit `c5f75142383c1b9c0ce7a62aa76cb4a7fa34d298`.
- **Defaults preserved:** Legacy process-local `OperationRegistry`, published REST OpenAPI
  (`docs/openapi.json`), `contract/toolbox-contract.json`, `schemas/latex@1.json`, and
  `TOOLBOX_OUTPUT_VALIDATION=observe` (ADR-0040) remain unchanged by default.

## 1. Architecture and Component Autonomy

The store (`acessilia_toolbox.core.durable_operations.DurableOperationStore`) uses Python's
standard-library `sqlite3` in WAL mode with zero external services, zero message brokers
(`DO-01`), zero speculative multi-DB abstractions, and zero imports from `acessilia_core` or
`acessilia_sdk` (ADR-0002).

- **Independent database:** Toolbox owns its own SQLite database file and schema. Core owns
  its journal independently; no database is shared across components.
- **Single-host local POSIX storage:** The database directory must reside on local POSIX
  storage (`ext4`/`xfs`, local Docker volume or bind mount) supporting coherent POSIX file
  locking and `-wal`/`-shm` sidecars. NFS, SMB/CIFS, EFS, and multi-host shared storage are
  explicitly unsupported.
- **Short transactions (`BEGIN IMMEDIATE`):** Connections use `isolation_level=None` with
  explicit `BEGIN IMMEDIATE` for every write transaction (`PRAGMA journal_mode=WAL`,
  `PRAGMA synchronous=FULL`, `PRAGMA busy_timeout=5000`, `PRAGMA foreign_keys=ON`,
  `PRAGMA wal_autocheckpoint=1000`, `PRAGMA journal_size_limit=67108864`,
  `PRAGMA mmap_size=0`, `PRAGMA temp_store=MEMORY`). Provider calls, HTTP requests, and
  artifact streaming never execute inside a SQLite transaction.
- **Direct transactional acquisition (`DO-01`):** Workers acquire eligible `queued` records
  directly from `operations` via partial index `idx_operations_queued` without an external
  broker or dual-write queue boundary.
- **No effective success without a recoverable result (`AR-01`):** `complete_attempt()`
  refuses (`InvalidInputError`, HTTP `400`) to persist `state='finished'` with
  `result_availability='available'` when both `result_inline` and `result_artifact_id` are
  absent; the operation is left `running` and the physical attempt untouched rather than
  committing success with nothing to recover. Persisted cancellation (`ADR-0035`) is
  arbitrated first and always wins regardless of this check. For a result delivered by
  reference, verifying the referenced artifact's existence and retention protection is the
  calling operational adapter's responsibility, performed with its own artifact store
  strictly BEFORE calling `complete_attempt` — never inside the short SQLite write
  transaction, which never streams or re-opens artifact payloads.

## 2. Startup Guard for Upstream SQLite >= 3.51.3

SQLite versions below upstream `3.51.3` lack the WAL-reset corruption fix. Before creating
directories, opening the database file, reporting readiness, or acquiring work:

- `inspect_effective_sqlite_version()` inspects `sqlite3.sqlite_version_info`,
  `SELECT sqlite_version()`, and `SELECT sqlite_source_id()` on the same ephemeral
  `:memory:` connection to verify the effective loaded `libsqlite3` binary and its
  upstream provenance at runtime, taking the conservative minimum of the
  module-reported and engine-queried version so a partial spoof of either signal
  cannot pass.
- `require_supported_sqlite_version()` raises `SqliteVersionUnsupportedError`
  (`ConfigurationError`, HTTP `500 configuration_error`) explicitly via conditional logic —
  never `assert`, so `python -O` cannot disable it.
- `check_durable_store_readiness()` and `DurableOperationStore.readiness()` return
  `ready=False` (`reason="sqlite_version_unsupported"`) before touching the database path,
  and `/v1/ready` returns HTTP `503` when an opt-in durable store is unhealthy. Both
  readiness objects, the observability snapshot, and `inspect_pragmas()` surface
  `sqlite_source_id` for operational cross-checking against sqlite.org's published
  release info (see `docs/sqlite-qualification.md`).
- Vendor backports on older upstream SQLite versions are not implicitly accepted.

## 3. Conservative Physical Capacity Accounting (`DO-03`)

Each worker acquisition increments `ownership_generation` (fencing token) and records an
`execution_attempts` row with `physical_state = 'ACTIVE'`.

- **Lease expiry does not confirm physical termination:** When `lease_expires_at <= now`,
  `reconcile()` moves the operation from `running` to `reconciling` and transitions its
  attempt from `ACTIVE` to `POSSIBLY_ACTIVE`. The physical capacity slot remains occupied.
- **Upstream deadline expiry does not confirm physical termination:** Even after
  `upstream_deadline_at <= now`, `reconcile()` NEVER transitions `POSSIBLY_ACTIVE` to
  `CONFIRMED_STOPPED` and NEVER frees physical capacity. Overdue attempts are surfaced in
  observability (`physical_attempts_overdue_possibly_active`) for investigation and explicit
  reconciliation.
- **Cancellation does not confirm physical termination:** Cancelling a `running` or
  `reconciling` operation persists `cancel_requested` orthogonally and arbitrates terminal
  `cancelled` without retaining successful output (ADR-0035), while keeping any unconfirmed
  physical attempt charged as `POSSIBLY_ACTIVE`.
- **Verifiable evidence required:** A `POSSIBLY_ACTIVE` attempt transitions to
  `CONFIRMED_STOPPED` (releasing its slot and changing `physical_execution` to `drained`)
  ONLY through `confirm_attempt_terminated()` or `confirm_worker_terminated()` carrying a
  valid `evidence_kind` (`worker_exit_confirmed`, `provider_termination_confirmed`,
  `worker_returned_after_fence`, or `operator_reconciled`) and non-empty `evidence_detail`.

## 4. Explicit Retention and Recovery Policy (`DO-05`)

Deduplication in `0.3.0` is **window-bounded** and preserves opaque `operation_id`
compatibility. **`UUIDv7` and retention watermarks are intentionally not implemented in
`0.3.0`.** Four retention domains are managed explicitly and independently:

| Domain | Configuration / Boundary | Retention and Recovery Behavior |
| --- | --- | --- |
| **(a) Result payloads** | `RetentionPolicy.result_ttl_s` (`T_result`) | Retained for terminal `finished` operations until `result_expires_at`. Phase 1 pruning clears `result_inline_json` and `result_artifact_id`, sets `result_availability='expired'`, and **preserves `state='finished'`**. `get_result()` raises `OperationResultExpiredError` (HTTP `410`); identical replays observe the expired marker without re-execution or payload resurrection. |
| **(b) Deduplication / outcome markers** | `RetentionPolicy.marker_ttl_s` (`T_marker >= T_result`) | Retains `(authority_id, operation_id)`, immutable `task_id`, `command_fingerprint`, terminal `state`, `cancel_requested`, and sanitized failure/cancel disposition through `marker_expires_at`. Phase 2 pruning deletes expired terminal markers ONLY when no `ACTIVE` or `POSSIBLY_ACTIVE` physical attempts remain, advancing `earliest_retained_at`. Post-expiry automatic re-execution remains forbidden by contract. |
| **(c) Live input/output artifacts** | `operation_artifacts` + `RetentionPolicy.artifact_grace_s` (`T_artifact >= T_result`) | Input artifacts are protected atomically in the admission transaction across all non-terminal states and through `result_expires_at + artifact_grace_s` (or `completed_at + artifact_grace_s` on failure/cancel). Output artifacts are protected atomically at terminal `finished` commit through `result_expires_at + artifact_grace_s`. Shared content is never deleted on cancellation (ADR-0035). |
| **(d) Operational states** | `queued`, `running`, `reconciling` vs `finished`, `failed`, `cancelled` | Non-terminal operations are never purged by retention. Terminal operations with unconfirmed `POSSIBLY_ACTIVE` physical attempts are retained until physical termination is confirmed so `DO-03` accounting is never lost. |

## 5. Minimum Observability

`DurableOperationStore.observability_snapshot()` returns a payload-free, low-cardinality
snapshot covering all seven required dimensions (never using `operation_id` or `worker_id`
as metric keys):

1. **Contention:** `busy_errors_total`, `full_errors_total`, `io_errors_total`,
   `contended_tx_total`, `max_write_tx_ms`.
2. **Latency:** bounded rolling window (`256` samples) `min/p50/p95/p99/max/mean` ms per
   operation (`admit`, `read`, `acquire`, `renew`, `complete`, `cancel`, `reconcile`,
   `confirm_stop`, `prune`, `checkpoint`).
3. **WAL growth:** `db_bytes`, `wal_bytes`, `shm_bytes`, `total_bytes`, `wal_peak_bytes`,
   `journal_size_limit_bytes`, `wal_autocheckpoint_pages`.
4. **Checkpoints:** `checkpoints_total`, `checkpoint_stalls_total` (`busy != 0`), and
   `last_checkpoint`.
5. **Disk headroom:** `disk_total_bytes`, `disk_used_bytes`, `disk_free_bytes`,
   `disk_free_ratio`, `min_free_disk_bytes`, `headroom_ok`.
6. **Leases:** `active_leases`, `expired_unreconciled_leases`,
   `renewals_succeeded_total`, `renewals_rejected_total`,
   `stale_completions_rejected_total`.
7. **Uncertain states:** `operations_by_state`, `reconciling_operations`,
   `physical_attempts_active`, `physical_attempts_possibly_active`,
   `physical_attempts_overdue_possibly_active`,
   `terminal_outcome_uncertain_operations`, `result_expired_markers`.

## 6. Evidence Classes and Pending Qualification Boundaries

Keep these three evidence classes strictly separate:

1. **Experimental evidence (`W1` / `W2`):** Isolated disposable prototypes measuring
   SQLite WAL feasibility and container baseline findings. Not production proof.
2. **Automated regression tests (this implementation):** Deterministic unit and
   multi-process regression tests (`tests/unit/test_durable_operations_*.py`) verifying
   the startup guard, `BEGIN IMMEDIATE` multi-process contention, fencing, conservative
   `DO-03`, retention phases, artifact protection, observability, and abrupt process crash
   recovery (`os._exit(137)` / `os._exit(0)`).
3. **Deployment qualification (pending, NOT satisfied by this store alone):**
   - **Container build qualification addressed:** `Dockerfile` now compiles the official
     sqlite.org amalgamation release (checksum-verified against the distributor's own
     published SHA3-256) and overwrites the below-floor system `libsqlite3.so.0`
     (`python:3.12-slim`/Debian trixie ships `3.46.1`) with it, with the effective loaded
     library independently verified at build time, process startup, and per-process
     diagnostics (`sqlite_source_id` provenance). Real (non-mocked), Docker-driven
     positive/negative evidence and the reusable procedure for Core's own journal are in
     `docs/sqlite-qualification.md`; automated coverage in
     `tests/integration/test_sqlite_wal_qualification.py` (opt-in, heavy).
   - Dedicated host-reboot and power-loss qualification on target local POSIX storage
     (strictly separate from process-crash tests).
   - Integrated Core `#639` / `#640` / Toolbox `#255` HTTP qualification (`#735`) and
     separate authorization before enabling durable operations by default or activating
     ADR-0040 `enforce`.

## 7. REST Wiring and Operational Identity (#255 identity + execution/state/cancellation)

This section documents the slice built on top of §1–§6: wiring REST execution, idempotent
status (via replay) and cancellation to this store instead of the process-local
`OperationRegistry`, plus the authenticated identity surface Core can rely on. Implemented in
`acessilia_toolbox.api.durable_wiring` and wired into `acessilia_toolbox.api.rest`
(`execute_capability`, `cancel_operation`). **Still opt-in and additive**: unchanged unless both
`TOOLBOX_DURABLE_OPERATIONS_DB` is set AND the caller sends `X-Acessilia-Operation-Id`; every
other call keeps today's `OperationRegistry`/stateless behavior exactly as before.

### 7.1 Operational identity (`store_metadata.authority_id`)

- **Opaque, store-bound, persisted:** generated once as `tbx-<16 hex chars>` on first
  `initialize()` of an empty database and persisted in `store_metadata`; every later open of
  the SAME database file rebinds to that SAME value (stable across process restart and
  in-place upgrade). An explicitly configured `authority_id` that disagrees with what is
  already persisted fails closed (`AuthorityMismatchError`, `409`) rather than silently
  rebinding.
- **Distinct for independently initialized databases:** two databases that were EACH created
  fresh (never sharing bytes) always get different generated ids — verified in
  `tests/unit/test_durable_identity_and_targeted_acquire.py::test_fresh_independent_stores_bind_distinct_authority_ids`.
- **Known, explicit limitation for byte-level clones/restores:** because the id is persisted
  INSIDE the database file, a `cp`/snapshot-restore of a populated database's file (including
  its `-wal`/`-shm` sidecars) inherits the SAME authority_id as its origin — identity derived
  purely from file content cannot itself distinguish "the same store after a restore" from "a
  different store that happens to be a clone." This is not fixed by this change; it is
  verified and documented as a limitation in
  `test_file_clone_inherits_authority_but_expected_header_detects_the_swap`. What DOES protect
  a caller against this is §7.2's fail-closed `expected_authority_id` check: a client that
  observed the ORIGINAL authority before the file was swapped for a clone/restore of a
  genuinely different store refuses to admit against it, instead of silently treating the
  swapped-in store as a continuation.
- **Diagnostic build/OS fingerprint is a SEPARATE, non-authoritative signal:**
  `durable_operations_policy.diagnostic_build_fingerprint()` reports `git_commit`, `image_tag`,
  `toolbox_version`, `python_version`, `platform` and the effective loaded SQLite version, for
  human/observability correlation only. It is NEVER compared for admission/fail-closed
  decisions and two stores with identical authority_id can report different fingerprints (a
  rolling upgrade) just as two stores with the SAME fingerprint (same container image) bind
  genuinely distinct authorities.

### 7.2 Authenticated identity surface for Core

Both headers are additive and apply only to the authenticated `execute`/`cancel` endpoints when
a durable store is configured:

| Header | Direction | Semantics |
|---|---|---|
| `X-Acessilia-Authority-Id` | Response | The current store's bound `authority_id`. Set on every durable-backed `execute`/`cancel` response, **including error responses** (e.g. `409 authority_mismatch`, `409 operation_conflict`, `503 operation_authority_unavailable`) via the global `ToolboxError` handler reading `error.details["authority_id"]`, since an error is exactly when a caller most needs to know which authority answered. |
| `X-Acessilia-Authority-Id-Expected` | Request (optional) | A previously observed `authority_id`. A mismatch fails closed BEFORE any admission/mutation (`409 authority_mismatch`) against the SAME store performing the admission. **Absence is inconclusive, never a positive binding**: an omitted header does not assert or confirm continuity with any prior call — it simply runs the call without that check, identical to a client that has never observed an authority before. |

A client establishes a baseline by reading `X-Acessilia-Authority-Id` from any successful
durable-backed response, then supplies it as `X-Acessilia-Authority-Id-Expected` on later calls
it needs to land on the SAME operational authority as before (for example before trusting that
an idempotent replay/cancellation targets the operation it originally submitted).

### 7.3 REST execution/cancellation wiring architecture (pilot scope)

- **Request-is-worker, not a worker pool:** the single-host pilot keeps REST's existing
  synchronous model. The HTTP request that admits a NEW operation (`DurableOperationStore.admit`)
  immediately claims it with the new, targeted `DurableOperationStore.acquire(operation_id=...)`
  — a variant of `acquire_next` that claims exactly the named `queued` row instead of the
  store-wide oldest one, so one HTTP request can never end up executing and returning a
  *different* operation's command. It then calls the SAME `CapabilityExecutor.execute` used by
  the legacy path and commits one authoritative terminal outcome via `complete_attempt`.
- **Cooperative cancellation against durable state:** `operations.ensure_not_cancelled` (used
  throughout `executor.py`/`result_builder.py`/`output_validation.py`) now accepts the new
  structural `CancellableOperation` protocol instead of the concrete in-memory `Operation`
  class. A small `_DurableCancelProxy` satisfies it by reading `cancel_requested` from the
  durable record at each checkpoint — one extra WAL read per checkpoint (cheap, concurrent with
  writers) rather than a free in-memory flag, and unlike the legacy flag this is never a second,
  driftable copy of the authoritative cancellation state.
- **Concurrent retries that do not win the claim poll instead of waiting in-process:** the
  legacy registry's instant async notify/joiner machinery (with its own budgets) is NOT
  reproduced here. A retry whose `acquire` loses the race (or an admission for an operation
  already `running`/`reconciling`) polls `get_operation` every 100&nbsp;ms up to a 130&nbsp;s
  bound, then replays the terminal result once it lands. This trades a little latency for a
  much smaller surface, and is an explicit scope decision for this pilot, not a claim that it
  matches legacy's latency.
- **`execution_slots` capacity is still shared and still enforced** across both paths (legacy
  and durable); it is a plain `threading.BoundedSemaphore` unrelated to operation identity, so
  reusing it is not the same as depending on `OperationRegistry` for identity/state.
- **Replayed results are inline-only in this pilot:** a terminal `finished` outcome whose
  result was persisted BY REFERENCE (`result_artifact_id`, no `result_inline`) is not replayable
  through this REST wiring yet (`ProviderExecutionError`); every automated test here produces
  small inline JSON results, which is the common case today.
- **One intentional behavioral divergence from the legacy registry:** a conflicting retry
  (same `operation_id`, different command) gets the durable store's own `409 operation_conflict`
  instead of the legacy registry's `400 invalid_input`. Both leave the original command/outcome
  untouched; only the error code/status differs. Documented and asserted in
  `test_conflicting_retry_is_a_durable_operation_conflict_not_invalid_input`.
- **No separate preparation-concurrency budget on the durable path**: unlike the legacy
  registry's `preparing()` semaphore, input hashing for the durable path is not independently
  bounded in this pilot (only `execution_slots` bounds actual provider execution). Acceptable
  for a pilot; worth revisiting before wider rollout.

