"""S3 diagnostics keep backend text out of public errors and routine logs."""

from io import BytesIO

import pytest
from tests.fixtures.storage import MissingObjectError, s3_store

from acessilia_toolbox.core.errors import (
    ArtifactNotFoundError,
    InvalidInputError,
    ProviderUnavailableError,
)
from acessilia_toolbox.core.fingerprint import fingerprint_bytes

PRIVATE = "PRIVATE_BACKEND_MARKER https://access:secret@private.test/bucket"
ARTIFACT = fingerprint_bytes(b"payload")


@pytest.mark.parametrize("action", ["put", "put_stream", "exists", "stat", "get", "copy_to"])
def test_s3_failure_messages_and_logs_are_safe(monkeypatch, caplog, action):
    store = s3_store()
    error = ConnectionError(PRIVATE)

    def failed(**kwargs):
        raise error

    method = ("put_object" if action.startswith("put") else
              "head_object" if action in {"exists", "stat"} else "get_object")
    monkeypatch.setattr(store._client, method, failed)
    with pytest.raises(ProviderUnavailableError) as caught:
        if action == "put":
            store.put(b"payload")
        elif action == "put_stream":
            store.put_stream(BytesIO(b"payload"))
        elif action == "copy_to":
            store.copy_to(ARTIFACT, BytesIO(), max_bytes=100)
        else:
            getattr(store, action)(ARTIFACT)
    operation = "write" if action.startswith("put") else (
        "lookup" if action in {"exists", "stat"} else "read"
    )
    assert caught.value.message == f"object storage {operation} failed"
    assert caught.value.__cause__ is error
    assert PRIVATE not in str(caught.value.to_payload())
    assert PRIVATE not in caplog.text
    assert operation in caplog.text and "ConnectionError" in caplog.text


@pytest.mark.parametrize("action", ["get", "copy_to"])
def test_stream_read_failures_are_sanitized(monkeypatch, caplog, action):
    store = s3_store()
    error = OSError(PRIVATE)

    class Body:
        closed = False

        def read(self, *args):
            raise error

        def close(self):
            self.closed = True

    body = Body()
    monkeypatch.setattr(store._client, "get_object", lambda **kw: {"Body": body})
    with pytest.raises(ProviderUnavailableError) as caught:
        if action == "get":
            store.get(ARTIFACT)
        else:
            store.copy_to(ARTIFACT, BytesIO(), max_bytes=100)
            pytest.fail("copy must fail")
    assert caught.value.message == "object storage read failed"
    assert caught.value.__cause__ is error
    assert PRIVATE not in caplog.text
    if action == "copy_to":
        assert body.closed


@pytest.mark.parametrize("action", ["exists", "stat", "get", "copy_to"])
def test_real_missing_objects_keep_their_semantics(monkeypatch, caplog, action):
    store = s3_store()
    error = MissingObjectError()

    def missing(**kwargs):
        raise error

    monkeypatch.setattr(store._client, "head_object", missing)
    monkeypatch.setattr(store._client, "get_object", missing)
    if action == "exists":
        assert store.exists(ARTIFACT) is False
    else:
        with pytest.raises(ArtifactNotFoundError) as caught:
            if action == "copy_to":
                store.copy_to(ARTIFACT, BytesIO(), max_bytes=100)
            else:
                getattr(store, action)(ARTIFACT)
        assert caught.value.__cause__ is error
    assert caplog.text == ""


def test_bounded_copy_validation_is_not_an_outage():
    store = s3_store()
    ref = store.put(b"payload")
    with pytest.raises(InvalidInputError):
        store.copy_to(ref.artifact_id, BytesIO(), max_bytes=1)


@pytest.mark.parametrize("known", [False, True])
def test_s3_logs_keep_only_safe_error_codes_and_numeric_status(monkeypatch, caplog, known):
    store = s3_store()
    error = ConnectionError(PRIVATE)
    error.response = {
        "Error": {"Code": "AccessDenied" if known else PRIVATE, "Message": PRIVATE},
        "ResponseMetadata": {"HTTPStatusCode": 403 if known else PRIVATE},
    }

    def failed(**kwargs):
        raise error

    monkeypatch.setattr(store._client, "head_object", failed)
    with pytest.raises(ProviderUnavailableError) as caught:
        store.exists(ARTIFACT)
    assert caught.value.__cause__ is error
    assert PRIVATE not in caplog.text
    if known:
        assert "AccessDenied" in caplog.text and "403" in caplog.text
    else:
        assert "unclassified" in caplog.text and "unknown" in caplog.text
