"""Transport and lifecycle regressions from the strict parameter form review."""

import asyncio
from threading import BoundedSemaphore
from urllib.parse import quote, quote_from_bytes

import pytest
from fastapi import Depends, UploadFile
from fastapi.testclient import TestClient
from tests.fixtures.operation_requests import ENDPOINT, HEADERS, PAYLOAD, PDF
from tests.fixtures.operation_requests import client as client
from tests.integration.test_multipart_parameters import invoke, multipart

from acessilia_toolbox.api import parameter_form, rest
from acessilia_toolbox.api.app import create_app
from acessilia_toolbox.api.parameter_form import ParameterFormRoute
from acessilia_toolbox.providers.storage import FilesystemArtifactStore

pytestmark = pytest.mark.integration


@pytest.mark.parametrize("named", [False, True])
@pytest.mark.parametrize("position", ["only", "first", "last"])
def test_decoded_parameter_name_cannot_bypass_the_charset_policy(
    client, monkeypatch, named, position,
):
    raw = b'{"PRIVATE":"+AOc-"}'
    body, content_type = multipart(raw, envelope_charset="utf-7")
    body = body.replace(b'name="parameters"', b'name="+AHAAYQByAGEAbQBlAHQAZQByAHM-"')
    if position != "only":
        # A valid literal field on either side cannot erase the captured error.
        boundary = content_type.split("boundary=", 1)[1].split(";", 1)[0].encode()
        extra = b'--' + boundary + b'\r\nContent-Disposition: form-data; name="parameters"'
        extra += b'\r\n\r\n{}\r\n'
        body = extra + body if position == "last" else body.replace(
            b'--' + boundary + b'--', extra + b'--' + boundary + b'--',
        )
    slots = client.app.state.execution_slots = BoundedSemaphore(1)
    calls = []

    async def forbidden(*args, **kwargs):
        calls.append(True)
        raise AssertionError("input preparation must not run")

    monkeypatch.setattr(rest, "_operation_input", forbidden)
    monkeypatch.setattr(rest, "_execution_input", forbidden)
    headers = HEADERS if named else {"Authorization": HEADERS["Authorization"]}
    response = client.post(ENDPOINT, content=body,
                           headers={**headers, "Content-Type": content_type})
    assert response.status_code == 400, response.text
    assert response.json()["details"] == {"reason": "charset"}
    assert "PRIVATE" not in response.text
    assert calls == client.app.state.test_calls == []
    assert client.app.state.operations.get(HEADERS["X-Acessilia-Operation-Id"]) is None
    assert slots.acquire(blocking=False)
    slots.release()


def urlencoded(client, tmp_path, raw, *, name=b"parameters", charset=None):
    store = FilesystemArtifactStore(tmp_path)
    ref = store.put(PAYLOAD, media_type=PDF)
    client.app.state.store = client.app.state.executor._store = store
    body = b"provider=stub&version=1&artifact_id=" + quote(ref.artifact_id).encode()
    if raw is not None:
        body += b"&" + name + b"=" + raw
    content_type = "application/x-www-form-urlencoded"
    if charset is not None:
        content_type += "; charset=" + charset
    return body, content_type


@pytest.mark.parametrize("named", [False, True])
@pytest.mark.parametrize("raw", [b'{"PRIVATE":"%FF"}', b'{"PRIVATE":"\xff"}'])
def test_urlencoded_parameters_refuse_invalid_original_bytes(client, tmp_path, named, raw):
    body, content_type = urlencoded(client, tmp_path, raw, name=b"%70arameters")
    headers = HEADERS if named else {"Authorization": HEADERS["Authorization"]}
    response = client.post(ENDPOINT, content=body,
                           headers={**headers, "Content-Type": content_type})
    assert response.status_code == 400, response.text
    assert response.json()["details"] == {"reason": "unicode"}
    assert "PRIVATE" not in response.text
    assert client.app.state.test_calls == []


@pytest.mark.parametrize("failure", ["header", "parser"])
def test_parser_exception_keeps_the_framework_sanitized_refusal(client, monkeypatch, failure):
    if failure == "header":
        def fail(*args, **kwargs):
            raise RuntimeError("PRIVATE header failure")

        monkeypatch.setattr(parameter_form, "parse_options_header", fail)
    else:
        async def fail(*args, **kwargs):
            raise RuntimeError("PRIVATE parsing failure")

        monkeypatch.setattr(parameter_form._ParameterFormParser, "parse", fail)
    response = invoke(client, b"{}")
    assert response.status_code == 400
    assert response.json() == {"detail": "There was an error parsing the body"}
    assert client.app.state.test_calls == []


def test_invalid_retry_releases_join_admission_without_changing_retained_owner(client):
    registry = client.app.state.operations
    registry._max_total_joiners = 1
    first = invoke(client, b"{}")
    owner = registry.get(HEADERS["X-Acessilia-Operation-Id"])
    fingerprint = owner.request_fingerprint
    assert invoke(client, b'{"x":"\xff"}').status_code == 400
    assert registry._joiners == owner.joiners == 0
    with registry.joining(owner):
        assert invoke(client, b'{"x":"\xff"}').status_code == 503
        assert registry._joiners == owner.joiners == 1
    assert registry._joiners == owner.joiners == 0
    assert owner.state == "finished" and owner.request_fingerprint == fingerprint
    assert invoke(client, b"{}").json() == first.json()
    assert len(client.app.state.test_calls) == 1


def test_upload_remains_open_through_request_dependency_teardown(client, monkeypatch):
    observations = []
    uploads = []

    async def observe_upload(file: UploadFile):
        uploads.append(file)
        try:
            yield
        finally:
            observations.append(file.file.closed)

    async def unused():
        pass

    # Add a request-scoped yield dependency without replacing the execution route.
    for route in rest.router.routes:
        if route.name == "execute_capability":
            monkeypatch.setattr(route, "dependencies", [*route.dependencies, Depends(unused)])
            break
    # A fresh app is necessary because dependency graphs are fixed at registration.
    app = create_app(client.app.state.executor._capabilities,
                     client.app.state.executor._providers)
    app.state.executor = client.app.state.executor
    app.dependency_overrides[unused] = observe_upload
    with TestClient(app) as transport:
        assert invoke(transport, b"{}").status_code == 200
    assert observations == [False]
    assert uploads and all(upload.file.closed for upload in uploads)


@pytest.mark.parametrize("explicit_name", [False, True])
def test_strict_form_marker_survives_endpoint_and_route_renaming(
    client, monkeypatch, explicit_name,
):
    monkeypatch.setattr(rest.execute_capability, "__name__", "renamed_execution")
    route = ParameterFormRoute(
        "/v1/renamed/{capability_id}:execute", endpoint=rest.execute_capability,
        methods=["POST"], name="custom_route_name" if explicit_name else None,
    )
    client.app.router.routes.append(route)
    body, content_type = multipart(b'{"x":"\xff"}')
    response = client.post(ENDPOINT.replace("/capabilities/", "/renamed/"), content=body,
                           headers={**HEADERS, "Content-Type": content_type})
    assert response.status_code == 400, response.text
    assert response.json()["details"] == {"reason": "unicode"}
    assert client.app.state.test_calls == []


@pytest.mark.parametrize("raw", [None, b"", b'{"x":"%C3%A7+%2B"}',
                                 '{"x":"ç +"}'.encode()])
def test_urlencoded_valid_utf8_keeps_percent_and_plus_semantics(client, tmp_path, monkeypatch, raw):
    received = []
    original = client.app.state.executor.execute

    def observe(*args, **kwargs):
        received.append(kwargs["parameters"])
        return original(*args, **kwargs)

    monkeypatch.setattr(client.app.state.executor, "execute", observe)
    body, content_type = urlencoded(client, tmp_path, raw, charset="UTF8")
    response = client.post(ENDPOINT, content=body,
                           headers={**HEADERS, "Content-Type": content_type})
    assert response.status_code == 200, response.text
    expected = {} if not raw else {"x": "ç +" if b"%" in raw else "ç  "}
    assert received == [expected]


@pytest.mark.parametrize("charset", ["latin-1", "utf-7", "us-ascii", "unknown-private"])
def test_urlencoded_declared_charset_is_checked_even_for_empty_parameters(
    client, tmp_path, charset,
):
    body, content_type = urlencoded(client, tmp_path, b"", charset=charset)
    response = client.post(ENDPOINT, content=body,
                           headers={**HEADERS, "Content-Type": content_type})
    assert response.status_code == 400
    assert response.json()["details"] == {"reason": "charset"}


@pytest.mark.parametrize("position", ["first", "last"])
def test_urlencoded_every_repeated_parameter_value_must_be_valid(client, tmp_path, position):
    first, last = (b'{"x":"%FF"}', b"{}")
    if position == "last":
        first, last = last, first
    body, content_type = urlencoded(client, tmp_path, first)
    body += b"&parameters=" + last
    response = client.post(ENDPOINT, content=body,
                           headers={**HEADERS, "Content-Type": content_type})
    assert response.status_code == 400
    assert response.json()["details"] == {"reason": "unicode"}
    assert client.app.state.test_calls == []


def test_urlencoded_last_valid_occurrence_is_used(client, tmp_path, monkeypatch):
    from unittest.mock import Mock

    execute = Mock(wraps=client.app.state.executor.execute)
    monkeypatch.setattr(client.app.state.executor, "execute", execute)
    body, content_type = urlencoded(client, tmp_path, b'{"x":1}')
    body += b'&%70arameters={"x":2}'
    response = client.post(ENDPOINT, content=body,
                           headers={**HEADERS, "Content-Type": content_type})
    assert response.status_code == 200
    assert execute.call_args.kwargs["parameters"] == {"x": 2}


def test_urlencoded_refusal_precedes_preparation_and_frees_owner_admission(
    client, tmp_path, monkeypatch,
):
    from unittest.mock import AsyncMock

    body, content_type = urlencoded(client, tmp_path, b'{"x":"%FF"}')
    slots = client.app.state.execution_slots = BoundedSemaphore(1)
    with monkeypatch.context() as patch:
        forbidden = AsyncMock(side_effect=AssertionError("input preparation must not run"))
        patch.setattr(rest, "_operation_input", forbidden)
        patch.setattr(rest, "_execution_input", forbidden)
        response = client.post(ENDPOINT, content=body,
                               headers={**HEADERS, "Content-Type": content_type})
        assert response.status_code == 400
        forbidden.assert_not_called()
    assert client.app.state.operations.get(HEADERS["X-Acessilia-Operation-Id"]) is None
    assert slots.acquire(blocking=False)
    slots.release()
    valid = body.replace(b"%FF", b"ok")
    assert client.post(ENDPOINT, content=valid,
                       headers={**HEADERS, "Content-Type": content_type}).status_code == 200


@pytest.mark.parametrize("valid", [False, True])
def test_urlencoded_fragmented_name_and_utf8_bytes(client, tmp_path, valid):
    raw = '{"x":"😀ç"}'.encode() if valid else b'{"x":"\xc3\xa7\xff"}'
    body, content_type = urlencoded(client, tmp_path, quote_from_bytes(raw).encode(),
                                    name=b"%70arameters")

    async def chunks():
        for byte in body:
            yield bytes([byte])

    async def run():
        import httpx

        async with httpx.AsyncClient(transport=httpx.ASGITransport(client.app),
                                     base_url="http://test") as api:
            return await api.post(ENDPOINT, content=chunks(),
                                  headers={**HEADERS, "Content-Type": content_type})

    assert asyncio.run(run()).status_code == (200 if valid else 400)


@pytest.mark.parametrize("limit", ["part", "fields"])
def test_urlencoded_preserves_framework_form_limits(client, tmp_path, limit):
    raw = b'{"x":"' + b"x" * (1024 * 1024) + b'"}' if limit == "part" else b"{}"
    body, content_type = urlencoded(client, tmp_path, raw)
    if limit == "fields":
        body += b"&x=1" * 1000
    response = client.post(ENDPOINT, content=body,
                           headers={**HEADERS, "Content-Type": content_type})
    assert response.status_code == 400
    assert "maximum" in response.json()["detail"].lower()
    assert client.app.state.test_calls == []


def test_endpoint_exception_is_outside_the_parsing_refusal_boundary(client, monkeypatch):
    def fail(*args):
        raise RuntimeError("endpoint failure")

    monkeypatch.setattr(rest, "_parse_parameters", fail)
    with pytest.raises(RuntimeError, match="endpoint failure"):
        invoke(client, b"{}")


def test_urlencoded_auth_scope_and_capacity_precede_wire_errors(client, tmp_path):
    body, content_type = urlencoded(client, tmp_path, b'{"x":"%FF"}')

    def post(**overrides):
        return client.post(ENDPOINT, content=body, headers={
            **HEADERS, "Content-Type": content_type, **overrides,
        })

    assert post(Authorization="Bearer wrong").status_code == 401
    assert invoke(client, b"{}").status_code == 200
    assert post(**{"X-Acessilia-Task-Id": "another"}).status_code == 404
    owner = client.app.state.operations.get(HEADERS["X-Acessilia-Operation-Id"])
    registry = client.app.state.operations
    registry._max_total_joiners = 1
    with registry.joining(owner):
        assert post().status_code == 503
    assert post().status_code == 400
    assert registry._joiners == owner.joiners == 0
    assert owner.state == "finished" and len(client.app.state.test_calls) == 1


def test_urlencoded_streamed_body_limit_retains_413(client, tmp_path):
    import httpx

    from acessilia_toolbox.api.upload_limit import UploadLimitMiddleware

    body, content_type = urlencoded(client, tmp_path, b"{}")

    async def chunks():
        yield body[:-1]
        yield body[-1:]

    async def run():
        app = UploadLimitMiddleware(client.app, max_bytes=len(body) - 1)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app),
                                     base_url="http://test") as api:
            return await api.post(ENDPOINT, content=chunks(), headers={
                **HEADERS, "Content-Type": content_type,
            })

    assert asyncio.run(run()).status_code == 413
    assert client.app.state.test_calls == []


@pytest.mark.parametrize("failure", ["disconnect", "cancel", "interrupt", "exit"])
def test_asgi_interruption_cleans_partial_spools_and_preserves_control_exceptions(
    client, monkeypatch, failure,
):
    import starlette.formparsers

    opened = []
    original = starlette.formparsers.SpooledTemporaryFile

    def track(*args, **kwargs):
        stream = original(*args, **kwargs)
        opened.append(stream)
        return stream

    monkeypatch.setattr(starlette.formparsers, "SpooledTemporaryFile", track)
    body, content_type = multipart(b"{}", payload=b"%PDF-" + b"x" * (1024 * 1024))
    split = body.index(b'name="parameters"') - 40
    sent = []
    control = {"cancel": asyncio.CancelledError(), "interrupt": KeyboardInterrupt(),
               "exit": SystemExit()}.get(failure)

    async def run():
        first = True

        async def receive():
            nonlocal first
            if first:
                first = False
                return {"type": "http.request", "body": body[:split], "more_body": True}
            if control is not None:
                raise control
            return {"type": "http.disconnect"}

        async def send(message):
            sent.append(message)

        scope = {
            "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1",
            "method": "POST", "scheme": "http", "path": ENDPOINT,
            "raw_path": ENDPOINT.encode(), "query_string": b"", "root_path": "",
            "headers": [(key.lower().encode(), value.encode()) for key, value in
                        {**HEADERS, "Content-Type": content_type}.items()],
            "server": ("test", 80), "client": ("test", 1234),
        }
        if control is None:
            await client.app(scope, receive, send)
        else:
            with pytest.raises(type(control)) as caught:
                await client.app(scope, receive, send)
            assert caught.value is control

    asyncio.run(run())
    if control is None:
        assert next(message["status"] for message in sent
                    if message["type"] == "http.response.start") == 400
    assert opened and all(stream.closed and stream._rolled for stream in opened)
    assert client.app.state.test_calls == []
