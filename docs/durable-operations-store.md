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
