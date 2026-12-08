"""AR-03: a real HTTP client error never proves that remote computation stopped."""

from __future__ import annotations

import contextlib
import socket
import sqlite3
import threading
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, HTTPServer
from types import SimpleNamespace

import httpx
import pytest
from tests.fixtures.durable_rest import (
    ENDPOINT,
    HEADERS,
    PAYLOAD,
    PDF,
    _qualified_sqlite_if_older_host,  # noqa: F401
)
from tests.fixtures.durable_rest import client as client

from acessilia_toolbox.core.durable_operations import DurableOperationStore
from acessilia_toolbox.core.errors import InvalidInputError
from acessilia_toolbox.core.fingerprint import fingerprint_bytes
from acessilia_toolbox.core.provider import ProviderDescriptor
from acessilia_toolbox.providers.docling_math import DoclingMathProvider


@contextmanager
def active_remote(*, disconnect: bool, cancel):
    entered, release, stopped = threading.Event(), threading.Event(), threading.Event()
    state = SimpleNamespace(entered=entered, release=release, stopped=stopped, calls=0)

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            state.calls += 1
            entered.set()
            if cancel is not None:
                cancel()
            if disconnect:
                self.connection.shutdown(socket.SHUT_RDWR)
                self.connection.close()
            try:
                assert release.wait(10), "test did not release remote computation"
                if not disconnect:
                    with contextlib.suppress(BrokenPipeError, ConnectionResetError):
                        self.send_response(200)
                        self.end_headers()
                        self.wfile.write(b"{}")
            finally:
                stopped.set()

    with HTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        state.url = f"http://127.0.0.1:{server.server_port}"
        try:
            yield state
        finally:
            release.set()
            server.shutdown()
            thread.join(timeout=5)
            assert not thread.is_alive()


def invoke(client, operation_id="op-durable"):
    return client.post(
        ENDPOINT,
        headers={**HEADERS, "X-Acessilia-Operation-Id": operation_id},
        files={"file": ("doc.pdf", b"%PDF-next" if operation_id == "op-next" else PAYLOAD, PDF)},
        data={"provider": "stub", "version": "1"},
    )


@pytest.mark.parametrize("disconnect", [False, True], ids=["timeout", "lost-connection"])
@pytest.mark.parametrize("cancel_wins", [False, True], ids=["failed", "cancelled"])
def test_remote_error_keeps_physical_capacity_after_terminal_arbitration(
    client,
    monkeypatch,
    disconnect,
    cancel_wins,
) -> None:
    store = client.app.state.test_durable_store
    task_id = HEADERS["X-Acessilia-Task-Id"]
    original_execute = client.app.state.executor.execute
    client.app.state.max_concurrent_executions = 1
    client.app.state.execution_slots = threading.BoundedSemaphore(1)
    cancel = (lambda: store.request_cancel("op-durable", task_id=task_id)) if cancel_wins else None

    with active_remote(disconnect=disconnect, cancel=cancel) as remote:
        provider = DoclingMathProvider(
            ProviderDescriptor(
                id="remote-math",
                version="1",
                capabilities=["math.recognize"],
                endpoint=remote.url,
            )
        )

        def remote_execute(*args, **kwargs):
            with httpx.Client(base_url=remote.url, timeout=0.2, trust_env=False) as transport:
                return provider._convert(transport, PAYLOAD, "doc.pdf", PDF)

        monkeypatch.setattr(client.app.state.executor, "execute", remote_execute)
        response = invoke(client)
        expected_code = (
            "operation_cancelled"
            if cancel_wins
            else ("provider_unavailable" if disconnect else "provider_timeout")
        )
        assert response.status_code == (409 if cancel_wins else (503 if disconnect else 504))
        assert response.json()["code"] == expected_code
        assert remote.entered.is_set() and not remote.stopped.is_set()
        record = store.get_operation("op-durable", task_id=task_id)
        assert record.state == ("cancelled" if cancel_wins else "failed")
        assert record.physical_execution == "possibly_active"
        assert store.count_physical_slots_in_use().total_occupied == 1
        with sqlite3.connect(store.config.resolved_db_path) as conn:
            attempt = conn.execute(
                "SELECT attempt_id, physical_state, termination_evidence_kind, finished_at "
                "FROM execution_attempts WHERE operation_id='op-durable'"
            ).fetchone()
        assert attempt[1:] == ("POSSIBLY_ACTIVE", None, None)

        # The reservation survives reopen, elapsed deadlines, cancellation and retention.
        with DurableOperationStore(store.config) as reopened:
            reopened.initialize()
            assert reopened.count_physical_slots_in_use().total_occupied == 1
        future = time.time() + 3600
        store.reconcile(max_physical_concurrency=1, now=future)
        store.request_cancel("op-durable", task_id=task_id)
        store.prune_retention(now=future)
        assert store.count_physical_slots_in_use(now=future).total_occupied == 1
        assert store.is_artifact_protected(fingerprint_bytes(PAYLOAD), now=future)
        assert fingerprint_bytes(PAYLOAD) in store.protected_artifact_ids(now=future)

        # Neither a same-ID replay nor a fresh operation can reuse this physical slot.
        assert invoke(client).json()["code"] == expected_code
        refused = invoke(client, "op-next")
        assert refused.status_code == 503
        assert not refused.json()["details"]["terminal"]
        assert store.get_operation("op-next", task_id=task_id).state == "queued"
        assert store.acquire_next(worker_id="retry", max_physical_concurrency=1, now=future) is None
        assert remote.calls == 1 and not remote.stopped.is_set()
        with pytest.raises(InvalidInputError):
            store.confirm_attempt_terminated(
                attempt_id=attempt[0],
                evidence_kind="upstream_deadline_expired",
                evidence_detail="client timed out",
            )
        assert store.count_physical_slots_in_use().total_occupied == 1

    # Only after joining the actual remote handler may physical confirmation free capacity.
    assert remote.stopped.is_set()
    assert store.confirm_attempt_terminated(
        attempt_id=attempt[0],
        evidence_kind="provider_termination_confirmed",
        evidence_detail="test supervisor released and joined the actual remote computation",
    )
    assert store.count_physical_slots_in_use().total_occupied == 0
    assert not store.is_artifact_protected(fingerprint_bytes(PAYLOAD), now=future)
    monkeypatch.setattr(client.app.state.executor, "execute", original_execute)
    assert invoke(client, "op-next").status_code == 200
    assert store.count_physical_slots_in_use().total_occupied == 0
    assert invoke(client).json()["code"] == expected_code
