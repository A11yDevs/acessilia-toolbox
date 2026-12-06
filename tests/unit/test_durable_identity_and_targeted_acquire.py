"""Operational identity (#255a) and the targeted ``acquire`` claim (#255c wiring).

Covers what ``test_durable_operations_store.py`` does not:
- Fresh, independently initialized stores bind distinct opaque authority ids.
- Restarting (reopening) the same store path without a configured authority_id
  rebinds to the SAME persisted authority (stability across restart/upgrade).
- A byte-level file clone of a populated store inherits the SAME authority_id
  (a documented, inherent limitation of deriving identity purely from file
  content) -- but a client that observed the ORIGINAL authority before the
  swap is protected by the fail-closed ``expected_authority_id`` check, which
  is exactly the REST ``X-Acessilia-Authority-Id-Expected`` mechanism wired in
  ``durable_wiring.py``.
- ``DurableOperationStore.acquire`` claims exactly the named operation and
  never a different queued row, unlike the broker-less ``acquire_next``.
- The non-authoritative diagnostic build/OS fingerprint never varies with, and
  is never used to compare, operational authority.
"""

from __future__ import annotations

import shutil
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from acessilia_toolbox.core import durable_operations, durable_operations_policy
from acessilia_toolbox.core.durable_operations import AuthorityMismatchError, DurableOperationStore
from acessilia_toolbox.core.durable_operations_policy import (
    DurableStoreConfig,
    RetentionPolicy,
    SqliteRuntimeInfo,
    diagnostic_build_fingerprint,
)


@pytest.fixture(autouse=True)
def _qualified_sqlite_if_older_host(monkeypatch: pytest.MonkeyPatch) -> None:
    """Use native SQLite >= 3.51.3 untouched when available; simulate only on older hosts."""
    if sqlite3.sqlite_version_info[:3] >= (3, 51, 3):
        return
    fake = SqliteRuntimeInfo(
        version="3.51.3", version_info=(3, 51, 3), engine_version="3.51.3", meets_minimum=True
    )
    monkeypatch.setattr(durable_operations_policy, "inspect_effective_sqlite_version", lambda: fake)
    monkeypatch.setattr(durable_operations, "inspect_effective_sqlite_version", lambda: fake)


def _cmd(idx: int = 1, **overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "capability_id": "math.recognize",
        "capability_version": 1,
        "contract_binding": {"id": "math.recognize", "version": 1},
        "provider_id": "rapid-latex-ocr",
        "provider_binding": {"id": "rapid-latex-ocr", "version": "1.0.0"},
        "input_artifact_id": f"sha256:{idx:064x}",
        "parameters": {},
        "language": "pt-BR",
        "no_cache": False,
    }
    base.update(overrides)
    return base


def _open(path: Path, *, authority_id: str | None = None) -> DurableOperationStore:
    store = DurableOperationStore(
        DurableStoreConfig(
            db_path=path,
            authority_id=authority_id,
            min_free_disk_bytes=0,
            retention=RetentionPolicy(result_ttl_s=60.0, marker_ttl_s=300.0, artifact_grace_s=15.0),
        )
    )
    store.initialize()
    return store


def test_fresh_independent_stores_bind_distinct_authority_ids(tmp_path: Path) -> None:
    store_a = _open(tmp_path / "a.db")
    store_b = _open(tmp_path / "b.db")
    try:
        assert store_a.authority_id != store_b.authority_id
        assert store_a.authority_id.startswith("tbx-")
        assert store_b.authority_id.startswith("tbx-")
    finally:
        store_a.close()
        store_b.close()


def test_restart_of_the_same_store_preserves_its_authority_id(tmp_path: Path) -> None:
    path = tmp_path / "ops.db"
    store = _open(path)
    try:
        bound = store.authority_id
        store.admit(operation_id="op-1", task_id="task-a", **_cmd(1))
    finally:
        store.close()

    # Simulate a process restart: a brand new store object reopening the same
    # file, with no configured authority_id, must rebind the SAME identity.
    restarted = _open(path)
    try:
        assert restarted.authority_id == bound
        # And the admitted operation is still there (restart recovery).
        record = restarted.get_operation("op-1", task_id="task-a")
        assert record.authority_id == bound
    finally:
        restarted.close()


def test_configured_authority_mismatch_on_restart_fails_closed(tmp_path: Path) -> None:
    path = tmp_path / "ops.db"
    _open(path).close()
    mismatched = DurableOperationStore(
        DurableStoreConfig(
            db_path=path, authority_id="a-different-authority", min_free_disk_bytes=0
        )
    )
    try:
        with pytest.raises(AuthorityMismatchError):
            mismatched.initialize()
    finally:
        mismatched.close()


def test_file_clone_inherits_authority_but_expected_header_detects_the_swap(
    tmp_path: Path,
) -> None:
    """Document the limitation: identity derived purely from file content cannot
    itself distinguish a clone from the original. The fail-closed
    ``expected_authority_id`` check is what actually protects a caller: a
    client that observed the ORIGINAL authority before the file was replaced
    by a clone/restore of a DIFFERENT store refuses to admit against it.
    """
    original_path = tmp_path / "original.db"
    other_path = tmp_path / "other.db"
    original = _open(original_path)
    other = _open(other_path)
    try:
        observed_authority = original.authority_id
        assert observed_authority != other.authority_id
    finally:
        original.close()
        other.close()

    # A clone of `other.db` (a genuinely different, independent store) swapped
    # in at the path a client believes is `original.db`.
    cloned_path = tmp_path / "swapped.db"
    shutil.copyfile(other_path, cloned_path)
    for suffix in ("-wal", "-shm"):
        src = Path(str(other_path) + suffix)
        if src.exists():
            shutil.copyfile(src, Path(str(cloned_path) + suffix))

    swapped = _open(cloned_path)
    try:
        # The clone inherited `other`'s authority, NOT a fresh one: distinct
        # databases get distinct identities only when independently
        # initialized (see the fresh-stores test above), not when one is a
        # byte-level copy of another's file.
        assert swapped.authority_id == other.authority_id
        assert swapped.authority_id != observed_authority

        # The client's prior observation of `original`'s authority now fails
        # closed against the swapped-in store instead of silently admitting.
        with pytest.raises(AuthorityMismatchError) as exc:
            swapped.admit(
                operation_id="op-after-swap",
                task_id="task-a",
                expected_authority_id=observed_authority,
                **_cmd(1),
            )
        assert exc.value.http_status == 409
        assert exc.value.code == "authority_mismatch"
    finally:
        swapped.close()


def test_acquire_claims_only_the_named_operation_never_a_different_queued_row(
    tmp_path: Path,
) -> None:
    store = _open(tmp_path / "ops.db")
    try:
        store.admit(operation_id="op-older", task_id="task-a", **_cmd(1))
        store.admit(operation_id="op-newer", task_id="task-a", **_cmd(2))

        # acquire_next would pick the OLDEST queued row (op-older); acquire()
        # targeted at op-newer must claim exactly that one regardless.
        acquired = store.acquire(operation_id="op-newer", task_id="task-a", worker_id="w1")
        assert acquired is not None
        assert acquired.operation_id == "op-newer"

        record = store.get_operation("op-newer", task_id="task-a")
        assert record.state == "running"
        still_queued = store.get_operation("op-older", task_id="task-a")
        assert still_queued.state == "queued"

        # A second targeted claim of the same (now running) operation fails
        # rather than re-claiming or claiming a different row.
        assert store.acquire(operation_id="op-newer", task_id="task-a", worker_id="w2") is None
        assert store.acquire(operation_id="op-older", task_id="task-a", worker_id="w2") is not None
    finally:
        store.close()


def test_acquire_respects_cancellation_and_physical_capacity(tmp_path: Path) -> None:
    store = _open(tmp_path / "ops.db")
    try:
        store.admit(operation_id="op-1", task_id="task-a", **_cmd(1))
        store.request_cancel("op-1", task_id="task-a")
        assert store.acquire(operation_id="op-1", task_id="task-a", worker_id="w1") is None

        store.admit(operation_id="op-2", task_id="task-a", **_cmd(2))
        store.admit(operation_id="op-3", task_id="task-a", **_cmd(3))
        occupied = store.acquire(
            operation_id="op-2", task_id="task-a", worker_id="w1", max_physical_concurrency=1
        )
        assert occupied is not None
        # Capacity 1 is already occupied by op-2's ACTIVE attempt; a second
        # targeted claim must not exceed it even for an unrelated operation.
        assert (
            store.acquire(
                operation_id="op-3", task_id="task-a", worker_id="w1", max_physical_concurrency=1
            )
            is None
        )
    finally:
        store.close()


def test_diagnostic_build_fingerprint_is_independent_of_operational_authority(
    tmp_path: Path,
) -> None:
    store_a = _open(tmp_path / "a.db")
    store_b = _open(tmp_path / "b.db")
    try:
        assert store_a.authority_id != store_b.authority_id
        fp_a = diagnostic_build_fingerprint()
        fp_b = diagnostic_build_fingerprint()
        # Same process: the diagnostic signature is identical for both stores,
        # precisely because it is NOT part of (and never gates) their distinct
        # operational authorities.
        assert fp_a.as_dict() == fp_b.as_dict()
        assert "git_commit" in fp_a.as_dict()
        assert "effective_sqlite_version" in fp_a.as_dict()
    finally:
        store_a.close()
        store_b.close()
