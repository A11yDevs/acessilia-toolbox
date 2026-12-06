"""RV-07: authenticate and bind cancellation before touching durable state."""

from __future__ import annotations

import sqlite3
from dataclasses import replace
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient
from tests.fixtures.durable_rest import (
    ENDPOINT,
    HEADERS,
    PAYLOAD,
    PDF,
    _qualified_sqlite_if_older_host,  # noqa: F401
    build_app,
)
from tests.fixtures.durable_rest import client as client

from acessilia_toolbox.api.durable_wiring import (
    AUTHORITY_ID_EXPECTED_HEADER,
    AUTHORITY_ID_HEADER,
    LEGACY_AUTHORITY_ID_EXPECTED_HEADER,
    OPERATIONS_PROFILE,
    OPERATIONS_PROFILE_HEADER,
)
from acessilia_toolbox.core.durable_operations_policy import AuthorityMismatchError

CANCEL = "/v1/operations/op-durable:cancel"
OPERATION = HEADERS["X-Acessilia-Operation-Id"]
TASK = HEADERS["X-Acessilia-Task-Id"]


def admit(store):
    store.admit(
        operation_id=OPERATION,
        task_id=TASK,
        capability_id="document.extract",
        capability_version=1,
        contract_binding={"id": "document.extract", "version": 1},
        provider_id="stub",
        provider_binding={"id": "stub", "version": "1.0"},
        input_artifact_id="sha256:" + "a" * 64,
    )
    return read(store)


def read(store):
    # Request latency is telemetry, not persisted operation state.
    return replace(store.get_operation(OPERATION, task_id=TASK), tx_ms=0)


def bound_headers(store, **overrides):
    return {
        **HEADERS,
        OPERATIONS_PROFILE_HEADER: OPERATIONS_PROFILE,
        AUTHORITY_ID_EXPECTED_HEADER: store.authority_id,
        **overrides,
    }


def test_candidate_cancel_requires_expected_authority_before_store_mutation(client, monkeypatch):
    store = client.app.state.test_durable_store
    before = admit(store)
    cancel = Mock(side_effect=AssertionError("unbound cancellation reached the store"))
    monkeypatch.setattr(store, "request_cancel", cancel)

    response = client.post(
        CANCEL, headers={**HEADERS, OPERATIONS_PROFILE_HEADER: OPERATIONS_PROFILE}
    )

    assert response.status_code == 400, response.text
    assert response.json()["code"] == "invalid_input"
    cancel.assert_not_called()
    assert read(store) == before


@pytest.mark.parametrize(
    "header", [AUTHORITY_ID_EXPECTED_HEADER, LEGACY_AUTHORITY_ID_EXPECTED_HEADER]
)
@pytest.mark.parametrize("candidate", [False, True], ids=["legacy", "candidate"])
def test_cancel_for_a_cannot_mutate_independent_b_with_identical_ids(
    client, tmp_path, monkeypatch, header, candidate
):
    store_a = client.app.state.test_durable_store
    before_a = admit(store_a)
    app_b = build_app(tmp_path / "b.db")
    store_b = app_b.state.test_durable_store
    before_b = admit(store_b)
    assert store_a.authority_id != store_b.authority_id
    cancel_b = Mock(wraps=store_b.request_cancel)
    monkeypatch.setattr(store_b, "request_cancel", cancel_b)
    try:
        with TestClient(app_b) as client_b:
            response = client_b.post(
                CANCEL,
                headers={
                    **HEADERS,
                    **({OPERATIONS_PROFILE_HEADER: OPERATIONS_PROFILE} if candidate else {}),
                    header: store_a.authority_id,
                },
            )
        assert response.status_code == 409, response.text
        assert response.json()["code"] == "authority_mismatch"
        assert response.headers[AUTHORITY_ID_HEADER] == store_b.authority_id
        cancel_b.assert_not_called()  # Refusal precedes the mutation entry point.
        assert read(store_a) == before_a
        assert read(store_b) == before_b

        # The store independently enforces this rule if called without HTTP.
        with pytest.raises(AuthorityMismatchError):
            cancel_b(OPERATION, task_id=TASK, expected_authority_id=store_a.authority_id)
        assert read(store_b) == before_b
    finally:
        store_b.close()


@pytest.mark.parametrize("authorization", [None, "Bearer invalid"])
def test_authentication_precedes_identity_reads_and_cancel(client, monkeypatch, authorization):
    store = client.app.state.test_durable_store
    before = admit(store)
    identity = Mock(side_effect=AssertionError("unauthenticated identity read"))
    cancel = Mock(side_effect=AssertionError("unauthenticated mutation"))
    monkeypatch.setattr(store, "operational_identity", identity)
    monkeypatch.setattr(store, "request_cancel", cancel)
    headers = bound_headers(store)
    headers.pop("Authorization")
    if authorization is not None:
        headers["Authorization"] = authorization

    response = client.post(CANCEL, headers=headers)

    assert response.status_code == 401
    assert AUTHORITY_ID_HEADER not in response.headers
    identity.assert_not_called()
    cancel.assert_not_called()
    assert read(store) == before


@pytest.mark.parametrize("task", [None, "other-task"])
def test_task_scope_is_checked_before_cancel_requested(client, task):
    store = client.app.state.test_durable_store
    before = admit(store)
    headers = bound_headers(store)
    headers.pop("X-Acessilia-Task-Id")
    if task is not None:
        headers["X-Acessilia-Task-Id"] = task

    response = client.post(CANCEL, headers=headers)

    assert response.status_code == (400 if task is None else 404), response.text
    assert "terminal" not in response.json().get("details", {})
    assert read(store) == before


def test_conflicting_authority_headers_refuse_before_mutation(client, monkeypatch):
    store = client.app.state.test_durable_store
    before = admit(store)
    cancel = Mock(side_effect=AssertionError("conflicting authority reached cancellation"))
    monkeypatch.setattr(store, "request_cancel", cancel)

    response = client.post(
        CANCEL,
        headers=bound_headers(store, **{LEGACY_AUTHORITY_ID_EXPECTED_HEADER: "other-authority"}),
    )

    assert response.status_code == 400, response.text
    cancel.assert_not_called()
    assert read(store) == before


def test_cancel_unknown_operation_is_inconclusive_and_leaves_known_operation_intact(client):
    store = client.app.state.test_durable_store
    before = admit(store)

    response = client.post("/v1/operations/absent:cancel", headers=bound_headers(store))

    assert response.status_code == 404
    assert "terminal" not in response.json().get("details", {})
    assert read(store) == before


def test_missing_store_identity_cannot_fall_back_to_legacy_mutation(client, monkeypatch):
    store = client.app.state.test_durable_store
    before = admit(store)
    cancel = Mock(side_effect=AssertionError("durable cancel fell back to volatile state"))
    monkeypatch.setattr(client.app.state.operations, "cancel", cancel)
    client.app.state.durable_operations = None

    response = client.post(CANCEL, headers=bound_headers(store))

    assert response.status_code == 503
    assert response.json()["code"] == "operation_authority_unavailable"
    assert AUTHORITY_ID_HEADER not in response.headers
    assert "terminal" not in response.json().get("details", {})
    cancel.assert_not_called()
    assert read(store) == before


def test_unknown_live_store_identity_refuses_before_mutation(client, monkeypatch):
    store = client.app.state.test_durable_store
    before = admit(store)
    cancel = Mock(side_effect=AssertionError("unknown identity reached cancellation"))
    monkeypatch.setattr(store, "request_cancel", cancel)
    # Simulate a live store no longer matching its persisted identity.
    with sqlite3.connect(store.config.db_path) as connection:
        connection.execute("UPDATE store_metadata SET authority_id = 'UNKNOWN'")
    try:
        response = client.post(CANCEL, headers=bound_headers(store))
        assert response.status_code == 503
        assert response.json()["code"] == "operation_authority_unavailable"
        assert AUTHORITY_ID_HEADER not in response.headers
        assert "terminal" not in response.json().get("details", {})
        cancel.assert_not_called()
    finally:
        with sqlite3.connect(store.config.db_path) as connection:
            connection.execute(
                "UPDATE store_metadata SET authority_id = ?", (store.authority_id,)
            )
    assert read(store) == before


def test_cancel_write_lock_timeout_is_inconclusive_without_mutation(client):
    store = client.app.state.test_durable_store
    before = admit(store)
    store._conn.execute("PRAGMA busy_timeout = 1")
    with sqlite3.connect(store.config.db_path) as connection:
        connection.execute("BEGIN IMMEDIATE")
        response = client.post(CANCEL, headers=bound_headers(store))
        connection.rollback()

    assert response.status_code == 503, response.text
    assert response.json()["code"] == "operation_authority_unavailable"
    assert "terminal" not in response.json().get("details", {})
    assert read(store) == before


def test_cancel_uses_the_store_bound_before_app_store_is_replaced(client, tmp_path, monkeypatch):
    store_a = client.app.state.test_durable_store
    admit(store_a)
    app_b = build_app(tmp_path / "replacement.db")
    store_b = app_b.state.test_durable_store
    before_b = admit(store_b)
    identity = store_a.operational_identity

    def switch_store(expected=None):
        observed = identity(expected)
        client.app.state.durable_operations = store_b
        return observed

    monkeypatch.setattr(store_a, "operational_identity", switch_store)
    try:
        response = client.post(CANCEL, headers=bound_headers(store_a))
        assert response.status_code == 200, response.text
        assert response.json()["authority_id"] == store_a.authority_id
        assert read(store_a).cancel_requested
        assert read(store_b) == before_b
    finally:
        client.app.state.durable_operations = store_a
        store_b.close()


@pytest.mark.parametrize("candidate", [False, True], ids=["legacy", "candidate"])
def test_matching_cancel_preserves_physical_capacity_until_evidence(client, candidate):
    store = client.app.state.test_durable_store
    admit(store)
    acquired = store.acquire(operation_id=OPERATION, task_id=TASK, worker_id="worker")
    assert acquired is not None
    assert store.count_physical_slots_in_use().total_occupied == 1

    response = client.post(CANCEL, headers=bound_headers(store) if candidate else HEADERS)

    assert response.status_code == 200, response.text
    assert response.json()["cancel_requested"] is True
    if candidate:
        assert response.json()["state"] == "running"
        assert response.json()["terminal"] is False
        assert response.json()["physical_execution"] == "active"
    else:
        assert response.json() == {
            "operation_id": OPERATION, "state": "cancel_requested", "cancel_requested": True
        }
    assert read(store).state == "running"
    assert store.count_physical_slots_in_use().total_occupied == 1
    store.confirm_attempt_terminated(
        attempt_id=acquired.attempt_id,
        evidence_kind="worker_exit_confirmed",
        evidence_detail="worker exit observed",
    )
    assert store.count_physical_slots_in_use().total_occupied == 0


@pytest.mark.parametrize("candidate", [False, True], ids=["legacy", "candidate"])
def test_cancel_preserves_finished_result(client, candidate):
    response = client.post(
        ENDPOINT, headers=HEADERS,
        files={"file": ("doc.pdf", PAYLOAD, PDF)}, data={"provider": "stub", "version": "1"},
    )
    assert response.status_code == 200, response.text
    store = client.app.state.test_durable_store
    before = read(store)
    assert before.state == "finished"

    cancelled = client.post(CANCEL, headers=bound_headers(store) if candidate else HEADERS)

    assert cancelled.status_code == 200, cancelled.text
    assert cancelled.json()["state"] == "finished"
    assert cancelled.json()["cancel_requested"] is False
    assert read(store) == before
    assert len(client.app.state.test_calls) == 1
