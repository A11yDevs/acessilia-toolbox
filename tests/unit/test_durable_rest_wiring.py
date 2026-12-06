"""REST execution/cancellation driven by the DurableOperationStore (#255 wiring).

Real HTTP requests against ``acessilia_toolbox.api.app.create_app`` with an
opt-in durable store configured — not direct calls into the store or into
private REST helpers. Covers: idempotent admission/replay without
re-executing the provider, the authenticated identity surface
(``X-Acessilia-Authority-Id`` / ``...-Expected``), cancellation preserved
across the durable path (ADR-0035), invalid input still refused before
admission (ADR-0040 ``observe`` default untouched), and restart recovery
across two independent app/store instances pointed at the same database file.
"""

from __future__ import annotations

import asyncio
import threading

import httpx
import pytest
from tests.fixtures.durable_rest import (
    ENDPOINT,
    HEADERS,
    PAYLOAD,
    PDF,
    _qualified_sqlite_if_older_host,  # noqa: F401
    build_app,
)
from tests.fixtures.durable_rest import client as client

from acessilia_toolbox.api.durable_wiring import AUTHORITY_ID_EXPECTED_HEADER, AUTHORITY_ID_HEADER
from acessilia_toolbox.core.errors import OperationNotFoundError


def invoke(client, *, headers=None, content=PAYLOAD, fields=None):
    data = {"provider": "stub", "version": "1", **(fields or {})}
    return client.post(
        ENDPOINT,
        files={"file": ("doc.pdf", content, PDF)},
        data=data,
        headers={**HEADERS, **(headers or {})},
    )


def test_execute_admits_durably_and_reports_authority_header(client) -> None:
    response = invoke(client)
    assert response.status_code == 200, response.text
    store = client.app.state.test_durable_store
    assert response.headers[AUTHORITY_ID_HEADER] == store.authority_id
    record = store.get_operation(
        HEADERS["X-Acessilia-Operation-Id"], task_id=HEADERS["X-Acessilia-Task-Id"]
    )
    assert record.state == "finished"
    assert len(client.app.state.test_calls) == 1


def test_identical_retry_replays_without_reexecuting_the_provider(client) -> None:
    first = invoke(client)
    assert first.status_code == 200, first.text
    second = invoke(client, headers={"X-Acessilia-Attempt-Id": "attempt-2"})
    assert second.status_code == 200
    assert second.json() == first.json()
    assert len(client.app.state.test_calls) == 1


def test_conflicting_retry_is_a_durable_operation_conflict_not_invalid_input(client) -> None:
    """Documented divergence from the legacy registry: the durable path reports
    the store's own ``409 operation_conflict`` for a changed retry instead of
    the legacy registry's ``400 invalid_input``. The original command/outcome
    is left untouched either way.
    """
    first = invoke(client)
    assert first.status_code == 200, first.text
    changed = invoke(client, fields={"version": "2"})
    assert changed.status_code == 409, changed.text
    assert changed.json()["code"] == "operation_conflict"
    assert len(client.app.state.test_calls) == 1


def test_authority_expected_header_mismatch_fails_closed_with_current_authority(client) -> None:
    response = invoke(client, headers={AUTHORITY_ID_EXPECTED_HEADER: "a-stale-authority"})
    assert response.status_code == 409, response.text
    assert response.json()["code"] == "authority_mismatch"
    # Even on the error path, the CURRENT authority is disclosed so the caller
    # can decide whether to resume against it (fail-closed, not silent).
    store = client.app.state.test_durable_store
    assert response.headers[AUTHORITY_ID_HEADER] == store.authority_id
    assert len(client.app.state.test_calls) == 0


def test_authority_expected_header_match_admits_normally(client) -> None:
    authority_id = client.app.state.test_durable_store.authority_id
    response = invoke(client, headers={AUTHORITY_ID_EXPECTED_HEADER: authority_id})
    assert response.status_code == 200, response.text


def test_invalid_parameters_are_refused_before_durable_admission(client) -> None:
    deep_parameters = '{"x": [' + ("[" * 64) + "0" + ("]" * 64) + "]}"
    response = invoke(client, fields={"parameters": deep_parameters})
    assert response.status_code == 400, response.text
    assert response.json()["code"] == "invalid_input"
    assert len(client.app.state.test_calls) == 0
    store = client.app.state.test_durable_store
    with pytest.raises(OperationNotFoundError):
        store.get_operation(
            HEADERS["X-Acessilia-Operation-Id"], task_id=HEADERS["X-Acessilia-Task-Id"]
        )


def test_cancellation_during_durable_execution_wins_and_is_persisted(
    client, monkeypatch: pytest.MonkeyPatch
) -> None:
    entered, release = threading.Event(), threading.Event()
    original = client.app.state.executor.execute

    def blocked(*args, **kwargs):
        entered.set()
        assert release.wait(15)
        return original(*args, **kwargs)

    monkeypatch.setattr(client.app.state.executor, "execute", blocked)

    async def run() -> httpx.Response:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(client.app), base_url="http://test"
        ) as api:
            owner = asyncio.create_task(
                api.post(
                    ENDPOINT,
                    headers=HEADERS,
                    files={"file": ("doc.pdf", PAYLOAD, PDF)},
                    data={"provider": "stub", "version": "1"},
                )
            )
            try:
                assert await asyncio.to_thread(entered.wait, 10)
                cancel = await asyncio.wait_for(
                    api.post(
                        f"/v1/operations/{HEADERS['X-Acessilia-Operation-Id']}:cancel",
                        headers=HEADERS,
                    ),
                    10,
                )
                assert cancel.status_code == 200, cancel.text
                assert cancel.json()["cancel_requested"] is True
            finally:
                release.set()
            return await owner

    response = asyncio.run(run())
    assert response.status_code == 409, response.text
    assert response.json()["code"] == "operation_cancelled"
    store = client.app.state.test_durable_store
    record = store.get_operation(
        HEADERS["X-Acessilia-Operation-Id"], task_id=HEADERS["X-Acessilia-Task-Id"]
    )
    assert record.state == "cancelled"
    assert record.cancel_requested is True


def test_cancel_unknown_operation_is_404(client) -> None:
    response = client.post("/v1/operations/does-not-exist:cancel", headers=HEADERS)
    assert response.status_code == 404


def test_restart_recovers_the_same_authority_and_replays_without_reexecution(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two independent app/store instances over the same db file: the second
    (simulating a process restart) binds the same authority_id and replays
    the first's retained result without calling the provider again.
    """
    from fastapi.testclient import TestClient

    monkeypatch.setattr("acessilia_toolbox.api.auth.TOOLBOX_API_KEY", "durable-test")
    db_path = tmp_path / "ops.db"
    calls: list[tuple[str, int]] = []

    first_app = build_app(db_path, calls=calls)
    with TestClient(first_app) as first_client:
        first_response = invoke(first_client)
        assert first_response.status_code == 200, first_response.text
        authority_id = first_app.state.test_durable_store.authority_id
    first_app.state.test_durable_store.close()

    second_app = build_app(db_path, calls=calls)
    with TestClient(second_app) as second_client:
        assert second_app.state.test_durable_store.authority_id == authority_id
        replay = invoke(second_client, headers={"X-Acessilia-Attempt-Id": "attempt-after-restart"})
        assert replay.status_code == 200, replay.text
        assert replay.json() == first_response.json()
    second_app.state.test_durable_store.close()

    # Exactly one real provider execution across BOTH process incarnations.
    assert len(calls) == 1
