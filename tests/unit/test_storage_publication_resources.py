"""Metadata error policy and ownership of temporary file descriptors."""

import errno
import os
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO

import pytest

from acessilia_toolbox.core.errors import ProviderUnavailableError
from acessilia_toolbox.providers import storage
from acessilia_toolbox.providers.storage import FilesystemArtifactStore


@pytest.mark.parametrize("stage", ["link", "lock", "rename"])
@pytest.mark.parametrize("number", [errno.EBADF, errno.EINVAL])
def test_unexpected_metadata_errors_are_not_hidden(tmp_path, monkeypatch, stage, number):
    import fcntl

    target = tmp_path / "metadata"
    error = OSError(number, "unexpected metadata error")

    def failed(*args, **kwargs):
        raise error

    def unsupported(*args):
        raise OSError(errno.ENOTSUP, "hard links unsupported")

    monkeypatch.setattr(storage.os, "link", failed if stage == "link" else unsupported)
    if stage == "lock":
        monkeypatch.setattr(fcntl, "flock", failed)
    elif stage == "rename":
        monkeypatch.setattr(type(target), "replace", failed)
    with pytest.raises(OSError) as caught:
        storage._atomic_write(target, b"metadata", exclusive=True)
    assert caught.value is error
    assert not target.exists()
    assert not list(tmp_path.glob(".metadata.*"))


@pytest.mark.parametrize("fault", ["seek", "fdopen", "metadata-fdopen"])
def test_owned_temporary_descriptor_is_closed_when_preparation_fails(tmp_path, monkeypatch, fault):
    store = FilesystemArtifactStore(tmp_path)
    descriptors = []
    original_mkstemp = storage.tempfile.mkstemp
    original_fdopen = storage.os.fdopen
    error = ValueError("temporary preparation failed")

    def created(*args, **kwargs):
        fd, name = original_mkstemp(*args, **kwargs)
        descriptors.append(fd)
        return fd, name

    def failed_fdopen(*args, **kwargs):
        assert kwargs["closefd"] is False
        raise error

    class Input(BytesIO):
        def seek(self, *args, **kwargs):
            if descriptors and fault == "seek":
                raise error
            return super().seek(*args, **kwargs)

    monkeypatch.setattr(storage.tempfile, "mkstemp", created)
    if fault != "seek":
        monkeypatch.setattr(storage.os, "fdopen", failed_fdopen)
    try:
        with pytest.raises(ValueError) as caught:
            if fault == "metadata-fdopen":
                storage._atomic_write(tmp_path / "metadata", b"payload", exclusive=True)
            else:
                store.put_stream(Input(b"payload"))
        assert caught.value is error
        assert len(descriptors) == 1
        with pytest.raises(OSError) as closed:
            os.fstat(descriptors[0])
        assert closed.value.errno == errno.EBADF
        assert not [p for p in tmp_path.rglob("*") if p.is_file()]
    finally:
        # The unfixed baseline leaks; the regression itself must not leak descriptors.
        monkeypatch.setattr(storage.os, "fdopen", original_fdopen)
        for fd in descriptors:
            try:
                os.fstat(fd)
            except OSError:
                continue
            os.close(fd)


@pytest.mark.parametrize("number", [errno.ENOTSUP, errno.ENOSYS, errno.EXDEV, errno.EPERM])
def test_supported_metadata_lock_fallback_preserves_first_publisher(tmp_path, monkeypatch, number):
    target = tmp_path / "metadata"

    def unsupported(*args):
        raise OSError(number, "hard links unavailable")

    monkeypatch.setattr(storage.os, "link", unsupported)

    def publish(index):
        storage._atomic_write(target, f"metadata-{index}".encode(), exclusive=True)
        return target.read_bytes()

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(publish, range(8)))
    assert all(value == target.read_bytes() for value in results)
    assert target.with_name("metadata.lock").is_file()
    assert not list(tmp_path.glob(".metadata.*"))


@pytest.mark.parametrize("stage", ["link", "lock", "rename"])
def test_metadata_availability_failures_are_normalized_at_the_store_boundary(
    tmp_path, monkeypatch, stage,
):
    import fcntl

    store = FilesystemArtifactStore(tmp_path)
    error = PermissionError(errno.EACCES, "private metadata error", str(tmp_path))
    original_replace = type(tmp_path).replace

    def failed(*args, **kwargs):
        raise error

    def unsupported(*args):
        raise OSError(errno.ENOTSUP, "hard links unsupported")

    monkeypatch.setattr(storage.os, "link", failed if stage == "link" else unsupported)
    if stage == "lock":
        monkeypatch.setattr(fcntl, "flock", failed)
    elif stage == "rename":
        def replace(path, target):
            if str(target).endswith(storage.METADATA_SUFFIX):
                raise error
            return original_replace(path, target)

        monkeypatch.setattr(type(tmp_path), "replace", replace)
    with pytest.raises(ProviderUnavailableError) as caught:
        store.put(b"payload")
    assert caught.value.__cause__ is error
    assert str(tmp_path) not in caught.value.message
    assert not [p for p in tmp_path.rglob("*") if p.name.startswith(".")]
