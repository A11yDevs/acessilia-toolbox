"""Artifact failures and cancellation preserve the operation's publication boundary."""

import asyncio
import errno
from pathlib import Path
from threading import BoundedSemaphore, Event

import httpx
import pytest
from fastapi.testclient import TestClient
from tests.fixtures.persistence import (
    CAPABILITY,
    OUTPUTS,
    PAYLOAD,
    PDF,
    ObservedFilesystemStore,
    RecordingCache,
    persistence_executor,
)
from tests.fixtures.storage import s3_store
from tests.integration.test_artifacts_api import client as client_fixture
from tests.integration.test_artifacts_api import store as store_fixture

from acessilia_toolbox.api import rest
from acessilia_toolbox.api.app import create_app
from acessilia_toolbox.core.errors import ProviderTimeoutError, ProviderUnavailableError
from acessilia_toolbox.providers import storage
from acessilia_toolbox.providers.storage import FailoverArtifactStore, FilesystemArtifactStore

client = client_fixture
store = store_fixture
HEADERS = {"X-Acessilia-Task-Id": "task", "X-Acessilia-Operation-Id": "op"}


@pytest.fixture(autouse=True)
def healthy_structure(monkeypatch):
    provider = persistence_executor(None, RecordingCache())[1]
    monkeypatch.setattr("acessilia_toolbox.api.rest.create_adapter", lambda _: provider)


def deny_filesystem(monkeypatch, root, number=errno.EROFS):
    original = storage.tempfile.mkstemp
    calls = []

    def denied(*args, **kwargs):
        directory = kwargs.get("dir")
        if directory is not None and Path(directory).resolve().is_relative_to(root.resolve()):
            calls.append(directory)
            raise OSError(number, "private mount failure", str(root))
        return original(*args, **kwargs)

    monkeypatch.setattr(storage.tempfile, "mkstemp", denied)
    return calls


@pytest.mark.parametrize("mode", ["primary", "local", "shared"])
@pytest.mark.parametrize("number", [errno.EACCES, errno.EROFS, errno.ENOSPC])
def test_unwritable_filesystem_returns_503_and_retains_the_named_failure(
    client, store, monkeypatch, mode, number,
):
    primary = s3_store()
    primary._client.available = False
    effective = store if mode == "primary" else FailoverArtifactStore(
        primary, store, fallback_mode=mode
    )
    client.app.state.store = client.app.state.executor._store = effective
    client.app.state.execution_slots = BoundedSemaphore(1)
    calls = deny_filesystem(monkeypatch, store.root, number)
    probe = TestClient(client.app, raise_server_exceptions=False)

    ready = probe.get("/v1/ready")
    assert ready.status_code == 503
    assert ready.json()["checks"] == {"catalog": True, "structure": True, "storage": False}
    before = len(calls)

    def upload():
        return probe.post("/v1/artifacts", headers=HEADERS,
                          files={"file": ("file.txt", b"payload", "text/plain")})

    first = upload()
    assert first.status_code == 503
    assert first.json() == {
        "code": "provider_unavailable", "message": "filesystem artifact storage is unavailable",
    }
    assert str(store.root) not in first.text
    assert "private mount failure" not in first.text
    assert len(calls) == before + 1  # The upload tries its actual write, not a readiness preflight.
    assert upload().json() == first.json()
    assert len(calls) == before + 1
    operation = client.app.state.operations.get("op")
    assert operation.state == "failed" and operation.result is None
    assert client.app.state.execution_slots.acquire(blocking=False)
    client.app.state.execution_slots.release()


@pytest.mark.parametrize("mode", ["disabled", "local", "shared"])
def test_writable_s3_primary_works_with_an_unwritable_backup(client, store, monkeypatch, mode):
    primary = s3_store()
    effective = FailoverArtifactStore(primary, store, fallback_mode=mode)
    client.app.state.store = client.app.state.executor._store = effective
    calls = deny_filesystem(monkeypatch, store.root)
    assert client.get("/v1/ready").status_code == 200
    uploaded = client.post("/v1/artifacts", files={"file": ("new.txt", b"payload", "text/plain")})
    assert uploaded.status_code == 200
    assert uploaded.json()["store"] == "s3"
    assert calls == []


def test_upload_attempts_writes_even_when_ready_is_cached(client, store, monkeypatch):
    monkeypatch.setattr(storage, "_monotonic", lambda: 100.0)
    assert client.get("/v1/ready").status_code == 200
    calls = deny_filesystem(monkeypatch, store.root)
    uploaded = client.post("/v1/artifacts", files={"file": ("new.txt", b"payload", "text/plain")})
    assert uploaded.status_code == 503
    assert len(calls) == 1
    # The observation retains its five-second TTL despite actual write failure.
    assert client.get("/v1/ready").status_code == 200
    assert len(calls) == 1


@pytest.mark.parametrize("stop_after", [1, 2, 3], ids=["json", "first-binary", "last-binary"])
def test_http_cancel_during_publication_keeps_existing_objects_and_suppresses_later_writes(
    tmp_path, stop_after,
):
    release = Event()
    store = ObservedFilesystemStore(tmp_path)
    shared = FilesystemArtifactStore.put(store, OUTPUTS[0].payload, filename="shared.bin")
    cache = RecordingCache()
    executor, provider = persistence_executor(store, cache)
    app = create_app(executor._capabilities, executor._providers, store=store, cache=cache)
    app.state.executor = executor
    app.state.execution_slots = BoundedSemaphore(1)

    async def run():
        entered = asyncio.Event()
        loop = asyncio.get_running_loop()

        def pause(ref):
            if len(store.written) == stop_after:
                loop.call_soon_threadsafe(entered.set)
                assert release.wait(10)

        store.after_write = pause
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app), base_url="http://fixture"
        ) as c:
            async def execute():
                return await c.post(f"/v1/capabilities/{CAPABILITY}:execute", headers=HEADERS,
                                    files={"file": ("input.pdf", PAYLOAD, PDF)})

            owner = asyncio.create_task(execute())
            try:
                await asyncio.wait_for(entered.wait(), 10)
                cancelled = await c.post("/v1/operations/op:cancel", headers=HEADERS)
                assert cancelled.status_code == 200
                assert cancelled.json()["state"] == "cancel_requested"
                assert not owner.done()
                assert not app.state.execution_slots.acquire(blocking=False)
            finally:
                release.set()
                response = await asyncio.wait_for(owner, 10)
            assert response.status_code == 409
            assert response.json()["code"] == "operation_cancelled"
            assert (await execute()).json() == response.json()
            assert app.state.operations.get("op").state == "cancelled"
            assert app.state.operations.get("op").result is None

    asyncio.run(run())
    assert len(store.attempts) == len(store.written) == stop_after
    assert provider.calls == 1 and not cache.puts and not cache.entries
    assert store.stat(shared.artifact_id) == shared
    assert all(store.exists(ref.artifact_id) for ref in store.written)
    assert app.state.execution_slots.acquire(blocking=False)
    app.state.execution_slots.release()


@pytest.mark.parametrize("error_type", [None, ProviderUnavailableError, ProviderTimeoutError])
def test_cancel_during_cache_write_keeps_data_but_refuses_owner_and_retry(tmp_path, error_type):
    store, cache = ObservedFilesystemStore(tmp_path), RecordingCache()
    executor, provider = persistence_executor(store, cache)
    app = create_app(executor._capabilities, executor._providers, store=store, cache=cache)
    app.state.executor = executor
    def cancel():
        app.state.operations.cancel("op", task_id="task")
        if error_type is not None:
            raise error_type("expected cache failure")

    cache.after_put = cancel
    with TestClient(app) as c:
        def execute():
            return c.post(f"/v1/capabilities/{CAPABILITY}:execute", headers=HEADERS,
                          files={"file": ("input.pdf", PAYLOAD, PDF)})

        response = execute()
        assert response.status_code == 409
        assert response.json()["code"] == "operation_cancelled"
        assert execute().json() == response.json()
        recovered = c.post(
            f"/v1/capabilities/{CAPABILITY}:execute",
            headers={**HEADERS, "X-Acessilia-Operation-Id": "other-operation"},
            files={"file": ("input.pdf", PAYLOAD, PDF)},
        )
        assert recovered.status_code == 200
        assert recovered.json()["provenance"]["cache_hit"] is True
        assert app.state.operations.get("other-operation").state == "finished"
    assert provider.calls == 1
    assert len(cache.puts) == len(cache.entries) == 1
    assert app.state.operations.get("op").result is None
    assert all(store.exists(ref.artifact_id) for ref in store.written)


@pytest.mark.parametrize("position", [2, 3], ids=["first-binary", "last-binary"])
@pytest.mark.parametrize("error_type", [ProviderUnavailableError, ProviderTimeoutError])
def test_cancel_during_failed_binary_write_refuses_http_owner_and_retry(
    tmp_path, position, error_type,
):
    store, cache = ObservedFilesystemStore(tmp_path), RecordingCache()
    executor, provider = persistence_executor(store, cache)
    app = create_app(executor._capabilities, executor._providers, store=store, cache=cache)
    app.state.executor = executor

    def failed(ref):
        if len(store.written) == position:
            app.state.operations.cancel("op", task_id="task")
            raise error_type("expected storage failure")

    store.after_write = failed
    with TestClient(app) as c:
        def execute():
            return c.post(f"/v1/capabilities/{CAPABILITY}:execute", headers=HEADERS,
                          files={"file": ("input.pdf", PAYLOAD, PDF)})

        first = execute()
        assert first.status_code == 409
        assert first.json()["code"] == "operation_cancelled"
        assert execute().json() == first.json()
    assert provider.calls == 1
    assert app.state.operations.get("op").state == "cancelled"
    assert app.state.operations.get("op").result is None
    assert len(store.attempts) == len(store.written) == position
    assert all(store.exists(ref.artifact_id) for ref in store.written)
    assert not cache.entries and not cache.puts


def test_backend_file_limit_is_503_while_ingress_limit_remains_413(client, store, monkeypatch):
    monkeypatch.setattr(rest, "MAX_UPLOAD_BYTES", 16)
    calls = deny_filesystem(monkeypatch, store.root, errno.EFBIG)
    response = client.post("/v1/artifacts", files={"file": ("file.txt", b"payload", "text/plain")})
    assert response.status_code == 503
    assert response.json()["code"] == "provider_unavailable"
    assert len(calls) == 1
    oversized = client.post("/v1/artifacts", files={"file": ("file.txt", b"x" * 17, "text/plain")})
    assert oversized.status_code == 413
    assert oversized.json()["code"] == "upload_too_large"
    assert len(calls) == 1


@pytest.mark.parametrize("number", list(dict.fromkeys([
    errno.ENOTSUP, errno.EOPNOTSUPP, errno.ENOSYS, errno.ENOLCK,
])))
@pytest.mark.parametrize("mode", ["disabled", "local", "shared"])
def test_unavailable_metadata_locks_return_503_or_use_the_permitted_fallback(
    client, store, monkeypatch, number, mode,
):
    import fcntl

    fallback = s3_store()
    effective = FailoverArtifactStore(store, fallback, fallback_mode=mode)
    client.app.state.store = client.app.state.executor._store = effective
    calls = []

    def unsupported(*args):
        raise OSError(errno.ENOTSUP, "hard links unsupported")

    def unavailable(*args):
        calls.append(args)
        raise OSError(number, "private locking failure", str(store.root))

    monkeypatch.setattr(storage.os, "link", unsupported)
    monkeypatch.setattr(fcntl, "flock", unavailable)
    probe = TestClient(client.app, raise_server_exceptions=False)
    response = probe.post(
        "/v1/artifacts", files={"file": ("file.txt", b"payload", "text/plain")},
    )
    if mode == "disabled":
        assert response.status_code == 503
        assert response.json() == {
            "code": "provider_unavailable",
            "message": "filesystem artifact storage is unavailable",
        }
        assert fallback._client.put_calls == 0
    else:
        assert response.status_code == 200
        assert response.json()["store"] == "s3"
        assert fallback.get(response.json()["artifact_id"]) == b"payload"
    assert "private locking failure" not in response.text
    assert str(store.root) not in response.text
    assert len(calls) == 1
    assert not [p for p in store.root.rglob("*") if p.name.startswith(".")]
