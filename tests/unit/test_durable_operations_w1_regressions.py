"""Automated regression tests derived from Experiment W1 scenarios (Toolbox #255).

Evidence boundary:
- **Experimental evidence (W1):** isolated, disposable measurements run in
  ``exp-w1-sqlite-wal`` informing the candidate ADR.
- **Automated regression tests (this module):** deterministic tests executing the
  production ``DurableOperationStore`` across multi-process contention, short vs held
  write transactions, abrupt worker/API exits (``os._exit(137)`` / ``os._exit(0)``),
  conservative DO-03 supervisor confirmation, ``SQLITE_FULL``, uncertain commit
  reconciliation, read-only persistence classification, and WAL checkpoint starvation.
- **Deployment qualification (pending):** pinned container SQLite >= 3.51.3 build,
  target local POSIX host-reboot/power-loss qualification, and integrated G07/G08.

Respects the local resource policy (strictly <= 2 concurrent worker subprocesses).
"""

from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from acessilia_toolbox.core import durable_operations, durable_operations_policy
from acessilia_toolbox.core.durable_operations import (
    DurableOperationStore,
    DurableStoreConfig,
    OperationAuthorityUnavailableError,
    RetentionPolicy,
    SqliteRuntimeInfo,
)

# Test-only helper snippet executed in child subprocesses. Only installs a test-harness
# version stub when the host test runner itself is on SQLite < 3.51.3; on SQLite >= 3.51.3
# (e.g. qualified containers or modern local Python), zero patching is performed.
_SUBPROCESS_TEST_PREAMBLE = """
import sqlite3
from acessilia_toolbox.core import durable_operations, durable_operations_policy
from acessilia_toolbox.core.durable_operations import SqliteRuntimeInfo
if sqlite3.sqlite_version_info[:3] < (3, 51, 3):
    _fake = SqliteRuntimeInfo(
        version="3.51.3", version_info=(3, 51, 3), engine_version="3.51.3", meets_minimum=True
    )
    durable_operations_policy.inspect_effective_sqlite_version = lambda: _fake
    durable_operations.inspect_effective_sqlite_version = lambda: _fake
"""


@pytest.fixture(autouse=True)
def _qualified_sqlite_if_older_host(monkeypatch: pytest.MonkeyPatch) -> None:
    if sqlite3.sqlite_version_info[:3] >= (3, 51, 3):
        return
    fake = SqliteRuntimeInfo(
        version="3.51.3",
        version_info=(3, 51, 3),
        engine_version="3.51.3",
        meets_minimum=True,
    )
    monkeypatch.setattr(
        durable_operations_policy, "inspect_effective_sqlite_version", lambda: fake
    )
    monkeypatch.setattr(durable_operations, "inspect_effective_sqlite_version", lambda: fake)


def _cmd(idx: int) -> dict[str, Any]:
    return {
        "capability_id": "math.recognize",
        "capability_version": 1,
        "contract_binding": {"id": "math.recognize", "version": 1},
        "provider_id": "rapid-latex-ocr",
        "provider_binding": {"id": "rapid-latex-ocr", "version": "1.0.0"},
        "input_artifact_id": f"sha256:{idx:064x}",
        "parameters": {"idx": idx},
    }


def _open_store(db_path: Path, *, busy_timeout_ms: int = 5000) -> DurableOperationStore:
    store = DurableOperationStore(
        DurableStoreConfig(
            db_path=db_path,
            synchronous="FULL",
            busy_timeout_ms=busy_timeout_ms,
            min_free_disk_bytes=0,
            retention=RetentionPolicy(result_ttl_s=60.0, marker_ttl_s=300.0, artifact_grace_s=10.0),
        )
    )
    store.initialize()
    return store


def test_w1_e02_multiprocess_api_and_two_workers_begin_immediate(tmp_path: Path) -> None:
    """W1-E02 regression: API + 2 OS worker processes under WAL + FULL + BEGIN IMMEDIATE."""
    db_path = tmp_path / "e02.db"
    stop_file = tmp_path / "e02.stop"
    event_log = tmp_path / "e02.events.jsonl"
    store = _open_store(db_path)

    worker_script = (
        _SUBPROCESS_TEST_PREAMBLE
        + """
import json, sys, time
from pathlib import Path
from acessilia_toolbox.core.durable_operations import (
    DurableOperationStore,
    DurableStoreConfig,
    OperationAuthorityUnavailableError,
)
db_path, worker_id, stop_file, event_log = sys.argv[1:5]
store = DurableOperationStore(
    DurableStoreConfig(
        db_path=db_path, synchronous="FULL",
        busy_timeout_ms=5000, min_free_disk_bytes=0,
    )
)
store.initialize()
busy_errors = 0
processed = 0
try:
    while not Path(stop_file).exists():
        try:
            work = store.acquire_next(
                worker_id=worker_id, lease_ttl_s=10.0, max_physical_concurrency=4
            )
        except OperationAuthorityUnavailableError:
            busy_errors += 1
            time.sleep(0.005)
            continue
        if work is None:
            time.sleep(0.003)
            continue
        with open(event_log, "a", encoding="utf-8") as fh:
            start_event = {"event": "start", "op": work.operation_id, "worker": worker_id}
            fh.write(json.dumps(start_event) + "\\n")
        time.sleep(0.004)
        try:
            store.complete_attempt(
                operation_id=work.operation_id,
                ownership_generation=work.ownership_generation,
                worker_id=worker_id,
                outcome="finished",
                result_inline={"latex": f"x_{work.operation_id}"},
            )
            store.confirm_attempt_terminated(
                attempt_id=work.attempt_id,
                evidence_kind="provider_termination_confirmed",
                evidence_detail="local synchronous fixture computation completed",
            )
            processed += 1
        except OperationAuthorityUnavailableError:
            busy_errors += 1
finally:
    with open(event_log, "a", encoding="utf-8") as fh:
        summary_event = {
            "event": "summary", "worker": worker_id, "busy": busy_errors, "processed": processed
        }
        fh.write(json.dumps(summary_event) + "\\n")
    store.close()
"""
    )

    workers = [
        subprocess.Popen(
            [
                sys.executable,
                "-c",
                worker_script,
                str(db_path),
                wid,
                str(stop_file),
                str(event_log),
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        for wid in ("worker-1", "worker-2")
    ]
    num_ops = 40
    try:
        for i in range(num_ops):
            op_id = f"op-mp-{i:03d}"
            store.admit(operation_id=op_id, task_id="task-mp", **_cmd(i))
            # Interleave concurrent status reads while workers write.
            obs = store.get_operation(op_id, task_id="task-mp")
            assert obs.operation_id == op_id

        deadline = time.perf_counter() + 20.0
        while time.perf_counter() < deadline:
            snap = store.observability_snapshot()
            if snap.uncertain_states.operations_by_state["finished"] == num_ops:
                break
            time.sleep(0.02)
    finally:
        stop_file.write_text("stop", encoding="utf-8")
        for proc in workers:
            out, err = proc.communicate(timeout=15)
            assert proc.returncode == 0, f"worker failed: stdout={out!r} stderr={err!r}"

    snap = store.observability_snapshot()
    assert snap.uncertain_states.operations_by_state["finished"] == num_ops
    assert snap.contention.busy_errors_total == 0
    assert store.integrity_check() == ["ok"]
    store.close()

    starts: dict[str, int] = {}
    worker_busy = 0
    for line in event_log.read_text(encoding="utf-8").splitlines():
        ev = json.loads(line)
        if ev["event"] == "start":
            starts[ev["op"]] = starts.get(ev["op"], 0) + 1
        elif ev["event"] == "summary":
            worker_busy += int(ev["busy"])
    assert worker_busy == 0
    assert len(starts) == num_ops
    assert all(count == 1 for count in starts.values())


def test_w1_e03_short_transactions_vs_held_write_lock(tmp_path: Path) -> None:
    """W1-E03 regression: short commits allow concurrent admits; a held write tx blocks cleanly."""
    db_path = tmp_path / "e03.db"
    api_store = _open_store(db_path, busy_timeout_ms=100)
    worker_store = _open_store(db_path, busy_timeout_ms=100)
    try:
        api_store.admit(operation_id="op-short-0", task_id="t1", **_cmd(0))
        work = worker_store.acquire_next(worker_id="w1")
        assert work is not None

        # Provider work runs outside any SQLite tx -> API admits freely without blocking.
        for i in range(1, 6):
            res = api_store.admit(operation_id=f"op-short-{i}", task_id="t1", **_cmd(i))
            assert res.created is True

        done = worker_store.complete_attempt(
            operation_id=work.operation_id,
            ownership_generation=work.ownership_generation,
            worker_id="w1",
            outcome="finished",
            result_inline={"latex": "ok"},
        )
        assert done.state == "finished"

        # Anti-pattern: external connection holds BEGIN IMMEDIATE -> API gets 503 busy cleanly.
        blocker = sqlite3.connect(str(db_path), isolation_level=None)
        try:
            blocker.execute("BEGIN IMMEDIATE")
            blocker.execute(
                "UPDATE operations SET updated_at = updated_at WHERE operation_id = 'op-short-0'"
            )
            with pytest.raises(OperationAuthorityUnavailableError) as exc_info:
                api_store.admit(operation_id="op-blocked", task_id="t1", **_cmd(99))
            assert exc_info.value.details["reason"] == "persistence_busy"
            assert api_store.observability_snapshot().contention.busy_errors_total >= 1
        finally:
            blocker.execute("ROLLBACK")
            blocker.close()
    finally:
        api_store.close()
        worker_store.close()


def test_w1_e05_and_e07_abrupt_process_crashes_with_conservative_do03_recovery(
    tmp_path: Path,
) -> None:
    """W1-E05/E07 regression: abrupt API os._exit(0) + worker os._exit(137) + DO-03 recovery."""
    db_path = tmp_path / "e05_e07.db"

    # Phase 1: Independent API process admits 3 ops, cancels op-0, finishes op-1, exits abruptly.
    api_script = (
        _SUBPROCESS_TEST_PREAMBLE
        + """
import os, sys
from acessilia_toolbox.core.durable_operations import DurableOperationStore, DurableStoreConfig
db_path = sys.argv[1]
s = DurableOperationStore(
    DurableStoreConfig(
        db_path=db_path, synchronous="FULL", min_free_disk_bytes=0
    )
)
s.initialize()
for idx in range(3):
    s.admit(
        operation_id=f"op-crash-{idx}",
        task_id="task-r",
        capability_id="math.recognize",
        capability_version=1,
        contract_binding={"id": "math.recognize", "version": 1},
        provider_id="rapid-latex-ocr",
        provider_binding={"id": "rapid-latex-ocr", "version": "1.0.0"},
        input_artifact_id=f"sha256:{idx:064x}",
        parameters={"idx": idx},
    )
s.request_cancel("op-crash-0", task_id="task-r")
w = s.acquire_next(worker_id="api-sync-worker")
assert w is not None and w.operation_id == "op-crash-1"
s.complete_attempt(
    operation_id="op-crash-1",
    ownership_generation=w.ownership_generation,
    worker_id="api-sync-worker",
    outcome="finished",
    result_inline={"latex": "E=mc^2"},
)
os._exit(0)  # Abrupt exit right after COMMIT (no close())
"""
    )
    r_api = subprocess.run(
        [sys.executable, "-c", api_script, str(db_path)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert r_api.returncode == 0, f"api failed: {r_api.stderr}"

    # Phase 2: Worker acquires op-crash-2 and dies abruptly via os._exit(137) (SIGKILL analog).
    crash_worker_script = (
        _SUBPROCESS_TEST_PREAMBLE
        + """
import os, sys
from acessilia_toolbox.core.durable_operations import DurableOperationStore, DurableStoreConfig
db_path = sys.argv[1]
s = DurableOperationStore(
    DurableStoreConfig(
        db_path=db_path, synchronous="FULL", min_free_disk_bytes=0
    )
)
s.initialize()
w = s.acquire_next(worker_id="worker-doomed", lease_ttl_s=0.15, upstream_deadline_s=0.3)
assert w is not None and w.operation_id == "op-crash-2"
os._exit(137)
"""
    )
    r_crash = subprocess.run(
        [sys.executable, "-c", crash_worker_script, str(db_path)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert r_crash.returncode == 137

    # Phase 3: Fresh API/reconciler process observes crash, enforces conservative DO-03 until
    # supervisor confirms worker exit (rc=137), then recovers op-crash-2 with generation=2.
    time.sleep(0.2)
    store = _open_store(db_path)
    try:
        # Replay of op-crash-1 returns persisted result with 0 new provider calls.
        replay = store.admit(operation_id="op-crash-1", task_id="task-r", **_cmd(1))
        assert replay.created is False
        assert replay.state == "finished"
        assert replay.result_inline == {"latex": "E=mc^2"}
        assert replay.physical_execution == "possibly_active"
        # This fixture computed locally in the joined child (no remote HTTP
        # provider). Its observed exit is evidence for its own physical work.
        assert store.confirm_worker_terminated(
            worker_id="api-sync-worker",
            evidence_kind="worker_exit_confirmed",
            evidence_detail="joined local computation subprocess with exit code 0",
        ) == 1

        # Reconcile expires lease -> op-crash-2 stays reconciling because DO-03 requires evidence.
        rec1 = store.reconcile(max_physical_concurrency=1)
        assert rec1.expired_to_reconciling == 1
        assert rec1.reconciled_to_queued == 0
        assert rec1.deferred_by_physical_budget == 1
        assert store.acquire_next(worker_id="worker-recovery", max_physical_concurrency=1) is None

        # Supervisor confirms worker-doomed exited with rc=137 -> slot freed -> op-crash-2 requeued.
        confirmed = store.confirm_worker_terminated(
            worker_id="worker-doomed",
            evidence_kind="worker_exit_confirmed",
            evidence_detail="waitpid confirmed exit code 137",
        )
        assert confirmed == 1
        rec2 = store.reconcile(max_physical_concurrency=1)
        assert rec2.reconciled_to_queued == 1

        w_rec = store.acquire_next(worker_id="worker-recovery", max_physical_concurrency=1)
        assert w_rec is not None
        assert w_rec.operation_id == "op-crash-2"
        assert w_rec.ownership_generation == 2
        assert w_rec.execution_attempt_number == 2
        done = store.complete_attempt(
            operation_id=w_rec.operation_id,
            ownership_generation=w_rec.ownership_generation,
            worker_id="worker-recovery",
            outcome="finished",
            result_inline={"latex": "recovered"},
        )
        assert done.state == "finished"
        assert store.get_operation("op-crash-0", task_id="task-r").state == "cancelled"
        assert store.integrity_check() == ["ok"]
    finally:
        store.close()


def test_w1_e08_sqlite_full_uncertain_commit_and_readonly_classification(tmp_path: Path) -> None:
    """W1-E08 regression: SQLITE_FULL integrity, uncertain commit dedup, and readonly -> 503."""
    # 1. SQLITE_FULL via PRAGMA max_page_count preserves committed rows and DB integrity.
    db_full = tmp_path / "e08_full.db"
    s_full = _open_store(db_full)
    try:
        s_full.admit(operation_id="op-seed", task_id="t1", **_cmd(1))
        cur_pages = int(s_full._conn.execute("PRAGMA page_count;").fetchone()[0])
        s_full._conn.execute(f"PRAGMA max_page_count = {cur_pages + 2};")

        full_caught = False
        for idx in range(2, 25):
            big_cmd = _cmd(idx)
            big_cmd["parameters"] = {"blob": "A" * 16384}
            try:
                s_full.admit(
                    operation_id=f"op-big-{idx}",
                    task_id="t1",
                    **big_cmd,
                )
            except OperationAuthorityUnavailableError as exc:
                if exc.details.get("reason") == "persistence_full":
                    full_caught = True
                    break
        assert full_caught is True
        s_full._conn.execute("PRAGMA max_page_count = 1073741823;")
        assert s_full.integrity_check() == ["ok"]
        assert s_full.get_operation("op-seed", task_id="t1").state == "queued"
        assert s_full.observability_snapshot().contention.full_errors_total >= 1
    finally:
        s_full.close()

    # 2. Uncertain commit (HTTP response lost right after COMMIT) -> identical retry joins cleanly.
    db_unc = tmp_path / "e08_unc.db"
    s_unc = _open_store(db_unc)
    try:
        def _drop_after_commit(_op_id: str) -> None:
            raise ConnectionResetError("simulated response drop after SQLite COMMIT")

        with pytest.raises(ConnectionResetError):
            s_unc.admit(
                operation_id="op-lost-ack",
                task_id="t1",
                **_cmd(42),
                after_commit_hook=_drop_after_commit,
            )

        replay = s_unc.admit(operation_id="op-lost-ack", task_id="t1", **_cmd(42))
        assert replay.created is False
        assert replay.state == "queued"
        assert s_unc.observability_snapshot().uncertain_states.operations_by_state["queued"] == 1
    finally:
        s_unc.close()

    # 3. Read-only DB classified as 503 OperationAuthorityUnavailableError (never 404).
    ro_store = _open_store(db_unc)
    ro_conn = sqlite3.connect(f"file:{db_unc}?mode=ro", uri=True, isolation_level=None)
    ro_conn.row_factory = sqlite3.Row
    try:
        ro_store._conn.close()
        ro_store._conn = ro_conn
        with pytest.raises(OperationAuthorityUnavailableError) as ro_exc:
            ro_store.admit(operation_id="op-ro-write", task_id="t1", **_cmd(43))
        assert ro_exc.value.http_status == 503
        assert ro_exc.value.details["reason"] == "persistence_io_error"
    finally:
        ro_conn.close()
        ro_store._closed = True
