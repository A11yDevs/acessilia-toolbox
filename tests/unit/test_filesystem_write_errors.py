"""Expected filesystem write failures use the provider-unavailable taxonomy."""

import errno
from io import BytesIO

import pytest

from acessilia_toolbox.core.errors import InvalidInputError, ProviderUnavailableError
from acessilia_toolbox.core.fingerprint import fingerprint_bytes
from acessilia_toolbox.providers import storage
from acessilia_toolbox.providers.storage import FilesystemArtifactStore


@pytest.mark.parametrize("streamed", [False, True], ids=["bytes", "stream"])
@pytest.mark.parametrize("number", [
    errno.EACCES, errno.EPERM, errno.EROFS, errno.ENOSPC, errno.EDQUOT, errno.EIO,
    errno.ESTALE, errno.ENODEV, errno.ENXIO, errno.ENOENT, errno.ENOTDIR,
    errno.ETIMEDOUT, errno.EMFILE, errno.ENFILE,
])
def test_unavailable_filesystem_writes_are_normalized(tmp_path, monkeypatch, streamed, number):
    store = FilesystemArtifactStore(tmp_path)

    def denied(**kwargs):
        raise OSError(number, "private mount failure", str(tmp_path))

    monkeypatch.setattr(storage.tempfile, "mkstemp", denied)
    write, payload = (
        (store.put_stream, BytesIO(b"payload")) if streamed else (store.put, b"payload")
    )
    with pytest.raises(ProviderUnavailableError) as caught:
        write(payload)
    assert str(tmp_path) not in caught.value.message
    assert caught.value.to_payload() == {
        "code": "provider_unavailable", "message": "filesystem artifact storage is unavailable",
    }


@pytest.mark.parametrize("stage", ["directory", "copy", "fsync", "replace", "metadata"])
def test_failed_publication_cleans_temporaries_without_deleting_published_content(
    tmp_path, monkeypatch, stage,
):
    store = FilesystemArtifactStore(tmp_path)
    payload = b"new artifact"
    artifact_id = fingerprint_bytes(payload)
    target = store._path(artifact_id)
    error = OSError(errno.ENOSPC, "private disk failure", str(tmp_path))
    with monkeypatch.context() as patch:
        def fail(*args, **kwargs):
            raise error

        if stage == "directory":
            original = type(tmp_path).mkdir

            def mkdir(path, *args, **kwargs):
                if path == target.parent:
                    raise error
                return original(path, *args, **kwargs)

            patch.setattr(type(tmp_path), "mkdir", mkdir)
        elif stage == "copy":
            def partial(source, destination, **kwargs):
                destination.write(b"partial")
                raise error

            patch.setattr(storage.shutil, "copyfileobj", partial)
        elif stage == "fsync":
            patch.setattr(storage.os, "fsync", fail)
        elif stage == "replace":
            patch.setattr(type(tmp_path), "replace", fail)
        else:
            patch.setattr(storage, "_atomic_write", fail)
        with pytest.raises(ProviderUnavailableError) as caught:
            store.put(payload, filename="first.txt")
        assert caught.value.__cause__ is error

    assert target.exists() is (stage == "metadata")
    assert not [p for p in tmp_path.rglob("*") if p.is_file() and p.name.startswith(".")]
    # Retrying an ordinary store call repairs metadata without changing identity.
    ref = store.put(payload, filename="first.txt")
    assert ref.artifact_id == artifact_id
    assert store.get(ref.artifact_id) == payload
    assert store.put(payload, filename="later.txt").filename == "first.txt"


@pytest.mark.parametrize("error", [
    InvalidInputError("invalid input"), ValueError("programming error"), TypeError("wrong type"),
    OSError(errno.EBADF, "bad descriptor"), OSError(errno.EINVAL, "invalid argument"),
    RuntimeError("unexpected error"),
])
def test_non_availability_errors_are_not_hidden(tmp_path, monkeypatch, error):
    store = FilesystemArtifactStore(tmp_path)

    def fail(*args, **kwargs):
        raise error

    monkeypatch.setattr(storage.shutil, "copyfileobj", fail)
    with pytest.raises(type(error)) as caught:
        store.put(b"payload")
    assert caught.value is error
    assert not [p for p in tmp_path.rglob("*") if p.is_file()]
