"""A stopped service must not keep a physical slot per refused call (#376).

A request whose connection was never established was never sent, so no remote work
can be running. Everything that fails after the request left keeps its slot (AR-03).
Sockets are real: only the transport knows whether a connection existed.
"""

from __future__ import annotations

import ast
import json
import socket
import sys
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import httpx
import pytest
from tests.fixtures.durable_async import PNG
from tests.fixtures.durable_rest import _qualified_sqlite_if_older_host  # noqa: F401
from tests.unit.test_durable_provider_returned import (
    after_provider,
    evidence,
    occupied,
)
from tests.unit.test_durable_provider_returned import owner as owner
from tests.unit.test_openai_vlm_provider import chat_response, provider_with

from acessilia_toolbox.core.errors import ProviderTimeoutError, ProviderUnavailableError
from acessilia_toolbox.core.operations import ProviderCallEvidence, provider_call
from acessilia_toolbox.core.provider import ProviderDescriptor
from acessilia_toolbox.providers import (
    edge_tts_provider,
    mineru,
    music_omr,
    piper_tts_provider,
)
from acessilia_toolbox.providers.http_support import note_if_never_connected

NEVER_STARTED = "the provider call failed before any work was sent or started"
PROVIDERS = Path(piper_tts_provider.__file__).parent


def piper(url: str) -> piper_tts_provider.PiperTtsProvider:
    return piper_tts_provider.PiperTtsProvider(
        ProviderDescriptor(
            id="piper-tts", version="1", capabilities=["audio.synthesize"],
            endpoint=url, timeout_seconds=1,
        )
    )


def speak(url: str) -> None:
    piper(url).execute("audio.synthesize", b"oi", filename="d.txt", media_type="text/plain")


@pytest.fixture
def closed_url():
    with socket.socket() as reserved:
        # Bound and not listening: the kernel refuses, and no one else takes the port.
        reserved.bind(("127.0.0.1", 0))
        yield f"http://127.0.0.1:{reserved.getsockname()[1]}"


@contextmanager
def server(handle):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            handle(self)

    with HTTPServer(("127.0.0.1", 0), Handler) as httpd:
        thread = threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        try:
            yield f"http://127.0.0.1:{httpd.server_port}"
        finally:
            httpd.shutdown()
            thread.join(timeout=5)


def test_refused_connections_never_use_up_the_capacity(owner, monkeypatch, closed_url):
    with monkeypatch.context() as patch:
        after_provider(patch, owner, lambda _: speak(closed_url))
        for name in ("one", "two", "three"):
            record = owner.run(name)
            assert (record.state, record.physical_execution) == ("failed", "drained")
            assert record.error["code"] == "provider_unavailable"
            assert "unreachable" in record.error["message"]
            assert evidence(owner, name) == [("provider_not_entered", NEVER_STARTED)]
            assert occupied(owner) == 0
    assert owner.run("next").state == "finished"


@pytest.mark.parametrize("failure", ["lost-connection", "timeout"])
def test_a_request_that_was_sent_keeps_its_slot(owner, monkeypatch, failure):
    release = threading.Event()

    def handle(request):
        if failure == "timeout":
            release.wait(10)
        else:
            request.connection.shutdown(socket.SHUT_RDWR)

    with server(handle) as url, monkeypatch.context() as patch:
        try:
            after_provider(patch, owner, lambda _: speak(url))
            record = owner.run()
        finally:
            release.set()
    assert (record.state, record.physical_execution) == ("failed", "possibly_active")
    assert evidence(owner) == [(None, None)]
    assert owner.run("next").state == "queued"


@pytest.mark.parametrize(
    ("package", "provider", "call"),
    [
        ("edge_tts", edge_tts_provider.EdgeTtsProvider, ("audio.synthesize", b"oi")),
        ("homr", music_omr.HomrProvider, ("music.omr", PNG)),
    ],
)
def test_a_package_that_is_not_installed_keeps_no_slot(
    owner, monkeypatch, package, provider, call
):
    adapter = provider(
        ProviderDescriptor(
            id=package, version=getattr(provider, "implemented_version", "1"),
            capabilities=[call[0]],
        )
    )
    with monkeypatch.context() as patch:
        patch.setitem(sys.modules, package, None)
        after_provider(
            patch, owner,
            lambda _: adapter.execute(*call, filename="input", media_type="text/plain"),
        )
        record = owner.run()
    assert (record.state, record.physical_execution) == ("failed", "drained")
    assert "is not installed" in record.error["message"]
    assert evidence(owner) == [("provider_not_entered", NEVER_STARTED)]
    assert owner.run("next").state == "finished"


def test_recovering_from_a_refusal_proves_nothing_about_a_later_failure():
    refused, attempt = httpx.ConnectError("refused"), ProviderCallEvidence()
    operation = type("Operation", (), {"provider_call": attempt})()
    with pytest.raises(ProviderTimeoutError), provider_call(operation):
        try:
            raise refused
        except httpx.ConnectError as exc:
            note_if_never_connected(exc)
        raise ProviderTimeoutError("the second service took the work")
    assert attempt == ProviderCallEvidence()

    # The noted failure belongs to its own call, not to whoever raises it again.
    with pytest.raises(ProviderUnavailableError), provider_call(operation):
        raise ProviderUnavailableError("again") from refused
    assert attempt == ProviderCallEvidence()


@pytest.mark.parametrize("accepted", [False, True], ids=["submission", "poll"])
def test_mineru_poll_refused_after_the_work_was_accepted(monkeypatch, accepted):
    def answer(request: httpx.Request) -> httpx.Response:
        if accepted and request.method == "POST":
            return httpx.Response(202, content=json.dumps({"task_id": "t1"}))
        raise httpx.ConnectError("refused", request=request)

    monkeypatch.setattr(mineru, "sleep", lambda _: None)
    provider = mineru.MineruProvider(
        ProviderDescriptor(
            id="mineru", version="1", capabilities=["document.structure.extract"],
            endpoint="http://mineru",
        )
    )
    client = httpx.Client(base_url="http://mineru", transport=httpx.MockTransport(answer))
    monkeypatch.setattr(provider, "_client", lambda *args, **kwargs: client)
    attempt = ProviderCallEvidence()
    operation = type("Operation", (), {"provider_call": attempt})()
    with pytest.raises(ProviderUnavailableError), provider_call(operation):
        provider.execute(
            "document.structure.extract", b"%PDF-1.4", filename="a.pdf",
            media_type="application/pdf",
        )
    assert attempt.never_started is not accepted


JUDGE = ("document.adjudicate.page", {"candidate_a": "a", "candidate_b": "b"})
SAMPLES = ("table.recognize", {"samples": 2})


@pytest.mark.parametrize("call", [JUDGE, SAMPLES], ids=["judge", "table-samples"])
@pytest.mark.parametrize("answered", [0, 1])
def test_a_second_inference_refused_after_the_first_one_ran(owner, monkeypatch, call, answered):
    requests = []

    def answer(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if len(requests) > answered:
            raise httpx.ConnectError("refused", request=request)
        return chat_response("A", logprobs=[("1", -0.1), ("2", -2.3)])

    capability, parameters = call
    vlm = provider_with(answer)
    with monkeypatch.context() as patch:
        after_provider(
            patch, owner,
            lambda _: vlm.execute(
                capability, PNG, filename="p.png", media_type="image/png",
                parameters=parameters,
            ),
        )
        record = owner.run()
    assert len(requests) == answered + 1
    assert (record.state, record.error["code"]) == ("failed", "provider_unavailable")
    if answered:
        assert record.physical_execution == "possibly_active"
        assert evidence(owner) == [(None, None)]
    else:
        assert record.physical_execution == "drained"
        assert evidence(owner) == [("provider_not_entered", NEVER_STARTED)]


def test_a_failure_after_sending_outweighs_a_later_refusal():
    attempt = ProviderCallEvidence()
    operation = type("Operation", (), {"provider_call": attempt})()
    refused = httpx.ConnectError("refused")
    with pytest.raises(ProviderUnavailableError), provider_call(operation):
        note_if_never_connected(httpx.ReadTimeout("the first request may still run"))
        note_if_never_connected(refused)
        raise ProviderUnavailableError("unreachable") from refused
    assert attempt == ProviderCallEvidence()


def _handlers(path: Path) -> list[tuple[str, bool]]:
    """Handlers that turn a transport failure into an outage, and whether they note it."""
    found = []
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8-sig"))):
        if not isinstance(node, ast.ExceptHandler):
            continue
        text = ast.unparse(node)
        if text.startswith(
            ("except httpx.TimeoutException", "except httpx.HTTPError", "except httpx.RequestError")
        ) and ("raise ProviderUnavailableError" in text or "raise ProviderTimeoutError" in text):
            found.append((f"{path.name}:{node.lineno}", "note_if_never_connected(exc)" in text))
    return found


def test_every_sidecar_adapter_notes_a_refused_connection():
    handlers = [item for path in sorted(PROVIDERS.glob("*.py")) for item in _handlers(path)]
    assert len(handlers) >= 32
    assert [where for where, noted in handlers if not noted] == []
