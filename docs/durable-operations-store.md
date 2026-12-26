# Durable Operational Store (SQLite WAL — Toolbox #255)

- **Scope:** Single-host pilot durable operational store (`0.3.0`), opt-in only.
- **Common contractual reference (pinned):** `A11yDevs/acessilia` branch
  `docs/adr-candidate-recoverable-identified-operations` (Draft PR `#1083`, including
  `HUMAN-RATIFICATION.md`), commit `c5f75142383c1b9c0ce7a62aa76cb4a7fa34d298`.
- **Defaults preserved:** Legacy process-local behavior, `contract/toolbox-contract.json`,
  `schemas/latex@1.json`, and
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
- **Logical completion does not confirm physical termination (AR-03):**
  `complete_attempt()` arbitrates `finished`/`failed`/`cancelled` independently and keeps
  an unconfirmed attempt `POSSIBLY_ACTIVE`, with no invented `worker_completed` evidence.
  A remote timeout, lost connection, other error raised by the provider call or
  client-process exit is not proof that the provider stopped. Completion is confirmed
  separately, as `provider_termination_confirmed`, once the provider call has returned
  normally; exceptional paths remain charged until explicit evidence. A failure *after*
  that return does not undo it: when a cancellation checkpoint, output validation, the
  reported-version check, or an artifact or cache write fails on a returned result, the
  executor has already recorded the return on the attempt and the caller confirms
  the same evidence kind, with a detail that names this case. The result is still withheld.
  The other exception is a call that never started: when the executor fails before invoking the
  provider (manifest or input validation, output-contract preparation, cache-key
  preparation, a cancellation checkpoint), it records that on the attempt and the
  caller confirms `provider_not_entered`, because no execution call was started. A cache hit
  records the same, so interrupting the task that awaits it also releases the slot. A task interrupted while
  its acquisition still runs in a worker thread confirms the same kind for the attempt that
  thread acquired, because the executor was never called; if the acquisition itself failed,
  its commit is unknown and nothing is released. An interruption with that evidence is
  retained as `409 operation_interrupted_before_execution`; `operation_outcome_uncertain`
  stays for interruptions after the provider call may have started. The former is terminal
  and proves that no provider execution started, but it does not authorize an automatic
  resubmission: repeating is the requester's decision, under a new operation identity. Adapter
  hooks run before that point (request validation, reported-version probes) may still
  contact a live endpoint; the evidence covers execution, not every provider request.
  The last exception is work that never started: when the provider call fails because no
  connection to the service was ever established (refused, unknown host or connection
  timeout) or because its package is not installed, the adapter notes it on the attempt and the caller confirms
  `provider_not_entered`, with a detail that names this case. Without it, a stopped service
  kept one slot per refused call and ended up blocking every capability (#376).
  A failed call also ends when its work did (#378), confirmed as
  `provider_termination_confirmed` with a detail that names this case. The adapter notes the
  answer to each execution request, and the slot is released when the last one was final and
  none was lost. An error answer is final, and so is an answer the adapter cannot use. Not
  final: `202`, which promises work; `408`, `499`, `502`, `503`, `504`, `520`, `522` and
  `524`, where a timeout or a gateway may hide a service that goes on. The `503` of the sidecars in `docker/` is final,
  because they give it before starting any work. A provider with `transport: in_process` has no
  other computation, so its exception ends it.

  This rests on what each service does, checked in its source:

  | Service | Where it works | What proves the end |
  | --- | --- | --- |
  | sidecars in `docker/` | inside the request | any final answer, and `503` |
  | docling-serve 1.37.0, local engine | in a worker the request waits for | any final answer; when the wait expires it answers `504` |
  | mineru-api 4.0.12 | in a task that outlives the request | `200`, `409`, or a `4xx` to the submission |
  | nougat-ocr 0.1.17 | inside the request | any final answer |
  | OpenAI-compatible models and TeleOCR | outside this repository, assumed inside the request | any final answer |

  A new HTTP adapter, or a new version of one of these services, needs the same check before
  it relies on `note_answer`.

  Any other cancellation, timeout or error raised inside the provider call is never marked and
  keeps its reservation, including a connection lost after the request was sent and a poll that
  fails after the service accepted the work. A local supervisor may confirm its own joined computation,
  without generalizing that evidence to independent HTTP providers. Live artifacts and
  terminal markers remain protected while the physical reservation is unresolved.
- **Verifiable evidence required:** A `POSSIBLY_ACTIVE` attempt transitions to
  `CONFIRMED_STOPPED` (releasing its slot and changing `physical_execution` to `drained`)
  ONLY through `confirm_attempt_terminated()` or `confirm_worker_terminated()` carrying a
  valid `evidence_kind` (`worker_exit_confirmed`, `provider_termination_confirmed`,
  `provider_not_entered`, `worker_returned_after_fence`, or `operator_reconciled`) and
  non-empty `evidence_detail`.

REST applies `TOOLBOX_MAX_CONCURRENT_EXECUTIONS` to durable acquisition as well as its
local request semaphore. Releasing a drained HTTP request's local slot does not free its
possibly-active remote reservation: a queued operation refused by the durable physical
budget returns `503 provider_unavailable` with `terminal: false`, without starting a provider.
Elapsed leases/deadlines and retries of a retained terminal failure cannot reuse that slot.
See [the AR-03 regression evidence](259-ar03-physical-lifetime.md).

## 4. Explicit Retention and Recovery Policy (`DO-05`)

Deduplication in `0.3.0` is **window-bounded** and keyed by
`(authority_id, operation_id)`, aligned with ADR-0044 and Core `#639`/`#640`. The
`operations` table primary key is already that pair, so the same opaque
`operation_id` under two independent store authorities names two independent
operations, while replay within one authority joins the retained outcome only when
the immutable `task_id` and sealed command fingerprint match. `operation_id` stays
opaque (UUIDv4 accepted) and the key did not change in this release, so existing
schema-v2 stores need no migration. **`UUIDv7` and retention watermarks are
intentionally not implemented in `0.3.0`.** Four retention domains are managed
explicitly and independently:

| Domain | Configuration / Boundary | Retention and Recovery Behavior |
| --- | --- | --- |
| **(a) Result payloads** | `RetentionPolicy.result_ttl_s` (`T_result`, default `604800` s = 7 days) | Retained for terminal `finished` operations until `result_expires_at`. Phase 1 pruning clears `result_inline_json` and `result_artifact_id`, sets `result_availability='expired'`, and **preserves `state='finished'`**. `get_result()` raises `OperationResultExpiredError` (HTTP `410`); identical replays observe the expired marker without re-execution or payload resurrection. |
| **(b) Deduplication / outcome markers** | `RetentionPolicy.marker_ttl_s` (`T_marker >= T_result`, default `604800` s) | Retains `(authority_id, operation_id)`, immutable `task_id`, `command_fingerprint`, terminal `state`, `cancel_requested`, and sanitized failure/cancel disposition through `marker_expires_at`. Phase 2 pruning deletes expired terminal markers ONLY when no `ACTIVE` or `POSSIBLY_ACTIVE` physical attempts remain AND no `operation_artifacts` row is still protected, advancing `earliest_retained_at`. Post-expiry automatic re-execution remains forbidden by contract. |
| **(c) Live input/output artifacts** | `operation_artifacts` + `RetentionPolicy.artifact_grace_s` (`T_artifact >= T_result`) | Input artifacts are protected atomically in the admission transaction across all non-terminal states and through `result_expires_at + artifact_grace_s` (or `completed_at + artifact_grace_s` on failure/cancel). Output artifacts are protected atomically at terminal `finished` commit through `result_expires_at + artifact_grace_s`. Phase 2 never deletes an operation while any of its artifacts remain protected, so the `ON DELETE CASCADE` on `operation_artifacts` cannot truncate this window even when `T_marker == T_result`. Shared content is never deleted on cancellation (ADR-0035). |
| **(d) Operational states** | `queued`, `running`, `reconciling` vs `finished`, `failed`, `cancelled` | Non-terminal operations are never purged by retention. Terminal operations with unconfirmed `POSSIBLY_ACTIVE` physical attempts are retained until physical termination is confirmed so `DO-03` accounting is never lost. |

### Pilot values for the retention windows (#322 step 3)

The shipped defaults are **Toolbox-local pilot parameters**, configurable per deployment:

| Window | Env var | Default |
| --- | --- | --- |
| Result payload (`T_result`) | `TOOLBOX_DURABLE_RESULT_TTL_SECONDS` | `604800` (7 d) |
| Deduplication / outcome marker (`T_marker`) | `TOOLBOX_DURABLE_MARKER_TTL_SECONDS` | `604800` (7 d) |
| Artifact grace (`T_artifact`) | `TOOLBOX_DURABLE_ARTIFACT_GRACE_SECONDS` | `300` (300 s) |

They are not Core S2 or S4 decisions, and Core's S2 and S4 remain open. Core `#1097`
(`core640-semantic-spec.md`) and AEP-0003 §6 keep the retention policy as a Draft proposal.
ADR-0041 states "No arbitrary numerical window is established here": the concrete policy and
windows remain open. Re-align these parameters if Core records a decision.
`T_marker >= T_result` is enforced at startup. With the default equality, phase 2
retains an expired marker while its artifacts remain protected, so the HTTP `410`
expired-marker window survives at least through `result_expires_at + artifact_grace_s`; a
deployment that needs a longer `410` window sets `T_marker` strictly greater than
`T_result`. Expiry never re-executes: an expired marker is pruned only without active or
possibly-active physical attempts and without protected artifacts (see the table above).

### Core retention dependency

The default result retention equals the Core journal resume retention
(`EXPIRY_SECONDS` = 7 days, `CORE_JOURNAL_RESUME_RETENTION_S`). A Toolbox
deployment MUST configure `TOOLBOX_DURABLE_RESULT_TTL_SECONDS` greater than or
equal to the Core deployment's journal retention: if the Core increases it, the
Toolbox deployment must follow, otherwise a Core operation could resume after its
Toolbox result was already purged. The marker window must remain `>= T_result`;
phase 2 never prunes a marker whose artifacts are still protected, so with the
default equality the HTTP `410` expired-marker window is preserved through the
artifact grace. A deployment that needs a longer `410` window sets
`TOOLBOX_DURABLE_MARKER_TTL_SECONDS` strictly greater than the result TTL.

### G07 storage measurement

G07 is measured from `DurableOperationStore.retention_storage_snapshot()` together
with the WAL/disk dimensions of `observability_snapshot()`: configured result,
marker and grace windows; retained inline result payload bytes; result artifact
references; retained and expired markers; and distinct protected artifacts. The
counters are low cardinality (no `operation_id` or `worker_id`) and are recorded
during the qualification run; this document does not claim a production storage
figure. Inline payload bytes are UTF-8 byte counts; payload bytes held by the
external artifact store are outside this DB-side snapshot and are represented only
by the artifact reference count.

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

## 7. REST Wiring and Operational Identity

This opt-in synchronous pilot uses `DurableOperationStore` for identified capability
execution, query, result recovery and cancellation. Unidentified calls and legacy
non-durable deployments retain their existing behavior. The Draft depends on the
SQLite deployment work in [#258](https://github.com/A11yDevs/acessilia-toolbox/pull/258),
which depends on the store in [#257](https://github.com/A11yDevs/acessilia-toolbox/pull/257).
Asynchronous `POST /v1/capabilities/math.recognize:submit` (ADR-0044; #322 step 2)
is opt-in with `TOOLBOX_DURABLE_ASYNC=1` on a configured durable store: `202` for a
fresh admission, `200` with `deduplicated: true` for an identical replay, `409` for a
conflicting command; only `math.recognize@2` is submittable. It does not select a production provider, close
#255, enable durability by default, or qualify a release gate.

### 7.1 Store identity and independent restore procedure

The opaque `tbx-<32 random hex digits>` authority is generated once and persisted in
`store_metadata.authority_id`. Build/OS fingerprints are diagnostic only and never
participate in identity comparisons. Reopening the same store, including a schema-v1
to schema-v2 upgrade, preserves its authority and retained operations.
`TOOLBOX_DURABLE_AUTHORITY_ID` optionally pins an existing authority: using it to
choose a fresh database's identity is rejected, preventing two independent databases
from receiving the same configured value.

Schema v2 also persists a private filesystem binding (`st_dev:st_ino`) separately
from the public authority. A new-file copy, snapshot restore or replacement gets a
new random authority when initialized. All operation/attempt/artifact-reference keys
are rekeyed in one transaction; running operations become `reconciling`, and active
attempts remain `POSSIBLY_ACTIVE`. Cancellation and retained outcomes are preserved.
Neither a copied lease nor elapsed time proves that physical work stopped.

With REST and workers stopped, an independent restore that overwrites the existing
inode MUST renew its identity before reopening service:

```sh
python scripts/renew_restored_store_identity.py /state/operations.db
```

This procedure is also required for independent clones of legacy schema-v1 databases
that predate the filesystem binding. An out-of-band restore of identical bytes into
the same inode cannot be detected from those bytes; bypassing the procedure is outside
this guarantee. Copying live SQLite database/WAL/SHM files independently is unsupported:
stop/checkpoint the source or use SQLite's backup mechanism to obtain a coherent copy.
The topology requires stable local filesystem identity; migration to a different device
or inode is treated conservatively as an independent authority. Network filesystems and
multi-host/shared-volume identity virtualization are unsupported.

The live instance validates its persisted identity and filesystem binding again inside
write transactions. Replacing the database while it is open, removing metadata, or
changing its authority refuses further admission (`503 operation_authority_unavailable`)
instead of writing through a stale independent connection. Unknown identity carries no
positive authority response header.

### 7.2 Authenticated surface for Core/SDK

Every durable operational route requires `Authorization: Bearer <TOOLBOX_API_KEY>`.
The development unauthenticated bypass does not enable this surface. Authentication
precedes identity reads, task matching, replay and mutation; 401 responses disclose no
identity. Public health/readiness diagnostics do not establish a client binding.

| Surface | Meaning |
| --- | --- |
| `GET /v1/operations/authority` | Discovery: `{contract_version: "operations.v1-candidate", authority_id: "tbx-..."}`, plus the authority header. No task scope is required. |
| Response `X-Acessilia-Authority-Id` | The observed live admitting store's opaque identity, including typed errors after authenticated discovery. |
| Request `X-Acessilia-Expected-Authority-Id` | Canonical header from the pinned contract. A mismatch returns `409 authority_mismatch` before preparation/admission/cancellation; admission checks that same store instance and transaction. |
| Request `X-Acessilia-Authority-Id-Expected` | Compatibility alias for the initial unpublished Draft; conflicting canonical/alias values return `400 invalid_input`. Core should use the canonical spelling. |
| `GET /v1/operations/{operation_id}` | Authenticated, immutable `X-Acessilia-Task-Id` scope; versioned state, terminal/cancellation flags, physical accounting, attempt and retention metadata. |
| `GET /v1/operations/{operation_id}/result` | Recover the retained result without rerunning providers or reopening original input; terminal failures retain their typed HTTP error and `details.state`/`details.terminal`. |
| `POST /v1/operations/{operation_id}:cancel` | Same durable record. Unversioned calls retain the strict legacy response and optional expected-authority header; `X-Acessilia-Operations-Profile: operations.v1-candidate` requires an expected-authority header before mutation and returns orthogonal durable state/terminal/cancel flags. |

A consumer discovers the authority, journals it with the operation correlation, then
sends `X-Acessilia-Expected-Authority-Id` on execute/query/result/cancel. A missing expected
header is not continuity proof; unknown/missing identity and unavailable lookup remain
inconclusive, never permission to replay against an independent store. A 404 is a scoped
snapshot, not proof that an earlier ambiguous submission cannot still commit.

Candidate cancellation without an expected authority returns `400 invalid_input` before
calling the store. Both accepted header spellings bind the same request-local store;
replacing the app's configured store during the request cannot redirect the mutation.
The store also checks authority and immutable task scope before changing cancellation
state. Authentication failure, unknown live identity, a scoped 404 or a store write-lock
timeout do not mark the operation terminal or release physical capacity. A transport
timeout or lost response remains ambiguous: clients must recover against the bound
authority rather than infer that cancellation committed or execution stopped.

`docs/openapi.json` includes these additive routes and input headers. Status, result and
versioned cancellation JSON are checked against vendored schemas from contractual
reference `c5f75142383c1b9c0ce7a62aa76cb4a7fa34d298` in
`tests/fixtures/durable_contract/`. The candidate status of that package is preserved.

### 7.3 Execution, recovery and compatibility

The request that wins targeted acquisition executes as a fenced worker and renews its
lease while preparing input/executing. Concurrent joiners poll the durable record at
100 ms intervals for at most 130 s; expiry returns `504 operation_wait_timeout`, with
`terminal: false`, without cancelling the operation. There is no separate volatile
`OperationRegistry` source on this path. Shared execution slots remain occupied until
blocking work and lease renewal have drained.

Query/poll reconciliation moves expired ownership to conservative recovery. Cancellation
survives restart and suppresses reacquisition; possibly active work continues consuming
capacity until explicit physical termination evidence is supplied. The public application
does not start a dispatcher automatically. The opt-in internal `DurableDispatcher` handles
recoverable `math.recognize@2` commands (#322) without a waiting request; its host must
explicitly construct, run and drain it. It admits only parameters the closed @2 object
accepts, refusing others with `400 invalid_input` before admission, and never claims
commands sealed for another capability or version, including `math.recognize@1`. Without that host, queued work still requires an identical
request. Orphaned attempts require reconciliation and physical-termination evidence before
safe retry. See the [internal async evidence and limits](255-async-evidence.md).
Named `POST /v1/artifacts` uploads are refused before admission when the durable
store is enabled, rather than creating an independent volatile operation. Upload input
without operation headers, then use its immutable artifact reference for identified
capability execution. Default non-durable deployments keep their legacy upload path.
Raw-upload bytes are not persisted as a recoverable input artifact. Immutable artifact
references are the contractual input for future asynchronous interoperability; upload
retries also bind filename/media type and are not declared cross-mode equivalent.

The existing executor preserves ADR-0035 publication boundaries and ADR-0040 `observe`
default. Enforced invalid output remains `502 provider_output_invalid`; it is retained
and replayed without new provider execution. Cancellation withholds logical success,
while completed/in-flight shared artifact/cache writes may remain. Authority loss or stale
ownership stops cooperative publication. Legacy identified sync conflicts stay
`400 invalid_input`; the explicitly negotiated candidate profile returns `409 operation_conflict`.

REST replay supports inline results and verified references to the unchanged execution
envelope. The store keeps a synchronous result inline up to 64 KiB; a larger one is
retained by reference, in the artifact store, as every asynchronous result is, up to
64 MiB. If that envelope or one of its outputs cannot be stored and read back, the
operation fails: a result nobody could recover is not a success. There is no independent
preparation/joiner concurrency budget on this pilot path. Retention maintenance is explicit
(`prune_retention`), not a new background service. Public async submission, provider
qualification and consumer integration remain separate work. Post-window server-side
late-ID prevention is deferred by the ratified policy; consumers must prohibit replay
after expiry, including after marker deletion.

## 8. Evidence and qualification boundary

See [the operational evidence report](255-operational-evidence.md) for exact commands and
results. Container tests exercise real TCP HTTP against the real effective SQLite library,
process recreation/upgrade metadata, independent clone/restore/replacement, SIGKILL plus
cancellation reconciliation, typed invalid-output replay and the unchanged observe default.
They intentionally replace `OperationRegistry` with a failing sentinel to detect accidental
volatile fallback. They do not use SQLite-version monkeypatches.

Host reboot and power loss: **NAO_DEMONSTRADO**. No target-host reboot/power-cut storage
infrastructure was exercised; container/process crash evidence is separate. Core #639/#640
and integrated #735 acceptance, real provider inference and release gates remain pending.
