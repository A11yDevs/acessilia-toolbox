"""Artifact storage adapters.

The filesystem backend needs no extra dependency and doubles as the default for
local runs. S3/MinIO is optional and only imported when configured, keeping the
core install light.
"""

from __future__ import annotations

import errno
import json
import logging
import os
import shutil
import tempfile
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path
from typing import Any, BinaryIO, NoReturn, TypeVar, cast
from urllib.parse import quote, unquote

from acessilia_toolbox.core.artifact import ArtifactRef, ArtifactStore, shards
from acessilia_toolbox.core.errors import (
    ArtifactNotFoundError,
    ConfigurationError,
    InvalidInputError,
    ProviderUnavailableError,
    ToolboxError,
)
from acessilia_toolbox.core.fingerprint import fingerprint_bytes, fingerprint_stream
from acessilia_toolbox.core.input_memory import check_in_memory_size, read_in_memory
from acessilia_toolbox.core.provider import ProviderDescriptor
from acessilia_toolbox.providers.s3_errors import (
    DIAGNOSTIC_CODES,
    MISSING_CODES,
    S3Failure,
    classify,
    error_fields,
    is_service_error,
)

METADATA_SUFFIX = ".meta.json"
LOG = logging.getLogger(__name__)
T = TypeVar("T")
_STORAGE_READY_CACHE_TTL_SECONDS = 5.0
_STORAGE_READY_LOCK = threading.RLock()
_monotonic = time.monotonic
FALLBACK_MODES = frozenset({"disabled", "local", "shared"})
# Expected storage failures; invalid descriptors/arguments and programming errors propagate.
_FILESYSTEM_WRITE_UNAVAILABLE = frozenset({
    errno.EACCES, errno.EPERM, errno.EROFS, errno.ENOSPC, errno.EDQUOT,
    errno.EIO, errno.ESTALE, errno.ENODEV, errno.ENXIO, errno.ENOENT, errno.ENOTDIR,
    errno.ETIMEDOUT, errno.EMFILE, errno.ENFILE,
    errno.EFBIG,
    # Exclusive publication requires working link/lock/rename primitives.
    errno.ENOTSUP, errno.EOPNOTSUPP, errno.ENOSYS, errno.ENOLCK,
})
# Feature/operation restrictions may permit lock + atomic rename instead.
_HARD_LINK_FALLBACK_ERRORS = frozenset({
    errno.ENOTSUP, errno.EOPNOTSUPP, errno.ENOSYS, errno.EXDEV, errno.EPERM,
})


def _filesystem_write_unavailable(exc: BaseException) -> bool:
    """One write-eligibility predicate for publication and readiness.

    ``PermissionError``/``TimeoutError`` are recognized even without an errno,
    matching the errors the write path actually encounters. Other ``OSError``
    instances are eligible only for the documented errno set.
    """
    return isinstance(exc, (PermissionError, TimeoutError)) or (
        isinstance(exc, OSError) and exc.errno in _FILESYSTEM_WRITE_UNAVAILABLE
    )


@dataclass(frozen=True)
class StorageReadiness:
    """One cached write evaluation; it makes no claim about artifact reads."""

    ready: bool
    write_backend: str | None = None
    fallback_mode: str | None = None
    unavailability_code: str | None = None
    # Internal cached policy only; not part of StorageReadinessDetails on the wire.
    _fallback_eligible: bool = False


_STORAGE_READY_CACHE: dict[int, tuple[object, float, StorageReadiness]] = {}


def _copy_bounded(source: BinaryIO, destination: BinaryIO, max_bytes: int) -> None:
    total = 0
    while chunk := source.read(1024 * 1024):
        total += len(chunk)
        if total > max_bytes:
            raise InvalidInputError(f"artifact exceeds {max_bytes} bytes")
        destination.write(chunk)


def _atomic_write(target: Path, payload: bytes, *, exclusive: bool = False) -> None:
    fd, name = tempfile.mkstemp(dir=target.parent, prefix=f".{target.name}.")
    temporary = Path(name)
    try:
        try:
            # Keep raw-descriptor ownership even when fdopen fails to construct.
            with os.fdopen(fd, "wb", closefd=False) as stream:
                stream.write(payload)
                stream.flush()
                os.fsync(stream.fileno())
        finally:
            os.close(fd)
        if exclusive:
            try:
                os.link(temporary, target)
            except FileExistsError:
                pass
            except OSError as exc:
                if exc.errno not in _HARD_LINK_FALLBACK_ERRORS:
                    raise
                # Keep the lock file: unlinking it could let concurrent writers
                # lock different inodes. Closing it releases the advisory lock.
                try:
                    import fcntl
                except ImportError as import_error:
                    LOG.warning("filesystem metadata lock support unavailable", exc_info=True)
                    raise ProviderUnavailableError(
                        "filesystem metadata publication requires hard links or "
                        "shared advisory locks and atomic rename"
                    ) from import_error
                with target.with_name(target.name + ".lock").open("a+b") as lock:
                    fcntl.flock(lock, fcntl.LOCK_EX)
                    if not target.exists():
                        temporary.replace(target)
        else:
            temporary.replace(target)
    finally:
        temporary.unlink(missing_ok=True)


class FilesystemArtifactStore:
    """Content-addressable store on a local or mounted filesystem."""

    backend = "filesystem"

    def __init__(self, root: Path) -> None:
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)

    def put(
        self,
        payload: bytes,
        *,
        media_type: str = "application/octet-stream",
        filename: str | None = None,
    ) -> ArtifactRef:
        return self.put_stream(BytesIO(payload), media_type=media_type, filename=filename)

    def put_stream(
        self, stream: BinaryIO, *, media_type: str = "application/octet-stream",
        filename: str | None = None,
    ) -> ArtifactRef:
        # Initial input validation/hashing is separate from backend publication;
        # input I/O failures here retain their existing classification.
        stream.seek(0)
        artifact_id = fingerprint_stream(stream)
        size = stream.tell()
        try:
            return self._publish(
                stream, artifact_id, size, media_type=media_type, filename=filename
            )
        except OSError as exc:
            if not _filesystem_write_unavailable(exc):
                raise
            LOG.warning("filesystem artifact write unavailable", exc_info=True)
            raise ProviderUnavailableError("filesystem artifact storage is unavailable") from exc

    def _publish(
        self, stream: BinaryIO, artifact_id: str, size: int, *,
        media_type: str, filename: str | None,
    ) -> ArtifactRef:
        """Publish one object and its metadata without rolling back shared content."""
        target = self._path(artifact_id)
        target.parent.mkdir(parents=True, exist_ok=True)
        valid = False
        if target.exists():
            with target.open("rb") as existing:
                valid = fingerprint_stream(existing) == artifact_id
        if not valid:
            fd, name = tempfile.mkstemp(dir=target.parent, prefix=f".{target.name}.")
            temporary = Path(name)
            try:
                try:
                    with os.fdopen(fd, "wb", closefd=False) as out:
                        stream.seek(0)
                        shutil.copyfileobj(stream, out, length=1024 * 1024)
                        out.flush()
                        os.fsync(out.fileno())
                finally:
                    os.close(fd)
                temporary.replace(target)
            finally:
                temporary.unlink(missing_ok=True)
        ref = ArtifactRef(artifact_id=artifact_id, media_type=media_type, size=size,
                          uri=target.as_uri(), storage_backend=self.backend, filename=filename)
        _atomic_write(target.with_suffix(target.suffix + METADATA_SUFFIX),
                      ref.model_dump_json().encode("utf-8"), exclusive=True)
        return self.stat(artifact_id)

    def copy_to(self, artifact_id: str, destination: BinaryIO, *, max_bytes: int) -> None:
        target = self._path(artifact_id)
        if not target.is_file():
            raise ArtifactNotFoundError(f"unknown artifact {artifact_id}", artifact_id=artifact_id)
        with target.open("rb") as source:
            _copy_bounded(source, destination, max_bytes)

    def get(self, artifact_id: str) -> bytes:
        target = self._path(artifact_id)
        if not target.is_file():
            raise ArtifactNotFoundError(f"unknown artifact {artifact_id}", artifact_id=artifact_id)
        return target.read_bytes()

    def exists(self, artifact_id: str) -> bool:
        return self._path(artifact_id).is_file()

    def stat(self, artifact_id: str) -> ArtifactRef:
        target = self._path(artifact_id)
        if not target.is_file():
            raise ArtifactNotFoundError(f"unknown artifact {artifact_id}", artifact_id=artifact_id)
        metadata = target.with_suffix(target.suffix + METADATA_SUFFIX)
        if metadata.is_file():
            return ArtifactRef.model_validate_json(metadata.read_text(encoding="utf-8"))
        return ArtifactRef(
            artifact_id=artifact_id,
            size=target.stat().st_size,
            uri=target.as_uri(),
            storage_backend=self.backend,
        )

    def _path(self, artifact_id: str) -> Path:
        first, second, digest = shards(artifact_id)
        target = (self.root / first / second / digest).resolve()
        if not target.is_relative_to(self.root.resolve()):
            raise ConfigurationError("artifact path escapes storage root")
        return target


class S3ArtifactStore:
    """MinIO/S3 store. Requires the optional `storage` extra."""

    backend = "s3"

    def __init__(self, descriptor: ProviderDescriptor) -> None:
        try:
            import boto3
            from botocore.config import Config
        except ImportError as exc:
            raise ConfigurationError(
                "S3 storage requires the 'storage' extra: pip install 'acessilia-toolbox[storage]'",
                provider=descriptor.id,
            ) from exc

        config = descriptor.config
        self.bucket = str(config.get("bucket") or "acessilia")
        self._client = boto3.client(
            "s3",
            endpoint_url=descriptor.endpoint,
            aws_access_key_id=config.get("access_key"),
            aws_secret_access_key=config.get("secret_key"),
            region_name=config.get("region", "us-east-1"),
            # Keep outages below the API client's timeout so failover can run.
            # Explicit total attempts also prevents AWS retry environment settings
            # from extending the wait for an unavailable primary.
            config=Config(
                connect_timeout=3,
                read_timeout=5,
                retries={"total_max_attempts": 1, "mode": "standard"},
            ),
        )

    def put(
        self,
        payload: bytes,
        *,
        media_type: str = "application/octet-stream",
        filename: str | None = None,
    ) -> ArtifactRef:
        return self._put(payload, fingerprint_bytes(payload), len(payload), media_type, filename)

    def put_stream(
        self, stream: BinaryIO, *, media_type: str = "application/octet-stream",
        filename: str | None = None,
    ) -> ArtifactRef:
        stream.seek(0)
        artifact_id = fingerprint_stream(stream)
        return self._put(stream, artifact_id, stream.tell(), media_type, filename)

    def _put(
        self, payload: bytes | BinaryIO, artifact_id: str, size: int,
        media_type: str, filename: str | None,
    ) -> ArtifactRef:
        key = self._key(artifact_id)
        metadata = {"filename-utf8": quote(filename, safe="")} if filename else {}
        for attempt in range(3):
            try:
                if not isinstance(payload, bytes):
                    payload.seek(0)
                self._client.put_object(
                    Bucket=self.bucket,
                    Key=key,
                    Body=payload,
                    ContentType=media_type,
                    Metadata=metadata,
                    IfNoneMatch="*",
                    **({"ContentLength": size} if not isinstance(payload, bytes) else {}),
                )
                break
            except Exception as exc:
                if not is_service_error(exc):
                    raise self._failure(exc, "write") from exc
                classified = classify(exc)
                if classified.kind == "precondition":
                    # Another publisher won the conditional write. Return its
                    # metadata; if it disappeared in between, keep the bounded
                    # publication race inside the write context.
                    try:
                        return self.stat(artifact_id)
                    except ArtifactNotFoundError as missing:
                        if attempt < 2:
                            continue
                        # The bounded race is exhausted: keep the write error,
                        # but leave one sanitized diagnostic for readiness.
                        self._log_failure(exc, "write", classified)
                        raise ProviderUnavailableError(
                            "object storage write failed"
                        ) from missing
                    except ProviderUnavailableError as unavailable:
                        raise ProviderUnavailableError(
                            "object storage write failed"
                        ) from unavailable
                    except ToolboxError as permanent:
                        # Preserve configuration/rejection/internal
                        # classification, but describe the attempted write.
                        raise type(permanent)("object storage write failed") from permanent
                if classified.kind == "conflict" and attempt < 2:
                    time.sleep(0.05 * (attempt + 1))
                    continue
                raise self._failure(exc, "write", classified) from exc
        return ArtifactRef(
            artifact_id=artifact_id,
            media_type=media_type,
            size=size,
            uri=f"s3://{self.bucket}/{key}",
            storage_backend=self.backend,
            filename=filename,
        )

    def copy_to(self, artifact_id: str, destination: BinaryIO, *, max_bytes: int) -> None:
        key = self._key(artifact_id)
        try:
            response = self._client.get_object(Bucket=self.bucket, Key=key)
            with self._response_body(response["Body"]) as source:
                _copy_bounded(source, destination, max_bytes)
        except InvalidInputError:
            raise
        except Exception as exc:
            self._raise_read_error(exc, artifact_id)

    def get(self, artifact_id: str) -> bytes:
        key = self._key(artifact_id)
        try:
            response = self._client.get_object(Bucket=self.bucket, Key=key)
            with self._response_body(response["Body"]) as source:
                body: bytes = source.read()
        except Exception as exc:
            self._raise_read_error(exc, artifact_id)
        return body

    def exists(self, artifact_id: str) -> bool:
        key = self._key(artifact_id)
        try:
            self._client.head_object(Bucket=self.bucket, Key=key)
        except Exception as exc:
            if self._is_missing(exc):
                return False
            raise self._failure(exc, "lookup") from exc
        return True

    def stat(self, artifact_id: str) -> ArtifactRef:
        key = self._key(artifact_id)
        try:
            head: dict[str, Any] = self._client.head_object(
                Bucket=self.bucket, Key=key
            )
            return ArtifactRef(
                artifact_id=artifact_id,
                media_type=head.get("ContentType", "application/octet-stream"),
                size=int(head.get("ContentLength", 0)),
                uri=f"s3://{self.bucket}/{key}",
                storage_backend=self.backend,
                filename=(
                    unquote(head["Metadata"]["filename-utf8"])
                    if "filename-utf8" in (head.get("Metadata") or {})
                    else (head.get("Metadata") or {}).get("filename")
                ),
            )
        except Exception as exc:
            self._raise_read_error(exc, artifact_id, operation="lookup")

    def _key(self, artifact_id: str) -> str:
        return "objects/" + "/".join(shards(artifact_id))

    @classmethod
    def _is_missing(cls, exc: Exception) -> bool:
        if not is_service_error(exc):
            return False
        code, _ = error_fields(exc)
        return code in MISSING_CODES

    @classmethod
    def _log_failure(
        cls, exc: Exception, operation: str, classified: S3Failure | None = None,
        *, bucket_check: bool = False,
    ) -> None:
        # Never copy driver text/tracebacks, even when the cause remains chained.
        if classified is None:
            classified = classify(exc, bucket_check=bucket_check)
        code, status = error_fields(exc) if is_service_error(exc) else (None, None)
        safe_code = code if code in DIAGNOSTIC_CODES else "unclassified"
        LOG.warning(
            "object storage %s failed (%s; kind=%s; code=%s; status=%s)",
            operation, type(exc).__name__, classified.kind, safe_code,
            status if status is not None else "unknown",
        )

    @classmethod
    def _failure(
        cls, exc: Exception, operation: str, classified: S3Failure | None = None,
        *, bucket_check: bool = False,
    ) -> ToolboxError:
        if classified is None:
            classified = classify(exc, bucket_check=bucket_check)
        cls._log_failure(exc, operation, classified)
        return classified.error_type(f"object storage {operation} failed")

    @contextmanager
    def _response_body(self, source: Any) -> Iterator[Any]:
        """Close owned response bodies without hiding the primary failure."""
        failed = False
        try:
            yield source
        except BaseException:
            failed = True
            raise
        finally:
            close = getattr(source, "close", None)
            if callable(close):
                try:
                    close()
                except Exception as exc:
                    if not failed:
                        raise
                    self._log_failure(exc, "close")

    @classmethod
    def _raise_read_error(
        cls, exc: Exception, artifact_id: str, *, operation: str = "read",
    ) -> NoReturn:
        if cls._is_missing(exc):
            raise ArtifactNotFoundError(
                f"unknown artifact {artifact_id}", artifact_id=artifact_id
            ) from exc
        raise cls._failure(exc, operation) from exc


class FailoverArtifactStore:
    """Read from either backend; fallback writes require an explicit policy.

    ``shared`` declares a backup visible to every replica. ``local`` is for
    single-instance deployments and offers no cross-host availability.
    ``disabled`` propagates primary write failures but still serves backup reads
    for missing objects and classified availability failures; permanent
    configuration, rejection and internal failures stop reads and writes.
    """

    backend = "failover"

    def __init__(
        self, primary: ArtifactStore, fallback: ArtifactStore, *, fallback_mode: str = "disabled"
    ) -> None:
        if fallback_mode not in FALLBACK_MODES:
            raise ConfigurationError("artifact fallback mode must be disabled, local or shared")
        self.primary = primary
        self.fallback = fallback
        self.fallback_mode = fallback_mode

    def put(
        self,
        payload: bytes,
        *,
        media_type: str = "application/octet-stream",
        filename: str | None = None,
    ) -> ArtifactRef:
        try:
            return self.primary.put(payload, media_type=media_type, filename=filename)
        except ProviderUnavailableError as exc:
            if self.fallback_mode == "disabled":
                LOG.warning("primary artifact store unavailable; fallback writes disabled: %s", exc)
                raise
            LOG.warning("primary artifact store unavailable; writing to fallback: %s", exc)
            return self.fallback.put(payload, media_type=media_type, filename=filename)

    def put_stream(
        self, stream: BinaryIO, *, media_type: str = "application/octet-stream",
        filename: str | None = None,
    ) -> ArtifactRef:
        try:
            put_stream = getattr(self.primary, "put_stream", None)
            if callable(put_stream):
                return cast(
                    ArtifactRef, put_stream(stream, media_type=media_type, filename=filename)
                )
            return self.primary.put(
                read_in_memory(stream), media_type=media_type, filename=filename
            )
        except ProviderUnavailableError as exc:
            if self.fallback_mode == "disabled":
                LOG.warning("primary artifact store unavailable; fallback writes disabled: %s", exc)
                raise
            LOG.warning("primary artifact store unavailable; writing to fallback: %s", exc)
            stream.seek(0)
            put_stream = getattr(self.fallback, "put_stream", None)
            if callable(put_stream):
                return cast(
                    ArtifactRef, put_stream(stream, media_type=media_type, filename=filename)
                )
            return self.fallback.put(
                read_in_memory(stream), media_type=media_type, filename=filename
            )

    def copy_to(self, artifact_id: str, destination: BinaryIO, *, max_bytes: int) -> None:
        def copy(store: ArtifactStore) -> None:
            destination.seek(0)
            destination.truncate()
            copy_to = getattr(store, "copy_to", None)
            if callable(copy_to):
                copy_to(artifact_id, destination, max_bytes=max_bytes)
            else:
                check_in_memory_size(store.stat(artifact_id).size)
                payload = store.get(artifact_id)
                check_in_memory_size(len(payload))
                if len(payload) > max_bytes:
                    raise InvalidInputError(f"artifact exceeds {max_bytes} bytes")
                destination.write(payload)

        try:
            copy(self.primary)
        except (ArtifactNotFoundError, ProviderUnavailableError) as exc:
            try:
                copy(self.fallback)
            except ArtifactNotFoundError:
                if isinstance(exc, ProviderUnavailableError):
                    raise exc from None
                raise

    def get(self, artifact_id: str) -> bytes:
        return self._read(self.primary.get, self.fallback.get, artifact_id)

    def stat(self, artifact_id: str) -> ArtifactRef:
        return self._read(self.primary.stat, self.fallback.stat, artifact_id)

    def exists(self, artifact_id: str) -> bool:
        try:
            if self.primary.exists(artifact_id):
                return True
        except ProviderUnavailableError as exc:
            if self.fallback.exists(artifact_id):
                return True
            raise exc from None
        return self.fallback.exists(artifact_id)

    def _read(
        self,
        primary_read: Callable[[str], T],
        fallback_read: Callable[[str], T],
        artifact_id: str,
    ) -> T:
        try:
            return primary_read(artifact_id)
        except (ArtifactNotFoundError, ProviderUnavailableError) as exc:
            try:
                return fallback_read(artifact_id)
            except ArtifactNotFoundError:
                if isinstance(exc, ProviderUnavailableError):
                    raise exc from None
                raise


def create_artifact_store(descriptor: ProviderDescriptor) -> Any:
    """Build the store matching a provider descriptor's transport."""
    if descriptor.transport == "s3":
        return S3ArtifactStore(descriptor)
    root = descriptor.config.get("root")
    if not root:
        raise ConfigurationError(
            f"filesystem storage provider {descriptor.id} needs a 'root' path",
            provider=descriptor.id,
        )
    return FilesystemArtifactStore(Path(str(root)))


def load_metadata(path: Path) -> dict[str, Any]:
    return dict(json.loads(path.read_text(encoding="utf-8")))


def storage_ready(store: ArtifactStore | None) -> bool:
    """Whether the effective storage policy permits writes, cached for five seconds."""
    return storage_readiness(store).ready


def storage_readiness(store: ArtifactStore | None) -> StorageReadiness:
    """Evaluate write availability and its diagnosis together, including failures."""
    if store is None:
        LOG.warning("storage readiness failed: no artifact store is configured")
        return StorageReadiness(False, unavailability_code="not_configured")

    with _STORAGE_READY_LOCK:
        now = _monotonic()
        cached = _STORAGE_READY_CACHE.get(id(store))
        if cached is not None and cached[0] is store:
            checked_at, result = cached[1], cached[2]
            if now - checked_at < _STORAGE_READY_CACHE_TTL_SECONDS:
                return result

        try:
            result = _storage_readiness_uncached(store)
        except Exception as exc:
            if isinstance(store, S3ArtifactStore):
                # _failure() already emitted the single classified driver
                # diagnostic for normalized errors. An exception escaping the
                # normalizer still gets one sanitized line, never a traceback.
                if not isinstance(exc, ToolboxError):
                    store._log_failure(exc, "readiness")
            else:
                LOG.warning(
                    "storage readiness probe failed for backend %s",
                    getattr(store, "backend", type(store).__name__),
                    exc_info=True,
                )
            result = StorageReadiness(
                False,
                fallback_mode=(
                    store.fallback_mode if isinstance(store, FailoverArtifactStore) else None
                ),
                unavailability_code="write_unavailable",
                _fallback_eligible=(
                    isinstance(exc, ProviderUnavailableError)
                    or (isinstance(store, FilesystemArtifactStore)
                        and _filesystem_write_unavailable(exc))
                ),
            )

        _STORAGE_READY_CACHE[id(store)] = (store, _monotonic(), result)
        for key, entry in tuple(_STORAGE_READY_CACHE.items()):
            if now - entry[1] >= _STORAGE_READY_CACHE_TTL_SECONDS * 12:
                _STORAGE_READY_CACHE.pop(key, None)
        return result


def _storage_readiness_uncached(store: ArtifactStore) -> StorageReadiness:
    if isinstance(store, FailoverArtifactStore):
        primary = storage_readiness(store.primary)
        if primary.ready:
            return StorageReadiness(True, primary.write_backend, store.fallback_mode)
        eligible = primary._fallback_eligible
        if eligible and store.fallback_mode in {"local", "shared"}:
            fallback = storage_readiness(store.fallback)
            if fallback.ready:
                LOG.warning(
                    "primary artifact storage is unavailable; readiness is served by fallback"
                )
                return StorageReadiness(True, fallback.write_backend, store.fallback_mode)
            eligible = fallback._fallback_eligible
        return StorageReadiness(
            False, fallback_mode=store.fallback_mode, unavailability_code="write_unavailable",
            _fallback_eligible=eligible,
        )
    if isinstance(store, FilesystemArtifactStore):
        fd, path = tempfile.mkstemp(dir=store.root)
        os.close(fd)
        os.unlink(path)
        return StorageReadiness(True, store.backend)
    if isinstance(store, S3ArtifactStore):
        try:
            store._client.head_bucket(Bucket=store.bucket)
        except Exception as exc:
            # HeadBucket has no object to be missing: a generic/unknown 404
            # here means the bucket itself is absent or misconfigured.
            raise store._failure(exc, "readiness", bucket_check=True) from exc
        # A fixed, immutable probe checks write permission on a cache miss
        # without accumulating objects or requiring DeleteObject permission.
        store.put(b"acessilia-toolbox readiness probe\n")
        return StorageReadiness(True, store.backend)
    LOG.warning(
        "storage readiness is unsupported for backend %s",
        getattr(store, "backend", type(store).__name__),
    )
    return StorageReadiness(False, unavailability_code="probe_unsupported")
