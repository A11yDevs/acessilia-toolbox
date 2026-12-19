"""Real Botocore failures and failover behavior, without an external S3 service."""

from __future__ import annotations

import asyncio
from io import BytesIO
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import boto3
import pytest
from botocore import exceptions as sdk
from botocore.response import StreamingBody
from botocore.stub import Stubber
from tests.fixtures.storage import s3_store
from urllib3.exceptions import ReadTimeoutError as UrllibReadTimeout

from acessilia_toolbox.core.errors import (
    ArtifactNotFoundError,
    ConfigurationError,
    InvalidInputError,
    ProviderExecutionError,
    ProviderUnavailableError,
    ToolboxError,
)
from acessilia_toolbox.core.fingerprint import fingerprint_bytes
from acessilia_toolbox.providers.s3_errors import classify
from acessilia_toolbox.providers.storage import FailoverArtifactStore, FilesystemArtifactStore

PRIVATE = "PRIVATE_STORAGE_MARKER https://access:secret@private.test/bucket"
ARTIFACT = fingerprint_bytes(b"payload")
ACTIONS = ["put", "put_stream", "get", "copy_to", "stat", "exists"]


def invoke(store: Any, action: str, artifact_id: str = ARTIFACT) -> Any:
    if action == "put":
        return store.put(b"payload")
    if action == "put_stream":
        return store.put_stream(BytesIO(b"payload"))
    if action == "copy_to":
        destination = BytesIO()
        store.copy_to(artifact_id, destination, max_bytes=100)
        return destination.getvalue()
    return getattr(store, action)(artifact_id)


def driver_method(action: str) -> str:
    return (
        "put_object"
        if action.startswith("put")
        else ("head_object" if action in {"stat", "exists"} else "get_object")
    )


def service_error(code: str, status: int) -> sdk.ClientError:
    return sdk.ClientError(
        {
            "Error": {"Code": code, "Message": PRIVATE},
            "ResponseMetadata": {"HTTPStatusCode": status, "RequestId": PRIVATE},
        },
        "StorageOperation",
    )


@pytest.mark.parametrize("action", ACTIONS)
@pytest.mark.parametrize(
    "code,status,expected",
    [
        ("AccessDenied", 403, ConfigurationError),
        ("NoSuchBucket", 404, ConfigurationError),
        ("InvalidAccessKeyId", 403, ConfigurationError),
        ("SignatureDoesNotMatch", 403, ConfigurationError),
        ("ExpiredToken", 400, ConfigurationError),
        ("AuthorizationHeaderMalformed", 400, ConfigurationError),
        ("SlowDown", 503, ProviderUnavailableError),
        ("ThrottlingException", 400, ProviderUnavailableError),
        ("UnknownRateLimit", 429, ProviderUnavailableError),
        ("RequestTimeout", 400, ProviderUnavailableError),
        ("InternalError", 500, ProviderUnavailableError),
        ("UnknownServiceFailure", 502, ProviderUnavailableError),
        ("InvalidRequest", 400, ProviderExecutionError),
        ("InvalidArgument", 400, ProviderExecutionError),
        ("BadDigest", 400, ProviderExecutionError),
        ("UnknownRejection", 400, ProviderExecutionError),
        # Known permanent codes win over contradictory generic HTTP status.
        ("AccessDenied", 503, ConfigurationError),
        ("InvalidRequest", 500, ProviderExecutionError),
        ("InvalidRequest", 429, ProviderExecutionError),
        ("403", 403, ConfigurationError),
        ("UnknownDenied", 403, ConfigurationError),
    ],
)
def test_service_classification_preserves_safe_public_errors_and_causes(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    action: str,
    code: str,
    status: int,
    expected: type[ToolboxError],
) -> None:
    store = s3_store()
    error = service_error(code, status)
    method = Mock(side_effect=error)
    monkeypatch.setattr(store._client, driver_method(action), method)
    with pytest.raises(expected) as caught:
        invoke(store, action)
    assert caught.value.__cause__ is error
    assert method.call_count == 1
    assert PRIVATE not in str(caught.value.to_payload()) and PRIVATE not in caplog.text
    assert not any(record.exc_info for record in caplog.records)


@pytest.mark.parametrize("action", ACTIONS)
@pytest.mark.parametrize(
    "error,expected",
    [
        (sdk.EndpointConnectionError(endpoint_url=PRIVATE), ProviderUnavailableError),
        (sdk.ConnectionClosedError(endpoint_url=PRIVATE), ProviderUnavailableError),
        (sdk.ConnectTimeoutError(endpoint_url=PRIVATE), ProviderUnavailableError),
        (sdk.ReadTimeoutError(endpoint_url=PRIVATE), ProviderUnavailableError),
        (sdk.ProxyConnectionError(proxy_url=PRIVATE), ProviderUnavailableError),
        (sdk.ResponseStreamingError(error=PRIVATE), ProviderUnavailableError),
        (sdk.IncompleteReadError(actual_bytes=1, expected_bytes=9), ProviderUnavailableError),
        (sdk.NoCredentialsError(), ConfigurationError),
        (sdk.PartialCredentialsError(provider=PRIVATE, cred_var="secret"), ConfigurationError),
        (sdk.CredentialRetrievalError(provider=PRIVATE, error_msg=PRIVATE), ConfigurationError),
        (sdk.ParamValidationError(report=PRIVATE), ConfigurationError),
        (sdk.SSLError(endpoint_url=PRIVATE, error=PRIVATE), ConfigurationError),
        (sdk.HTTPClientError(error=PRIVATE), ToolboxError),
        (
            sdk.ChecksumError(
                checksum_type="sha256", expected_checksum=PRIVATE, actual_checksum=PRIVATE
            ),
            ToolboxError,
        ),
        (TypeError(PRIVATE), ToolboxError),
        (ValueError(PRIVATE), ToolboxError),
        (OSError(PRIVATE), ToolboxError),
    ],
)
def test_client_exception_classes_are_not_all_outages(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    action: str,
    error: Exception,
    expected: type[ToolboxError],
) -> None:
    store = s3_store()
    monkeypatch.setattr(store._client, driver_method(action), Mock(side_effect=error))
    with pytest.raises(expected) as caught:
        invoke(store, action)
    assert type(caught.value) is expected
    assert caught.value.__cause__ is error
    assert PRIVATE not in str(caught.value.to_payload()) and PRIVATE not in caplog.text


@pytest.mark.parametrize("action", ACTIONS)
@pytest.mark.parametrize("fake_code", ["NoSuchKey", "PreconditionFailed", "SlowDown"])
def test_programming_error_with_response_shaped_attributes_cannot_be_hidden(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    action: str,
    fake_code: str,
) -> None:
    primary = s3_store()
    fallback = FilesystemArtifactStore(tmp_path)
    fallback.put(b"payload")  # A read fallback would otherwise appear successful.
    error = TypeError(PRIVATE)
    error.response = {"Error": {"Code": fake_code}}  # type: ignore[attr-defined]
    monkeypatch.setattr(primary._client, driver_method(action), Mock(side_effect=error))
    backup = Mock(wraps=fallback)
    effective = FailoverArtifactStore(primary, backup, fallback_mode="local")
    with pytest.raises(ToolboxError) as caught:
        invoke(effective, action)
    assert type(caught.value) is ToolboxError and caught.value.__cause__ is error
    assert caught.value.code == "internal_error" and caught.value.http_status == 500
    assert backup.mock_calls == []


@pytest.mark.parametrize("action", ACTIONS)
def test_recognized_communication_failure_can_use_existing_fallback_policy(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    action: str,
) -> None:
    primary = s3_store()
    fallback = FilesystemArtifactStore(tmp_path)
    fallback.put(b"payload")
    error = sdk.EndpointConnectionError(endpoint_url=PRIVATE)
    monkeypatch.setattr(primary._client, driver_method(action), Mock(side_effect=error))
    result = invoke(FailoverArtifactStore(primary, fallback, fallback_mode="local"), action)
    if action.startswith("put") or action == "stat":
        assert result.storage_backend == "filesystem"
    else:
        assert result == (True if action == "exists" else b"payload")


@pytest.mark.parametrize("action", ["get", "copy_to", "stat", "exists"])
def test_invalid_identifier_is_rejected_before_calling_s3(action: str) -> None:
    store = s3_store()
    store._client = Mock()
    with pytest.raises(InvalidInputError, match="invalid SHA-256"):
        invoke(store, action, "not-a-digest")
    assert store._client.mock_calls == []


@pytest.mark.parametrize("action", ACTIONS)
@pytest.mark.parametrize("kind", [KeyboardInterrupt, SystemExit, asyncio.CancelledError])
def test_driver_control_exceptions_are_not_normalized_or_failed_over(
    monkeypatch: pytest.MonkeyPatch,
    action: str,
    kind: type[BaseException],
) -> None:
    primary = s3_store()
    error = kind()
    monkeypatch.setattr(primary._client, driver_method(action), Mock(side_effect=error))
    backup = Mock()
    with pytest.raises(kind) as caught:
        invoke(FailoverArtifactStore(primary, backup, fallback_mode="local"), action)
    assert caught.value is error and backup.mock_calls == []


@pytest.mark.parametrize("code,status,kind,expected", [
    ("OperationAborted", 409, "conflict", ProviderUnavailableError),
    ("ConditionalRequestConflict", 409, "conflict", ProviderUnavailableError),
    ("UnknownConflict", 409, "conflict", ProviderUnavailableError),
    ("PreconditionFailed", 412, "precondition", ProviderUnavailableError),
    ("UnknownPrecondition", 412, "precondition", ProviderUnavailableError),
    # Known permanent service codes keep precedence over conditional statuses.
    ("AccessDenied", 409, "configuration", ConfigurationError),
    ("AccessDenied", 412, "configuration", ConfigurationError),
    ("InvalidRequest", 409, "invalid_request", ProviderExecutionError),
    ("InvalidRequest", 412, "invalid_request", ProviderExecutionError),
])
def test_conditional_codes_and_statuses_share_one_interpretation(
    code: str, status: int, kind: str, expected: type[ToolboxError],
) -> None:
    failure = classify(service_error(code, status))
    assert (failure.kind, failure.error_type) == (kind, expected)


@pytest.mark.parametrize(
    "code,status",
    [
        ("404", 404),
        ("NotFound", 404),
        ("NoSuchKey", 404),
        ("UnknownNotFound", 404),
    ],
)
def test_generic_404_is_a_bucket_configuration_problem_only_for_bucket_checks(
    code: str, status: int,
) -> None:
    error = service_error(code, status)
    object_lookup = classify(error)
    bucket_check = classify(error, bucket_check=True)
    assert (object_lookup.kind, object_lookup.error_type) == (
        "service_rejected", ProviderExecutionError,
    )
    assert (bucket_check.kind, bucket_check.error_type) == (
        "configuration", ConfigurationError,
    )


def test_stubber_generated_service_exception_and_actual_missing_subclass() -> None:
    store = s3_store()
    store._client = boto3.client(
        "s3",
        endpoint_url="http://127.0.0.1:1",
        region_name="us-east-1",
        aws_access_key_id="test",
        aws_secret_access_key="test",
    )
    with Stubber(store._client) as stubber:
        stubber.add_client_error(
            "head_object",
            service_error_code="NoSuchBucket",
            http_status_code=404,
            service_message=PRIVATE,
        )
        with pytest.raises(ConfigurationError):
            store.stat(ARTIFACT)
        stubber.assert_no_pending_responses()
    missing = store._client.exceptions.NoSuchKey({"Error": {"Code": "NoSuchKey"}}, "GetObject")
    assert isinstance(missing, sdk.ClientError)
    store._client = Mock(get_object=Mock(side_effect=missing))
    with pytest.raises(ArtifactNotFoundError):
        store.get(ARTIFACT)


@pytest.mark.parametrize("action", ["get", "copy_to"])
@pytest.mark.parametrize("timeout", [False, True])
def test_actual_streaming_body_translates_transport_errors_and_closes(
    monkeypatch: pytest.MonkeyPatch,
    action: str,
    timeout: bool,
) -> None:
    class Raw(BytesIO):
        def read(self, *args: Any) -> bytes:
            if timeout:
                raise UrllibReadTimeout(None, PRIVATE, PRIVATE)
            return super().read(*args)

    raw = Raw(b"short")
    body = StreamingBody(raw, 100)  # Also exercise real IncompleteReadError.
    store = s3_store()
    monkeypatch.setattr(store._client, "get_object", lambda **kw: {"Body": body})
    with pytest.raises(ProviderUnavailableError) as caught:
        invoke(store, action)
    assert isinstance(
        caught.value.__cause__, sdk.ReadTimeoutError if timeout else sdk.IncompleteReadError
    )
    assert raw.closed


def test_local_destination_error_does_not_trigger_an_s3_read_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    primary = s3_store()
    ref = primary.put(b"payload")
    error = OSError(28, PRIVATE)

    class FullDisk(BytesIO):
        def write(self, value: bytes) -> int:
            raise error

    backup = Mock()
    with pytest.raises(ToolboxError) as caught:
        FailoverArtifactStore(primary, backup).copy_to(ref.artifact_id, FullDisk(), max_bytes=100)
    assert type(caught.value) is ToolboxError and caught.value.__cause__ is error
    assert caught.value.code == "internal_error" and caught.value.http_status == 500
    assert backup.mock_calls == []


@pytest.mark.parametrize("head", [{"ContentLength": PRIVATE}, {"Metadata": PRIVATE}])
def test_malformed_head_metadata_is_a_safe_internal_failure_without_fallback(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    head: dict[str, Any],
) -> None:
    primary = s3_store()
    monkeypatch.setattr(primary._client, "head_object", lambda **kw: head)
    backup = Mock()
    with pytest.raises(ToolboxError) as caught:
        FailoverArtifactStore(primary, backup).stat(ARTIFACT)
    assert type(caught.value) is ToolboxError
    assert caught.value.code == "internal_error" and caught.value.http_status == 500
    assert PRIVATE not in str(caught.value.to_payload()) and PRIVATE not in caplog.text
    assert not any(record.exc_info for record in caplog.records)
    assert backup.mock_calls == []
