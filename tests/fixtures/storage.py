"""S3 permissions and probe counters without an external service."""

from io import BytesIO

from botocore.exceptions import ClientError

from acessilia_toolbox.providers.storage import S3ArtifactStore


class FakeS3Client:
    def __init__(self) -> None:
        self.available = True
        self.objects: dict[str, tuple[bytes, str, dict[str, str]]] = {}

    def put_object(self, **kwargs: object) -> None:
        if not self.available:
            raise ConnectionError("MinIO offline")
        body = kwargs["Body"]
        content = body.read() if hasattr(body, "read") else bytes(body)
        self.objects[str(kwargs["Key"])] = (
            content,
            str(kwargs["ContentType"]),
            dict(kwargs["Metadata"]),
        )

    def get_object(self, **kwargs: object) -> dict[str, object]:
        if not self.available:
            raise ConnectionError("MinIO offline")
        key = str(kwargs["Key"])
        if key not in self.objects:
            raise MissingObjectError()
        return {"Body": ByteBody(self.objects[key][0])}

    def head_object(self, **kwargs: object) -> dict[str, object]:
        if not self.available:
            raise ConnectionError("MinIO offline")
        key = str(kwargs["Key"])
        if key not in self.objects:
            raise MissingObjectError()
        payload, media_type, metadata = self.objects[key]
        return {
            "ContentLength": len(payload),
            "ContentType": media_type,
            "Metadata": metadata,
        }


class MissingObjectError(ClientError):
    def __init__(self) -> None:
        super().__init__({"Error": {"Code": "NoSuchKey"}}, "GetObject")


class ByteBody:
    def __init__(self, payload: bytes) -> None:
        self.payload = BytesIO(payload)

    def read(self, size: int = -1) -> bytes:
        return self.payload.read(size)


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
            raise ClientError({"Error": {"Code": "AccessDenied"}}, "PutObject")
        if kwargs.get("IfNoneMatch") == "*" and kwargs["Key"] in self.objects:
            raise ClientError({"Error": {"Code": "PreconditionFailed"}}, "PutObject")
        return super().put_object(**kwargs)


def s3_store():
    store = object.__new__(S3ArtifactStore)
    store.bucket = "fixture"
    store._client = PermissionS3()
    return store
