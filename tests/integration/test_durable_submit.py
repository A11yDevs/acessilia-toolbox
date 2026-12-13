"""Public ``:submit`` route and startup hook for durable operations (#322 step 2)."""

from __future__ import annotations

import time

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
)
from tests.fixtures.durable_rest import _qualified_sqlite_if_older_host  # noqa: F401

ENDPOINT = "/v1/capabilities/math.recognize:submit"
SUBMIT_HEADERS = {**HEADERS, "X-Acessilia-Operation-Id": OPERATION}


@pytest.fixture
def env(tmp_path, monkeypatch, _qualified_sqlite_if_older_host):  # noqa: F811
    monkeypatch.setattr("acessilia_toolbox.api.auth.TOOLBOX_API_KEY", "durable-test")
    monkeypatch.setenv("TOOLBOX_DURABLE_ASYNC", "1")
    dispatcher, capabilities, providers, artifacts = build_slice(tmp_path)
    app = app_for(dispatcher, capabilities, providers, artifacts)
    ref = artifacts.put(PNG, media_type="image/png", filename="crop.png")
    with TestClient(app) as client:
        yield client, ref.artifact_id, tmp_path
    dispatcher.durable.close()


def submit(client, artifact_id, *, headers=None, **body):
    return client.post(
        ENDPOINT,
        headers=SUBMIT_HEADERS if headers is None else headers,
        json={"artifact_id": artifact_id, "provider": PROVIDER, "no_cache": True, **body},
    )


def wait_finished(client, operation=OPERATION):
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        status = client.get(f"/v1/operations/{operation}", headers=HEADERS).json()
        if status["terminal"]:
            return status
        time.sleep(0.05)
    raise AssertionError("operation did not finish")


def test_valid_submission_is_accepted_then_executed_and_correlated(env):
    client, artifact_id, root = env
    response = submit(client, artifact_id)
    assert response.status_code == 202
    body = response.json()
    assert body["operation_id"] == OPERATION
    assert body["capability"] == "math.recognize" and body["capability_version"] == 2
    assert body["provider"] == PROVIDER
    assert body["deduplicated"] is False
    assert body["attempt"]["execution_attempt_number"] == 0
    assert "completed_at" not in body
    assert response.headers["Location"] == f"/v1/operations/{OPERATION}"
    assert response.headers["X-Acessilia-Authority-Id"] == body["authority_id"]

    status = wait_finished(client)
    assert status["state"] == "finished" and status["authority_id"] == body["authority_id"]
    result = client.get(f"/v1/operations/{OPERATION}/result", headers=HEADERS)
    assert result.status_code == 200
    assert result.json()["operation_id"] == OPERATION
    assert result.json()["capability"] == "math.recognize@2"
    assert result.json()["document"]["contract"] == "math-recognition@2"
    assert result.json()["document"]["provenance"]["provider"] == PROVIDER
    assert calls(root) == ["called"]


def test_identical_replay_is_deduplicated_and_never_reexecutes(env):
    client, artifact_id, root = env
    assert submit(client, artifact_id).status_code == 202
    wait_finished(client)
    replay = submit(client, artifact_id, headers={**SUBMIT_HEADERS, "X-Acessilia-Attempt-Id": "a2"})
    assert replay.status_code == 200
    assert replay.json()["deduplicated"] is True
    assert replay.json()["state"] == "finished"
    assert calls(root) == ["called"]


def test_lost_response_is_recovered_by_resubmitting_the_same_identity(env):
    client, artifact_id, root = env
    submit(client, artifact_id)  # the caller never observes this response
    retry = submit(client, artifact_id)
    assert retry.status_code == 200 and retry.json()["deduplicated"] is True
    wait_finished(client)
    assert client.get(f"/v1/operations/{OPERATION}/result", headers=HEADERS).status_code == 200
    assert calls(root) == ["called"]


def test_conflicting_command_is_refused_without_touching_the_original(env):
    client, artifact_id, _ = env
    assert submit(client, artifact_id).status_code == 202
    conflict = submit(client, artifact_id, language="en-US")
    assert conflict.status_code == 409
    assert conflict.json()["code"] == "operation_conflict"
    assert wait_finished(client)["state"] == "finished"


def test_other_task_cannot_observe_or_replay_an_operation(env):
    client, artifact_id, _ = env
    assert submit(client, artifact_id).status_code == 202
    other = submit(client, artifact_id, headers={**SUBMIT_HEADERS, "X-Acessilia-Task-Id": "other"})
    assert other.status_code == 404
    assert other.json()["code"] == "operation_not_found"


@pytest.mark.parametrize(
    "body",
    [
        {"artifact_id": "not-a-digest"},
        {"artifact_id": "sha256:" + "a" * 64, "unknown": 1},
        {"artifact_id": "sha256:" + "a" * 64, "parameters": ["list"]},
        {"artifact_id": "sha256:" + "a" * 64, "version": 0},
        {},
    ],
)
def test_malformed_body_is_a_pre_admission_400(env, body):
    client, _, _ = env
    response = client.post(ENDPOINT, headers=SUBMIT_HEADERS, json=body)
    assert response.status_code == 400 and response.json()["code"] == "invalid_input"
    assert client.get(f"/v1/operations/{OPERATION}", headers=HEADERS).status_code == 404


def test_non_json_body_is_400(env):
    client, _, _ = env
    response = client.post(ENDPOINT, headers=SUBMIT_HEADERS, content=b"not json")
    assert response.status_code == 400


def test_parameters_refused_by_the_contract_are_never_admitted(env):
    client, artifact_id, root = env
    response = submit(client, artifact_id, parameters={"not_a_parameter": True})
    assert response.status_code == 400 and response.json()["code"] == "invalid_input"
    assert client.get(f"/v1/operations/{OPERATION}", headers=HEADERS).status_code == 404
    assert calls(root) == []


@pytest.mark.parametrize("drop", ["X-Acessilia-Operation-Id", "X-Acessilia-Task-Id"])
def test_missing_identity_headers_are_400(env, drop):
    client, artifact_id, _ = env
    headers = {k: v for k, v in SUBMIT_HEADERS.items() if k != drop}
    assert submit(client, artifact_id, headers=headers).status_code == 400


def test_unknown_artifact_and_unsupported_capability(env):
    client, _, _ = env
    assert submit(client, "sha256:" + "b" * 64).status_code == 404
    other = client.post(
        "/v1/capabilities/document.table.normalize:submit",
        headers=SUBMIT_HEADERS,
        json={"artifact_id": "sha256:" + "b" * 64},
    )
    assert other.status_code == 404


def test_authentication_precedes_everything(env):
    client, artifact_id, _ = env
    headers = {k: v for k, v in SUBMIT_HEADERS.items() if k != "Authorization"}
    assert submit(client, artifact_id, headers=headers).status_code == 401


def test_route_is_unavailable_unless_async_dispatch_is_enabled(
    tmp_path, monkeypatch, _qualified_sqlite_if_older_host  # noqa: F811
):
    monkeypatch.setattr("acessilia_toolbox.api.auth.TOOLBOX_API_KEY", "durable-test")
    monkeypatch.delenv("TOOLBOX_DURABLE_ASYNC", raising=False)
    dispatcher, capabilities, providers, artifacts = build_slice(tmp_path)
    app = app_for(dispatcher, capabilities, providers, artifacts)
    ref = artifacts.put(PNG, media_type="image/png", filename="crop.png")
    with TestClient(app) as client:
        response = submit(client, ref.artifact_id)
    dispatcher.durable.close()
    assert response.status_code == 503
    assert response.json()["code"] == "operation_authority_unavailable"
    assert TASK  # fixture identity stays shared with the other durable suites
