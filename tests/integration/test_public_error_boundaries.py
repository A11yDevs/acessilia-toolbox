"""Invalid inputs and storage outages produce controlled public HTTP errors."""

import json
from threading import BoundedSemaphore

import pytest
from botocore.exceptions import ClientError, NoCredentialsError
from fastapi.testclient import TestClient
from tests.fixtures.operation_requests import (
    ENDPOINT,
    HEADERS,
    PAYLOAD,
    PDF,
)
from tests.fixtures.operation_requests import (
    client as operation_client_fixture,
)
from tests.fixtures.storage import s3_store
from tests.integration.test_artifacts_api import StubProvider
from tests.integration.test_artifacts_api import client as artifact_client_fixture
from tests.integration.test_artifacts_api import store as artifact_store_fixture

from acessilia_toolbox.providers.storage import FailoverArtifactStore

artifact_client = artifact_client_fixture
store = artifact_store_fixture
operation_client = operation_client_fixture
pytestmark = pytest.mark.integration
PRIVATE = "PRIVATE_BACKEND_MARKER https://access:secret@private.test/bucket"


@pytest.mark.parametrize("named", [False, True])
@pytest.mark.parametrize("raw", [
    '{"x":' + '[' * 10000 + '0' + ']' * 10000 + '}',
    '{"x":' + '[' * 64 + '0' + ']' * 64 + '}',
    '{"x":1,"x":2}', '{"x":NaN}', '{"x":1e999}', '{"x":"\\ud800"}',
], ids=["decoder-depth", "depth-65", "duplicate", "nan", "float-overflow", "surrogate"])
def test_parameter_refusal_releases_the_operation_and_execution_slot(operation_client, raw, named):
    app = operation_client.app
    app.state.execution_slots = BoundedSemaphore(1)
    headers = HEADERS if named else {"Authorization": HEADERS["Authorization"]}
    probe = TestClient(app, raise_server_exceptions=False)

    def invoke(parameters):
        return probe.post(
            ENDPOINT, headers=headers,
            files={"file": ("doc.pdf", PAYLOAD, PDF)},
            data={"provider": "stub", "version": "1", "parameters": parameters},
        )

    response = invoke(raw)
    assert response.status_code == 400
    assert response.json()["code"] == "invalid_input"
    assert app.state.test_calls == []
    assert app.state.operations.get(HEADERS["X-Acessilia-Operation-Id"]) is None
    assert app.state.execution_slots.acquire(blocking=False)
    app.state.execution_slots.release()
    assert invoke('{"x":1}').status_code == 200
    assert len(app.state.test_calls) == 1


@pytest.mark.parametrize("action", [
    "upload", "metadata", "download", "execute-reference", "execute-inline",
])
@pytest.mark.parametrize("failure,status,code", [
    ("communication", 503, "provider_unavailable"),
    ("credentials", 500, "configuration_error"),
    ("access", 500, "configuration_error"),
    ("request", 502, "provider_execution_failed"),
    ("internal", 500, "internal_error"),
])
def test_s3_public_http_errors_do_not_contain_backend_details(
    artifact_client, monkeypatch, action, failure, status, code,
):
    s3 = s3_store()
    ref = s3.put(b"%PDF-test", filename="input.pdf", media_type=PDF)
    artifact_client.app.state.store = artifact_client.app.state.executor._store = s3

    def failed(**kwargs):
        if failure == "communication":
            raise ConnectionError(PRIVATE)
        if failure == "credentials":
            raise NoCredentialsError()
        if failure in {"access", "request"}:
            raise ClientError({"Error": {
                "Code": "AccessDenied" if failure == "access" else "InvalidRequest",
                "Message": PRIVATE,
            }}, "StorageOperation")
        raise TypeError(PRIVATE)

    method = "put_object" if action in {"upload", "execute-inline"} else (
        "head_object" if action == "metadata" else "get_object"
    )
    monkeypatch.setattr(s3._client, method, failed)
    probe = TestClient(artifact_client.app, raise_server_exceptions=False)
    if action == "upload":
        response = probe.post("/v1/artifacts", files={"file": ("input.pdf", b"new", PDF)})
    elif action == "execute-inline":
        response = probe.post(ENDPOINT, files={"file": ("input.pdf", b"%PDF-test", PDF)})
    elif action == "execute-reference":
        response = probe.post(ENDPOINT, data={"artifact_id": ref.artifact_id})
    else:
        suffix = "/metadata" if action == "metadata" else ""
        response = probe.get(f"/v1/artifacts/{ref.artifact_id}{suffix}")
    if action == "execute-inline" and failure == "communication":
        assert response.status_code == 200
        assert response.json()["artifacts"][0]["uri"] is None
    else:
        assert response.status_code == status
        assert response.json()["code"] == code
    assert PRIVATE not in response.text
    assert "private.test" not in response.text and "secret" not in response.text


@pytest.mark.parametrize("mode", ["disabled", "local", "shared"])
def test_sanitized_s3_failure_preserves_write_policy_and_backup_reads(
    artifact_client, store, monkeypatch, mode,
):
    s3 = s3_store()
    effective = FailoverArtifactStore(s3, store, fallback_mode=mode)
    artifact_client.app.state.store = artifact_client.app.state.executor._store = effective
    shared = store.put(b"shared", filename="existing.txt")

    def failed(**kwargs):
        raise ConnectionError(PRIVATE)

    monkeypatch.setattr(s3._client, "put_object", failed)
    monkeypatch.setattr(s3._client, "head_object", failed)
    monkeypatch.setattr(s3._client, "get_object", failed)
    response = artifact_client.post("/v1/artifacts", files={"file": ("file.txt", b"new", PDF)})
    assert response.status_code == (503 if mode == "disabled" else 200)
    assert PRIVATE not in response.text
    if mode != "disabled":
        assert response.json()["store"] == "filesystem"
    assert artifact_client.get(f"/v1/artifacts/{shared.artifact_id}").content == b"shared"


@pytest.mark.parametrize("named", [False, True])
def test_bad_parameters_do_not_resolve_or_hash_inputs(operation_client, monkeypatch, named):
    app = operation_client.app
    calls = []

    def forbidden(*args, **kwargs):
        calls.append(True)
        raise RuntimeError("input must not be prepared")

    monkeypatch.setattr("acessilia_toolbox.api.rest._operation_input", forbidden)
    monkeypatch.setattr("acessilia_toolbox.api.rest._execution_input", forbidden)
    headers = HEADERS if named else {"Authorization": HEADERS["Authorization"]}
    response = TestClient(app, raise_server_exceptions=False).post(
        ENDPOINT, headers=headers,
        data={"provider": "stub", "artifact_id": "sha256:" + "a" * 64, "parameters": "{"},
    )
    assert response.status_code == 400
    assert calls == [] and app.state.test_calls == []
    assert app.state.operations.get(HEADERS["X-Acessilia-Operation-Id"]) is None


@pytest.mark.parametrize("stage", ["head_bucket", "put_object"])
@pytest.mark.parametrize("mode", ["primary", "disabled", "local", "shared"])
@pytest.mark.parametrize("configuration", [False, True])
def test_s3_readiness_logs_and_http_are_private(
    artifact_client, store, monkeypatch, caplog, stage, mode, configuration,
):
    from acessilia_toolbox.providers import storage

    s3 = s3_store()
    response = {
        "Error": {"Code": "AccessDenied", "Message": PRIVATE},
        "ResponseMetadata": {"HTTPStatusCode": 403},
    }
    error = ClientError(response, "StorageOperation") if configuration else ConnectionError(PRIVATE)
    if not configuration:
        error.response = response
    calls = []

    def failed(**kwargs):
        calls.append(True)
        raise error

    monkeypatch.setattr(storage, "_STORAGE_READY_CACHE", {})
    monkeypatch.setattr("acessilia_toolbox.api.rest.create_adapter", StubProvider)
    monkeypatch.setattr(s3._client, stage, failed)
    effective = s3 if mode == "primary" else FailoverArtifactStore(s3, store, fallback_mode=mode)
    artifact_client.app.state.store = artifact_client.app.state.executor._store = effective
    response = artifact_client.get("/v1/ready")
    ready = not configuration and mode in {"local", "shared"}
    assert response.status_code == (200 if ready else 503)
    assert response.json()["checks"]["storage"] is ready
    assert PRIVATE not in response.text and PRIVATE not in caplog.text
    assert "private.test" not in caplog.text and "secret" not in caplog.text
    classified = [
        record.getMessage()
        for record in caplog.records
        if "object storage " in record.getMessage() and "kind=" in record.getMessage()
    ]
    assert len(classified) == 1
    assert "storage readiness probe failed" not in caplog.text
    expected_operation = "readiness" if stage == "head_bucket" else "write"
    assert f"object storage {expected_operation} failed" in classified[0]
    if configuration:
        assert "kind=configuration" in classified[0]
        assert "AccessDenied" in caplog.text and "403" in caplog.text
    else:
        assert "kind=communication" in classified[0] and "code=unclassified" in classified[0]
    assert not any(record.exc_info for record in caplog.records)
    assert artifact_client.get("/v1/ready").json() == response.json()
    assert len(calls) == 1


@pytest.mark.parametrize("named", [False, True])
def test_multipart_invalid_bytes_are_refused_without_latin1_recovery(
    operation_client, monkeypatch, named,
):
    seen = []
    execute = operation_client.app.state.executor.execute

    def observe(*args, **kwargs):
        seen.append(kwargs["parameters"])
        return execute(*args, **kwargs)

    monkeypatch.setattr(operation_client.app.state.executor, "execute", observe)
    raw = b'{"x":"\xc3\xa7\xff"}'
    headers = HEADERS if named else {"Authorization": HEADERS["Authorization"]}
    response = operation_client.post(ENDPOINT, headers=headers, files={
        "file": ("doc.pdf", PAYLOAD, PDF), "provider": (None, "stub"),
        "version": (None, "1"), "parameters": (None, raw),
    })
    assert response.status_code == 400
    assert response.json()["code"] == "invalid_input"
    assert response.json()["details"]["reason"] == "unicode"
    assert seen == []


@pytest.mark.parametrize("depth", [64, 65])
def test_http_mixed_container_depth_boundary(operation_client, depth):
    value = 0
    for index in range(depth - 1):
        value = [value] if index % 2 else {"nested": value}
    raw = json.dumps({"x": value})
    response = operation_client.post(
        ENDPOINT, headers=HEADERS, data={"provider": "stub", "parameters": raw},
        files={"file": ("doc.pdf", PAYLOAD, PDF)},
    )
    assert response.status_code == (200 if depth == 64 else 400)
