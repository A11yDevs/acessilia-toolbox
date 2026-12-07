from io import BytesIO

import pytest
from botocore.exceptions import ClientError, EndpointConnectionError, ReadTimeoutError
from tests.fixtures.storage import FakeS3Client

from acessilia_toolbox.core.errors import (
    ArtifactNotFoundError,
    ConfigurationError,
    ProviderExecutionError,
    ProviderUnavailableError,
    ToolboxError,
)
from acessilia_toolbox.providers.storage import (
    FailoverArtifactStore,
    S3ArtifactStore,
    storage_readiness,
)


class ConflictError(ClientError):
    def __init__(self, code):
        super().__init__({"Error": {"Code": code}}, "PutObject")


def _put(store, streamed, **kwargs):
    return (
        store.put_stream(BytesIO(b"data"), **kwargs) if streamed else store.put(b"data", **kwargs)
    )


@pytest.mark.parametrize("streamed", [False, True])
@pytest.mark.parametrize(
    "codes, expected_calls, success",
    [
        (["ConditionalRequestConflict"], 2, True),
        ([409], 2, True),
        (["409", "409", "409"], 3, False),
        (["AccessDenied"], 1, False),
    ],
)
def test_conditional_write_retries_only_conflicts(
    monkeypatch, codes, expected_calls, success, streamed
):
    class Client(FakeS3Client):
        calls = 0

        def put_object(self, **kwargs):
            self.calls += 1
            if self.calls <= len(codes):
                if hasattr(kwargs["Body"], "read"):
                    kwargs["Body"].read()
                raise ConflictError(codes[self.calls - 1])
            assert kwargs["IfNoneMatch"] == "*"
            return super().put_object(**kwargs)

    monkeypatch.setattr("acessilia_toolbox.providers.storage.time.sleep", lambda _: None)
    store = object.__new__(S3ArtifactStore)
    store.bucket = "test"
    store._client = Client()
    if success:
        ref = _put(store, streamed)
        assert ref.size == 4
        assert store.get(ref.artifact_id) == b"data"
    else:
        expected = ConfigurationError if codes == ["AccessDenied"] else ProviderUnavailableError
        with pytest.raises(expected):
            _put(store, streamed)
    assert store._client.calls == expected_calls


@pytest.mark.parametrize("streamed", [False, True])
@pytest.mark.parametrize("precondition", ["PreconditionFailed", "412", 412])
def test_conflict_then_precondition_returns_winner(monkeypatch, streamed, precondition):
    class Client(FakeS3Client):
        calls = 0

        def put_object(self, **kwargs):
            self.calls += 1
            if self.calls == 1:
                super().put_object(**{**kwargs, "Metadata": {"filename-utf8": "first.pdf"}})
                raise ConflictError("ConditionalRequestConflict")
            raise ConflictError(precondition)

    monkeypatch.setattr("acessilia_toolbox.providers.storage.time.sleep", lambda _: None)
    store = object.__new__(S3ArtifactStore)
    store.bucket = "test"
    store._client = Client()
    assert _put(store, streamed, filename="second.pdf").filename == "first.pdf"
    assert store._client.calls == 2


def _service_error(code, status, action="PutObject"):
    return ClientError(
        {"Error": {"Code": code, "Message": "private backend detail"},
         "ResponseMetadata": {"HTTPStatusCode": status}},
        action,
    )


def _store_with(client):
    store = object.__new__(S3ArtifactStore)
    store.bucket = "test"
    store._client = client
    return store


@pytest.mark.parametrize("streamed", [False, True])
def test_precondition_missing_winner_retries_with_a_rewound_stream(monkeypatch, streamed):
    class Client(FakeS3Client):
        put_calls = 0
        head_calls = 0

        def put_object(self, **kwargs):
            self.put_calls += 1
            body = kwargs["Body"]
            if hasattr(body, "read"):
                assert body.tell() == 0
            if self.put_calls == 1:
                if hasattr(body, "read"):
                    body.read(2)
                raise ConflictError("PreconditionFailed")
            assert kwargs["IfNoneMatch"] == "*"
            return super().put_object(**kwargs)

        def head_object(self, **kwargs):
            self.head_calls += 1
            raise ConflictError("NoSuchKey")

    monkeypatch.setattr("acessilia_toolbox.providers.storage.time.sleep", lambda _: None)
    store = _store_with(Client())

    ref = _put(store, streamed)

    assert ref.size == 4
    assert store.get(ref.artifact_id) == b"data"
    assert store._client.put_calls == 2
    assert store._client.head_calls == 1


@pytest.mark.parametrize("streamed", [False, True])
def test_precondition_missing_winner_exhausts_budget_as_write_unavailable(
    monkeypatch, streamed, caplog,
):
    class Client(FakeS3Client):
        put_calls = 0
        head_calls = 0

        def put_object(self, **kwargs):
            self.put_calls += 1
            if hasattr(kwargs["Body"], "read"):
                assert kwargs["Body"].tell() == 0
            raise ConflictError("PreconditionFailed")

        def head_object(self, **kwargs):
            self.head_calls += 1
            raise ConflictError("NoSuchKey")

    monkeypatch.setattr("acessilia_toolbox.providers.storage.time.sleep", lambda _: None)
    store = _store_with(Client())

    with pytest.raises(ProviderUnavailableError) as caught:
        _put(store, streamed)

    assert caught.value.message == "object storage write failed"
    assert isinstance(caught.value.__cause__, ArtifactNotFoundError)
    assert store._client.put_calls == 3
    assert store._client.head_calls == 3
    classified = [
        record.getMessage()
        for record in caplog.records
        if "object storage write failed" in record.getMessage()
    ]
    assert len(classified) == 1
    assert "kind=precondition" in classified[0]
    assert "PreconditionFailed" in classified[0]


@pytest.mark.parametrize("streamed", [False, True])
@pytest.mark.parametrize("head_error,expected,code", [
    (
        ClientError({"Error": {"Code": "AccessDenied"}}, "HeadObject"),
        ConfigurationError, "configuration_error",
    ),
    (
        ClientError({"Error": {"Code": "InvalidRequest"}}, "HeadObject"),
        ProviderExecutionError, "provider_execution_failed",
    ),
    (
        EndpointConnectionError(endpoint_url="http://private.test"),
        ProviderUnavailableError, "provider_unavailable",
    ),
    (TypeError("private backend detail"), ToolboxError, "internal_error"),
])
def test_post_precondition_lookup_failure_keeps_its_classification(
    monkeypatch, streamed, head_error, expected, code,
):
    class Client(FakeS3Client):
        def put_object(self, **kwargs):
            raise ConflictError("PreconditionFailed")

        def head_object(self, **kwargs):
            raise head_error

    monkeypatch.setattr("acessilia_toolbox.providers.storage.time.sleep", lambda _: None)
    store = _store_with(Client())

    with pytest.raises(expected) as caught:
        _put(store, streamed)

    assert type(caught.value) is expected
    assert caught.value.code == code
    assert caught.value.message == "object storage write failed"
    cause = caught.value
    while cause is not None and cause is not head_error:
        cause = cause.__cause__
    assert cause is head_error
    assert "private backend detail" not in str(caught.value.to_payload())


def test_post_precondition_permanent_failure_never_writes_to_fallback(monkeypatch):
    class Client(FakeS3Client):
        def put_object(self, **kwargs):
            raise ConflictError("PreconditionFailed")

        def head_object(self, **kwargs):
            raise ClientError({"Error": {"Code": "AccessDenied"}}, "HeadObject")

    monkeypatch.setattr("acessilia_toolbox.providers.storage.time.sleep", lambda _: None)
    primary = _store_with(Client())
    backup = FakeS3Client()
    failover = FailoverArtifactStore(
        primary, _store_with(backup), fallback_mode="local"
    )

    with pytest.raises(ConfigurationError):
        failover.put(b"data")

    assert backup.objects == {}


@pytest.mark.parametrize("streamed", [False, True])
@pytest.mark.parametrize("code,status", [
    ("OperationAborted", 409),
    ("ConditionalRequestConflict", 409),
    ("UnknownConflict", 409),
    (409, 409),
])
def test_conflicting_conditional_writes_retry_within_the_budget(
    monkeypatch, streamed, code, status,
):
    class Client(FakeS3Client):
        put_calls = 0

        def put_object(self, **kwargs):
            self.put_calls += 1
            body = kwargs["Body"]
            if hasattr(body, "read"):
                assert body.tell() == 0
            if self.put_calls == 1:
                if hasattr(body, "read"):
                    body.read(2)
                raise _service_error(code, status)
            return super().put_object(**kwargs)

    monkeypatch.setattr("acessilia_toolbox.providers.storage.time.sleep", lambda _: None)
    store = _store_with(Client())

    ref = _put(store, streamed)

    assert ref.size == 4
    assert store.get(ref.artifact_id) == b"data"
    assert store._client.put_calls == 2


@pytest.mark.parametrize("streamed", [False, True])
def test_operation_aborted_exhausts_the_budget_as_availability(
    monkeypatch, streamed, caplog,
):
    class Client(FakeS3Client):
        put_calls = 0

        def put_object(self, **kwargs):
            self.put_calls += 1
            if hasattr(kwargs["Body"], "read"):
                assert kwargs["Body"].tell() == 0
            raise _service_error("OperationAborted", 409)

    monkeypatch.setattr("acessilia_toolbox.providers.storage.time.sleep", lambda _: None)
    store = _store_with(Client())

    with pytest.raises(ProviderUnavailableError) as caught:
        _put(store, streamed)

    assert caught.value.message == "object storage write failed"
    assert store._client.put_calls == 3
    assert "kind=conflict" in caplog.text and "OperationAborted" in caplog.text
    assert "private backend detail" not in caplog.text


@pytest.mark.parametrize("streamed", [False, True])
def test_unknown_code_with_412_returns_the_first_publisher(monkeypatch, streamed):
    class Client(FakeS3Client):
        def put_object(self, **kwargs):
            # The first publisher stored the object, then the conditional
            # response arrived with a backend-specific code and HTTP 412.
            super().put_object(**kwargs)
            raise _service_error("BackendSpecificWinner", 412)

    monkeypatch.setattr("acessilia_toolbox.providers.storage.time.sleep", lambda _: None)
    store = _store_with(Client())

    ref = _put(store, streamed, filename="second.txt")

    assert ref.filename == "second.txt"


def test_readiness_post_precondition_lookup_timeout_logs_the_driver_once(
    monkeypatch, caplog,
):
    class Client(FakeS3Client):
        def head_bucket(self, **kwargs):
            return {}

        def put_object(self, **kwargs):
            raise ConflictError("PreconditionFailed")

        def head_object(self, **kwargs):
            raise ReadTimeoutError(endpoint_url="http://private.test")

    store = _store_with(Client())

    observation = storage_readiness(store)

    assert observation.ready is False
    assert observation._fallback_eligible is True
    classified = [
        record.getMessage()
        for record in caplog.records
        if "kind=" in record.getMessage()
    ]
    assert len(classified) == 1
    assert "object storage lookup failed" in classified[0]
    assert "kind=timeout" in classified[0]
    assert "kind=internal" not in caplog.text
    assert "private.test" not in caplog.text


def test_standalone_readiness_logs_an_exhausted_conditional_race_once(
    monkeypatch, caplog,
):
    class Client(FakeS3Client):
        put_calls = 0
        head_calls = 0

        def head_bucket(self, **kwargs):
            return {}

        def put_object(self, **kwargs):
            self.put_calls += 1
            raise _service_error("PreconditionFailed", 412)

        def head_object(self, **kwargs):
            self.head_calls += 1
            raise _service_error("NoSuchKey", 404, "HeadObject")

    monkeypatch.setattr("acessilia_toolbox.providers.storage.time.sleep", lambda _: None)
    store = _store_with(Client())

    observation = storage_readiness(store)

    assert observation.ready is False
    assert observation.unavailability_code == "write_unavailable"
    assert observation._fallback_eligible is True
    assert store._client.put_calls == 3
    assert store._client.head_calls == 3
    classified = [
        record.getMessage()
        for record in caplog.records
        if "object storage " in record.getMessage()
    ]
    assert len(classified) == 1
    assert "object storage write failed" in classified[0]
    assert "kind=precondition" in classified[0]
    assert "PreconditionFailed" in classified[0]
    assert not any(record.exc_info for record in caplog.records)
    assert "private backend detail" not in caplog.text
