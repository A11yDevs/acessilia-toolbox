"""S3 permissions and probe counters without an external service."""

from acessilia_toolbox.providers.storage import S3ArtifactStore
from tests.unit.test_artifact_storage import FakeS3Client


class PermissionS3(FakeS3Client):
    def __init__(self):
        super().__init__()
        self.writable = True
        self.head_calls = 0
        self.put_calls = 0

    def head_bucket(self, **kwargs):
        self.head_calls += 1
        if not self.available:
            raise ConnectionError("MinIO offline")
        return {}

    def put_object(self, **kwargs):
        self.put_calls += 1
        if not self.writable:
            error = Exception("read-only policy")
            error.response = {"Error": {"Code": "AccessDenied"}}
            raise error
        if kwargs.get("IfNoneMatch") == "*" and kwargs["Key"] in self.objects:
            error = Exception("already exists")
            error.response = {"Error": {"Code": "PreconditionFailed"}}
            raise error
        return super().put_object(**kwargs)


def s3_store():
    store = object.__new__(S3ArtifactStore)
    store.bucket = "fixture"
    store._client = PermissionS3()
    return store
