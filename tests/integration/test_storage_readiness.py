"""Readiness, artifact writes and the public diagnosis use the same policy."""

import json
from datetime import UTC, datetime
from io import BytesIO
from pathlib import Path

import pytest
from jsonschema import validate
from tests.fixtures.storage import s3_store
from tests.integration.test_artifacts_api import client as client_fixture
from tests.integration.test_artifacts_api import store as store_fixture

from acessilia_toolbox.api.app import _store_from
from acessilia_toolbox.api.schemas import ReadinessResponse
from acessilia_toolbox.core.provider import ProviderDescriptor, ProviderHealth, ProviderRegistry
from acessilia_toolbox.providers import storage
from acessilia_toolbox.providers.storage import (
    FailoverArtifactStore,
    FilesystemArtifactStore,
    StorageReadiness,
)

client = client_fixture
store = store_fixture


@pytest.fixture(autouse=True)
def healthy_structure(monkeypatch):
    class Healthy:
        def health(self):
            return ProviderHealth(provider="docling", healthy=True, checked_at=datetime.now(UTC))

    monkeypatch.setattr("acessilia_toolbox.api.rest.create_adapter", lambda _: Healthy())


def use_store(client, store):
    client.app.state.store = store
    client.app.state.executor._store = store


def assert_readiness(response, expected, *, backend, mode, code=None):
    assert response.status_code == (200 if expected else 503)
    body = response.json()
    assert body == {
        "status": "ready" if expected else "unavailable",
        "checks": {"catalog": True, "structure": True, "storage": expected},
        "storage": {
            "write_backend": backend, "fallback_mode": mode, "unavailability_code": code,
        },
    }
    assert all(type(value) is bool for value in body["checks"].values())
    assert ReadinessResponse.model_validate(body).model_dump(mode="json") == body
    validate(body, ReadinessResponse.model_json_schema())
    assert "read-only policy" not in response.text


@pytest.mark.parametrize("mode", ["disabled", "local", "shared"])
@pytest.mark.parametrize("primary_writable", [False, True])
def test_failover_http_readiness_agrees_with_uploads(
    client, mode, primary_writable,
):
    primary, fallback = s3_store(), s3_store()
    existing = fallback.put(b"previously stored", filename="old.txt")
    primary._client.writable = primary_writable
    failover = FailoverArtifactStore(primary, fallback, fallback_mode=mode)
    use_store(client, failover)
    expected = primary_writable

    assert_readiness(
        client.get("/v1/ready"), expected, backend="s3" if expected else None, mode=mode,
        code=None if expected else "write_unavailable",
    )
    uploaded = client.post(
        "/v1/artifacts", files={"file": ("new.txt", b"new content", "text/plain")}
    )
    assert uploaded.status_code == (200 if expected else 500)
    if not expected:
        assert uploaded.json()["code"] == "configuration_error"
        # A healthy backup never receives content after a permanent failure.
        assert fallback._client.put_calls == 1
    assert client.get(f"/v1/artifacts/{existing.artifact_id}").content == b"previously stored"
    metadata = client.get(f"/v1/artifacts/{existing.artifact_id}/metadata")
    assert metadata.status_code == 200
    assert metadata.json()["filename"] == "old.txt"


@pytest.mark.parametrize("mode", ["disabled", "local", "shared"])
@pytest.mark.parametrize("primary_available", [False, True])
def test_filesystem_fallback_diagnosis_matches_effective_write_backend(
    client, store, mode, primary_available,
):
    primary = s3_store()
    primary._client.available = primary_available
    existing = store.put(b"backup artifact")
    failover = FailoverArtifactStore(primary, store, fallback_mode=mode)
    use_store(client, failover)
    expected = primary_available or mode != "disabled"
    backend = "s3" if primary_available else "filesystem" if expected else None

    assert_readiness(
        client.get("/v1/ready"), expected, backend=backend, mode=mode,
        code=None if expected else "write_unavailable",
    )
    for write, payload in [(failover.put, b"bytes"), (failover.put_stream, BytesIO(b"stream"))]:
        if expected:
            assert write(payload).storage_backend == backend
    uploaded = client.post(
        "/v1/artifacts", files={"file": ("new.txt", b"new content", "text/plain")}
    )
    assert uploaded.status_code == (200 if expected else 503)
    if expected:
        assert uploaded.json()["store"] == backend
    assert client.get(f"/v1/artifacts/{existing.artifact_id}").content == b"backup artifact"


def test_filesystem_is_primary_when_s3_is_not_configurable(client, store, monkeypatch):
    monkeypatch.setenv("TOOLBOX_ARTIFACT_FALLBACK_MODE", "disabled")
    providers = ProviderRegistry([
        ProviderDescriptor(
            id="unconfigured-s3", transport="s3", capabilities=["artifact.store"],
            endpoint="${UNCONFIGURED_S3_ENDPOINT}",
        ),
        ProviderDescriptor(
            id="filesystem", capabilities=["artifact.store"], config={"root": str(store.root)},
        ),
    ])
    effective = _store_from(providers)
    assert isinstance(effective, FilesystemArtifactStore)
    use_store(client, effective)
    assert_readiness(client.get("/v1/ready"), True, backend="filesystem", mode=None)
    uploaded = client.post(
        "/v1/artifacts", files={"file": ("file.txt", b"content", "text/plain")}
    )
    assert uploaded.status_code == 200
    assert uploaded.json()["store"] == "filesystem"


def test_missing_storage_has_a_public_stable_code(client):
    use_store(client, None)
    assert_readiness(
        client.get("/v1/ready"), False, backend=None, mode=None, code="not_configured",
    )


@pytest.mark.parametrize("ready", [False, True])
@pytest.mark.parametrize("invalid_field", ["fallback_mode", "unavailability_code", "write_backend"])
def test_invalid_optional_diagnosis_preserves_the_storage_decision(
    client, monkeypatch, caplog, ready, invalid_field,
):
    values = {
        "ready": ready,
        "write_backend": "s3" if ready else None,
        "fallback_mode": "disabled",
        "unavailability_code": None if ready else "write_unavailable",
    }
    values[invalid_field] = {} if invalid_field == "write_backend" else "future-value"
    observation = StorageReadiness(**values)
    calls = []

    def observed(store):
        calls.append(store)
        return observation

    monkeypatch.setattr(storage, "storage_readiness", observed)
    response = client.get("/v1/ready")

    assert response.status_code == (200 if ready else 503)
    assert response.json() == {
        "status": "ready" if ready else "unavailable",
        "checks": {"catalog": True, "structure": True, "storage": ready},
        "storage": None,
    }
    assert calls == [client.app.state.store]
    ReadinessResponse.model_validate(response.json())
    assert "readiness storage diagnosis validation failed" in caplog.text
    assert "readiness storage check failed" not in caplog.text


def test_failed_storage_evaluation_remains_unready_without_diagnosis(client, monkeypatch, caplog):
    calls = []

    def failed(store):
        calls.append(store)
        raise RuntimeError("private probe failure")

    monkeypatch.setattr(storage, "storage_readiness", failed)
    response = client.get("/v1/ready")
    assert response.status_code == 503
    assert response.json() == {
        "status": "unavailable",
        "checks": {"catalog": True, "structure": True, "storage": False},
        "storage": None,
    }
    assert calls == [client.app.state.store]
    assert "readiness storage check failed" in caplog.text
    assert "readiness storage diagnosis validation failed" not in caplog.text
    assert "private probe failure" not in response.text


@pytest.mark.parametrize("mode", ["disabled", "local", "shared"])
def test_http_status_and_diagnosis_share_the_cached_write_evaluation(
    client, store, monkeypatch, mode,
):
    clock = [100.0]
    monkeypatch.setattr(storage, "_monotonic", lambda: clock[0])
    primary = s3_store()
    use_store(client, FailoverArtifactStore(primary, store, fallback_mode=mode))

    initial = client.get("/v1/ready")
    assert_readiness(initial, True, backend="s3", mode=mode)
    assert primary._client.head_calls == primary._client.put_calls == 1
    primary._client.available = False
    clock[0] += 4.9
    assert client.get("/v1/ready").json() == initial.json()
    assert primary._client.head_calls == primary._client.put_calls == 1

    clock[0] += 0.1
    outage = client.get("/v1/ready")
    expected = mode != "disabled"
    assert_readiness(
        outage, expected, backend="filesystem" if expected else None, mode=mode,
        code=None if expected else "write_unavailable",
    )
    assert primary._client.head_calls == 2
    assert primary._client.put_calls == 1  # The failed bucket check stops before the write probe.
    primary._client.available = True
    assert client.get("/v1/ready").json() == outage.json()
    assert primary._client.head_calls == 2 and primary._client.put_calls == 1
    clock[0] += 5.0
    assert_readiness(client.get("/v1/ready"), True, backend="s3", mode=mode)
    assert primary._client.head_calls == 3 and primary._client.put_calls == 2


def test_readiness_examples_and_legacy_payloads_match_the_model():
    schema = ReadinessResponse.model_json_schema()
    for example in schema["examples"]:
        assert ReadinessResponse.model_validate(example).model_dump(mode="json") == example
        validate(example, schema)
    legacy = {"status": "ready", "checks": {"catalog": True, "structure": True, "storage": True}}
    assert ReadinessResponse.model_validate(legacy).storage is None
    assert ReadinessResponse.model_validate(legacy).model_dump(exclude_unset=True) == legacy
    assert "storage" not in schema["required"]


@pytest.mark.parametrize("source", ["committed", "served"])
def test_published_openapi_readiness_examples_match_the_wire_contract(client, source):
    if source == "committed":
        path = Path(__file__).resolve().parents[2] / "docs" / "openapi.json"
        document = json.loads(path.read_text(encoding="utf-8"))
    else:
        response = client.get("/v1/openapi.json")
        assert response.status_code == 200
        document = response.json()
    examples = document["components"]["schemas"]["ReadinessResponse"]["examples"]
    assert {example["status"] for example in examples} == {"ready", "unavailable"}
    schema = {
        "$ref": "#/components/schemas/ReadinessResponse", "components": document["components"],
    }
    for example in examples:
        validate(example, schema)
        model = ReadinessResponse.model_validate(example)
        # FastAPI drops optional nulls from examples; omitted defaults remain valid.
        assert model.model_dump(mode="json", exclude_unset=True) == example
