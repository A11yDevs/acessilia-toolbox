"""Public ``:submit`` route and startup hook for durable operations (#322 step 2)."""

from __future__ import annotations

import asyncio
import logging
import time

import pytest
from fastapi.testclient import TestClient
from tests.fixtures.durable_async import (
    HEADERS,
    OPERATION,
    PNG,
    PROVIDER,
    app_for,
    build_slice,
    calls,
)
from tests.fixtures.durable_rest import _qualified_sqlite_if_older_host  # noqa: F401

from acessilia_toolbox.api.app import create_app
from acessilia_toolbox.api.durable_dispatcher import DurableDispatcher
from acessilia_toolbox.core.capability import CapabilityRegistry
from acessilia_toolbox.core.errors import ConfigurationError
from acessilia_toolbox.core.provider import ProviderRegistry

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
    assert body["completed_at"] is None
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
    status = client.get(f"/v1/operations/{OPERATION}", headers=HEADERS).json()
    assert {k: v for k, v in replay.json().items() if k != "deduplicated"} == status
    assert replay.json()["completed_at"] is not None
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
        {"artifact_id": "a" * 64},
        {"artifact_id": "sha256:" + "A" * 64},
        {"artifact_id": " sha256:" + "a" * 64},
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


def test_invalid_json_body_is_400(env):
    client, _, _ = env
    response = client.post(
        ENDPOINT,
        headers={**SUBMIT_HEADERS, "Content-Type": "application/json"},
        content=b"not json",
    )
    assert response.status_code == 400


@pytest.mark.parametrize("content_type", ["text/plain", "application/x-www-form-urlencoded", None])
def test_non_json_content_type_is_415_before_body_validation(env, content_type):
    client, _, _ = env
    headers = dict(SUBMIT_HEADERS)
    if content_type:
        headers["Content-Type"] = content_type
    # The body is also invalid: 415 must win, and nothing is admitted.
    response = client.post(ENDPOINT, headers=headers, content=b"not json")
    assert response.status_code == 415
    assert response.json()["code"] == "unsupported_media_type"
    assert client.get(f"/v1/operations/{OPERATION}", headers=HEADERS).status_code == 404


def test_json_content_type_with_charset_is_accepted(env):
    client, artifact_id, _ = env
    body = f'{{"artifact_id": "{artifact_id}", "provider": "{PROVIDER}", "no_cache": true}}'
    response = client.post(
        ENDPOINT,
        headers={**SUBMIT_HEADERS, "Content-Type": "application/json; charset=utf-8"},
        content=body.encode(),
    )
    assert response.status_code == 202


@pytest.mark.parametrize("expected", ["", "0" * 64, "other-authority"])
def test_divergent_or_empty_expected_authority_is_409(env, expected):
    client, artifact_id, _ = env
    headers = {**SUBMIT_HEADERS, "X-Acessilia-Expected-Authority-Id": expected}
    response = submit(client, artifact_id, headers=headers)
    assert response.status_code == 409
    assert client.get(f"/v1/operations/{OPERATION}", headers=HEADERS).status_code == 404


def test_matching_expected_authority_is_accepted(env):
    client, artifact_id, _ = env
    first = submit(client, artifact_id)
    headers = {
        **SUBMIT_HEADERS,
        "X-Acessilia-Expected-Authority-Id": first.json()["authority_id"],
    }
    assert submit(client, artifact_id, headers=headers).status_code == 200


@pytest.mark.parametrize(
    "path, body",
    [
        ("math.recognize", {"version": 1}),
        ("math.recognize", {"version": 3}),
        ("math.recognize", {"provider": "no-such-provider"}),
    ],
)
def test_unsupported_version_or_unknown_provider_is_a_defined_4xx(env, path, body):
    client, artifact_id, _ = env
    response = client.post(
        f"/v1/capabilities/{path}:submit",
        headers=SUBMIT_HEADERS,
        json={"artifact_id": artifact_id, **body},
    )
    assert response.status_code == 404
    assert response.json()["code"] in {"capability_not_found", "provider_not_found"}
    assert client.get(f"/v1/operations/{OPERATION}", headers=HEADERS).status_code == 404


def test_non_terminal_replay_is_200_deduplicated_with_poll_hint(env, monkeypatch):
    client, artifact_id, root = env
    # Keep the operation queued deterministically: no worker may acquire it.
    for _ in range(client.app.state.max_concurrent_executions):
        client.app.state.durable_dispatcher.slots.acquire(blocking=False)
    assert submit(client, artifact_id).status_code == 202
    replay = submit(client, artifact_id)
    assert replay.status_code == 200
    body = replay.json()
    assert body["deduplicated"] is True and body["terminal"] is False
    assert body["completed_at"] is None
    assert body["poll_after_ms"] == 1000 and replay.headers["Retry-After"] == "1"
    assert calls(root) == []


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
    tmp_path,
    monkeypatch,
    _qualified_sqlite_if_older_host,  # noqa: F811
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


def test_durable_async_without_a_durable_store_is_a_configuration_error(monkeypatch):
    monkeypatch.setattr("acessilia_toolbox.api.auth.TOOLBOX_API_KEY", "durable-test")
    monkeypatch.delenv("TOOLBOX_DURABLE_OPERATIONS_DB", raising=False)
    with pytest.raises(ConfigurationError):
        create_app(CapabilityRegistry([]), ProviderRegistry([]), durable_async=True)


def test_shutdown_timeout_cancels_a_stuck_drain_and_logs(
    tmp_path,
    monkeypatch,
    caplog,
    _qualified_sqlite_if_older_host,  # noqa: F811
):
    monkeypatch.setattr("acessilia_toolbox.api.auth.TOOLBOX_API_KEY", "durable-test")
    monkeypatch.setenv("TOOLBOX_DURABLE_ASYNC", "1")
    monkeypatch.setenv("TOOLBOX_DURABLE_SHUTDOWN_TIMEOUT_S", "0.2")
    cancelled = []

    class StuckDispatcher(DurableDispatcher):
        async def run(self, stop, *, poll_interval_s=0.1):
            try:
                await asyncio.Event().wait()  # ignores ``stop``: a drain that never ends
            except asyncio.CancelledError:
                cancelled.append(True)
                raise

    monkeypatch.setattr("acessilia_toolbox.api.app.DurableDispatcher", StuckDispatcher)
    dispatcher, capabilities, providers, artifacts = build_slice(tmp_path)
    app = app_for(dispatcher, capabilities, providers, artifacts)
    started = time.monotonic()
    with caplog.at_level(logging.WARNING, logger="acessilia_toolbox.api.app"), TestClient(app):
        pass
    dispatcher.durable.close()
    assert time.monotonic() - started < 5
    assert cancelled == [True]
    assert any("remain recoverable" in record.getMessage() for record in caplog.records)


def test_shutdown_drains_a_cooperative_worker_without_cancelling(
    tmp_path,
    monkeypatch,
    _qualified_sqlite_if_older_host,  # noqa: F811
):
    monkeypatch.setattr("acessilia_toolbox.api.auth.TOOLBOX_API_KEY", "durable-test")
    monkeypatch.setenv("TOOLBOX_DURABLE_ASYNC", "1")
    finished = []

    class DrainingDispatcher(DurableDispatcher):
        async def run(self, stop, *, poll_interval_s=0.1):
            await stop.wait()
            await asyncio.sleep(0.1)  # in-flight work finishing after the stop signal
            finished.append(True)

    monkeypatch.setattr("acessilia_toolbox.api.app.DurableDispatcher", DrainingDispatcher)
    dispatcher, capabilities, providers, artifacts = build_slice(tmp_path)
    app = app_for(dispatcher, capabilities, providers, artifacts)
    with TestClient(app):
        pass
    dispatcher.durable.close()
    assert finished == [True]


@pytest.mark.parametrize("value", ["0", "-1", "abc", "nan", "inf"])
def test_invalid_shutdown_timeout_is_a_configuration_error(
    tmp_path,
    monkeypatch,
    value,
    _qualified_sqlite_if_older_host,  # noqa: F811
):
    monkeypatch.setattr("acessilia_toolbox.api.auth.TOOLBOX_API_KEY", "durable-test")
    monkeypatch.setenv("TOOLBOX_DURABLE_ASYNC", "1")
    monkeypatch.setenv("TOOLBOX_DURABLE_SHUTDOWN_TIMEOUT_S", value)
    dispatcher, capabilities, providers, artifacts = build_slice(tmp_path)
    with pytest.raises(ConfigurationError):
        app_for(dispatcher, capabilities, providers, artifacts)
    dispatcher.durable.close()
