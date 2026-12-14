"""Minimum observability and readiness snapshots for the durable SQLite WAL store.

Covers all seven dimensions mandated by Human Ratification Decision 11:
1. Write/lock contention (busy/full/IO error counters and contended transaction count).
2. Transaction latency (bounded rolling window per store operation category).
3. WAL file growth (``.db``, ``-wal``, ``-shm`` sizes, peak WAL bytes, limits).
4. Checkpoint progress and stalls (total checkpoints, ``busy != 0`` stalls, last result).
5. Disk usage and headroom (filesystem total/used/free bytes, configured floor).
6. Worker leases (active, expired unreconciled, renewal succeeded/rejected, stale commits).
7. Uncertain and unresolved states (``reconciling``, ``ACTIVE``/``POSSIBLY_ACTIVE``/overdue
   physical attempts, terminal ``operation_outcome_uncertain``, expired-result markers).

All snapshots are payload-free and avoid high-cardinality labels (no ``operation_id``
or ``worker_id`` keys).
"""

from __future__ import annotations

import math
import shutil
import threading
from collections import deque
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from acessilia_toolbox.core.durable_operations_policy import MINIMUM_SQLITE_VERSION_STR

LATENCY_WINDOW_SIZE = 256
LATENCY_CATEGORIES: tuple[str, ...] = (
    "admit",
    "read",
    "acquire",
    "renew",
    "complete",
    "cancel",
    "reconcile",
    "confirm_stop",
    "prune",
    "checkpoint",
)


@dataclass(frozen=True)
class LatencySummary:
    count: int
    min_ms: float
    p50_ms: float
    p95_ms: float
    p99_ms: float
    max_ms: float
    mean_ms: float


@dataclass(frozen=True)
class ContentionMetrics:
    busy_errors_total: int
    full_errors_total: int
    io_errors_total: int
    contended_tx_total: int
    max_write_tx_ms: float


@dataclass(frozen=True)
class WalMetrics:
    db_bytes: int
    wal_bytes: int
    shm_bytes: int
    total_bytes: int
    wal_peak_bytes: int
    journal_size_limit_bytes: int
    wal_autocheckpoint_pages: int


@dataclass(frozen=True)
class CheckpointRecord:
    mode: str
    busy: int
    log_frames: int
    checkpointed_frames: int
    duration_ms: float
    recorded_at: float

    @property
    def wal_absent(self) -> bool:
        """``PRAGMA wal_checkpoint`` reports no WAL to checkpoint via SQLite's ``-1``
        sentinel (not in WAL mode, or the checkpoint attempt itself errored)."""
        return self.log_frames < 0 or self.checkpointed_frames < 0

    @property
    def stalled(self) -> bool:
        """AR-02: a stall is explicit lock contention (``busy != 0``) OR incomplete
        progress (``checkpointed_frames < log_frames``). ``PASSIVE`` mode can stop
        early to avoid blocking and report ``busy == 0`` despite leaving frames
        unchecked, so ``busy`` alone under-reports stalls for the default mode.
        Absence of a WAL to checkpoint (``wal_absent``) is never a stall."""
        if self.wal_absent:
            return False
        return self.busy != 0 or self.checkpointed_frames < self.log_frames


@dataclass(frozen=True)
class CheckpointMetrics:
    checkpoints_total: int
    checkpoint_stalls_total: int
    last_checkpoint: CheckpointRecord | None


@dataclass(frozen=True)
class DiskMetrics:
    disk_total_bytes: int
    disk_used_bytes: int
    disk_free_bytes: int
    disk_free_ratio: float
    min_free_disk_bytes: int
    headroom_ok: bool


@dataclass(frozen=True)
class LeaseMetrics:
    active_leases: int
    expired_unreconciled_leases: int
    renewals_succeeded_total: int
    renewals_rejected_total: int
    stale_completions_rejected_total: int


@dataclass(frozen=True)
class UncertainStateMetrics:
    operations_by_state: dict[str, int]
    reconciling_operations: int
    physical_attempts_active: int
    physical_attempts_possibly_active: int
    physical_attempts_overdue_possibly_active: int
    terminal_outcome_uncertain_operations: int
    result_expired_markers: int


@dataclass(frozen=True)
class RetentionStorageMetrics:
    """G07 storage accounting for the explicit retention domains.

    Sized from the live store so a run can measure payloads, markers, and
    protected artifacts per deployment retention configuration. The real
    measurement is taken during the qualification run; these fields are the
    low-cardinality counters it records.

    ``retained_result_bytes`` counts only the inline result payload as UTF-8
    bytes. Results whose payload lives in the artifact store are counted by
    ``retained_result_artifact_references``; their payload bytes are held by the
    external artifact store and are outside this DB-side snapshot.
    ``protected_artifacts`` counts distinct artifact ids, not the input/output
    references that protect them.
    """

    result_ttl_s: float
    marker_ttl_s: float
    artifact_grace_s: float
    retained_results: int
    retained_result_bytes: int
    retained_result_artifact_references: int
    expired_result_markers: int
    retained_markers: int
    protected_artifacts: int


@dataclass(frozen=True)
class DurableStoreObservabilitySnapshot:
    authority_id: str
    sqlite_version: str
    captured_at: float
    contention: ContentionMetrics
    latency_ms: dict[str, LatencySummary]
    wal: WalMetrics
    checkpoints: CheckpointMetrics
    disk: DiskMetrics
    leases: LeaseMetrics
    uncertain_states: UncertainStateMetrics
    sqlite_source_id: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class DurableStoreReadiness:
    ready: bool
    reason: str | None
    authority_id: str | None
    sqlite_version: str
    wal_mode: bool
    disk_headroom_ok: bool | None
    detail: str | None = None
    minimum_sqlite_version: str = MINIMUM_SQLITE_VERSION_STR
    sqlite_source_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def summarize_latencies(samples: list[float]) -> LatencySummary:
    if not samples:
        return LatencySummary(
            count=0, min_ms=0.0, p50_ms=0.0, p95_ms=0.0, p99_ms=0.0, max_ms=0.0, mean_ms=0.0
        )
    ordered = sorted(samples)
    total = len(ordered)

    def _pct(fraction: float) -> float:
        index = min(total - 1, max(0, math.ceil(fraction * total) - 1))
        return round(ordered[index], 3)

    return LatencySummary(
        count=total,
        min_ms=round(ordered[0], 3),
        p50_ms=_pct(0.50),
        p95_ms=_pct(0.95),
        p99_ms=_pct(0.99),
        max_ms=round(ordered[-1], 3),
        mean_ms=round(sum(ordered) / total, 3),
    )


def inspect_wal_files(db_path: Path) -> tuple[int, int, int]:
    """Return ``(db_bytes, wal_bytes, shm_bytes)`` for a SQLite WAL database path."""
    sizes: list[int] = []
    for suffix in ("", "-wal", "-shm"):
        candidate = Path(f"{db_path}{suffix}")
        try:
            sizes.append(candidate.stat().st_size if candidate.exists() else 0)
        except OSError:
            sizes.append(0)
    return sizes[0], sizes[1], sizes[2]


def inspect_disk_metrics(db_path: Path, *, min_free_disk_bytes: int) -> DiskMetrics:
    """Measure filesystem capacity and headroom for the directory holding ``db_path``."""
    target = db_path.parent
    while not target.exists() and target != target.parent:
        target = target.parent
    usage = shutil.disk_usage(target)
    ratio = round(usage.free / usage.total, 4) if usage.total > 0 else 0.0
    return DiskMetrics(
        disk_total_bytes=usage.total,
        disk_used_bytes=usage.used,
        disk_free_bytes=usage.free,
        disk_free_ratio=ratio,
        min_free_disk_bytes=min_free_disk_bytes,
        headroom_ok=usage.free >= min_free_disk_bytes,
    )


class StoreMetricsTracker:
    """Thread-safe bounded in-process counters and rolling latencies for one store instance."""

    def __init__(self, *, contended_tx_threshold_ms: float = 50.0) -> None:
        self._lock = threading.Lock()
        self._contended_threshold_ms = contended_tx_threshold_ms
        self._latencies: dict[str, deque[float]] = {
            category: deque(maxlen=LATENCY_WINDOW_SIZE) for category in LATENCY_CATEGORIES
        }
        self._busy_errors_total = 0
        self._full_errors_total = 0
        self._io_errors_total = 0
        self._contended_tx_total = 0
        self._max_write_tx_ms = 0.0
        self._wal_peak_bytes = 0
        self._checkpoints_total = 0
        self._checkpoint_stalls_total = 0
        self._last_checkpoint: CheckpointRecord | None = None
        self._renewals_succeeded_total = 0
        self._renewals_rejected_total = 0
        self._stale_completions_rejected_total = 0

    def record_latency(self, category: str, duration_ms: float, *, is_write: bool = False) -> None:
        with self._lock:
            bucket = self._latencies.setdefault(category, deque(maxlen=LATENCY_WINDOW_SIZE))
            bucket.append(duration_ms)
            if is_write:
                if duration_ms > self._max_write_tx_ms:
                    self._max_write_tx_ms = duration_ms
                if duration_ms >= self._contended_threshold_ms:
                    self._contended_tx_total += 1

    def record_busy_error(self) -> None:
        with self._lock:
            self._busy_errors_total += 1

    def record_full_error(self) -> None:
        with self._lock:
            self._full_errors_total += 1

    def record_io_error(self) -> None:
        with self._lock:
            self._io_errors_total += 1

    def observe_wal_bytes(self, wal_bytes: int) -> int:
        with self._lock:
            if wal_bytes > self._wal_peak_bytes:
                self._wal_peak_bytes = wal_bytes
            return self._wal_peak_bytes

    def record_checkpoint(self, record: CheckpointRecord) -> None:
        with self._lock:
            self._checkpoints_total += 1
            if record.stalled:
                self._checkpoint_stalls_total += 1
            self._last_checkpoint = record
            self._latencies["checkpoint"].append(record.duration_ms)

    def record_lease_renewal(self, *, succeeded: bool) -> None:
        with self._lock:
            if succeeded:
                self._renewals_succeeded_total += 1
            else:
                self._renewals_rejected_total += 1

    def record_stale_completion_rejected(self) -> None:
        with self._lock:
            self._stale_completions_rejected_total += 1

    def contention_snapshot(self) -> ContentionMetrics:
        with self._lock:
            return ContentionMetrics(
                busy_errors_total=self._busy_errors_total,
                full_errors_total=self._full_errors_total,
                io_errors_total=self._io_errors_total,
                contended_tx_total=self._contended_tx_total,
                max_write_tx_ms=round(self._max_write_tx_ms, 3),
            )

    def latency_snapshot(self) -> dict[str, LatencySummary]:
        with self._lock:
            return {
                category: summarize_latencies(list(values))
                for category, values in self._latencies.items()
            }

    def checkpoint_snapshot(self) -> CheckpointMetrics:
        with self._lock:
            return CheckpointMetrics(
                checkpoints_total=self._checkpoints_total,
                checkpoint_stalls_total=self._checkpoint_stalls_total,
                last_checkpoint=self._last_checkpoint,
            )

    def lease_counters(self) -> tuple[int, int, int]:
        with self._lock:
            return (
                self._renewals_succeeded_total,
                self._renewals_rejected_total,
                self._stale_completions_rejected_total,
            )
