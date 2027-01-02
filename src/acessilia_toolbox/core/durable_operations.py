"""Single-host SQLite WAL durable operational store for Acessilia Toolbox (#255).

Pure Python standard-library ``sqlite3`` implementation pinned to the ratified
single-host pilot direction (``A11yDevs/acessilia@c5f75142383c1b9c0ce7a62aa76cb4a7fa34d298``):

- Independent Toolbox database (never shared with Core; zero Core/SDK imports).
- Transactional operational record with direct worker acquisition (DO-01, no broker).
- Explicit startup guard for upstream SQLite >= 3.51.3 before opening or acquiring.
- Short ``BEGIN IMMEDIATE`` write transactions (never holding locks across HTTP/providers).
- Fenced worker ownership generations, lease renewal, and crash recovery (DO-02, DO-06).
- Conservative DO-03 physical capacity accounting: lease or upstream deadline expiration
  never confirms physical termination without explicit evidence.
- Explicit retention separating result payloads, deduplication markers (window-bounded,
  no UUIDv7/watermark in 0.3.0), live input/output artifacts, and operational states.
- Minimum observability covering contention, latency, WAL growth, checkpoints, disk
  headroom, leases, and uncertain states.
"""

from __future__ import annotations

import contextlib
import json
import math
import sqlite3
import tempfile
import threading
import time
import uuid
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from acessilia_toolbox.core.durable_operations_observability import (
    CheckpointRecord,
    DurableStoreObservabilitySnapshot,
    DurableStoreReadiness,
    LeaseMetrics,
    RetentionStorageMetrics,
    StoreMetricsTracker,
    UncertainStateMetrics,
    WalMetrics,
    inspect_disk_metrics,
    inspect_wal_files,
)
from acessilia_toolbox.core.durable_operations_policy import (
    TERMINAL_STATES,
    VALID_CHECKPOINT_MODES,
    AuthorityMismatchError,
    DurableOperationState,
    DurableStoreConfig,
    OperationAuthorityUnavailableError,
    OperationConflictError,
    OperationNotReadyError,
    OperationOutcomeUncertainError,
    OperationResultExpiredError,
    PhysicalExecutionStatus,
    ResultAvailability,
    RetentionPolicy,
    SqliteRuntimeInfo,
    SqliteVersionUnsupportedError,
    StaleOwnershipError,
    TerminalOperationState,
    WalCheckpointMode,
    canonical_artifact_id,
    durable_command_fingerprint,
    inspect_effective_sqlite_version,
    require_supported_sqlite_version,
    validate_authority_id,
    validate_identifier,
    validate_termination_evidence,
)
from acessilia_toolbox.core.errors import (
    ConfigurationError,
    InvalidInputError,
    OperationCancelledError,
    OperationNotFoundError,
)
from acessilia_toolbox.core.fingerprint import canonical_json

SCHEMA_VERSION = 2

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS store_metadata (
    singleton_id         INTEGER PRIMARY KEY CHECK (singleton_id = 1),
    schema_version       INTEGER NOT NULL,
    authority_id         TEXT NOT NULL,
    created_at           REAL NOT NULL,
    earliest_retained_at REAL NOT NULL,
    updated_at           REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS operations (
    authority_id             TEXT NOT NULL,
    operation_id             TEXT NOT NULL,
    task_id                  TEXT NOT NULL,
    capability_id            TEXT NOT NULL,
    capability_version       INTEGER NOT NULL,
    contract_binding_json    TEXT NOT NULL,
    provider_id              TEXT NOT NULL,
    provider_binding_json    TEXT NOT NULL,
    command_fingerprint      TEXT NOT NULL,
    command_payload_json     TEXT NOT NULL,
    state                    TEXT NOT NULL CHECK (
        state IN ('queued', 'running', 'reconciling', 'finished', 'failed', 'cancelled')
    ),
    result_availability      TEXT NOT NULL CHECK (
        result_availability IN (
            'pending', 'available', 'withheld_cancelled', 'none_failed', 'expired'
        )
    ),
    cancel_requested_at      REAL,
    cancel_reason            TEXT,
    ownership_generation     INTEGER NOT NULL DEFAULT 0,
    execution_attempt_number INTEGER NOT NULL DEFAULT 0,
    current_attempt_id       TEXT,
    current_worker_id        TEXT,
    lease_expires_at         REAL,
    max_attempts             INTEGER NOT NULL DEFAULT 3,
    repeatable               INTEGER NOT NULL DEFAULT 1 CHECK (repeatable IN (0, 1)),
    result_inline_json       TEXT,
    result_artifact_id       TEXT,
    error_json               TEXT,
    provenance_json          TEXT,
    admitted_at              REAL NOT NULL,
    updated_at               REAL NOT NULL,
    completed_at             REAL,
    result_expires_at        REAL,
    marker_expires_at        REAL,
    result_purged_at         REAL,
    PRIMARY KEY (authority_id, operation_id)
);

CREATE INDEX IF NOT EXISTS idx_operations_queued
    ON operations (authority_id, admitted_at, operation_id)
    WHERE state = 'queued' AND cancel_requested_at IS NULL;

CREATE INDEX IF NOT EXISTS idx_operations_running_lease
    ON operations (authority_id, lease_expires_at)
    WHERE state = 'running';

CREATE INDEX IF NOT EXISTS idx_operations_reconciling
    ON operations (authority_id, updated_at)
    WHERE state = 'reconciling';

CREATE INDEX IF NOT EXISTS idx_operations_retention
    ON operations (authority_id, completed_at, result_expires_at, marker_expires_at)
    WHERE completed_at IS NOT NULL;

CREATE TABLE IF NOT EXISTS execution_attempts (
    attempt_id                  TEXT PRIMARY KEY,
    authority_id                TEXT NOT NULL,
    operation_id                TEXT NOT NULL,
    ownership_generation        INTEGER NOT NULL,
    execution_attempt_number    INTEGER NOT NULL,
    worker_id                   TEXT NOT NULL,
    provider_binding_json       TEXT NOT NULL,
    started_at                  REAL NOT NULL,
    lease_expires_at            REAL NOT NULL,
    upstream_deadline_at        REAL NOT NULL,
    physical_state              TEXT NOT NULL CHECK (
        physical_state IN ('ACTIVE', 'POSSIBLY_ACTIVE', 'CONFIRMED_STOPPED', 'COMPLETED')
    ),
    termination_evidence_kind   TEXT,
    termination_evidence_detail TEXT,
    finished_at                 REAL,
    FOREIGN KEY (authority_id, operation_id)
        REFERENCES operations (authority_id, operation_id) ON DELETE CASCADE,
    UNIQUE (authority_id, operation_id, ownership_generation)
);

CREATE INDEX IF NOT EXISTS idx_attempts_physical
    ON execution_attempts (authority_id, physical_state, upstream_deadline_at)
    WHERE physical_state IN ('ACTIVE', 'POSSIBLY_ACTIVE');

CREATE TABLE IF NOT EXISTS operation_artifacts (
    authority_id    TEXT NOT NULL,
    operation_id    TEXT NOT NULL,
    artifact_id     TEXT NOT NULL,
    role            TEXT NOT NULL CHECK (role IN ('input', 'output')),
    protected_until REAL NOT NULL,
    PRIMARY KEY (authority_id, operation_id, artifact_id, role),
    FOREIGN KEY (authority_id, operation_id)
        REFERENCES operations (authority_id, operation_id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_operation_artifacts_lookup
    ON operation_artifacts (artifact_id, protected_until);
"""


# ---------------------------------------------------------------------------
# Frozen domain DTOs
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class OperationRecord:
    authority_id: str
    operation_id: str
    task_id: str
    capability_id: str
    capability_version: int
    provider_id: str
    command_fingerprint: str
    state: DurableOperationState
    result_availability: ResultAvailability
    physical_execution: PhysicalExecutionStatus
    cancel_requested: bool
    cancel_reason: str | None
    ownership_generation: int
    execution_attempt_number: int
    current_attempt_id: str | None
    lease_expires_at: float | None
    created: bool
    admitted_at: float
    updated_at: float
    completed_at: float | None
    earliest_retained_at: float
    result_expires_at: float | None
    marker_expires_at: float | None
    result_purged_at: float | None
    result_inline: dict[str, Any] | None
    result_artifact_id: str | None
    error: dict[str, Any] | None
    provenance: dict[str, Any] | None
    tx_ms: float

    @property
    def terminal(self) -> bool:
        return self.state in TERMINAL_STATES

    @property
    def deduplicated(self) -> bool:
        return not self.created

    def legacy_cancel_projection(self) -> dict[str, Any]:
        """Project durable state onto the strict legacy ``OperationCancelResponse``.

        Preserves ADR-0019 / legacy SDK compatibility: never emits ``queued`` or
        ``reconciling`` or extra fields.
        """
        if self.state in TERMINAL_STATES:
            legacy_state: str = self.state
        elif self.cancel_requested:
            legacy_state = "cancel_requested"
        else:
            legacy_state = "running"
        return {
            "operation_id": self.operation_id,
            "state": legacy_state,
            "cancel_requested": self.cancel_requested,
        }


@dataclass(frozen=True)
class OperationResultRecord:
    authority_id: str
    operation_id: str
    capability_id: str
    capability_version: int
    provider_id: str
    state: TerminalOperationState
    result_availability: ResultAvailability
    result_inline: dict[str, Any] | None
    result_artifact_id: str | None
    error: dict[str, Any] | None
    provenance: dict[str, Any] | None
    completed_at: float
    result_expires_at: float | None
    marker_expires_at: float | None


@dataclass(frozen=True)
class AcquiredWork:
    authority_id: str
    operation_id: str
    task_id: str
    capability_id: str
    capability_version: int
    provider_id: str
    command_payload: dict[str, Any]
    contract_binding: dict[str, Any]
    provider_binding: dict[str, Any]
    ownership_generation: int
    execution_attempt_number: int
    attempt_id: str
    worker_id: str
    lease_expires_at: float
    upstream_deadline_at: float
    tx_ms: float


@dataclass(frozen=True)
class LeaseRenewalResult:
    renewed: bool
    cancel_requested: bool
    lease_expires_at: float | None
    tx_ms: float


@dataclass(frozen=True)
class PhysicalSlotUsage:
    active: int
    possibly_active: int
    total_occupied: int
    overdue_possibly_active: int


@dataclass(frozen=True)
class ReconcileStats:
    expired_to_reconciling: int
    overdue_possibly_active: int
    reconciled_to_cancelled: int
    reconciled_to_queued: int
    reconciled_to_failed: int
    deferred_by_physical_budget: int
    tx_ms: float


@dataclass(frozen=True)
class RetentionPruneResult:
    purged_results: int
    deleted_markers: int
    skipped_markers_with_active_attempts: int
    skipped_markers_with_protected_artifacts: int
    earliest_retained_at: float
    checkpoint: CheckpointRecord | None
    tx_ms: float


# ---------------------------------------------------------------------------
# Readiness check helper (blocks BEFORE opening/creating DB)
# ---------------------------------------------------------------------------


def _serialize_result(result: Mapping[str, Any] | bytes) -> tuple[bytes, int]:
    """Canonical UTF-8 JSON payload and byte count; bytes are already serialized."""
    payload = (
        result
        if isinstance(result, bytes)
        else canonical_json(dict(result), allow_nan=False).encode("utf-8")
    )
    return payload, len(payload)


def check_durable_store_readiness(config: DurableStoreConfig) -> DurableStoreReadiness:
    """Evaluate readiness of a configured durable store BEFORE opening or acquiring.

    1. Inspects effective loaded SQLite library (must be >= 3.51.3). If unsupported,
       returns ``ready=False`` immediately without creating or opening ``db_path``.
    2. Verifies filesystem headroom and local POSIX directory writability.
    3. If the DB already exists, checks WAL journal mode without running writes.
    """
    try:
        runtime = inspect_effective_sqlite_version()
    except SqliteVersionUnsupportedError as exc:
        return DurableStoreReadiness(
            ready=False,
            reason="sqlite_version_unsupported",
            authority_id=config.authority_id,
            sqlite_version=str(exc.details.get("effective_sqlite_version", "unknown")),
            wal_mode=False,
            disk_headroom_ok=None,
            detail=exc.message,
        )
    if not runtime.meets_minimum:
        return DurableStoreReadiness(
            ready=False,
            reason="sqlite_version_unsupported",
            authority_id=config.authority_id,
            sqlite_version=runtime.engine_version,
            sqlite_source_id=runtime.source_id,
            wal_mode=False,
            disk_headroom_ok=None,
            detail=(
                f"effective SQLite {runtime.engine_version} is below required upstream "
                f"{runtime.minimum_version}"
            ),
        )

    db_path = config.resolved_db_path
    try:
        disk = inspect_disk_metrics(db_path, min_free_disk_bytes=config.min_free_disk_bytes)
    except OSError as exc:
        return DurableStoreReadiness(
            ready=False,
            reason="storage_path_unavailable",
            authority_id=config.authority_id,
            sqlite_version=runtime.engine_version,
            sqlite_source_id=runtime.source_id,
            wal_mode=False,
            disk_headroom_ok=False,
            detail=str(exc),
        )
    if not disk.headroom_ok:
        return DurableStoreReadiness(
            ready=False,
            reason="disk_headroom_exhausted",
            authority_id=config.authority_id,
            sqlite_version=runtime.engine_version,
            sqlite_source_id=runtime.source_id,
            wal_mode=False,
            disk_headroom_ok=False,
            detail=(
                f"free disk {disk.disk_free_bytes} B is below minimum {disk.min_free_disk_bytes} B"
            ),
        )

    if not db_path.exists():
        return DurableStoreReadiness(
            ready=False,
            reason="store_not_initialized",
            authority_id=config.authority_id,
            sqlite_version=runtime.engine_version,
            sqlite_source_id=runtime.source_id,
            wal_mode=False,
            disk_headroom_ok=True,
            detail=f"durable operation store has not been initialized at {db_path.name}",
        )

    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(
            f"file:{db_path}?mode=ro",
            uri=True,
            timeout=min(config.busy_timeout_ms / 1000.0, 2.0),
            isolation_level=None,
        )
        mode_row = conn.execute("PRAGMA journal_mode;").fetchone()
        wal_ok = bool(mode_row and str(mode_row[0]).lower() == "wal")
        meta_row = conn.execute(
            "SELECT authority_id FROM store_metadata WHERE singleton_id = 1"
        ).fetchone()
        authority_id = str(meta_row[0]) if meta_row is not None else config.authority_id
        if config.authority_id is not None and authority_id != config.authority_id:
            return DurableStoreReadiness(
                ready=False,
                reason="authority_mismatch",
                authority_id=authority_id,
                sqlite_version=runtime.engine_version,
                sqlite_source_id=runtime.source_id,
                wal_mode=wal_ok,
                disk_headroom_ok=True,
                detail="persisted authority_id does not match configured authority_id",
            )
        if not wal_ok:
            return DurableStoreReadiness(
                ready=False,
                reason="wal_mode_required",
                authority_id=authority_id,
                sqlite_version=runtime.engine_version,
                sqlite_source_id=runtime.source_id,
                wal_mode=False,
                disk_headroom_ok=True,
                detail="durable operation store is not in WAL journal mode",
            )
        return DurableStoreReadiness(
            ready=True,
            reason=None,
            authority_id=authority_id,
            sqlite_version=runtime.engine_version,
            sqlite_source_id=runtime.source_id,
            wal_mode=True,
            disk_headroom_ok=True,
        )
    except sqlite3.Error as exc:
        return DurableStoreReadiness(
            ready=False,
            reason="persistence_unavailable",
            authority_id=config.authority_id,
            sqlite_version=runtime.engine_version,
            sqlite_source_id=runtime.source_id,
            wal_mode=False,
            disk_headroom_ok=True,
            detail=str(exc),
        )
    finally:
        if conn is not None:
            conn.close()


# ---------------------------------------------------------------------------
# Concrete SQLite WAL DurableOperationStore
# ---------------------------------------------------------------------------


class DurableOperationStore:
    """Single-host SQLite WAL operational store for Acessilia Toolbox (#255).

    All write methods execute strictly short ``BEGIN IMMEDIATE`` transactions and
    never perform HTTP or provider work while holding a database lock.
    """

    def __init__(self, config: DurableStoreConfig) -> None:
        # Mandatory startup guard BEFORE creating directories or opening SQLite.
        self._runtime_info: SqliteRuntimeInfo = require_supported_sqlite_version()
        self.config = config
        self._db_path = config.resolved_db_path
        self._lock = threading.RLock()
        self._metrics = StoreMetricsTracker(
            contended_tx_threshold_ms=config.contended_tx_threshold_ms
        )
        self._closed = False
        self._initialized = False
        self._authority_id: str | None = config.authority_id
        self._conn = self._open_connection(config)
        self._file_binding = self._current_file_binding()

    def _current_file_binding(self) -> str:
        stat = self._db_path.stat()
        return f"{stat.st_dev}:{stat.st_ino}"

    @property
    def authority_id(self) -> str:
        if self._authority_id is None:
            raise ConfigurationError("durable operation store has not been initialized")
        return self._authority_id

    @property
    def sqlite_runtime(self) -> SqliteRuntimeInfo:
        return self._runtime_info

    @staticmethod
    def _open_connection(config: DurableStoreConfig) -> sqlite3.Connection:
        db_path = config.resolved_db_path
        db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(
            str(db_path),
            timeout=config.busy_timeout_ms / 1000.0,
            isolation_level=None,
            check_same_thread=False,
        )
        conn.row_factory = sqlite3.Row
        conn.execute(f"PRAGMA busy_timeout = {int(config.busy_timeout_ms)};")
        conn.execute("PRAGMA foreign_keys = ON;")
        conn.execute(f"PRAGMA synchronous = {config.synchronous};")
        conn.execute(f"PRAGMA wal_autocheckpoint = {int(config.wal_autocheckpoint)};")
        conn.execute(f"PRAGMA journal_size_limit = {int(config.journal_size_limit_bytes)};")
        conn.execute(f"PRAGMA mmap_size = {int(config.mmap_size)};")
        conn.execute(f"PRAGMA temp_store = {config.temp_store};")
        return conn

    def initialize(
        self, *, now: float | None = None, independent_restore: bool = False
    ) -> dict[str, Any]:
        """Enable WAL mode, create schema via ``BEGIN IMMEDIATE``, and bind ``authority_id``."""
        require_supported_sqlite_version()
        self._ensure_open()
        ts = time.time() if now is None else now
        self._verify_local_directory_writable()

        with self._lock:
            mode_row = self._conn.execute("PRAGMA journal_mode = WAL;").fetchone()
            mode = str(mode_row[0]).lower() if mode_row is not None else ""
            if mode != "wal":
                raise ConfigurationError(
                    f"durable operation store requires WAL journal_mode, got {mode!r}"
                )

            with self._write_tx() as cur:
                for raw_stmt in SCHEMA_SQL.split(";"):
                    stmt = raw_stmt.strip()
                    if stmt:
                        cur.execute(stmt)

                columns = {row["name"] for row in cur.execute("PRAGMA table_info(store_metadata)")}
                if "file_binding" not in columns:
                    cur.execute("ALTER TABLE store_metadata ADD COLUMN file_binding TEXT")

                existing = cur.execute(
                    "SELECT authority_id, schema_version, file_binding "
                    "FROM store_metadata WHERE singleton_id = 1"
                ).fetchone()
                if existing is None:
                    if self.config.authority_id is not None:
                        raise ConfigurationError(
                            "authority_id pins an existing store; initialize a new store "
                            "without TOOLBOX_DURABLE_AUTHORITY_ID"
                        )
                    bound_authority = f"tbx-{uuid.uuid4().hex}"
                    cur.execute(
                        """
                        INSERT INTO store_metadata (
                            singleton_id, schema_version, authority_id,
                            created_at, earliest_retained_at, updated_at
                        ) VALUES (1, ?, ?, ?, ?, ?)
                        """,
                        (SCHEMA_VERSION, bound_authority, ts, ts, ts),
                    )
                    self._authority_id = bound_authority
                else:
                    if int(existing["schema_version"]) > SCHEMA_VERSION:
                        raise ConfigurationError("unsupported durable store schema version")
                    persisted_authority = validate_authority_id(existing["authority_id"])
                    # A new filesystem object is an independent clone/restore,
                    # even when it contains a byte-for-byte copy of this DB.
                    # In-place restores MUST use independent_restore explicitly:
                    # identical bytes written into the same inode are unobservable.
                    forked = independent_restore or existing["file_binding"] not in (
                        None,
                        self._file_binding,
                    )
                    if forked:
                        if self.config.authority_id is not None:
                            raise ConfigurationError(
                                "independent clone/restore requires a newly generated authority; "
                                "remove TOOLBOX_DURABLE_AUTHORITY_ID"
                            )
                        persisted_authority = f"tbx-{uuid.uuid4().hex}"
                        cur.execute("PRAGMA defer_foreign_keys = ON")
                        for table in ("operations", "execution_attempts", "operation_artifacts"):
                            cur.execute(
                                f"UPDATE {table} SET authority_id = ?", (persisted_authority,)
                            )
                        cur.execute(
                            "UPDATE operations SET state = 'reconciling' WHERE state = 'running'"
                        )
                        cur.execute(
                            "UPDATE execution_attempts SET physical_state = 'POSSIBLY_ACTIVE' "
                            "WHERE physical_state = 'ACTIVE'"
                        )
                    if (
                        self.config.authority_id is not None
                        and self.config.authority_id != persisted_authority
                    ):
                        raise AuthorityMismatchError(
                            "configured authority_id does not match persisted durable store",
                            configured_authority_id=self.config.authority_id,
                            persisted_authority_id=persisted_authority,
                        )
                    self._authority_id = persisted_authority

                cur.execute(
                    "UPDATE store_metadata SET authority_id = ?, schema_version = ?, "
                    "file_binding = ?, updated_at = ? WHERE singleton_id = 1",
                    (self._authority_id, SCHEMA_VERSION, self._file_binding, ts),
                )

            self._initialized = True
            self._observe_wal_growth()
            return self.inspect_pragmas()

    def _verify_local_directory_writable(self) -> None:
        """Verify the directory holding the DB allows creating/removing sidecar files."""
        parent = self._db_path.parent
        try:
            fd, probe_path = tempfile.mkstemp(prefix=".toolbox-wal-probe-", dir=str(parent))
            try:
                Path(probe_path).unlink(missing_ok=True)
            finally:
                with contextlib.suppress(OSError):
                    import os

                    os.close(fd)
        except OSError as exc:
            raise ConfigurationError(
                f"durable operation store directory {parent} is not writable for WAL/SHM files"
            ) from exc

    def inspect_pragmas(self) -> dict[str, Any]:
        self._ensure_open()
        with self._lock:
            pragmas: dict[str, Any] = {}
            for name in (
                "journal_mode",
                "synchronous",
                "busy_timeout",
                "foreign_keys",
                "wal_autocheckpoint",
                "journal_size_limit",
                "mmap_size",
                "temp_store",
                "page_size",
                "auto_vacuum",
            ):
                row = self._conn.execute(f"PRAGMA {name};").fetchone()
                pragmas[name] = row[0] if row is not None else None
            pragmas["sqlite_version"] = self._runtime_info.engine_version
            pragmas["sqlite_source_id"] = self._runtime_info.source_id
            pragmas["authority_id"] = self._authority_id
            return pragmas

    def readiness(self, *, now: float | None = None) -> DurableStoreReadiness:
        """Evaluate live readiness of this store instance (blocks if guard/WAL/disk fails)."""
        try:
            runtime = inspect_effective_sqlite_version()
        except SqliteVersionUnsupportedError as exc:
            return DurableStoreReadiness(
                ready=False,
                reason="sqlite_version_unsupported",
                authority_id=self._authority_id,
                sqlite_version=str(exc.details.get("effective_sqlite_version", "unknown")),
                wal_mode=False,
                disk_headroom_ok=None,
                detail=exc.message,
            )
        if not runtime.meets_minimum:
            return DurableStoreReadiness(
                ready=False,
                reason="sqlite_version_unsupported",
                authority_id=self._authority_id,
                sqlite_version=runtime.engine_version,
                sqlite_source_id=runtime.source_id,
                wal_mode=False,
                disk_headroom_ok=None,
                detail=(
                    f"effective SQLite {runtime.engine_version} is below required upstream "
                    f"{runtime.minimum_version}"
                ),
            )
        if self._closed or not self._initialized:
            return DurableStoreReadiness(
                ready=False,
                reason="store_closed" if self._closed else "store_not_initialized",
                authority_id=self._authority_id,
                sqlite_version=runtime.engine_version,
                sqlite_source_id=runtime.source_id,
                wal_mode=False,
                disk_headroom_ok=None,
            )
        try:
            disk = inspect_disk_metrics(
                self._db_path, min_free_disk_bytes=self.config.min_free_disk_bytes
            )
        except OSError as exc:
            return DurableStoreReadiness(
                ready=False,
                reason="storage_path_unavailable",
                authority_id=self._authority_id,
                sqlite_version=runtime.engine_version,
                sqlite_source_id=runtime.source_id,
                wal_mode=False,
                disk_headroom_ok=False,
                detail=str(exc),
            )
        if not disk.headroom_ok:
            return DurableStoreReadiness(
                ready=False,
                reason="disk_headroom_exhausted",
                authority_id=self._authority_id,
                sqlite_version=runtime.engine_version,
                sqlite_source_id=runtime.source_id,
                wal_mode=False,
                disk_headroom_ok=False,
                detail=(
                    f"free disk {disk.disk_free_bytes} B is below minimum "
                    f"{disk.min_free_disk_bytes} B"
                ),
            )
        with self._lock:
            try:
                mode_row = self._conn.execute("PRAGMA journal_mode;").fetchone()
                wal_ok = bool(mode_row and str(mode_row[0]).lower() == "wal")
                self._conn.execute(
                    "SELECT authority_id FROM store_metadata WHERE singleton_id = 1"
                ).fetchone()
                with contextlib.closing(self._conn.cursor()) as cur:
                    self._verify_bound_store(cur)
            except (sqlite3.Error, OperationAuthorityUnavailableError) as exc:
                if isinstance(exc, sqlite3.Error):
                    self._record_sqlite_error(exc)
                return DurableStoreReadiness(
                    ready=False,
                    reason="persistence_unavailable",
                    authority_id=self._authority_id,
                    sqlite_version=runtime.engine_version,
                    sqlite_source_id=runtime.source_id,
                    wal_mode=False,
                    disk_headroom_ok=True,
                    detail=str(exc),
                )
        if not wal_ok:
            return DurableStoreReadiness(
                ready=False,
                reason="wal_mode_required",
                authority_id=self._authority_id,
                sqlite_version=runtime.engine_version,
                sqlite_source_id=runtime.source_id,
                wal_mode=False,
                disk_headroom_ok=True,
            )
        _ = now
        return DurableStoreReadiness(
            ready=True,
            reason=None,
            authority_id=self._authority_id,
            sqlite_version=runtime.engine_version,
            sqlite_source_id=runtime.source_id,
            wal_mode=True,
            disk_headroom_ok=True,
        )

    def close(self) -> None:
        with self._lock:
            if not self._closed:
                self._closed = True
                self._conn.close()

    def __enter__(self) -> DurableOperationStore:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    # ------------------------------------------------------------------
    # Transaction helpers (strictly BEGIN IMMEDIATE for all writes)
    # ------------------------------------------------------------------

    def _ensure_open(self) -> None:
        if self._closed:
            raise OperationAuthorityUnavailableError(
                "durable operation store is closed",
                authority_id=self._authority_id,
                reason="store_closed",
            )

    def _ensure_initialized(self) -> str:
        self._ensure_open()
        if not self._initialized or self._authority_id is None:
            raise ConfigurationError(
                "durable operation store must be initialized before serving operations"
            )
        return self._authority_id

    def _check_expected_authority(self, expected_authority_id: str | None) -> str:
        bound = self._ensure_initialized()
        with self._lock, contextlib.closing(self._conn.cursor()) as cur:
            self._verify_bound_store(cur)
        if expected_authority_id is not None and expected_authority_id != bound:
            raise AuthorityMismatchError(
                "request targets a different operational authority",
                expected_authority_id=expected_authority_id,
                authority_id=bound,
            )
        return bound

    def _verify_bound_store(self, cur: sqlite3.Cursor) -> None:
        """Fail closed if a live connection no longer names its bound store."""
        try:
            row = cur.execute(
                "SELECT authority_id, file_binding FROM store_metadata WHERE singleton_id = 1"
            ).fetchone()
            valid = (
                row is not None
                and row["authority_id"] == self._authority_id
                and row["file_binding"] == self._file_binding
                and self._current_file_binding() == self._file_binding
            )
        except (sqlite3.Error, OSError):
            valid = False
        if not valid:
            raise OperationAuthorityUnavailableError(
                "operational store identity is unavailable or changed; reopen the store",
                reason="store_identity_unknown",
            )

    def operational_identity(self, expected_authority_id: str | None = None) -> str:
        """Read the authenticated surface's identity from this live store."""
        return self._check_expected_authority(expected_authority_id)

    def _record_sqlite_error(self, exc: sqlite3.Error) -> str:
        msg = str(exc).lower()
        if "database or disk is full" in msg or "disk full" in msg:
            self._metrics.record_full_error()
            return "persistence_full"
        if "locked" in msg or "busy" in msg:
            self._metrics.record_busy_error()
            return "persistence_busy"
        self._metrics.record_io_error()
        return "persistence_io_error"

    @contextlib.contextmanager
    def _write_tx(
        self,
        *,
        pre_admission_stage: bool = False,
    ) -> Iterator[sqlite3.Cursor]:
        self._ensure_open()
        with self._lock:
            cur = self._conn.cursor()
            try:
                cur.execute("BEGIN IMMEDIATE")
                if self._initialized:
                    self._verify_bound_store(cur)
                yield cur
                cur.execute("COMMIT")
            except sqlite3.OperationalError as exc:
                with contextlib.suppress(sqlite3.Error):
                    if self._conn.in_transaction:
                        cur.execute("ROLLBACK")
                reason = self._record_sqlite_error(exc)
                details: dict[str, Any] = {
                    "authority_id": self._authority_id,
                    "reason": reason,
                }
                if pre_admission_stage:
                    details["admission_committed"] = "unknown"
                raise OperationAuthorityUnavailableError(
                    "durable operational store write failed",
                    **details,
                ) from exc
            except Exception:
                with contextlib.suppress(sqlite3.Error):
                    if self._conn.in_transaction:
                        cur.execute("ROLLBACK")
                raise
            finally:
                cur.close()

    def _observe_wal_growth(self) -> tuple[int, int, int, int]:
        db_b, wal_b, shm_b = inspect_wal_files(self._db_path)
        peak = self._metrics.observe_wal_bytes(wal_b)
        return db_b, wal_b, shm_b, peak

    # ------------------------------------------------------------------
    # Operational admission, lookup, result retrieval, and cancellation
    # ------------------------------------------------------------------

    def admit(
        self,
        *,
        operation_id: str,
        task_id: str,
        capability_id: str,
        capability_version: int,
        contract_binding: Mapping[str, Any],
        provider_id: str,
        provider_binding: Mapping[str, Any],
        input_artifact_id: str,
        parameters: Mapping[str, Any] | None = None,
        language: str = "pt-BR",
        no_cache: bool = False,
        max_attempts: int = 3,
        repeatable: bool = True,
        expected_authority_id: str | None = None,
        now: float | None = None,
        after_commit_hook: Callable[[str], None] | None = None,
    ) -> OperationRecord:
        """Atomically admit a durable operation or idempotently replay an existing one.

        Enforces:
        - Unique ``(authority_id, operation_id)`` with immutable ``task_id``.
        - Cross-task collision -> non-disclosing ``OperationNotFoundError`` (404).
        - Conflicting canonical command -> ``OperationConflictError`` (409) without mutation.
        - Window-bounded deduplication (no UUIDv7 or retention watermark in 0.3.0).
        - Pre-admission queue depth and disk headroom refusal before mutating state.
        - Atomic input artifact protection in ``operation_artifacts``.
        """
        authority_id = self._check_expected_authority(expected_authority_id)
        op_id = validate_identifier(operation_id, "operation_id")
        bound_task_id = validate_identifier(task_id, "task_id")
        if not capability_id.strip():
            raise InvalidInputError("capability_id is required", field="capability_id")
        if not provider_id.strip():
            raise InvalidInputError("provider_id is required", field="provider_id")
        if isinstance(max_attempts, bool) or max_attempts < 1:
            raise InvalidInputError("max_attempts must be >= 1", field="max_attempts")

        params_dict = dict(parameters or {})
        canonical_input = canonical_artifact_id(input_artifact_id)
        fp = durable_command_fingerprint(
            capability_id=capability_id,
            capability_version=capability_version,
            contract_binding=contract_binding,
            provider_binding=provider_binding,
            input_artifact_id=canonical_input,
            parameters=params_dict,
            language=language,
            no_cache=no_cache,
        )
        command_payload = {
            "capability_id": capability_id,
            "capability_version": capability_version,
            "input_artifact_id": canonical_input,
            "parameters": params_dict,
            "language": language,
            "no_cache": bool(no_cache),
        }
        contract_json = canonical_json(dict(contract_binding), allow_nan=False)
        provider_json = canonical_json(dict(provider_binding), allow_nan=False)
        command_json = canonical_json(command_payload, allow_nan=False)

        # Check disk headroom outside the SQLite write lock; enforced only for NEW admissions
        # so idempotent replays of already-retained operations continue working under pressure.
        headroom_ok = True
        free_disk_bytes = 0
        if self.config.min_free_disk_bytes > 0:
            disk = inspect_disk_metrics(
                self._db_path, min_free_disk_bytes=self.config.min_free_disk_bytes
            )
            headroom_ok = disk.headroom_ok
            free_disk_bytes = disk.disk_free_bytes

        ts = time.time() if now is None else now
        t0 = time.perf_counter()
        created = False

        with self._write_tx(pre_admission_stage=True) as cur:
            earliest_retained_at = self._earliest_retained_at(cur)
            existing = cur.execute(
                """
                SELECT * FROM operations
                WHERE authority_id = ? AND operation_id = ?
                """,
                (authority_id, op_id),
            ).fetchone()
            if existing is not None:
                if existing["task_id"] != bound_task_id:
                    raise OperationNotFoundError(
                        "unknown operation",
                        operation_id=op_id,
                        authority_id=authority_id,
                        earliest_retained_at=earliest_retained_at,
                    )
                if existing["command_fingerprint"] != fp:
                    raise OperationConflictError(
                        "operation_id is already bound to a different command",
                        operation_id=op_id,
                        authority_id=authority_id,
                        reason="command_fingerprint_mismatch",
                    )
                physical = self._physical_execution_for(cur, authority_id, op_id)
                row = existing
            else:
                if not headroom_ok:
                    raise OperationAuthorityUnavailableError(
                        "durable operational store disk headroom below configured minimum",
                        authority_id=authority_id,
                        reason="disk_headroom_exhausted",
                        admission_committed=False,
                        refusal_stage="pre_admission",
                        disk_free_bytes=free_disk_bytes,
                        min_free_disk_bytes=self.config.min_free_disk_bytes,
                    )

                pending_row = cur.execute(
                    """
                    SELECT COUNT(*) AS cnt FROM operations
                    WHERE authority_id = ?
                      AND state = 'queued'
                      AND cancel_requested_at IS NULL
                    """,
                    (authority_id,),
                ).fetchone()
                pending_count = int(pending_row["cnt"]) if pending_row is not None else 0
                if pending_count >= self.config.max_pending_operations:
                    raise OperationAuthorityUnavailableError(
                        f"pending queue limit ({self.config.max_pending_operations}) reached",
                        authority_id=authority_id,
                        reason="queue_capacity_exhausted",
                        admission_committed=False,
                        refusal_stage="pre_admission",
                    )

                cur.execute(
                    """
                    INSERT INTO operations (
                        authority_id, operation_id, task_id,
                        capability_id, capability_version, contract_binding_json,
                        provider_id, provider_binding_json,
                        command_fingerprint, command_payload_json,
                        state, result_availability,
                        ownership_generation, execution_attempt_number,
                        max_attempts, repeatable, admitted_at, updated_at
                    ) VALUES (
                        ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'queued', 'pending',
                        0, 0, ?, ?, ?, ?
                    )
                    """,
                    (
                        authority_id,
                        op_id,
                        bound_task_id,
                        capability_id,
                        capability_version,
                        contract_json,
                        provider_id,
                        provider_json,
                        fp,
                        command_json,
                        max_attempts,
                        1 if repeatable else 0,
                        ts,
                        ts,
                    ),
                )
                input_protected_until = (
                    ts + self.config.retention.result_ttl_s + self.config.retention.artifact_grace_s
                )
                cur.execute(
                    """
                    INSERT INTO operation_artifacts (
                        authority_id, operation_id, artifact_id, role, protected_until
                    ) VALUES (?, ?, ?, 'input', ?)
                    """,
                    (authority_id, op_id, canonical_input, input_protected_until),
                )
                row = cur.execute(
                    """
                    SELECT * FROM operations
                    WHERE authority_id = ? AND operation_id = ?
                    """,
                    (authority_id, op_id),
                ).fetchone()
                physical = "idle"
                created = True

        tx_ms = (time.perf_counter() - t0) * 1000.0
        self._metrics.record_latency("admit", tx_ms, is_write=created)
        self._observe_wal_growth()

        if created and after_commit_hook is not None:
            after_commit_hook(op_id)

        return self._row_to_record(
            row,
            created=created,
            physical_execution=physical,
            earliest_retained_at=earliest_retained_at,
            tx_ms=tx_ms,
        )

    def get_operation(
        self,
        operation_id: str,
        *,
        task_id: str,
        expected_authority_id: str | None = None,
    ) -> OperationRecord:
        """Short read-only snapshot lookup (runs concurrently with writers in WAL mode)."""
        authority_id = self._check_expected_authority(expected_authority_id)
        op_id = validate_identifier(operation_id, "operation_id")
        bound_task_id = validate_identifier(task_id, "task_id")

        t0 = time.perf_counter()
        with self._lock:
            cur = self._conn.cursor()
            try:
                earliest_retained_at = self._earliest_retained_at(cur)
                row = cur.execute(
                    """
                    SELECT * FROM operations
                    WHERE authority_id = ? AND operation_id = ?
                    """,
                    (authority_id, op_id),
                ).fetchone()
                if row is None or row["task_id"] != bound_task_id:
                    raise OperationNotFoundError(
                        "unknown operation",
                        operation_id=op_id,
                        authority_id=authority_id,
                        earliest_retained_at=earliest_retained_at,
                    )
                physical = self._physical_execution_for(cur, authority_id, op_id)
            except sqlite3.OperationalError as exc:
                reason = self._record_sqlite_error(exc)
                raise OperationAuthorityUnavailableError(
                    "durable operational store lookup failed",
                    authority_id=authority_id,
                    authoritative_read=False,
                    reason=reason,
                ) from exc
            finally:
                cur.close()

        tx_ms = (time.perf_counter() - t0) * 1000.0
        self._metrics.record_latency("read", tx_ms, is_write=False)
        return self._row_to_record(
            row,
            created=False,
            physical_execution=physical,
            earliest_retained_at=earliest_retained_at,
            tx_ms=tx_ms,
        )

    def get_result(
        self,
        operation_id: str,
        *,
        task_id: str,
        expected_authority_id: str | None = None,
    ) -> OperationResultRecord:
        """Retrieve a retained terminal outcome with explicit expiry/cancel/not-ready typing."""
        record = self.get_operation(
            operation_id,
            task_id=task_id,
            expected_authority_id=expected_authority_id,
        )
        if not record.terminal:
            raise OperationNotReadyError(
                "operation result is not ready yet",
                operation_id=record.operation_id,
                authority_id=record.authority_id,
                state=record.state,
                terminal=False,
            )
        if record.state == "cancelled":
            raise OperationCancelledError(
                "operation was cancelled",
                operation_id=record.operation_id,
                authority_id=record.authority_id,
                terminal=True,
                state="cancelled",
            )
        if record.state == "finished" and record.result_availability == "expired":
            raise OperationResultExpiredError(
                "operation result payload has expired within the marker retention window",
                operation_id=record.operation_id,
                authority_id=record.authority_id,
                state="finished",
                result_expired_at=record.result_expires_at,
                marker_expires_at=record.marker_expires_at,
            )
        if (
            record.state == "failed"
            and record.error is not None
            and record.error.get("code") == "operation_outcome_uncertain"
        ):
            raise OperationOutcomeUncertainError(
                str(record.error.get("message") or "operation outcome is uncertain"),
                operation_id=record.operation_id,
                authority_id=record.authority_id,
                state="failed",
                terminal=True,
            )
        terminal_state: TerminalOperationState = record.state  # type: ignore[assignment]
        return OperationResultRecord(
            authority_id=record.authority_id,
            operation_id=record.operation_id,
            capability_id=record.capability_id,
            capability_version=record.capability_version,
            provider_id=record.provider_id,
            state=terminal_state,
            result_availability=record.result_availability,
            result_inline=record.result_inline,
            result_artifact_id=record.result_artifact_id,
            error=record.error,
            provenance=record.provenance,
            completed_at=record.completed_at or record.updated_at,
            result_expires_at=record.result_expires_at,
            marker_expires_at=record.marker_expires_at,
        )

    def request_cancel(
        self,
        operation_id: str,
        *,
        task_id: str,
        reason: str = "client_requested",
        expected_authority_id: str | None = None,
        now: float | None = None,
    ) -> OperationRecord:
        """Persist durable cancellation orthogonally to execution state (DO-06 / ADR-0035).

        - ``queued`` -> atomic ``cancelled`` (terminal, ``withheld_cancelled``).
        - ``running`` / ``reconciling`` -> persists ``cancel_requested_at`` without
          claiming physical termination (DO-03 physical slot remains reserved).
        - Already terminal -> leaves existing terminal outcome intact (commit-first wins).
        """
        authority_id = self._check_expected_authority(expected_authority_id)
        op_id = validate_identifier(operation_id, "operation_id")
        bound_task_id = validate_identifier(task_id, "task_id")
        ts = time.time() if now is None else now
        t0 = time.perf_counter()

        with self._write_tx() as cur:
            earliest_retained_at = self._earliest_retained_at(cur)
            row = cur.execute(
                """
                SELECT * FROM operations
                WHERE authority_id = ? AND operation_id = ?
                """,
                (authority_id, op_id),
            ).fetchone()
            if row is None or row["task_id"] != bound_task_id:
                raise OperationNotFoundError(
                    "unknown operation",
                    operation_id=op_id,
                    authority_id=authority_id,
                    earliest_retained_at=earliest_retained_at,
                )

            if row["state"] == "queued":
                result_exp = ts + self.config.retention.result_ttl_s
                marker_exp = ts + self.config.retention.marker_ttl_s
                cancel_err = canonical_json(
                    {
                        "code": "operation_cancelled",
                        "http_status": 409,
                        "message": "operation was cancelled before execution",
                        "details": {"operation_id": op_id, "terminal": True},
                    },
                    allow_nan=False,
                )
                cur.execute(
                    """
                    UPDATE operations
                    SET state = 'cancelled',
                        result_availability = 'withheld_cancelled',
                        cancel_requested_at = COALESCE(cancel_requested_at, ?),
                        cancel_reason = COALESCE(cancel_reason, ?),
                        error_json = ?,
                        completed_at = ?,
                        updated_at = ?,
                        result_expires_at = ?,
                        marker_expires_at = ?
                    WHERE authority_id = ?
                      AND operation_id = ?
                      AND state = 'queued'
                    """,
                    (
                        ts,
                        reason,
                        cancel_err,
                        ts,
                        ts,
                        result_exp,
                        marker_exp,
                        authority_id,
                        op_id,
                    ),
                )
                cur.execute(
                    """
                    UPDATE operation_artifacts
                    SET protected_until = ?
                    WHERE authority_id = ? AND operation_id = ? AND role = 'input'
                    """,
                    (ts + self.config.retention.artifact_grace_s, authority_id, op_id),
                )
            elif row["state"] in ("running", "reconciling"):
                cur.execute(
                    """
                    UPDATE operations
                    SET cancel_requested_at = COALESCE(cancel_requested_at, ?),
                        cancel_reason = COALESCE(cancel_reason, ?),
                        updated_at = ?
                    WHERE authority_id = ?
                      AND operation_id = ?
                      AND state IN ('running', 'reconciling')
                    """,
                    (ts, reason, ts, authority_id, op_id),
                )

            updated = cur.execute(
                """
                SELECT * FROM operations
                WHERE authority_id = ? AND operation_id = ?
                """,
                (authority_id, op_id),
            ).fetchone()
            physical = self._physical_execution_for(cur, authority_id, op_id)

        tx_ms = (time.perf_counter() - t0) * 1000.0
        self._metrics.record_latency("cancel", tx_ms, is_write=True)
        self._observe_wal_growth()
        return self._row_to_record(
            updated,
            created=False,
            physical_execution=physical,
            earliest_retained_at=earliest_retained_at,
            tx_ms=tx_ms,
        )

    # ------------------------------------------------------------------
    # Direct worker acquisition, lease renewal, and fenced completion
    # ------------------------------------------------------------------

    def count_physical_slots_in_use(self, *, now: float | None = None) -> PhysicalSlotUsage:
        """Count physically ACTIVE and POSSIBLY_ACTIVE execution attempts (DO-03)."""
        authority_id = self._ensure_initialized()
        ts = time.time() if now is None else now
        with self._lock:
            cur = self._conn.cursor()
            try:
                return self._count_physical_slots(cur, authority_id, ts)
            finally:
                cur.close()

    def acquire_next(
        self,
        *,
        worker_id: str,
        lease_ttl_s: float = 30.0,
        upstream_deadline_s: float = 120.0,
        max_physical_concurrency: int = 4,
        capability_id: str | None = None,
        capability_version: int | None = None,
        recoverable_input_only: bool = False,
        now: float | None = None,
    ) -> AcquiredWork | None:
        """Directly acquire the oldest eligible queued operation without a broker (DO-01).

        Re-verifies the SQLite >= 3.51.3 runtime guard, respects conservative DO-03
        physical capacity (ACTIVE + POSSIBLY_ACTIVE), suppresses cancelled operations,
        and atomically increments ``ownership_generation`` for fencing.
        Optional selectors leave unsupported capability/version and request-owned
        upload commands queued for their compatible executor, without claiming them.
        """
        require_supported_sqlite_version()
        authority_id = self._ensure_initialized()
        bound_worker_id = validate_identifier(worker_id, "worker_id")
        if not math.isfinite(lease_ttl_s) or lease_ttl_s <= 0:
            raise InvalidInputError("lease_ttl_s must be positive and finite", field="lease_ttl_s")
        if not math.isfinite(upstream_deadline_s) or upstream_deadline_s <= 0:
            raise InvalidInputError(
                "upstream_deadline_s must be positive and finite", field="upstream_deadline_s"
            )
        if isinstance(max_physical_concurrency, bool) or max_physical_concurrency < 1:
            raise InvalidInputError(
                "max_physical_concurrency must be >= 1", field="max_physical_concurrency"
            )

        ts = time.time() if now is None else now
        t0 = time.perf_counter()

        with self._write_tx() as cur:
            slots = self._count_physical_slots(cur, authority_id, ts)
            if slots.total_occupied >= max_physical_concurrency:
                return None

            candidate = cur.execute(
                """
                SELECT * FROM operations
                WHERE authority_id = ?
                  AND state = 'queued'
                  AND cancel_requested_at IS NULL
                  AND (? IS NULL OR capability_id = ?)
                  AND (? IS NULL OR capability_version = ?)
                  AND (? = 0 OR json_type(contract_binding_json, '$.uploaded_input') IS NULL)
                ORDER BY admitted_at ASC, operation_id ASC
                LIMIT 1
                """,
                (
                    authority_id, capability_id, capability_id,
                    capability_version, capability_version, int(recoverable_input_only),
                ),
            ).fetchone()
            if candidate is None:
                return None

            new_gen = int(candidate["ownership_generation"]) + 1
            new_attempt_num = int(candidate["execution_attempt_number"]) + 1
            attempt_id = f"att_{uuid.uuid4().hex}"
            lease_exp = ts + lease_ttl_s
            upstream_deadline = ts + upstream_deadline_s

            res = cur.execute(
                """
                UPDATE operations
                SET state = 'running',
                    ownership_generation = ?,
                    execution_attempt_number = ?,
                    current_attempt_id = ?,
                    current_worker_id = ?,
                    lease_expires_at = ?,
                    updated_at = ?
                WHERE authority_id = ?
                  AND operation_id = ?
                  AND state = 'queued'
                  AND cancel_requested_at IS NULL
                  AND ownership_generation = ?
                """,
                (
                    new_gen,
                    new_attempt_num,
                    attempt_id,
                    bound_worker_id,
                    lease_exp,
                    ts,
                    authority_id,
                    candidate["operation_id"],
                    candidate["ownership_generation"],
                ),
            )
            if res.rowcount != 1:
                return None

            cur.execute(
                """
                INSERT INTO execution_attempts (
                    attempt_id, authority_id, operation_id,
                    ownership_generation, execution_attempt_number,
                    worker_id, provider_binding_json,
                    started_at, lease_expires_at, upstream_deadline_at,
                    physical_state
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'ACTIVE')
                """,
                (
                    attempt_id,
                    authority_id,
                    candidate["operation_id"],
                    new_gen,
                    new_attempt_num,
                    bound_worker_id,
                    candidate["provider_binding_json"],
                    ts,
                    lease_exp,
                    upstream_deadline,
                ),
            )

        tx_ms = (time.perf_counter() - t0) * 1000.0
        self._metrics.record_latency("acquire", tx_ms, is_write=True)
        self._observe_wal_growth()
        return AcquiredWork(
            authority_id=authority_id,
            operation_id=str(candidate["operation_id"]),
            task_id=str(candidate["task_id"]),
            capability_id=str(candidate["capability_id"]),
            capability_version=int(candidate["capability_version"]),
            provider_id=str(candidate["provider_id"]),
            command_payload=json.loads(candidate["command_payload_json"]),
            contract_binding=json.loads(candidate["contract_binding_json"]),
            provider_binding=json.loads(candidate["provider_binding_json"]),
            ownership_generation=new_gen,
            execution_attempt_number=new_attempt_num,
            attempt_id=attempt_id,
            worker_id=bound_worker_id,
            lease_expires_at=lease_exp,
            upstream_deadline_at=upstream_deadline,
            tx_ms=tx_ms,
        )

    def acquire(
        self,
        *,
        operation_id: str,
        task_id: str,
        worker_id: str,
        lease_ttl_s: float = 30.0,
        upstream_deadline_s: float = 120.0,
        max_physical_concurrency: int = 4,
        expected_authority_id: str | None = None,
        now: float | None = None,
    ) -> AcquiredWork | None:
        """Directly acquire one specific ``queued`` operation (targeted variant of
        :meth:`acquire_next`).

        Lets a caller that just admitted (or is retrying) a known ``operation_id``
        claim exactly that record as its own worker, instead of the oldest eligible
        ``queued`` row store-wide. This avoids a synchronous request-is-worker caller
        ever executing and returning a *different* operation's command than the one
        its own HTTP request resolved. Returns ``None`` (no mutation) when the
        operation is not currently an unclaimed ``queued`` row (already claimed,
        cancelled, or terminal) or physical capacity is saturated; the caller falls
        back to reading the authoritative state instead of blindly retrying.
        """
        require_supported_sqlite_version()
        authority_id = self._check_expected_authority(expected_authority_id)
        op_id = validate_identifier(operation_id, "operation_id")
        bound_task_id = validate_identifier(task_id, "task_id")
        bound_worker_id = validate_identifier(worker_id, "worker_id")
        if not math.isfinite(lease_ttl_s) or lease_ttl_s <= 0:
            raise InvalidInputError("lease_ttl_s must be positive and finite", field="lease_ttl_s")
        if not math.isfinite(upstream_deadline_s) or upstream_deadline_s <= 0:
            raise InvalidInputError(
                "upstream_deadline_s must be positive and finite", field="upstream_deadline_s"
            )
        if isinstance(max_physical_concurrency, bool) or max_physical_concurrency < 1:
            raise InvalidInputError(
                "max_physical_concurrency must be >= 1", field="max_physical_concurrency"
            )

        ts = time.time() if now is None else now
        t0 = time.perf_counter()

        with self._write_tx() as cur:
            slots = self._count_physical_slots(cur, authority_id, ts)
            if slots.total_occupied >= max_physical_concurrency:
                return None

            candidate = cur.execute(
                """
                SELECT * FROM operations
                WHERE authority_id = ? AND operation_id = ?
                """,
                (authority_id, op_id),
            ).fetchone()
            if (
                candidate is None
                or candidate["task_id"] != bound_task_id
                or candidate["state"] != "queued"
                or candidate["cancel_requested_at"] is not None
            ):
                return None

            new_gen = int(candidate["ownership_generation"]) + 1
            new_attempt_num = int(candidate["execution_attempt_number"]) + 1
            attempt_id = f"att_{uuid.uuid4().hex}"
            lease_exp = ts + lease_ttl_s
            upstream_deadline = ts + upstream_deadline_s

            res = cur.execute(
                """
                UPDATE operations
                SET state = 'running',
                    ownership_generation = ?,
                    execution_attempt_number = ?,
                    current_attempt_id = ?,
                    current_worker_id = ?,
                    lease_expires_at = ?,
                    updated_at = ?
                WHERE authority_id = ?
                  AND operation_id = ?
                  AND state = 'queued'
                  AND cancel_requested_at IS NULL
                  AND ownership_generation = ?
                """,
                (
                    new_gen,
                    new_attempt_num,
                    attempt_id,
                    bound_worker_id,
                    lease_exp,
                    ts,
                    authority_id,
                    op_id,
                    candidate["ownership_generation"],
                ),
            )
            if res.rowcount != 1:
                return None

            cur.execute(
                """
                INSERT INTO execution_attempts (
                    attempt_id, authority_id, operation_id,
                    ownership_generation, execution_attempt_number,
                    worker_id, provider_binding_json,
                    started_at, lease_expires_at, upstream_deadline_at,
                    physical_state
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'ACTIVE')
                """,
                (
                    attempt_id,
                    authority_id,
                    op_id,
                    new_gen,
                    new_attempt_num,
                    bound_worker_id,
                    candidate["provider_binding_json"],
                    ts,
                    lease_exp,
                    upstream_deadline,
                ),
            )

        tx_ms = (time.perf_counter() - t0) * 1000.0
        self._metrics.record_latency("acquire", tx_ms, is_write=True)
        self._observe_wal_growth()
        return AcquiredWork(
            authority_id=authority_id,
            operation_id=op_id,
            task_id=bound_task_id,
            capability_id=str(candidate["capability_id"]),
            capability_version=int(candidate["capability_version"]),
            provider_id=str(candidate["provider_id"]),
            command_payload=json.loads(candidate["command_payload_json"]),
            contract_binding=json.loads(candidate["contract_binding_json"]),
            provider_binding=json.loads(candidate["provider_binding_json"]),
            ownership_generation=new_gen,
            execution_attempt_number=new_attempt_num,
            attempt_id=attempt_id,
            worker_id=bound_worker_id,
            lease_expires_at=lease_exp,
            upstream_deadline_at=upstream_deadline,
            tx_ms=tx_ms,
        )

    def renew_lease(
        self,
        *,
        operation_id: str,
        ownership_generation: int,
        worker_id: str,
        lease_ttl_s: float = 30.0,
        now: float | None = None,
    ) -> LeaseRenewalResult:
        """Conditionally renew lease for the current fenced worker owner.

        Exact boundary ``lease_expires_at <= now`` is rejected so expired leases
        cannot be silently resurrected.
        """
        authority_id = self._ensure_initialized()
        op_id = validate_identifier(operation_id, "operation_id")
        bound_worker_id = validate_identifier(worker_id, "worker_id")
        if not math.isfinite(lease_ttl_s) or lease_ttl_s <= 0:
            raise InvalidInputError("lease_ttl_s must be positive and finite", field="lease_ttl_s")

        ts = time.time() if now is None else now
        t0 = time.perf_counter()
        renewed = False
        cancel_requested = False
        new_exp: float | None = None

        with self._write_tx() as cur:
            row = cur.execute(
                """
                SELECT state, ownership_generation, current_worker_id,
                       lease_expires_at, cancel_requested_at
                FROM operations
                WHERE authority_id = ? AND operation_id = ?
                """,
                (authority_id, op_id),
            ).fetchone()
            cancel_requested = bool(row is not None and row["cancel_requested_at"] is not None)
            if (
                row is not None
                and row["state"] == "running"
                and int(row["ownership_generation"]) == ownership_generation
                and row["current_worker_id"] == bound_worker_id
                and row["lease_expires_at"] is not None
                and float(row["lease_expires_at"]) > ts
            ):
                new_exp = ts + lease_ttl_s
                res = cur.execute(
                    """
                    UPDATE operations
                    SET lease_expires_at = ?, updated_at = ?
                    WHERE authority_id = ?
                      AND operation_id = ?
                      AND state = 'running'
                      AND ownership_generation = ?
                      AND current_worker_id = ?
                      AND lease_expires_at > ?
                    """,
                    (
                        new_exp,
                        ts,
                        authority_id,
                        op_id,
                        ownership_generation,
                        bound_worker_id,
                        ts,
                    ),
                )
                if res.rowcount == 1:
                    cur.execute(
                        """
                        UPDATE execution_attempts
                        SET lease_expires_at = ?
                        WHERE authority_id = ?
                          AND operation_id = ?
                          AND ownership_generation = ?
                          AND physical_state = 'ACTIVE'
                        """,
                        (new_exp, authority_id, op_id, ownership_generation),
                    )
                    renewed = True

        tx_ms = (time.perf_counter() - t0) * 1000.0
        self._metrics.record_latency("renew", tx_ms, is_write=renewed)
        self._metrics.record_lease_renewal(succeeded=renewed)
        return LeaseRenewalResult(
            renewed=renewed,
            cancel_requested=cancel_requested,
            lease_expires_at=new_exp if renewed else None,
            tx_ms=tx_ms,
        )

    def fits_inline(self, result: Mapping[str, Any] | bytes) -> bool:
        """Whether ``complete_attempt`` would keep ``result`` inline, not refuse its size."""
        _, size = _serialize_result(result)
        return size <= self.config.max_inline_result_bytes

    def complete_attempt(
        self,
        *,
        operation_id: str,
        ownership_generation: int,
        worker_id: str,
        outcome: TerminalOperationState,
        result_inline: Mapping[str, Any] | bytes | None = None,
        result_artifact_id: str | None = None,
        output_artifact_ids: Sequence[str] = (),
        error: Mapping[str, Any] | None = None,
        provenance: Mapping[str, Any] | None = None,
        now: float | None = None,
    ) -> OperationRecord:
        """Fenced conditional terminal arbitration (ADR-0035 + DO-06).

        Rejects any worker whose ``ownership_generation`` or ``worker_id`` no longer
        owns the ``running`` operation, or whose lease expired, with
        ``StaleOwnershipError`` without mutating the operational record.
        If ``cancel_requested`` was persisted prior to terminal
        commit, cancellation wins and no successful output payload is retained.

        This arbitrates the logical outcome ONLY. Returning/raising from an HTTP
        client does not prove that remote work stopped. Physical capacity remains
        charged until confirm_attempt_terminated/confirm_worker_terminated receives
        independent evidence, even for a terminal failed/cancelled operation.

        AR-01: ``outcome="finished"`` requires a recoverable result representation
        (``result_inline`` and/or ``result_artifact_id``); a ``finished`` call with
        both absent raises ``InvalidInputError`` and leaves the operation ``running``
        instead of persisting ``finished``/``available`` with nothing to recover.
        This store never streams or re-opens artifact payloads inside the SQLite
        transaction: for a result delivered by reference, the calling operational
        adapter must independently verify the referenced artifact's existence and
        retention protection (e.g. via its own artifact store) BEFORE invoking
        ``complete_attempt``, entirely outside this short write transaction.
        ``output_artifact_ids`` protects the verified envelope's referenced outputs
        atomically with its terminal decision, for the same result recovery horizon.
        """
        authority_id = self._ensure_initialized()
        op_id = validate_identifier(operation_id, "operation_id")
        bound_worker_id = validate_identifier(worker_id, "worker_id")
        if outcome not in TERMINAL_STATES:
            raise InvalidInputError(f"invalid terminal outcome {outcome!r}", field="outcome")

        canonical_out_artifact = (
            canonical_artifact_id(result_artifact_id) if result_artifact_id is not None else None
        )
        protected_outputs = {canonical_artifact_id(value) for value in output_artifact_ids}
        if canonical_out_artifact is not None:
            protected_outputs.add(canonical_out_artifact)
        serialized_inline: str | None = None
        if outcome == "finished" and result_inline is not None:
            inline_payload, inline_size = _serialize_result(result_inline)
            if inline_size > self.config.max_inline_result_bytes:
                raise InvalidInputError(
                    f"inline result ({inline_size} B) exceeds max_inline_result_bytes "
                    f"({self.config.max_inline_result_bytes} B); store large outputs as artifacts",
                    field="result_inline",
                )
            serialized_inline = inline_payload.decode("utf-8")

        serialized_provenance = canonical_json(dict(provenance or {}), allow_nan=False)
        ts = time.time() if now is None else now
        t0 = time.perf_counter()

        with self._write_tx() as cur:
            earliest_retained_at = self._earliest_retained_at(cur)
            row = cur.execute(
                """
                SELECT * FROM operations
                WHERE authority_id = ? AND operation_id = ?
                """,
                (authority_id, op_id),
            ).fetchone()
            if row is None:
                raise OperationNotFoundError(
                    "unknown operation",
                    operation_id=op_id,
                    authority_id=authority_id,
                )

            if (
                row["state"] != "running"
                or int(row["ownership_generation"]) != ownership_generation
                or row["current_worker_id"] != bound_worker_id
                or row["lease_expires_at"] is None
                or float(row["lease_expires_at"]) <= ts
            ):
                self._metrics.record_stale_completion_rejected()
                raise StaleOwnershipError(
                    "fenced terminal commit rejected for superseded worker generation",
                    operation_id=op_id,
                    authority_id=authority_id,
                    expected_generation=ownership_generation,
                    current_generation=int(row["ownership_generation"]),
                    current_state=str(row["state"]),
                )

            # ADR-0035 arbitration: persisted cancellation wins over late success/failure.
            effective_outcome: TerminalOperationState = (
                "cancelled" if row["cancel_requested_at"] is not None else outcome
            )

            # AR-01: a 'finished' outcome must carry a recoverable result representation.
            # Persisted cancellation is arbitrated above and always takes precedence, so this
            # never fires for an operation whose cancellation already won; otherwise, refusing
            # here (before any UPDATE) leaves the operation 'running' and the physical attempt
            # untouched, so the worker can retry or report an explicit failure/cancellation
            # instead of silently committing effective success with nothing to recover.
            if (
                effective_outcome == "finished"
                and result_inline is None
                and canonical_out_artifact is None
            ):
                raise InvalidInputError(
                    "finished completion requires a recoverable result_inline or "
                    "result_artifact_id; refusing to persist finished/available with no "
                    "result representation",
                    field="result_inline",
                )

            result_exp = ts + self.config.retention.result_ttl_s
            marker_exp = ts + self.config.retention.marker_ttl_s

            if effective_outcome == "finished":
                result_avail: ResultAvailability = "available"
                stored_inline = serialized_inline
                stored_artifact = canonical_out_artifact
                err_str = None
            elif effective_outcome == "cancelled":
                result_avail = "withheld_cancelled"
                stored_inline = None
                stored_artifact = None
                err_str = canonical_json(
                    {
                        "code": "operation_cancelled",
                        "http_status": 409,
                        "message": "operation was cancelled",
                        "details": {"operation_id": op_id, "terminal": True},
                    },
                    allow_nan=False,
                )
            else:
                result_avail = "none_failed"
                stored_inline = None
                stored_artifact = None
                err_payload = dict(
                    error
                    or {
                        "code": "provider_execution_failed",
                        "http_status": 502,
                        "message": "provider execution failed",
                    }
                )
                err_str = canonical_json(err_payload, allow_nan=False)

            res = cur.execute(
                """
                UPDATE operations
                SET state = ?,
                    result_availability = ?,
                    current_worker_id = NULL,
                    lease_expires_at = NULL,
                    result_inline_json = ?,
                    result_artifact_id = ?,
                    error_json = ?,
                    provenance_json = ?,
                    completed_at = ?,
                    updated_at = ?,
                    result_expires_at = ?,
                    marker_expires_at = ?
                WHERE authority_id = ?
                  AND operation_id = ?
                  AND state = 'running'
                  AND ownership_generation = ?
                  AND current_worker_id = ?
                """,
                (
                    effective_outcome,
                    result_avail,
                    stored_inline,
                    stored_artifact,
                    err_str,
                    serialized_provenance,
                    ts,
                    ts,
                    result_exp,
                    marker_exp,
                    authority_id,
                    op_id,
                    ownership_generation,
                    bound_worker_id,
                ),
            )
            if res.rowcount != 1:
                self._metrics.record_stale_completion_rejected()
                raise StaleOwnershipError(
                    "concurrent state transition rejected fenced completion",
                    operation_id=op_id,
                    authority_id=authority_id,
                )

            # Logical completion is not physical termination evidence (DO-03).
            # In particular, an HTTP timeout can leave remote computation active.
            cur.execute(
                """
                UPDATE execution_attempts
                SET physical_state = 'POSSIBLY_ACTIVE'
                WHERE authority_id = ?
                  AND operation_id = ?
                  AND ownership_generation = ?
                  AND physical_state IN ('ACTIVE', 'POSSIBLY_ACTIVE')
                """,
                (authority_id, op_id, ownership_generation),
            )

            artifact_protected_until = (
                result_exp + self.config.retention.artifact_grace_s
                if effective_outcome == "finished"
                else ts + self.config.retention.artifact_grace_s
            )
            if effective_outcome == "finished":
                cur.executemany(
                    """
                    INSERT OR REPLACE INTO operation_artifacts (
                        authority_id, operation_id, artifact_id, role, protected_until
                    ) VALUES (?, ?, ?, 'output', ?)
                    """,
                    [
                        (authority_id, op_id, artifact_id, artifact_protected_until)
                        for artifact_id in sorted(protected_outputs)
                    ],
                )
            cur.execute(
                """
                UPDATE operation_artifacts
                SET protected_until = ?
                WHERE authority_id = ? AND operation_id = ? AND role = 'input'
                """,
                (artifact_protected_until, authority_id, op_id),
            )

            updated = cur.execute(
                """
                SELECT * FROM operations
                WHERE authority_id = ? AND operation_id = ?
                """,
                (authority_id, op_id),
            ).fetchone()
            physical = self._physical_execution_for(cur, authority_id, op_id)

        tx_ms = (time.perf_counter() - t0) * 1000.0
        self._metrics.record_latency("complete", tx_ms, is_write=True)
        self._observe_wal_growth()
        return self._row_to_record(
            updated,
            created=False,
            physical_execution=physical,
            earliest_retained_at=earliest_retained_at,
            tx_ms=tx_ms,
        )

    # ------------------------------------------------------------------
    # Conservative DO-03 physical confirmation & lease reconciliation
    # ------------------------------------------------------------------

    def confirm_attempt_terminated(
        self,
        *,
        attempt_id: str,
        evidence_kind: str,
        evidence_detail: str,
        now: float | None = None,
    ) -> bool:
        """Record verifiable evidence that a physical execution attempt has stopped (DO-03).

        Only explicit confirmation with valid evidence releases a ``POSSIBLY_ACTIVE``
        or ``ACTIVE`` physical capacity slot. Lease or deadline expiration alone is
        never accepted as evidence.
        """
        authority_id = self._ensure_initialized()
        bound_attempt_id = validate_identifier(attempt_id, "attempt_id")
        kind, detail = validate_termination_evidence(evidence_kind, evidence_detail)
        ts = time.time() if now is None else now
        t0 = time.perf_counter()

        with self._write_tx() as cur:
            res = cur.execute(
                """
                UPDATE execution_attempts
                SET physical_state = 'CONFIRMED_STOPPED',
                    termination_evidence_kind = ?,
                    termination_evidence_detail = ?,
                    finished_at = ?
                WHERE authority_id = ?
                  AND attempt_id = ?
                  AND physical_state IN ('ACTIVE', 'POSSIBLY_ACTIVE')
                """,
                (kind, detail, ts, authority_id, bound_attempt_id),
            )
            confirmed = res.rowcount == 1

        tx_ms = (time.perf_counter() - t0) * 1000.0
        self._metrics.record_latency("confirm_stop", tx_ms, is_write=confirmed)
        return confirmed

    def confirm_worker_terminated(
        self,
        *,
        worker_id: str,
        evidence_kind: str,
        evidence_detail: str,
        now: float | None = None,
    ) -> int:
        """Confirm all active/possibly-active attempts owned by a dead worker stopped (DO-03).

        Intended for supervisors or container runtimes after verifying OS process/container
        termination (e.g., ``waitpid`` exit status or container stop confirmation).
        Worker-exit evidence applies only when that worker owns the actual computation.
        An HTTP client's exit does not prove its independently running remote provider
        stopped; that requires separate provider termination/reconciliation evidence.
        """
        authority_id = self._ensure_initialized()
        bound_worker_id = validate_identifier(worker_id, "worker_id")
        kind, detail = validate_termination_evidence(evidence_kind, evidence_detail)
        ts = time.time() if now is None else now
        t0 = time.perf_counter()

        with self._write_tx() as cur:
            res = cur.execute(
                """
                UPDATE execution_attempts
                SET physical_state = 'CONFIRMED_STOPPED',
                    termination_evidence_kind = ?,
                    termination_evidence_detail = ?,
                    finished_at = ?
                WHERE authority_id = ?
                  AND worker_id = ?
                  AND physical_state IN ('ACTIVE', 'POSSIBLY_ACTIVE')
                """,
                (kind, detail, ts, authority_id, bound_worker_id),
            )
            confirmed = int(res.rowcount)

        tx_ms = (time.perf_counter() - t0) * 1000.0
        self._metrics.record_latency("confirm_stop", tx_ms, is_write=confirmed > 0)
        return confirmed

    def reconcile(
        self,
        *,
        max_physical_concurrency: int = 4,
        allow_overlap_retry: bool = False,
        now: float | None = None,
    ) -> ReconcileStats:
        """Reconcile expired leases and ``reconciling`` operations with conservative DO-03.

        1. ``running`` operations with ``lease_expires_at <= now`` transition to
           ``reconciling``; their physical attempt transitions ``ACTIVE -> POSSIBLY_ACTIVE``
           and **continues consuming a physical slot**.
        2. **Conservative DO-03 invariant:** Passing ``lease_expires_at`` OR
           ``upstream_deadline_at`` NEVER transitions ``POSSIBLY_ACTIVE`` to
           ``CONFIRMED_STOPPED`` and NEVER releases physical capacity without explicit
           termination evidence via ``confirm_attempt_terminated`` /
           ``confirm_worker_terminated``. Overdue attempts are counted in
           ``overdue_possibly_active`` for operational visibility.
        3. ``reconciling`` operations:
           - ``cancel_requested_at IS NOT NULL`` -> ``cancelled`` (no re-execution;
             orphaned physical attempt remains ``POSSIBLY_ACTIVE`` until confirmed).
           - ``repeatable == 0`` -> ``failed`` (``operation_outcome_uncertain``).
           - ``execution_attempt_number >= max_attempts`` -> ``failed``
             (``operation_outcome_uncertain``, ``attempts_exhausted``).
           - Otherwise -> ``queued`` ONLY when global physical capacity has room AND
             (``allow_overlap_retry`` or no previous attempt of this operation remains
             ``ACTIVE``/``POSSIBLY_ACTIVE``).
        """
        authority_id = self._ensure_initialized()
        if isinstance(max_physical_concurrency, bool) or max_physical_concurrency < 1:
            raise InvalidInputError(
                "max_physical_concurrency must be >= 1", field="max_physical_concurrency"
            )

        ts = time.time() if now is None else now
        t0 = time.perf_counter()

        expired_to_reconciling = 0
        reconciled_to_cancelled = 0
        reconciled_to_queued = 0
        reconciled_to_failed = 0
        deferred_by_physical_budget = 0

        with self._write_tx() as cur:
            expired_rows = cur.execute(
                """
                SELECT operation_id, ownership_generation
                FROM operations
                WHERE authority_id = ?
                  AND state = 'running'
                  AND lease_expires_at IS NOT NULL
                  AND lease_expires_at <= ?
                """,
                (authority_id, ts),
            ).fetchall()
            for expired in expired_rows:
                cur.execute(
                    """
                    UPDATE operations
                    SET state = 'reconciling',
                        current_worker_id = NULL,
                        lease_expires_at = NULL,
                        updated_at = ?
                    WHERE authority_id = ?
                      AND operation_id = ?
                      AND state = 'running'
                      AND ownership_generation = ?
                    """,
                    (ts, authority_id, expired["operation_id"], expired["ownership_generation"]),
                )
                cur.execute(
                    """
                    UPDATE execution_attempts
                    SET physical_state = 'POSSIBLY_ACTIVE'
                    WHERE authority_id = ?
                      AND operation_id = ?
                      AND ownership_generation = ?
                      AND physical_state = 'ACTIVE'
                    """,
                    (authority_id, expired["operation_id"], expired["ownership_generation"]),
                )
                expired_to_reconciling += 1

            # Conservative DO-03: count overdue POSSIBLY_ACTIVE attempts WITHOUT releasing them!
            slots = self._count_physical_slots(cur, authority_id, ts)
            occupied = slots.total_occupied
            overdue_possibly_active = slots.overdue_possibly_active

            reconciling_rows = cur.execute(
                """
                SELECT * FROM operations
                WHERE authority_id = ? AND state = 'reconciling'
                ORDER BY updated_at ASC, operation_id ASC
                """,
                (authority_id,),
            ).fetchall()

            for op in reconciling_rows:
                op_id = str(op["operation_id"])
                result_exp = ts + self.config.retention.result_ttl_s
                marker_exp = ts + self.config.retention.marker_ttl_s

                if op["cancel_requested_at"] is not None:
                    cancel_err = canonical_json(
                        {
                            "code": "operation_cancelled",
                            "http_status": 409,
                            "message": "operation was cancelled during reconciliation",
                            "details": {"operation_id": op_id, "terminal": True},
                        },
                        allow_nan=False,
                    )
                    cur.execute(
                        """
                        UPDATE operations
                        SET state = 'cancelled',
                            result_availability = 'withheld_cancelled',
                            error_json = ?,
                            completed_at = ?,
                            updated_at = ?,
                            result_expires_at = ?,
                            marker_expires_at = ?
                        WHERE authority_id = ?
                          AND operation_id = ?
                          AND state = 'reconciling'
                        """,
                        (cancel_err, ts, ts, result_exp, marker_exp, authority_id, op_id),
                    )
                    cur.execute(
                        """
                        UPDATE operation_artifacts
                        SET protected_until = ?
                        WHERE authority_id = ? AND operation_id = ? AND role = 'input'
                        """,
                        (ts + self.config.retention.artifact_grace_s, authority_id, op_id),
                    )
                    reconciled_to_cancelled += 1
                    continue

                if int(op["repeatable"]) == 0:
                    uncertain_err = canonical_json(
                        {
                            "code": "operation_outcome_uncertain",
                            "http_status": 409,
                            "message": (
                                "non-repeatable operation lost worker ownership; "
                                "physical effects are unresolved"
                            ),
                            "details": {
                                "operation_id": op_id,
                                "reason": "non_repeatable_owner_lost",
                                "terminal": True,
                            },
                        },
                        allow_nan=False,
                    )
                    cur.execute(
                        """
                        UPDATE operations
                        SET state = 'failed',
                            result_availability = 'none_failed',
                            error_json = ?,
                            completed_at = ?,
                            updated_at = ?,
                            result_expires_at = ?,
                            marker_expires_at = ?
                        WHERE authority_id = ?
                          AND operation_id = ?
                          AND state = 'reconciling'
                        """,
                        (uncertain_err, ts, ts, result_exp, marker_exp, authority_id, op_id),
                    )
                    reconciled_to_failed += 1
                    continue

                if int(op["execution_attempt_number"]) >= int(op["max_attempts"]):
                    exhausted_err = canonical_json(
                        {
                            "code": "operation_outcome_uncertain",
                            "http_status": 409,
                            "message": (
                                "maximum execution attempts exhausted while reconciling "
                                "lost ownership"
                            ),
                            "details": {
                                "operation_id": op_id,
                                "reason": "attempts_exhausted",
                                "attempts": int(op["execution_attempt_number"]),
                                "max_attempts": int(op["max_attempts"]),
                                "terminal": True,
                            },
                        },
                        allow_nan=False,
                    )
                    cur.execute(
                        """
                        UPDATE operations
                        SET state = 'failed',
                            result_availability = 'none_failed',
                            error_json = ?,
                            completed_at = ?,
                            updated_at = ?,
                            result_expires_at = ?,
                            marker_expires_at = ?
                        WHERE authority_id = ?
                          AND operation_id = ?
                          AND state = 'reconciling'
                        """,
                        (exhausted_err, ts, ts, result_exp, marker_exp, authority_id, op_id),
                    )
                    reconciled_to_failed += 1
                    continue

                op_active_row = cur.execute(
                    """
                    SELECT COUNT(*) AS cnt FROM execution_attempts
                    WHERE authority_id = ?
                      AND operation_id = ?
                      AND physical_state IN ('ACTIVE', 'POSSIBLY_ACTIVE')
                    """,
                    (authority_id, op_id),
                ).fetchone()
                op_still_active = int(op_active_row["cnt"]) if op_active_row is not None else 0

                if (op_still_active > 0 and not allow_overlap_retry) or (
                    occupied >= max_physical_concurrency
                ):
                    deferred_by_physical_budget += 1
                    continue

                cur.execute(
                    """
                    UPDATE operations
                    SET state = 'queued', updated_at = ?
                    WHERE authority_id = ?
                      AND operation_id = ?
                      AND state = 'reconciling'
                    """,
                    (ts, authority_id, op_id),
                )
                reconciled_to_queued += 1

        tx_ms = (time.perf_counter() - t0) * 1000.0
        self._metrics.record_latency("reconcile", tx_ms, is_write=True)
        self._observe_wal_growth()
        return ReconcileStats(
            expired_to_reconciling=expired_to_reconciling,
            overdue_possibly_active=overdue_possibly_active,
            reconciled_to_cancelled=reconciled_to_cancelled,
            reconciled_to_queued=reconciled_to_queued,
            reconciled_to_failed=reconciled_to_failed,
            deferred_by_physical_budget=deferred_by_physical_budget,
            tx_ms=tx_ms,
        )

    # ------------------------------------------------------------------
    # Explicit retention pruning, artifact protection, and WAL checkpoints
    # ------------------------------------------------------------------

    def is_artifact_protected(self, artifact_id: str, *, now: float | None = None) -> bool:
        """Return whether ``artifact_id`` is protected by any active or retained operation."""
        authority_id = self._ensure_initialized()
        canonical = canonical_artifact_id(artifact_id)
        ts = time.time() if now is None else now
        with self._lock:
            row = self._conn.execute(
                """
                SELECT 1
                FROM operation_artifacts oa
                JOIN operations o
                  ON o.authority_id = oa.authority_id
                 AND o.operation_id = oa.operation_id
                WHERE oa.authority_id = ?
                  AND oa.artifact_id = ?
                  AND (
                      o.state IN ('queued', 'running', 'reconciling')
                      OR oa.protected_until > ?
                      OR EXISTS (
                          SELECT 1 FROM execution_attempts ea
                          WHERE ea.authority_id = o.authority_id
                            AND ea.operation_id = o.operation_id
                            AND ea.physical_state IN ('ACTIVE', 'POSSIBLY_ACTIVE')
                      )
                  )
                LIMIT 1
                """,
                (authority_id, canonical, ts),
            ).fetchone()
            return row is not None

    def protected_artifact_ids(self, *, now: float | None = None) -> frozenset[str]:
        """Return all artifact IDs currently protected against garbage collection."""
        authority_id = self._ensure_initialized()
        ts = time.time() if now is None else now
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT DISTINCT oa.artifact_id
                FROM operation_artifacts oa
                JOIN operations o
                  ON o.authority_id = oa.authority_id
                 AND o.operation_id = oa.operation_id
                WHERE oa.authority_id = ?
                  AND (
                      o.state IN ('queued', 'running', 'reconciling')
                      OR oa.protected_until > ?
                      OR EXISTS (
                          SELECT 1 FROM execution_attempts ea
                          WHERE ea.authority_id = o.authority_id
                            AND ea.operation_id = o.operation_id
                            AND ea.physical_state IN ('ACTIVE', 'POSSIBLY_ACTIVE')
                      )
                  )
                """,
                (authority_id, ts),
            ).fetchall()
            return frozenset(str(row["artifact_id"]) for row in rows)

    def prune_retention(
        self,
        *,
        now: float | None = None,
        checkpoint_mode: WalCheckpointMode | None = "PASSIVE",
    ) -> RetentionPruneResult:
        """Execute explicit two-phase retention pruning (Decisions 4 & 10).

        - Phase 1 (``T_result``): purges expired result payloads on terminal ``finished``
          operations, setting ``result_availability = 'expired'`` while preserving
          ``state = 'finished'`` and keeping deduplication markers intact.
        - Phase 2 (``T_marker``): deletes expired terminal markers ONLY when no
          ``ACTIVE`` or ``POSSIBLY_ACTIVE`` physical attempts remain (preserving DO-03)
          and no ``operation_artifacts`` row is still protected (preserving domain (c)'s
          ``result_expires_at + artifact_grace_s`` window despite the ``ON DELETE CASCADE``
          foreign key), and advances ``store_metadata.earliest_retained_at`` as an advisory
          horizon (window-bounded deduplication; no UUIDv7/watermark rejection).
        - Non-terminal operational states (``queued``, ``running``, ``reconciling``) are
          never pruned.
        """
        authority_id = self._ensure_initialized()
        ts = time.time() if now is None else now
        t0 = time.perf_counter()

        with self._write_tx() as cur:
            p1 = cur.execute(
                """
                UPDATE operations
                SET result_inline_json = NULL,
                    result_artifact_id = NULL,
                    result_availability = 'expired',
                    result_purged_at = ?,
                    updated_at = ?
                WHERE authority_id = ?
                  AND state = 'finished'
                  AND result_availability = 'available'
                  AND result_purged_at IS NULL
                  AND result_expires_at IS NOT NULL
                  AND result_expires_at <= ?
                """,
                (ts, ts, authority_id, ts),
            )
            purged_results = int(p1.rowcount)

            expired_markers = cur.execute(
                """
                SELECT o.operation_id, o.admitted_at,
                       EXISTS (
                           SELECT 1 FROM execution_attempts ea
                           WHERE ea.authority_id = o.authority_id
                             AND ea.operation_id = o.operation_id
                             AND ea.physical_state IN ('ACTIVE', 'POSSIBLY_ACTIVE')
                       ) AS has_active_attempt,
                       EXISTS (
                           SELECT 1 FROM operation_artifacts oa
                           WHERE oa.authority_id = o.authority_id
                             AND oa.operation_id = o.operation_id
                             AND oa.protected_until > ?
                       ) AS has_protected_artifact
                FROM operations o
                WHERE o.authority_id = ?
                  AND o.state IN ('finished', 'failed', 'cancelled')
                  AND o.completed_at IS NOT NULL
                  AND o.marker_expires_at IS NOT NULL
                  AND o.marker_expires_at <= ?
                """,
                (ts, authority_id, ts),
            ).fetchall()

            deletable_ids: list[str] = []
            max_deleted_admitted = 0.0
            skipped_active = 0
            skipped_protected_artifacts = 0
            for row in expired_markers:
                if int(row["has_active_attempt"]) != 0:
                    skipped_active += 1
                    continue
                if int(row["has_protected_artifact"]) != 0:
                    skipped_protected_artifacts += 1
                    continue
                deletable_ids.append(str(row["operation_id"]))
                admitted_ts = float(row["admitted_at"])
                if admitted_ts > max_deleted_admitted:
                    max_deleted_admitted = admitted_ts

            if deletable_ids:
                cur.executemany(
                    "DELETE FROM operations WHERE authority_id = ? AND operation_id = ?",
                    [(authority_id, op_id) for op_id in deletable_ids],
                )
                cur.execute(
                    """
                    UPDATE store_metadata
                    SET earliest_retained_at = MAX(earliest_retained_at, ?),
                        updated_at = ?
                    WHERE singleton_id = 1
                    """,
                    (max_deleted_admitted, ts),
                )

            earliest_retained_at = self._earliest_retained_at(cur)

        tx_ms = (time.perf_counter() - t0) * 1000.0
        self._metrics.record_latency("prune", tx_ms, is_write=True)

        checkpoint_record = (
            self.run_checkpoint(mode=checkpoint_mode, now=ts)
            if checkpoint_mode is not None
            else None
        )
        self._observe_wal_growth()

        return RetentionPruneResult(
            purged_results=purged_results,
            deleted_markers=len(deletable_ids),
            skipped_markers_with_active_attempts=skipped_active,
            skipped_markers_with_protected_artifacts=skipped_protected_artifacts,
            earliest_retained_at=earliest_retained_at,
            checkpoint=checkpoint_record,
            tx_ms=tx_ms,
        )

    def run_checkpoint(
        self,
        *,
        mode: WalCheckpointMode = "PASSIVE",
        now: float | None = None,
    ) -> CheckpointRecord:
        """Run a WAL checkpoint and record progress or reader-induced stalls."""
        self._ensure_initialized()
        if mode not in VALID_CHECKPOINT_MODES:
            raise InvalidInputError(
                f"checkpoint mode must be one of {sorted(VALID_CHECKPOINT_MODES)}",
                field="mode",
            )
        ts = time.time() if now is None else now
        t0 = time.perf_counter()
        with self._lock:
            row = self._conn.execute(f"PRAGMA wal_checkpoint({mode});").fetchone()
        duration_ms = round((time.perf_counter() - t0) * 1000.0, 3)
        record = CheckpointRecord(
            mode=mode,
            busy=int(row[0]) if row is not None else 0,
            log_frames=int(row[1]) if row is not None else 0,
            checkpointed_frames=int(row[2]) if row is not None else 0,
            duration_ms=duration_ms,
            recorded_at=ts,
        )
        self._metrics.record_checkpoint(record)
        self._observe_wal_growth()
        return record

    # ------------------------------------------------------------------
    # Observability snapshot & integrity verification
    # ------------------------------------------------------------------

    def observability_snapshot(
        self, *, now: float | None = None
    ) -> DurableStoreObservabilitySnapshot:
        """Collect payload-free, low-cardinality observability across all 7 dimensions."""
        authority_id = self._ensure_initialized()
        ts = time.time() if now is None else now

        db_b, wal_b, shm_b, wal_peak = self._observe_wal_growth()
        disk = inspect_disk_metrics(
            self._db_path, min_free_disk_bytes=self.config.min_free_disk_bytes
        )

        with self._lock:
            cur = self._conn.cursor()
            try:
                state_counts: dict[str, int] = {
                    "queued": 0,
                    "running": 0,
                    "reconciling": 0,
                    "finished": 0,
                    "failed": 0,
                    "cancelled": 0,
                }
                for row in cur.execute(
                    """
                    SELECT state, COUNT(*) AS cnt
                    FROM operations
                    WHERE authority_id = ?
                    GROUP BY state
                    """,
                    (authority_id,),
                ).fetchall():
                    state_counts[str(row["state"])] = int(row["cnt"])

                active_leases = int(
                    cur.execute(
                        """
                        SELECT COUNT(*) AS cnt FROM operations
                        WHERE authority_id = ?
                          AND state = 'running'
                          AND lease_expires_at IS NOT NULL
                          AND lease_expires_at > ?
                        """,
                        (authority_id, ts),
                    ).fetchone()["cnt"]
                )
                expired_leases = int(
                    cur.execute(
                        """
                        SELECT COUNT(*) AS cnt FROM operations
                        WHERE authority_id = ?
                          AND state = 'running'
                          AND lease_expires_at IS NOT NULL
                          AND lease_expires_at <= ?
                        """,
                        (authority_id, ts),
                    ).fetchone()["cnt"]
                )
                slots = self._count_physical_slots(cur, authority_id, ts)
                terminal_uncertain = int(
                    cur.execute(
                        """
                        SELECT COUNT(*) AS cnt FROM operations
                        WHERE authority_id = ?
                          AND state = 'failed'
                          AND error_json LIKE '%"operation_outcome_uncertain"%'
                        """,
                        (authority_id,),
                    ).fetchone()["cnt"]
                )
                expired_result_markers = int(
                    cur.execute(
                        """
                        SELECT COUNT(*) AS cnt FROM operations
                        WHERE authority_id = ?
                          AND state = 'finished'
                          AND result_availability = 'expired'
                        """,
                        (authority_id,),
                    ).fetchone()["cnt"]
                )
            finally:
                cur.close()

        renew_ok, renew_rej, stale_rej = self._metrics.lease_counters()
        return DurableStoreObservabilitySnapshot(
            authority_id=authority_id,
            sqlite_version=self._runtime_info.engine_version,
            sqlite_source_id=self._runtime_info.source_id,
            captured_at=ts,
            contention=self._metrics.contention_snapshot(),
            latency_ms=self._metrics.latency_snapshot(),
            wal=WalMetrics(
                db_bytes=db_b,
                wal_bytes=wal_b,
                shm_bytes=shm_b,
                total_bytes=db_b + wal_b + shm_b,
                wal_peak_bytes=wal_peak,
                journal_size_limit_bytes=self.config.journal_size_limit_bytes,
                wal_autocheckpoint_pages=self.config.wal_autocheckpoint,
            ),
            checkpoints=self._metrics.checkpoint_snapshot(),
            disk=disk,
            leases=LeaseMetrics(
                active_leases=active_leases,
                expired_unreconciled_leases=expired_leases,
                renewals_succeeded_total=renew_ok,
                renewals_rejected_total=renew_rej,
                stale_completions_rejected_total=stale_rej,
            ),
            uncertain_states=UncertainStateMetrics(
                operations_by_state=state_counts,
                reconciling_operations=state_counts["reconciling"],
                physical_attempts_active=slots.active,
                physical_attempts_possibly_active=slots.possibly_active,
                physical_attempts_overdue_possibly_active=slots.overdue_possibly_active,
                terminal_outcome_uncertain_operations=terminal_uncertain,
                result_expired_markers=expired_result_markers,
            ),
        )

    def retention_storage_snapshot(self, *, now: float | None = None) -> RetentionStorageMetrics:
        """G07: account storage held by each explicit retention domain.

        Reports the configured windows plus live low-cardinality counters: retained
        result payload bytes, deduplication/outcome markers, expired result markers,
        and still-protected artifacts. The qualification run records this snapshot
        together with the WAL/disk metrics of :meth:`observability_snapshot`.
        """
        authority_id = self._ensure_initialized()
        ts = time.time() if now is None else now
        with self._lock:
            cur = self._conn.cursor()
            try:
                results = cur.execute(
                    """
                    SELECT COUNT(*) AS cnt,
                           COALESCE(SUM(
                               LENGTH(CAST(COALESCE(result_inline_json, '') AS BLOB))
                           ), 0) AS bytes,
                           COALESCE(SUM(
                               CASE WHEN result_artifact_id IS NOT NULL THEN 1 ELSE 0 END
                           ), 0) AS artifact_refs
                    FROM operations
                    WHERE authority_id = ?
                      AND state = 'finished'
                      AND result_availability = 'available'
                    """,
                    (authority_id,),
                ).fetchone()
                expired = cur.execute(
                    """
                    SELECT COUNT(*) AS cnt FROM operations
                    WHERE authority_id = ?
                      AND state = 'finished'
                      AND result_availability = 'expired'
                    """,
                    (authority_id,),
                ).fetchone()
                markers = cur.execute(
                    """
                    SELECT COUNT(*) AS cnt FROM operations
                    WHERE authority_id = ?
                      AND state IN ('finished', 'failed', 'cancelled')
                      AND marker_expires_at IS NOT NULL
                      AND marker_expires_at > ?
                    """,
                    (authority_id, ts),
                ).fetchone()
                artifacts = cur.execute(
                    """
                    SELECT COUNT(DISTINCT artifact_id) AS cnt FROM operation_artifacts
                    WHERE authority_id = ? AND protected_until > ?
                    """,
                    (authority_id, ts),
                ).fetchone()
            finally:
                cur.close()
        return RetentionStorageMetrics(
            result_ttl_s=self.config.retention.result_ttl_s,
            marker_ttl_s=self.config.retention.marker_ttl_s,
            artifact_grace_s=self.config.retention.artifact_grace_s,
            retained_results=int(results["cnt"]),
            retained_result_bytes=int(results["bytes"]),
            retained_result_artifact_references=int(results["artifact_refs"]),
            expired_result_markers=int(expired["cnt"]),
            retained_markers=int(markers["cnt"]),
            protected_artifacts=int(artifacts["cnt"]),
        )

    def integrity_check(self) -> list[str]:
        self._ensure_open()
        with self._lock:
            return [str(row[0]) for row in self._conn.execute("PRAGMA integrity_check;").fetchall()]

    # ------------------------------------------------------------------
    # Internal SQL helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _earliest_retained_at(cur: sqlite3.Cursor) -> float:
        row = cur.execute(
            "SELECT earliest_retained_at FROM store_metadata WHERE singleton_id = 1"
        ).fetchone()
        return float(row["earliest_retained_at"]) if row is not None else 0.0

    @staticmethod
    def _count_physical_slots(
        cur: sqlite3.Cursor, authority_id: str, now: float
    ) -> PhysicalSlotUsage:
        rows = cur.execute(
            """
            SELECT physical_state, COUNT(*) AS cnt
            FROM execution_attempts
            WHERE authority_id = ?
              AND physical_state IN ('ACTIVE', 'POSSIBLY_ACTIVE')
            GROUP BY physical_state
            """,
            (authority_id,),
        ).fetchall()
        active = 0
        possibly_active = 0
        for row in rows:
            if row["physical_state"] == "ACTIVE":
                active = int(row["cnt"])
            elif row["physical_state"] == "POSSIBLY_ACTIVE":
                possibly_active = int(row["cnt"])
        overdue_row = cur.execute(
            """
            SELECT COUNT(*) AS cnt FROM execution_attempts
            WHERE authority_id = ?
              AND physical_state = 'POSSIBLY_ACTIVE'
              AND upstream_deadline_at <= ?
            """,
            (authority_id, now),
        ).fetchone()
        overdue = int(overdue_row["cnt"]) if overdue_row is not None else 0
        return PhysicalSlotUsage(
            active=active,
            possibly_active=possibly_active,
            total_occupied=active + possibly_active,
            overdue_possibly_active=overdue,
        )

    @staticmethod
    def _physical_execution_for(
        cur: sqlite3.Cursor, authority_id: str, operation_id: str
    ) -> PhysicalExecutionStatus:
        rows = cur.execute(
            """
            SELECT physical_state FROM execution_attempts
            WHERE authority_id = ? AND operation_id = ?
            """,
            (authority_id, operation_id),
        ).fetchall()
        if not rows:
            return "idle"
        states = {str(row["physical_state"]) for row in rows}
        if "ACTIVE" in states:
            return "active"
        if "POSSIBLY_ACTIVE" in states:
            return "possibly_active"
        return "drained"

    @staticmethod
    def _row_to_record(
        row: sqlite3.Row,
        *,
        created: bool,
        physical_execution: PhysicalExecutionStatus,
        earliest_retained_at: float,
        tx_ms: float,
    ) -> OperationRecord:
        state: DurableOperationState = row["state"]
        result_availability: ResultAvailability = row["result_availability"]
        return OperationRecord(
            authority_id=str(row["authority_id"]),
            operation_id=str(row["operation_id"]),
            task_id=str(row["task_id"]),
            capability_id=str(row["capability_id"]),
            capability_version=int(row["capability_version"]),
            provider_id=str(row["provider_id"]),
            command_fingerprint=str(row["command_fingerprint"]),
            state=state,
            result_availability=result_availability,
            physical_execution=physical_execution,
            cancel_requested=row["cancel_requested_at"] is not None,
            cancel_reason=str(row["cancel_reason"]) if row["cancel_reason"] is not None else None,
            ownership_generation=int(row["ownership_generation"]),
            execution_attempt_number=int(row["execution_attempt_number"]),
            current_attempt_id=(
                str(row["current_attempt_id"]) if row["current_attempt_id"] is not None else None
            ),
            lease_expires_at=(
                float(row["lease_expires_at"]) if row["lease_expires_at"] is not None else None
            ),
            created=created,
            admitted_at=float(row["admitted_at"]),
            updated_at=float(row["updated_at"]),
            completed_at=(float(row["completed_at"]) if row["completed_at"] is not None else None),
            earliest_retained_at=earliest_retained_at,
            result_expires_at=(
                float(row["result_expires_at"]) if row["result_expires_at"] is not None else None
            ),
            marker_expires_at=(
                float(row["marker_expires_at"]) if row["marker_expires_at"] is not None else None
            ),
            result_purged_at=(
                float(row["result_purged_at"]) if row["result_purged_at"] is not None else None
            ),
            result_inline=(
                json.loads(row["result_inline_json"])
                if row["result_inline_json"] is not None
                else None
            ),
            result_artifact_id=(
                str(row["result_artifact_id"]) if row["result_artifact_id"] is not None else None
            ),
            error=json.loads(row["error_json"]) if row["error_json"] is not None else None,
            provenance=(
                json.loads(row["provenance_json"]) if row["provenance_json"] is not None else None
            ),
            tx_ms=round(tx_ms, 3),
        )


__all__ = [
    "AcquiredWork",
    "AuthorityMismatchError",
    "CheckpointRecord",
    "DurableOperationStore",
    "DurableStoreConfig",
    "DurableStoreObservabilitySnapshot",
    "DurableStoreReadiness",
    "LeaseRenewalResult",
    "OperationAuthorityUnavailableError",
    "OperationConflictError",
    "OperationNotReadyError",
    "OperationOutcomeUncertainError",
    "OperationRecord",
    "OperationResultExpiredError",
    "OperationResultRecord",
    "PhysicalSlotUsage",
    "ReconcileStats",
    "RetentionPolicy",
    "RetentionPruneResult",
    "RetentionStorageMetrics",
    "SqliteRuntimeInfo",
    "SqliteVersionUnsupportedError",
    "StaleOwnershipError",
    "check_durable_store_readiness",
    "durable_command_fingerprint",
    "inspect_effective_sqlite_version",
    "require_supported_sqlite_version",
]
