"""An owner task interrupted while acquiring must not lose the attempt it won.

The acquisition commits in a worker thread. ``run_blocking`` joins that thread
and then raises ``CancelledError`` instead of returning the acquired work, so
nobody would own the attempt or confirm that its provider call never started.
"""

from __future__ import annotations

import asyncio
import contextlib
import sqlite3
import threading
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient
from tests.fixtures.durable_async import (
    HEADERS,
    OPERATION,
    PNG,
    PROVIDER,
    TASK,
    app_for,
    build_slice,
    calls,
    submit,
)
from tests.fixtures.durable_rest import _qualified_sqlite_if_older_host  # noqa: F401

from acessilia_toolbox.core.durable_operations_policy import OperationAuthorityUnavailableError


@pytest.fixture(params=["async", "sync"])
def owner(request, tmp_path, monkeypatch):
    """One physical slot; ``start`` is the coroutine that owns the attempt."""
    monkeypatch.setattr("acessilia_toolbox.api.auth.TOOLBOX_API_KEY", "durable-test")
    parts = build_slice(tmp_path)
    dispatcher, _, _, artifacts = parts
    app = app_for(*parts)
    app.state.max_concurrent_executions = 1
    input_id = artifacts.put(PNG, media_type="image/png", filename="crop.png").artifact_id

    async def start(operation_id=OPERATION):
        if request.param == "async":
            # Idempotent: a retained submission is observed, not admitted again.
            await submit(dispatcher, artifacts, operation_id=operation_id)
            return await dispatcher.run_once()
        transport = httpx.ASGITransport(app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as api:
            return await api.post(
                "/v1/capabilities/math.recognize:execute",
                headers={**HEADERS, "X-Acessilia-Operation-Id": operation_id},
                data={
                    "provider": PROVIDER, "version": "2",
                    "artifact_id": input_id, "no_cache": "true",
                },
            )

    with TestClient(app) as client:
        yield SimpleNamespace(
            start=start, client=client, durable=dispatcher.durable, root=tmp_path,
            acquire="acquire_next" if request.param == "async" else "acquire",
        )
    dispatcher.durable.close()


async def interrupt_acquisition(owner, patch, *, acquire):
    """Cancel the owner while ``acquire`` runs in its thread, then let it end."""
    entered, release = threading.Event(), threading.Event()
    original = getattr(owner.durable, owner.acquire)

    def blocked(**kwargs):
        try:
            return acquire(original, kwargs)
        finally:
            entered.set()
            assert release.wait(5)

    patch.setattr(owner.durable, owner.acquire, blocked)
    task = asyncio.create_task(owner.start())
    try:
        assert await asyncio.to_thread(entered.wait, 5)
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()
    finally:
        release.set()
    with contextlib.suppress(asyncio.CancelledError):
        await task
    assert task.cancelled()


def attempts(owner):
    with sqlite3.connect(owner.durable.config.resolved_db_path) as conn:
        return conn.execute(
            "SELECT termination_evidence_kind FROM execution_attempts WHERE operation_id=?",
            (OPERATION,),
        ).fetchall()


def occupied(owner):
    return owner.durable.count_physical_slots_in_use().total_occupied


def run_next(owner):
    asyncio.run(owner.start("next"))
    return owner.durable.get_operation("next", task_id=TASK)


def test_interrupted_acquisition_releases_the_slot_it_won(owner, monkeypatch):
    with monkeypatch.context() as patch:
        asyncio.run(interrupt_acquisition(
            owner, patch, acquire=lambda original, kwargs: original(**kwargs)
        ))
    record = owner.durable.get_operation(OPERATION, task_id=TASK)
    assert (record.state, record.physical_execution) == ("failed", "drained")
    # The retained error agrees with the evidence: nothing about it is uncertain.
    assert record.error["code"] == "operation_interrupted_before_execution"
    assert record.error["http_status"] == 409
    assert attempts(owner) == [("provider_not_entered",)]
    assert occupied(owner) == 0
    assert calls(owner.root) == []
    replay = owner.client.get(f"/v1/operations/{OPERATION}/result", headers=HEADERS)
    assert replay.status_code == 409
    assert replay.json()["code"] == "operation_interrupted_before_execution"
    assert replay.json()["details"]["terminal"] is True
    assert run_next(owner).state == "finished"
    assert calls(owner.root) == ["called"]


def test_interruption_without_an_acquired_attempt_changes_nothing(owner, monkeypatch):
    with monkeypatch.context() as patch:
        asyncio.run(interrupt_acquisition(owner, patch, acquire=lambda original, kwargs: None))
    assert owner.durable.get_operation(OPERATION, task_id=TASK).state == "queued"
    assert attempts(owner) == []
    assert occupied(owner) == 0


def test_error_after_the_acquisition_commit_releases_nothing(owner, monkeypatch):
    # The caller cannot tell whether the commit happened: the state is unknown.
    def commit_then_fail(original, kwargs):
        original(**kwargs)
        raise OperationAuthorityUnavailableError("lost the commit acknowledgement")

    with monkeypatch.context() as patch:
        asyncio.run(interrupt_acquisition(owner, patch, acquire=commit_then_fail))
    assert attempts(owner) == [(None,)]
    assert occupied(owner) == 1
    assert run_next(owner).state == "queued"
    assert calls(owner.root) == []


def test_failure_to_arbitrate_still_confirms_the_unstarted_provider_call(owner, monkeypatch):
    def unavailable(**kwargs):
        raise OperationAuthorityUnavailableError("store unavailable")

    with monkeypatch.context() as patch:
        patch.setattr(owner.durable, "complete_attempt", unavailable)
        asyncio.run(interrupt_acquisition(
            owner, patch, acquire=lambda original, kwargs: original(**kwargs)
        ))
    assert attempts(owner) == [("provider_not_entered",)]
    assert occupied(owner) == 0
