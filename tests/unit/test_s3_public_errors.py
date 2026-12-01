"""S3 diagnostics keep backend text out of public errors and routine logs."""

import asyncio
from io import BytesIO

import pytest
from botocore.exceptions import ClientError, ResponseStreamingError
from tests.fixtures.storage import MissingObjectError, s3_store

from acessilia_toolbox.core.errors import (
    ArtifactNotFoundError,
    ConfigurationError,
    InvalidInputError,
    ProviderExecutionError,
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
    error = ResponseStreamingError(error=PRIVATE)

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
    assert body.closed


@pytest.mark.parametrize("action", ["exists", "stat", "get", "copy_to"])
@pytest.mark.parametrize("code", ["404", 404, "NoSuchKey", "NotFound"])
def test_real_missing_objects_keep_their_semantics(monkeypatch, caplog, action, code):
    store = s3_store()
    error = MissingObjectError()
    error.response["Error"]["Code"] = code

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
    error = ClientError({
        "Error": {"Code": "AccessDenied" if known else PRIVATE, "Message": PRIVATE},
        "ResponseMetadata": {"HTTPStatusCode": 403 if known else PRIVATE},
    }, "HeadObject")

    def failed(**kwargs):
        raise error

    monkeypatch.setattr(store._client, "head_object", failed)
    with pytest.raises(ConfigurationError if known else ProviderExecutionError) as caught:
        store.exists(ARTIFACT)
    assert caught.value.__cause__ is error
    assert PRIVATE not in caplog.text
    if known:
        assert "AccessDenied" in caplog.text and "403" in caplog.text
    else:
        assert "unclassified" in caplog.text and "unknown" in caplog.text


@pytest.mark.parametrize("response", [
    None, "private response", {"Error": None}, {"Error": []},
    {"Error": {"Code": {"bad": "shape"}}}, {"Error": {"Code": []}},
    pytest.param({"Error": {"Code": 10 ** 5000}}, id="oversized-numeric-code"),
    {"ResponseMetadata": {"HTTPStatusCode": "private status"}},
])
def test_malformed_s3_error_fields_preserve_the_original_failure(monkeypatch, response):
    store = s3_store()
    error = ConnectionError(PRIVATE)
    error.response = response

    def failed(**kwargs):
        raise error

    monkeypatch.setattr(store._client, "put_object", failed)
    with pytest.raises(ProviderUnavailableError) as caught:
        store.put(b"payload")
    assert caught.value.__cause__ is error
    assert caught.value.message == "object storage write failed"


@pytest.mark.parametrize("action", ["get", "copy_to"])
@pytest.mark.parametrize("failed_read, failed_close", [(False, False), (True, True), (False, True)])
def test_s3_body_ownership_and_primary_failure_are_preserved(
    monkeypatch, caplog, action, failed_read, failed_close,
):
    store = s3_store()
    read_error = ResponseStreamingError(error=PRIVATE)
    close_error = ConnectionError("private close failure")

    class Body(BytesIO):
        def read(self, *args):
            if failed_read:
                raise read_error
            return super().read(*args)

        def close(self):
            if self.closed:
                return
            super().close()
            if failed_close:
                raise close_error

    body = Body(b"payload")
    monkeypatch.setattr(store._client, "get_object", lambda **kw: {"Body": body})
    output = BytesIO()

    def read():
        return store.get(ARTIFACT) if action == "get" else store.copy_to(
            ARTIFACT, output, max_bytes=100,
        )

    if failed_read or failed_close:
        with pytest.raises(ProviderUnavailableError) as caught:
            read()
        assert caught.value.__cause__ is (read_error if failed_read else close_error)
    else:
        result = read()
        assert (result if action == "get" else output.getvalue()) == b"payload"
    assert body.closed
    assert PRIVATE not in caplog.text and "private close failure" not in caplog.text


def test_conditional_metadata_lookup_failure_has_a_write_message(monkeypatch):
    store = s3_store()
    conflict = ClientError({"Error": {"Code": "PreconditionFailed"}}, "PutObject")
    original = ConnectionError(PRIVATE)

    def put(**kwargs):
        raise conflict

    def head(**kwargs):
        raise original

    monkeypatch.setattr(store._client, "put_object", put)
    monkeypatch.setattr(store._client, "head_object", head)
    with pytest.raises(ProviderUnavailableError) as caught:
        store.put(b"payload")
    assert caught.value.message == "object storage write failed"
    assert caught.value.__cause__ is not None


@pytest.mark.parametrize("action", ["get", "copy_to"])
@pytest.mark.parametrize("error_type", [KeyboardInterrupt, asyncio.CancelledError])
def test_control_exceptions_keep_their_identity_and_close_the_body(monkeypatch, action, error_type):
    store = s3_store()
    error = error_type()

    class Body(BytesIO):
        def read(self, *args):
            raise error

    body = Body(b"payload")
    monkeypatch.setattr(store._client, "get_object", lambda **kw: {"Body": body})
    with pytest.raises(error_type) as caught:
        if action == "get":
            store.get(ARTIFACT)
        else:
            store.copy_to(ARTIFACT, BytesIO(), max_bytes=100)
    assert caught.value is error and body.closed


def test_copy_limit_error_survives_a_close_failure(monkeypatch, caplog):
    store = s3_store()

    class Body(BytesIO):
        def close(self):
            if self.closed:
                return
            super().close()
            raise OSError(PRIVATE)

    body = Body(b"payload")
    monkeypatch.setattr(store._client, "get_object", lambda **kw: {"Body": body})
    with pytest.raises(InvalidInputError):
        store.copy_to(ARTIFACT, BytesIO(), max_bytes=1)
    assert body.closed and PRIVATE not in caplog.text
