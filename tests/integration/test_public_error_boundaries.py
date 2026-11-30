"""Invalid inputs and storage outages produce controlled public HTTP errors."""

from threading import BoundedSemaphore

import pytest
from fastapi.testclient import TestClient
from tests.fixtures.storage import s3_store
from tests.integration.test_artifacts_api import client as artifact_client_fixture
from tests.integration.test_artifacts_api import store as artifact_store_fixture
from tests.unit.test_operation_request_identity import (
    ENDPOINT,
    HEADERS,
    PAYLOAD,
    PDF,
)
from tests.unit.test_operation_request_identity import (
    client as operation_client_fixture,
)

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


@pytest.mark.parametrize("action", ["upload", "metadata", "download", "execute-reference"])
def test_s3_public_http_errors_do_not_contain_backend_details(artifact_client, monkeypatch, action):
    s3 = s3_store()
    ref = s3.put(b"%PDF-test", filename="input.pdf", media_type=PDF)
    artifact_client.app.state.store = artifact_client.app.state.executor._store = s3

    def failed(**kwargs):
        raise ConnectionError(PRIVATE)

    method = "put_object" if action == "upload" else (
        "head_object" if action == "metadata" else "get_object"
    )
    monkeypatch.setattr(s3._client, method, failed)
    probe = TestClient(artifact_client.app, raise_server_exceptions=False)
    if action == "upload":
        response = probe.post("/v1/artifacts", files={"file": ("input.pdf", b"new", PDF)})
    elif action == "execute-reference":
        response = probe.post(ENDPOINT, data={"artifact_id": ref.artifact_id})
    else:
        suffix = "/metadata" if action == "metadata" else ""
        response = probe.get(f"/v1/artifacts/{ref.artifact_id}{suffix}")
    assert response.status_code == 503
    assert response.json()["code"] == "provider_unavailable"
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
