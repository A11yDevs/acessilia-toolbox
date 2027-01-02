"""Automated unit regression tests for the SQLite WAL durable operation store (#255).

Covers ratified single-host pilot decisions pinned to
``A11yDevs/acessilia@c5f75142383c1b9c0ce7a62aa76cb4a7fa34d298``:
- Transactional admission, canonical command fingerprint, idempotent replay, conflict (409),
  cross-task non-disclosing 404, authority binding and mismatch (409), queue/disk refusals.
- Direct worker acquisition without broker (DO-01), generation fencing, clock boundary.
- Conservative DO-03 physical capacity accounting: lease and upstream deadline expiration
  NEVER confirm physical termination without explicit evidence.
- Explicit retention policy separating result payloads, deduplication markers (window-bounded,
  no UUIDv7/watermark), live input/output artifacts, and operational states.
- Minimum observability across all 7 mandated dimensions.

Note on evidence classification: these are deterministic automated tests verifying
implementation invariants in isolation. They are distinct from W1 experimental measurements
and do not constitute host-reboot/power-loss or container deployment qualification.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

import pytest

from acessilia_toolbox.core import durable_operations, durable_operations_policy
from acessilia_toolbox.core.durable_operations import (
    AuthorityMismatchError,
    DurableOperationStore,
    DurableStoreConfig,
    OperationAuthorityUnavailableError,
    OperationConflictError,
    OperationNotReadyError,
    OperationOutcomeUncertainError,
    OperationResultExpiredError,
    RetentionPolicy,
    SqliteRuntimeInfo,
    StaleOwnershipError,
    durable_command_fingerprint,
)
from acessilia_toolbox.core.durable_operations_observability import CheckpointRecord
from acessilia_toolbox.core.errors import (
    ConfigurationError,
    InvalidInputError,
    OperationCancelledError,
    OperationNotFoundError,
)
from acessilia_toolbox.core.fingerprint import canonical_json


@pytest.fixture(autouse=True)
def _qualified_sqlite_if_older_host(monkeypatch: pytest.MonkeyPatch) -> None:
    """Use native SQLite >= 3.51.3 untouched when available; simulate only on older hosts."""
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


def _cmd(idx: int = 1, **overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "capability_id": "math.recognize",
        "capability_version": 1,
        "contract_binding": {
            "id": "math.recognize",
            "version": 1,
            "output": {"schema": "artifact/latex@1"},
        },
        "provider_id": "rapid-latex-ocr",
        "provider_binding": {"id": "rapid-latex-ocr", "version": "1.0.0", "config_digest": "cfg1"},
        "input_artifact_id": f"sha256:{idx:064x}",
        "parameters": {"dpi": 300, "mode": "formula"},
        "language": "pt-BR",
        "no_cache": False,
    }
    base.update(overrides)
    return base


def _make_store(
    tmp_path: Path,
    name: str = "ops.db",
    *,
    authority_id: str | None = None,
    max_pending_operations: int = 100,
    result_ttl_s: float = 60.0,
    marker_ttl_s: float = 300.0,
    artifact_grace_s: float = 15.0,
    min_free_disk_bytes: int = 0,
    max_inline_result_bytes: int = 64 * 1024,
) -> DurableOperationStore:
    store = DurableOperationStore(
        DurableStoreConfig(
            db_path=tmp_path / name,
            authority_id=authority_id,
            max_pending_operations=max_pending_operations,
            max_inline_result_bytes=max_inline_result_bytes,
            min_free_disk_bytes=min_free_disk_bytes,
            retention=RetentionPolicy(
                result_ttl_s=result_ttl_s,
                marker_ttl_s=marker_ttl_s,
                artifact_grace_s=artifact_grace_s,
            ),
        )
    )
    store.initialize()
    return store


def test_canonical_fingerprint_normalizes_artifact_and_parameter_order() -> None:
    bare_hex = "a" * 64
    fp1 = durable_command_fingerprint(
        capability_id="math.recognize",
        capability_version=1,
        contract_binding={"version": 1, "id": "math.recognize"},
        provider_binding={"version": "1.0.0", "id": "rapid-latex-ocr"},
        input_artifact_id=bare_hex,
        parameters={"b": 2, "a": 1},
    )
    fp2 = durable_command_fingerprint(
        capability_id="math.recognize",
        capability_version=1,
        contract_binding={"id": "math.recognize", "version": 1},
        provider_binding={"id": "rapid-latex-ocr", "version": "1.0.0"},
        input_artifact_id=f"sha256:{bare_hex}",
        parameters={"a": 1, "b": 2},
    )
    assert fp1 == fp2


def test_admission_replay_conflict_cross_task_and_authority_mismatch(tmp_path: Path) -> None:
    store = _make_store(tmp_path, max_pending_operations=2)
    try:
        t0 = 1_700_000_000.0
        ad1 = store.admit(
            operation_id="op-opaque-uuidv4-style", task_id="task-a", now=t0, **_cmd(1)
        )
        assert ad1.created is True
        assert ad1.deduplicated is False
        assert ad1.state == "queued"
        assert ad1.result_availability == "pending"
        assert ad1.physical_execution == "idle"
        assert ad1.ownership_generation == 0
        assert ad1.execution_attempt_number == 0

        # Identical replay with bare hex + reordered parameter keys joins idempotently.
        ad2 = store.admit(
            operation_id="op-opaque-uuidv4-style",
            task_id="task-a",
            now=t0 + 1.0,
            **_cmd(1, input_artifact_id=f"{1:064x}", parameters={"mode": "formula", "dpi": 300}),
        )
        assert ad2.created is False
        assert ad2.deduplicated is True
        assert ad2.command_fingerprint == ad1.command_fingerprint

        # Conflicting command for same task_id raises 409 operation_conflict without mutating.
        with pytest.raises(OperationConflictError) as conflict_exc:
            store.admit(
                operation_id="op-opaque-uuidv4-style",
                task_id="task-a",
                now=t0 + 2.0,
                **_cmd(1, parameters={"dpi": 150, "mode": "formula"}),
            )
        assert conflict_exc.value.http_status == 409
        assert conflict_exc.value.code == "operation_conflict"
        reloaded = store.get_operation("op-opaque-uuidv4-style", task_id="task-a")
        assert reloaded.command_fingerprint == ad1.command_fingerprint

        # Cross-task collision returns non-disclosing 404 on admit, get, result, cancel.
        for action in (
            lambda: store.admit(operation_id="op-opaque-uuidv4-style", task_id="task-b", **_cmd(1)),
            lambda: store.get_operation("op-opaque-uuidv4-style", task_id="task-b"),
            lambda: store.get_result("op-opaque-uuidv4-style", task_id="task-b"),
            lambda: store.request_cancel("op-opaque-uuidv4-style", task_id="task-b"),
        ):
            with pytest.raises(OperationNotFoundError) as not_found:
                action()
            assert not_found.value.http_status == 404
            assert not_found.value.code == "operation_not_found"

        # Expected authority mismatch fails closed with 409 authority_mismatch.
        with pytest.raises(AuthorityMismatchError) as auth_exc:
            store.get_operation(
                "op-opaque-uuidv4-style",
                task_id="task-a",
                expected_authority_id="other-authority",
            )
        assert auth_exc.value.http_status == 409
        assert auth_exc.value.code == "authority_mismatch"

        # Queue bound refusal carries explicit pre-admission semantics.
        store.admit(operation_id="op-2", task_id="task-a", now=t0 + 3.0, **_cmd(2))
        with pytest.raises(OperationAuthorityUnavailableError) as cap_exc:
            store.admit(operation_id="op-3", task_id="task-a", now=t0 + 4.0, **_cmd(3))
        assert cap_exc.value.http_status == 503
        assert cap_exc.value.details["admission_committed"] is False
        assert cap_exc.value.details["refusal_stage"] == "pre_admission"
        assert cap_exc.value.details["reason"] == "queue_capacity_exhausted"
    finally:
        store.close()

    # Re-opening the same DB with a different authority_id fails closed.
    wrong_auth = DurableOperationStore(
        DurableStoreConfig(
            db_path=tmp_path / "ops.db", authority_id="different-authority", min_free_disk_bytes=0
        )
    )
    try:
        with pytest.raises(AuthorityMismatchError):
            wrong_auth.initialize()
    finally:
        wrong_auth.close()


def test_local_physical_confirmation_is_independent_of_logical_failure(tmp_path: Path) -> None:
    store = _make_store(tmp_path)
    try:
        store.admit(operation_id="op-local", task_id="t1", **_cmd(1))
        work = store.acquire_next(worker_id="local-worker")
        assert work is not None
        assert store.confirm_attempt_terminated(
            attempt_id=work.attempt_id,
            evidence_kind="provider_termination_confirmed",
            evidence_detail="local supervisor joined the provider process after terminating it",
        )
        failed = store.complete_attempt(
            operation_id=work.operation_id,
            ownership_generation=work.ownership_generation,
            worker_id=work.worker_id,
            outcome="failed",
            error={"code": "provider_timeout", "http_status": 504, "message": "local deadline"},
        )
        assert failed.state == "failed"
        assert failed.error["code"] == "provider_timeout"
        assert failed.physical_execution == "drained"
        assert store.count_physical_slots_in_use().total_occupied == 0
    finally:
        store.close()


def test_conservative_do03_deadline_never_confirms_physical_stop_without_evidence(
    tmp_path: Path,
) -> None:
    """Ratified Decision 9: neither lease expiry nor upstream deadline frees a physical slot."""
    store = _make_store(tmp_path)
    try:
        t0 = 1_700_100_000.0
        for idx in (1, 2, 3):
            store.admit(operation_id=f"op-{idx}", task_id="t1", now=t0 + idx, **_cmd(idx))

        w1 = store.acquire_next(
            worker_id="w1",
            lease_ttl_s=10.0,
            upstream_deadline_s=30.0,
            max_physical_concurrency=2,
            now=t0 + 5.0,
        )
        w2 = store.acquire_next(
            worker_id="w2",
            lease_ttl_s=10.0,
            upstream_deadline_s=30.0,
            max_physical_concurrency=2,
            now=t0 + 5.0,
        )
        assert w1 is not None and w2 is not None
        assert (
            store.acquire_next(
                worker_id="w3",
                lease_ttl_s=10.0,
                upstream_deadline_s=30.0,
                max_physical_concurrency=2,
                now=t0 + 5.0,
            )
            is None
        )

        # Lease expires at t0 + 16s: ops move running -> reconciling, attempts -> POSSIBLY_ACTIVE.
        r1 = store.reconcile(max_physical_concurrency=2, now=t0 + 16.0)
        assert r1.expired_to_reconciling == 2
        assert r1.overdue_possibly_active == 0
        assert r1.deferred_by_physical_budget == 2
        slots_after_lease = store.count_physical_slots_in_use(now=t0 + 16.0)
        assert slots_after_lease.active == 0
        assert slots_after_lease.possibly_active == 2
        assert slots_after_lease.total_occupied == 2

        # Far past upstream_deadline_at (t0 + 500s >> t0 + 35s): MUST STILL STAY POSSIBLY_ACTIVE!
        r2 = store.reconcile(max_physical_concurrency=2, now=t0 + 500.0)
        assert r2.overdue_possibly_active == 2
        assert r2.reconciled_to_queued == 0
        assert r2.deferred_by_physical_budget == 2
        slots_overdue = store.count_physical_slots_in_use(now=t0 + 500.0)
        assert slots_overdue.possibly_active == 2
        assert slots_overdue.overdue_possibly_active == 2
        assert (
            store.acquire_next(worker_id="w3", max_physical_concurrency=2, now=t0 + 500.0) is None
        )

        # Cancelling op-1 marks it terminal cancelled while physical slot stays POSSIBLY_ACTIVE!
        store.request_cancel("op-1", task_id="t1", now=t0 + 501.0)
        r3 = store.reconcile(max_physical_concurrency=2, now=t0 + 501.0)
        assert r3.reconciled_to_cancelled == 1
        op1 = store.get_operation("op-1", task_id="t1")
        assert op1.state == "cancelled"
        assert op1.physical_execution == "possibly_active"
        assert store.count_physical_slots_in_use(now=t0 + 501.0).total_occupied == 2
        assert (
            store.acquire_next(worker_id="w3", max_physical_concurrency=2, now=t0 + 501.0) is None
        )

        # Non-evidence (lease_expired / deadline_expired / blank detail) is explicitly rejected.
        for bad_kind in ("lease_expired", "deadline_expired", "timeout"):
            with pytest.raises(InvalidInputError):
                store.confirm_attempt_terminated(
                    attempt_id=w1.attempt_id,
                    evidence_kind=bad_kind,
                    evidence_detail="timer elapsed",
                    now=t0 + 502.0,
                )
        with pytest.raises(InvalidInputError):
            store.confirm_attempt_terminated(
                attempt_id=w1.attempt_id,
                evidence_kind="worker_exit_confirmed",
                evidence_detail="   ",
                now=t0 + 502.0,
            )

        # Explicit verifiable termination evidence frees w1's physical slot -> op-3 can start!
        assert (
            store.confirm_attempt_terminated(
                attempt_id=w1.attempt_id,
                evidence_kind="worker_exit_confirmed",
                evidence_detail="pid=4242 exited with status=137",
                now=t0 + 503.0,
            )
            is True
        )
        assert store.get_operation("op-1", task_id="t1").physical_execution == "drained"
        assert store.count_physical_slots_in_use(now=t0 + 503.0).total_occupied == 1

        w3 = store.acquire_next(worker_id="w3", max_physical_concurrency=2, now=t0 + 503.0)
        assert w3 is not None and w3.operation_id == "op-3"
        assert store.count_physical_slots_in_use(now=t0 + 503.0).total_occupied == 2
    finally:
        store.close()


def test_fencing_clock_boundary_and_reconcile_outcomes(tmp_path: Path) -> None:
    store = _make_store(tmp_path)
    try:
        t0 = 1_700_200_000.0
        store.admit(operation_id="op-fence", task_id="t1", now=t0, max_attempts=2, **_cmd(1))
        w1 = store.acquire_next(worker_id="w-old", lease_ttl_s=10.0, now=t0)
        assert w1 is not None and w1.ownership_generation == 1

        # Exact clock boundary: before expiry succeeds, at/after expiry fails.
        ok = store.renew_lease(
            operation_id="op-fence",
            ownership_generation=1,
            worker_id="w-old",
            lease_ttl_s=10.0,
            now=t0 + 9.999,
        )
        assert ok.renewed is True and ok.lease_expires_at == pytest.approx(t0 + 19.999)
        expired = store.renew_lease(
            operation_id="op-fence",
            ownership_generation=1,
            worker_id="w-old",
            lease_ttl_s=10.0,
            now=t0 + 19.999,
        )
        assert expired.renewed is False

        # Reconcile expires lease -> confirm physical stop -> requeue -> w-new acquires gen=2.
        store.reconcile(now=t0 + 20.0)
        store.confirm_attempt_terminated(
            attempt_id=w1.attempt_id,
            evidence_kind="worker_exit_confirmed",
            evidence_detail="supervisor observed exit",
            now=t0 + 21.0,
        )
        r_requeue = store.reconcile(now=t0 + 21.0)
        assert r_requeue.reconciled_to_queued == 1
        w2 = store.acquire_next(worker_id="w-new", lease_ttl_s=10.0, now=t0 + 22.0)
        assert w2 is not None and w2.ownership_generation == 2 and w2.execution_attempt_number == 2

        # Stale worker gen=1 is rejected on both renew and complete without mutating op-fence.
        stale_renew = store.renew_lease(
            operation_id="op-fence", ownership_generation=1, worker_id="w-old", now=t0 + 23.0
        )
        assert stale_renew.renewed is False
        with pytest.raises(StaleOwnershipError):
            store.complete_attempt(
                operation_id="op-fence",
                ownership_generation=1,
                worker_id="w-old",
                outcome="finished",
                result_inline={"latex": "STALE"},
                now=t0 + 23.0,
            )
        assert store.get_operation("op-fence", task_id="t1").state == "running"

        # Current worker gen=2 commits authoritative result.
        done = store.complete_attempt(
            operation_id="op-fence",
            ownership_generation=2,
            worker_id="w-new",
            outcome="finished",
            result_inline={"latex": "x^2 + y^2 = z^2"},
            now=t0 + 24.0,
        )
        assert done.state == "finished"
        assert done.result_inline == {"latex": "x^2 + y^2 = z^2"}
        assert done.physical_execution == "possibly_active"
        assert store.confirm_attempt_terminated(
            attempt_id=w2.attempt_id,
            evidence_kind="provider_termination_confirmed",
            evidence_detail="local fixture computation returned its result",
            now=t0 + 24.0,
        )
        assert store.get_operation("op-fence", task_id="t1").physical_execution == "drained"

        # Non-repeatable operation losing lease transitions to terminal failed (outcome uncertain).
        store.admit(
            operation_id="op-nonrep", task_id="t1", repeatable=False, now=t0 + 30.0, **_cmd(2)
        )
        wnr = store.acquire_next(worker_id="w-nr", lease_ttl_s=5.0, now=t0 + 30.0)
        assert wnr is not None
        r_nr = store.reconcile(now=t0 + 36.0)
        assert r_nr.reconciled_to_failed == 1
        with pytest.raises(OperationOutcomeUncertainError):
            store.get_result("op-nonrep", task_id="t1")

        # Max attempts exhausted transitions to terminal failed (outcome uncertain).
        store.admit(
            operation_id="op-max", task_id="t1", max_attempts=1, now=t0 + 40.0, **_cmd(3)
        )
        wmax = store.acquire_next(worker_id="w-max", lease_ttl_s=5.0, now=t0 + 40.0)
        assert wmax is not None
        r_max = store.reconcile(now=t0 + 46.0)
        assert r_max.reconciled_to_failed == 1
        with pytest.raises(OperationOutcomeUncertainError):
            store.get_result("op-max", task_id="t1")
    finally:
        store.close()


def test_explicit_retention_windows_window_bounded_dedup_and_artifact_protection(
    tmp_path: Path,
) -> None:
    """Decisions 4 & 10: distinguish result, marker, live artifact, and operational state.

    Also verifies no UUIDv7 or retention watermark is implemented in this release.
    """
    with pytest.raises(ConfigurationError):
        RetentionPolicy(result_ttl_s=100.0, marker_ttl_s=50.0)  # T_marker < T_result forbidden

    store = _make_store(tmp_path, result_ttl_s=60.0, marker_ttl_s=300.0, artifact_grace_s=20.0)
    try:
        t0 = 1_700_300_000.0
        in_art = f"sha256:{11:064x}"
        out_art = f"sha256:{22:064x}"

        # Op 1: finishes with inline + output artifact.
        store.admit(
            operation_id="550e8400-e29b-41d4-a716-446655440000",  # opaque UUIDv4
            task_id="t1",
            now=t0,
            **_cmd(11, input_artifact_id=in_art),
        )
        assert store.is_artifact_protected(in_art, now=t0 + 1.0) is True
        with pytest.raises(OperationNotReadyError):
            store.get_result("550e8400-e29b-41d4-a716-446655440000", task_id="t1")

        w1 = store.acquire_next(worker_id="w1", now=t0 + 1.0)
        assert w1 is not None
        store.complete_attempt(
            operation_id=w1.operation_id,
            ownership_generation=w1.ownership_generation,
            worker_id="w1",
            outcome="finished",
            result_inline={"latex": "\\int_0^1 x dx"},
            result_artifact_id=out_art,
            now=t0 + 2.0,
        )
        store.confirm_attempt_terminated(
            attempt_id=w1.attempt_id,
            evidence_kind="provider_termination_confirmed",
            evidence_detail="local fixture completed publication",
            now=t0 + 2.0,
        )

        # Op 3 is admitted strictly before op 2 so that direct acquisition's
        # ``admitted_at ASC, operation_id ASC`` ordering (DO-01) deterministically
        # selects op 3 next, regardless of the two operation ids' lexical order.
        # Op 3: cancelled while running with POSSIBLY_ACTIVE attempt -> Phase 2 MUST NOT delete
        # while physical attempt is still unconfirmed (DO-03 safety).
        store.admit(operation_id="op-cancel-unconfirmed", task_id="t1", now=t0, **_cmd(44))

        # Op 2: stays non-terminal (queued) -> must NEVER be purged by retention.
        store.admit(operation_id="op-active-queued", task_id="t1", now=t0 + 0.5, **_cmd(33))
        w3 = store.acquire_next(worker_id="w-lost", lease_ttl_s=5.0, now=t0 + 1.0)
        assert w3 is not None
        store.request_cancel("op-cancel-unconfirmed", task_id="t1", now=t0 + 2.0)
        store.reconcile(now=t0 + 10.0)
        assert store.get_operation("op-cancel-unconfirmed", task_id="t1").state == "cancelled"
        with pytest.raises(OperationCancelledError):
            store.get_result("op-cancel-unconfirmed", task_id="t1")

        # Within T_result (t0 + 50s): result available and both input/output artifacts protected.
        res_ok = store.get_result("550e8400-e29b-41d4-a716-446655440000", task_id="t1")
        assert res_ok.result_inline == {"latex": "\\int_0^1 x dx"}
        assert res_ok.result_artifact_id == out_art
        assert store.is_artifact_protected(in_art, now=t0 + 50.0) is True
        assert store.is_artifact_protected(out_art, now=t0 + 50.0) is True

        # Phase 1 (T_result < now < T_marker, t0 + 70s): payload purged, state STAYS 'finished',
        # result_availability='expired', get_result -> 410, replay -> deduplicated expired marker!
        # Artifacts still protected during grace window (result_exp=t0+62, grace=20 -> t0+82).
        p1 = store.prune_retention(now=t0 + 70.0)
        assert p1.purged_results == 1
        assert p1.deleted_markers == 0
        obs_exp = store.get_operation("550e8400-e29b-41d4-a716-446655440000", task_id="t1")
        assert obs_exp.state == "finished"
        assert obs_exp.result_availability == "expired"
        assert obs_exp.result_inline is None
        assert store.is_artifact_protected(out_art, now=t0 + 70.0) is True

        with pytest.raises(OperationResultExpiredError) as exp_err:
            store.get_result("550e8400-e29b-41d4-a716-446655440000", task_id="t1")
        assert exp_err.value.http_status == 410
        assert exp_err.value.code == "operation_result_expired"

        # Identical replay during T_result < now < T_marker does NOT re-execute or resurrect!
        replay = store.admit(
            operation_id="550e8400-e29b-41d4-a716-446655440000",
            task_id="t1",
            now=t0 + 75.0,
            **_cmd(11, input_artifact_id=in_art),
        )
        assert replay.created is False
        assert replay.state == "finished"
        assert replay.result_availability == "expired"
        assert replay.result_inline is None

        # Conflicting replay during T_result < now < T_marker still raises 409 conflict!
        with pytest.raises(OperationConflictError):
            store.admit(
                operation_id="550e8400-e29b-41d4-a716-446655440000",
                task_id="t1",
                now=t0 + 76.0,
                **_cmd(11, input_artifact_id=in_art, parameters={"dpi": 999}),
            )

        # After result_exp + grace (t0 + 90s): input/output of finished op are released for GC,
        # while queued op's input artifact remains protected!
        assert store.is_artifact_protected(in_art, now=t0 + 90.0) is False
        assert store.is_artifact_protected(out_art, now=t0 + 90.0) is False
        assert f"sha256:{33:064x}" in store.protected_artifact_ids(now=t0 + 90.0)

        # Phase 2 (now >= T_marker, t0 + 400s): op1 marker deleted, op2 (queued) preserved,
        # op3 (cancelled with POSSIBLY_ACTIVE attempt) SKIPPED to preserve DO-03 slot!
        p2 = store.prune_retention(now=t0 + 400.0)
        assert p2.deleted_markers == 1
        assert p2.skipped_markers_with_active_attempts == 1
        assert store.get_operation("op-active-queued", task_id="t1").state == "queued"
        assert store.get_operation("op-cancel-unconfirmed", task_id="t1").state == "cancelled"
        assert store.count_physical_slots_in_use(now=t0 + 400.0).possibly_active == 1

        # Once op3 physical attempt is confirmed stopped, Phase 2 can cleanly purge its marker.
        store.confirm_attempt_terminated(
            attempt_id=w3.attempt_id,
            evidence_kind="worker_exit_confirmed",
            evidence_detail="worker container removed",
            now=t0 + 401.0,
        )
        p3 = store.prune_retention(now=t0 + 402.0)
        assert p3.deleted_markers == 1
        assert p3.skipped_markers_with_active_attempts == 0
    finally:
        store.close()


def test_legacy_cancel_projection_hides_new_durable_states(tmp_path: Path) -> None:
    store = _make_store(tmp_path)
    try:
        t0 = 1_700_400_000.0
        store.admit(operation_id="op-rec", task_id="t1", now=t0, **_cmd(1))
        w = store.acquire_next(worker_id="w1", lease_ttl_s=5.0, now=t0)
        assert w is not None
        store.reconcile(now=t0 + 6.0)
        rec = store.request_cancel("op-rec", task_id="t1", now=t0 + 7.0)
        assert rec.state == "reconciling"
        assert rec.cancel_requested is True
        legacy = rec.legacy_cancel_projection()
        assert legacy == {
            "operation_id": "op-rec",
            "state": "cancel_requested",
            "cancel_requested": True,
        }
    finally:
        store.close()


def test_minimum_observability_covers_all_seven_dimensions(tmp_path: Path) -> None:
    store = _make_store(tmp_path, result_ttl_s=10.0, marker_ttl_s=100.0)
    try:
        t0 = 1_700_500_000.0
        store.admit(operation_id="op-obs-1", task_id="t1", now=t0, **_cmd(1))
        w = store.acquire_next(worker_id="w1", lease_ttl_s=5.0, upstream_deadline_s=10.0, now=t0)
        assert w is not None

        # Open a second reader connection to force a WAL checkpoint stall (busy != 0).
        reader = sqlite3.connect(str(tmp_path / "ops.db"), isolation_level=None)
        try:
            reader.execute("BEGIN DEFERRED;")
            reader.execute("SELECT COUNT(*) FROM operations;").fetchone()
            for idx in range(2, 12):
                store.admit(operation_id=f"op-obs-{idx}", task_id="t1", now=t0 + idx, **_cmd(idx))
            stalled_ckpt = store.run_checkpoint(mode="TRUNCATE", now=t0 + 15.0)
            assert stalled_ckpt.stalled is True
        finally:
            reader.execute("COMMIT;")
            reader.close()

        # After closing reader, TRUNCATE checkpoint succeeds and resets WAL.
        clear_ckpt = store.run_checkpoint(mode="TRUNCATE", now=t0 + 16.0)
        assert clear_ckpt.stalled is False

        # Trigger an overdue POSSIBLY_ACTIVE attempt and check snapshot.
        store.reconcile(now=t0 + 20.0)
        snap = store.observability_snapshot(now=t0 + 20.0)
        payload = snap.to_dict()

        for section in (
            "contention",
            "latency_ms",
            "wal",
            "checkpoints",
            "disk",
            "leases",
            "uncertain_states",
        ):
            assert section in payload
        assert snap.checkpoints.checkpoints_total == 2
        assert snap.checkpoints.checkpoint_stalls_total == 1
        assert snap.latency_ms["admit"].count == 11
        assert snap.wal.wal_peak_bytes > 0
        assert snap.disk.disk_total_bytes > 0
        assert snap.disk.headroom_ok is True
        assert snap.uncertain_states.reconciling_operations == 1
        assert snap.uncertain_states.physical_attempts_possibly_active == 1
        assert snap.uncertain_states.physical_attempts_overdue_possibly_active == 1
        # Verify payload-free, low-cardinality snapshot (no operation_id / worker_id leak).
        assert "op-obs-1" not in str(payload)
        assert "w1" not in str(payload)
    finally:
        store.close()


def test_ar01_finished_without_result_refused_but_cancellation_still_wins(
    tmp_path: Path,
) -> None:
    """AR-01: refuse effective success with no recoverable result; cancellation precedence holds."""
    store = _make_store(tmp_path)
    try:
        t0 = 1_700_700_000.0

        # Op 1: worker reports 'finished' with neither result_inline nor result_artifact_id.
        store.admit(operation_id="op-no-result", task_id="t1", now=t0, **_cmd(1))
        w1 = store.acquire_next(worker_id="w1", now=t0)
        assert w1 is not None
        with pytest.raises(InvalidInputError) as exc_info:
            store.complete_attempt(
                operation_id=w1.operation_id,
                ownership_generation=w1.ownership_generation,
                worker_id="w1",
                outcome="finished",
                now=t0 + 1.0,
            )
        assert exc_info.value.details["field"] == "result_inline"

        # The operation is untouched: still 'running', same fenced generation, worker can retry.
        still_running = store.get_operation("op-no-result", task_id="t1")
        assert still_running.state == "running"
        assert still_running.ownership_generation == w1.ownership_generation

        # Retrying with a real inline result succeeds normally.
        done = store.complete_attempt(
            operation_id=w1.operation_id,
            ownership_generation=w1.ownership_generation,
            worker_id="w1",
            outcome="finished",
            result_inline={"latex": "ok"},
            now=t0 + 2.0,
        )
        assert done.state == "finished"
        assert done.result_availability == "available"

        # Op 2: cancellation persisted before the worker's late 'finished' call with no result
        # either -> cancellation still wins; this is NOT the AR-01 refusal case.
        store.admit(operation_id="op-cancel-no-result", task_id="t1", now=t0, **_cmd(2))
        w2 = store.acquire_next(worker_id="w2", now=t0)
        assert w2 is not None
        store.request_cancel("op-cancel-no-result", task_id="t1", now=t0 + 1.0)
        cancelled = store.complete_attempt(
            operation_id=w2.operation_id,
            ownership_generation=w2.ownership_generation,
            worker_id="w2",
            outcome="finished",
            now=t0 + 2.0,
        )
        assert cancelled.state == "cancelled"
        assert cancelled.result_availability == "withheld_cancelled"

        # Op 3: a by-reference result (artifact id only, no inline) is accepted.
        store.admit(operation_id="op-by-reference", task_id="t1", now=t0, **_cmd(3))
        w3 = store.acquire_next(worker_id="w3", now=t0)
        assert w3 is not None
        by_ref = store.complete_attempt(
            operation_id=w3.operation_id,
            ownership_generation=w3.ownership_generation,
            worker_id="w3",
            outcome="finished",
            result_artifact_id=f"sha256:{99:064x}",
            now=t0 + 1.0,
        )
        assert by_ref.state == "finished"
        assert by_ref.result_artifact_id == f"sha256:{99:064x}"
    finally:
        store.close()


def test_ar02_checkpoint_record_stalled_considers_incomplete_progress_and_wal_absence() -> None:
    """AR-02: ``stalled`` flags PASSIVE's silent incomplete progress, not just ``busy != 0``."""
    complete = CheckpointRecord(
        mode="PASSIVE", busy=0, log_frames=10, checkpointed_frames=10,
        duration_ms=0.1, recorded_at=0.0,
    )
    assert complete.stalled is False
    assert complete.wal_absent is False

    # PASSIVE mode stops early to avoid blocking: busy stays 0 even though it left frames
    # unchecked. Pre-AR-02, `.stalled` (busy != 0 only) silently missed this case.
    passive_incomplete = CheckpointRecord(
        mode="PASSIVE", busy=0, log_frames=10, checkpointed_frames=4,
        duration_ms=0.1, recorded_at=0.0,
    )
    assert passive_incomplete.stalled is True
    assert passive_incomplete.wal_absent is False

    busy_blocked = CheckpointRecord(
        mode="TRUNCATE", busy=1, log_frames=10, checkpointed_frames=10,
        duration_ms=0.1, recorded_at=0.0,
    )
    assert busy_blocked.stalled is True

    # No WAL to checkpoint (not in WAL mode, or the attempt itself errored) uses SQLite's `-1`
    # sentinel for both frame counts; this must never be misreported as a stall.
    wal_absent = CheckpointRecord(
        mode="PASSIVE", busy=0, log_frames=-1, checkpointed_frames=-1,
        duration_ms=0.1, recorded_at=0.0,
    )
    assert wal_absent.wal_absent is True
    assert wal_absent.stalled is False

    nothing_to_do = CheckpointRecord(
        mode="PASSIVE", busy=0, log_frames=0, checkpointed_frames=0,
        duration_ms=0.1, recorded_at=0.0,
    )
    assert nothing_to_do.wal_absent is False
    assert nothing_to_do.stalled is False


def test_ar02_passive_checkpoint_under_reader_snapshot_reports_incomplete_progress(
    tmp_path: Path,
) -> None:
    """AR-02 integration: a real PASSIVE checkpoint lagging a reader's snapshot is a stall."""
    store = _make_store(tmp_path)
    try:
        t0 = 1_700_800_000.0
        store.admit(operation_id="op-passive-1", task_id="t1", now=t0, **_cmd(1))

        reader = sqlite3.connect(str(tmp_path / "ops.db"), isolation_level=None)
        try:
            reader.execute("BEGIN DEFERRED;")
            reader.execute("SELECT COUNT(*) FROM operations;").fetchone()
            for idx in range(2, 12):
                store.admit(
                    operation_id=f"op-passive-{idx}", task_id="t1", now=t0 + idx, **_cmd(idx)
                )
            lagging = store.run_checkpoint(mode="PASSIVE", now=t0 + 15.0)
            assert lagging.busy == 0
            assert lagging.checkpointed_frames < lagging.log_frames
            assert lagging.stalled is True
        finally:
            reader.execute("COMMIT;")
            reader.close()

        caught_up = store.run_checkpoint(mode="PASSIVE", now=t0 + 16.0)
        assert caught_up.stalled is False
    finally:
        store.close()


def test_disk_headroom_guard_refuses_new_admission_but_allows_replay(
    tmp_path: Path,
) -> None:
    store = _make_store(tmp_path, min_free_disk_bytes=0)
    try:
        t0 = 1_700_600_000.0
        store.admit(operation_id="op-existing", task_id="t1", now=t0, **_cmd(1))
    finally:
        store.close()

    # Reopen with an unreachable free-disk floor (1 EiB) to exercise pre-admission pressure.
    tight = _make_store(tmp_path, min_free_disk_bytes=1 << 60)
    try:
        assert tight.readiness().ready is False
        assert tight.readiness().reason == "disk_headroom_exhausted"

        # Replay of an already-admitted operation still succeeds idempotently.
        replay = tight.admit(operation_id="op-existing", task_id="t1", now=t0 + 1.0, **_cmd(1))
        assert replay.created is False

        # New admission is refused pre-admission with structured 503 details.
        with pytest.raises(OperationAuthorityUnavailableError) as exc_info:
            tight.admit(operation_id="op-new-refused", task_id="t1", now=t0 + 2.0, **_cmd(2))
        assert exc_info.value.details["admission_committed"] is False
        assert exc_info.value.details["refusal_stage"] == "pre_admission"
        assert exc_info.value.details["reason"] == "disk_headroom_exhausted"
    finally:
        tight.close()


def test_retention_defaults_cover_core_resume_retention_and_env_overrides(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Retention stays deployment-configurable with defaults tied to Core's 7 days."""
    core_resume = durable_operations_policy.CORE_JOURNAL_RESUME_RETENTION_S
    assert core_resume == 604_800.0
    defaults = RetentionPolicy()
    assert defaults.result_ttl_s == core_resume
    assert defaults.marker_ttl_s >= defaults.result_ttl_s
    assert defaults.artifact_grace_s == 300.0
    assert (
        float(
            durable_operations_policy.DURABLE_STORE_ENV_DEFAULTS[
                "TOOLBOX_DURABLE_RESULT_TTL_SECONDS"
            ]
        )
        == core_resume
    )

    monkeypatch.setenv("TOOLBOX_DURABLE_OPERATIONS_DB", str(tmp_path / "env.db"))
    monkeypatch.setenv("TOOLBOX_DURABLE_RESULT_TTL_SECONDS", "1209600")
    monkeypatch.setenv("TOOLBOX_DURABLE_MARKER_TTL_SECONDS", "1209600")
    monkeypatch.setenv("TOOLBOX_DURABLE_ARTIFACT_GRACE_SECONDS", "600")
    cfg = DurableStoreConfig.from_env()
    assert cfg is not None
    assert cfg.retention.result_ttl_s == 1_209_600.0
    assert cfg.retention.marker_ttl_s == 1_209_600.0
    assert cfg.retention.artifact_grace_s == 600.0

    # A deployment may never retain results for less than the marker window.
    monkeypatch.setenv("TOOLBOX_DURABLE_RESULT_TTL_SECONDS", "1209600")
    monkeypatch.setenv("TOOLBOX_DURABLE_MARKER_TTL_SECONDS", "60")
    with pytest.raises(ConfigurationError):
        DurableStoreConfig.from_env()


def test_dedup_key_is_authority_and_operation_id(tmp_path: Path) -> None:
    """ADR-0044 / #639-#640: the same opaque operation_id is independent per authority."""
    store_a = _make_store(tmp_path, name="authority-a.db")
    store_b = _make_store(tmp_path, name="authority-b.db")
    try:
        assert store_a.authority_id != store_b.authority_id
        t0 = 1_700_700_000.0
        op_id = "550e8400-e29b-41d4-a716-446655440000"  # opaque UUIDv4

        adm_a = store_a.admit(operation_id=op_id, task_id="task-a", now=t0, **_cmd(1))
        adm_b = store_b.admit(operation_id=op_id, task_id="task-a", now=t0, **_cmd(1))
        assert adm_a.created is True and adm_b.created is True
        assert adm_a.authority_id == store_a.authority_id
        assert adm_b.authority_id == store_b.authority_id

        replay_a = store_a.admit(operation_id=op_id, task_id="task-a", now=t0 + 1.0, **_cmd(1))
        assert replay_a.created is False and replay_a.deduplicated is True
        assert store_b.get_operation(op_id, task_id="task-a").state == "queued"

        with pytest.raises(OperationConflictError):
            store_a.admit(
                operation_id=op_id,
                task_id="task-a",
                now=t0 + 2.0,
                **_cmd(1, parameters={"dpi": 150, "mode": "formula"}),
            )

        # The schema primary key is exactly (authority_id, operation_id).
        conn = sqlite3.connect(str(tmp_path / "authority-a.db"))
        try:
            pk_columns = [
                row[1]
                for row in sorted(
                    (row for row in conn.execute("PRAGMA table_info(operations);") if row[5]),
                    key=lambda row: row[5],
                )
            ]
        finally:
            conn.close()
        assert pk_columns == ["authority_id", "operation_id"]
    finally:
        store_a.close()
        store_b.close()


def test_retention_storage_metrics_for_g07(tmp_path: Path) -> None:
    """G07: storage counters follow result expiry (410) and marker pruning."""
    store = _make_store(tmp_path, result_ttl_s=60.0, marker_ttl_s=300.0, artifact_grace_s=20.0)
    try:
        t0 = 1_700_800_000.0
        out_art = f"sha256:{77:064x}"
        store.admit(operation_id="op-g07", task_id="t1", now=t0, **_cmd(7))
        work = store.acquire_next(worker_id="w1", now=t0 + 1.0)
        assert work is not None
        store.complete_attempt(
            operation_id=work.operation_id,
            ownership_generation=work.ownership_generation,
            worker_id="w1",
            outcome="finished",
            result_inline={"latex": "x^2"},
            result_artifact_id=out_art,
            now=t0 + 2.0,
        )
        store.confirm_attempt_terminated(
            attempt_id=work.attempt_id,
            evidence_kind="provider_termination_confirmed",
            evidence_detail="fixture publication complete",
            now=t0 + 2.0,
        )

        live = store.retention_storage_snapshot(now=t0 + 3.0)
        assert live.result_ttl_s == 60.0
        assert live.marker_ttl_s == 300.0
        assert live.artifact_grace_s == 20.0
        assert live.retained_results == 1
        assert live.retained_result_bytes > 0
        assert live.expired_result_markers == 0
        assert live.retained_markers == 1
        assert live.protected_artifacts >= 1

        # Phase 1: result payload purged, marker retained, HTTP 410 remains reachable.
        store.prune_retention(now=t0 + 70.0)
        expired = store.retention_storage_snapshot(now=t0 + 70.0)
        assert expired.retained_results == 0
        assert expired.retained_result_bytes == 0
        assert expired.expired_result_markers == 1
        assert expired.retained_markers == 1
        with pytest.raises(OperationResultExpiredError) as exc_info:
            store.get_result("op-g07", task_id="t1")
        assert exc_info.value.http_status == 410

        # Phase 2: marker removed once its window elapses.
        store.prune_retention(now=t0 + 400.0)
        pruned = store.retention_storage_snapshot(now=t0 + 400.0)
        assert pruned.retained_markers == 0
        assert pruned.expired_result_markers == 0
    finally:
        store.close()


def test_marker_equal_result_never_truncates_artifact_grace(tmp_path: Path) -> None:
    """RV-01: marker expiry must not cascade away still-protected artifacts."""
    store = _make_store(tmp_path, result_ttl_s=60.0, marker_ttl_s=60.0, artifact_grace_s=20.0)
    try:
        t0 = 1_700_900_000.0
        in_art = f"sha256:{11:064x}"
        out_art = f"sha256:{22:064x}"
        store.admit(
            operation_id="op-equal-windows",
            task_id="t1",
            now=t0,
            **_cmd(11, input_artifact_id=in_art),
        )
        work = store.acquire_next(worker_id="w1", now=t0 + 1.0)
        assert work is not None
        store.complete_attempt(
            operation_id=work.operation_id,
            ownership_generation=work.ownership_generation,
            worker_id="w1",
            outcome="finished",
            result_inline={"latex": "x^2"},
            result_artifact_id=out_art,
            now=t0 + 2.0,
        )
        store.confirm_attempt_terminated(
            attempt_id=work.attempt_id,
            evidence_kind="provider_termination_confirmed",
            evidence_detail="fixture publication complete",
            now=t0 + 2.0,
        )

        result_expires_at = t0 + 2.0 + 60.0
        protected_until = result_expires_at + 20.0
        assert store.is_artifact_protected(in_art, now=result_expires_at) is True
        assert store.is_artifact_protected(out_art, now=result_expires_at) is True

        pruned = store.prune_retention(now=result_expires_at)
        assert pruned.purged_results == 1
        assert pruned.deleted_markers == 0
        assert pruned.skipped_markers_with_active_attempts == 0
        assert pruned.skipped_markers_with_protected_artifacts == 1

        # The operation row (and therefore the 410 marker) survives the cascade while the
        # artifacts are protected, until result_expires_at + artifact_grace_s.
        assert store.is_artifact_protected(in_art, now=result_expires_at) is True
        assert store.is_artifact_protected(out_art, now=result_expires_at) is True
        with pytest.raises(OperationResultExpiredError) as exc_info:
            store.get_result("op-equal-windows", task_id="t1")
        assert exc_info.value.http_status == 410
        assert store.is_artifact_protected(out_art, now=protected_until - 0.1) is True

        after_grace = store.prune_retention(now=protected_until + 1.0)
        assert after_grace.deleted_markers == 1
        assert after_grace.skipped_markers_with_protected_artifacts == 0
        assert store.is_artifact_protected(out_art, now=protected_until + 1.0) is False
    finally:
        store.close()


def test_retained_result_bytes_counts_utf8_bytes(tmp_path: Path) -> None:
    """RV-02: SQLite LENGTH() on TEXT counts characters, so cast the payload to BLOB."""
    store = _make_store(tmp_path, result_ttl_s=60.0, marker_ttl_s=300.0)
    try:
        t0 = 1_700_910_000.0
        inline = {"latex": "\\int_0^1 \u00e9 dx"}
        serialized = canonical_json(inline, allow_nan=False)
        assert len(serialized.encode("utf-8")) > len(serialized)
        store.admit(operation_id="op-utf8", task_id="t1", now=t0, **_cmd(12))
        work = store.acquire_next(worker_id="w1", now=t0 + 1.0)
        assert work is not None
        store.complete_attempt(
            operation_id=work.operation_id,
            ownership_generation=work.ownership_generation,
            worker_id="w1",
            outcome="finished",
            result_inline=inline,
            now=t0 + 2.0,
        )

        snapshot = store.retention_storage_snapshot(now=t0 + 3.0)
        assert snapshot.retained_result_bytes == len(serialized.encode("utf-8"))
    finally:
        store.close()


def test_inline_size_boundary_is_shared_by_fits_inline_and_complete_attempt(
    tmp_path: Path,
) -> None:
    """AR-02: exactly the inline cap stays inline; one more byte is refused inline."""
    limit = 64 * 1024
    store = _make_store(tmp_path, max_inline_result_bytes=limit)
    try:
        overhead = len(canonical_json({"text": ""}, allow_nan=False).encode("utf-8"))
        at_limit = {"text": "x" * (limit - overhead)}
        over_limit = {"text": "x" * (limit + 1 - overhead)}
        assert len(canonical_json(at_limit, allow_nan=False).encode("utf-8")) == limit
        assert len(canonical_json(over_limit, allow_nan=False).encode("utf-8")) == limit + 1
        assert store.fits_inline(at_limit) is True
        assert store.fits_inline(over_limit) is False

        t0 = 1_700_930_000.0
        store.admit(operation_id="op-inline-at", task_id="t1", now=t0, **_cmd(20))
        at = store.acquire_next(worker_id="w-at", now=t0 + 1.0)
        assert at is not None
        inline = store.complete_attempt(
            operation_id=at.operation_id,
            ownership_generation=at.ownership_generation,
            worker_id="w-at",
            outcome="finished",
            result_inline=at_limit,
            now=t0 + 2.0,
        )
        assert inline.result_inline == at_limit

        store.admit(operation_id="op-inline-over", task_id="t1", now=t0, **_cmd(21))
        over = store.acquire_next(worker_id="w-over", now=t0 + 1.0)
        assert over is not None
        with pytest.raises(InvalidInputError) as exc_info:
            store.complete_attempt(
                operation_id=over.operation_id,
                ownership_generation=over.ownership_generation,
                worker_id="w-over",
                outcome="finished",
                result_inline=over_limit,
                now=t0 + 2.0,
            )
        assert exc_info.value.details["field"] == "result_inline"
        assert store.get_operation("op-inline-over", task_id="t1").state == "running"
        by_reference = store.complete_attempt(
            operation_id=over.operation_id,
            ownership_generation=over.ownership_generation,
            worker_id="w-over",
            outcome="finished",
            result_artifact_id=f"sha256:{77:064x}",
            now=t0 + 3.0,
        )
        assert by_reference.result_inline is None
        assert by_reference.result_artifact_id == f"sha256:{77:064x}"
    finally:
        store.close()


def test_retention_storage_counts_distinct_artifacts_and_references(tmp_path: Path) -> None:
    """RV-03: input/output roles of one artifact are one artifact; artifact bytes are not inline."""
    store = _make_store(tmp_path, result_ttl_s=60.0, marker_ttl_s=300.0)
    try:
        t0 = 1_700_920_000.0
        shared = f"sha256:{55:064x}"
        store.admit(
            operation_id="op-shared-artifact",
            task_id="t1",
            now=t0,
            **_cmd(15, input_artifact_id=shared),
        )
        work = store.acquire_next(worker_id="w1", now=t0 + 1.0)
        assert work is not None
        store.complete_attempt(
            operation_id=work.operation_id,
            ownership_generation=work.ownership_generation,
            worker_id="w1",
            outcome="finished",
            result_artifact_id=shared,
            now=t0 + 2.0,
        )

        snapshot = store.retention_storage_snapshot(now=t0 + 3.0)
        # Two protected rows (input and output) reference the same distinct artifact.
        assert snapshot.protected_artifacts == 1
        # The artifact payload is not in SQLite: only the reference is counted.
        assert snapshot.retained_result_bytes == 0
        assert snapshot.retained_result_artifact_references == 1
    finally:
        store.close()
