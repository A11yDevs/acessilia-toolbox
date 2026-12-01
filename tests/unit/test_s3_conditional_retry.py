from io import BytesIO

import pytest
from botocore.exceptions import ClientError
from tests.fixtures.storage import FakeS3Client

from acessilia_toolbox.core.errors import ConfigurationError, ProviderUnavailableError
from acessilia_toolbox.providers.storage import S3ArtifactStore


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
