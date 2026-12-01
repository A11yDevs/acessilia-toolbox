"""Execution parameter bytes survive HTTP multipart parsing without recovery."""

import asyncio
import json
from threading import BoundedSemaphore
from unittest.mock import Mock

import httpx
import pytest
from tests.fixtures.operation_requests import ENDPOINT, HEADERS, PAYLOAD, PDF
from tests.fixtures.operation_requests import client as client

pytestmark = pytest.mark.integration


def multipart(raw, *, part_type=None, envelope_charset=None, repeat=None, payload=PAYLOAD):
    parts = [
        ("file", ("doc.pdf", payload, PDF)),
        ("provider", (None, "stub")),
        ("version", (None, "1")),
    ]
    if raw is not None:
        parts.append(("parameters", (None, raw, part_type)))
    if repeat is not None:
        parts.append(("parameters", (None, repeat)))
    request = httpx.Request("POST", "http://test" + ENDPOINT, files=parts)
    body = request.read()
    content_type = request.headers["content-type"]
    if envelope_charset is not None:
        content_type += "; charset=" + envelope_charset
    return body, content_type


def invoke(client, raw, *, named=True, headers=None, **options):
    body, content_type = multipart(raw, **options)
    scope = HEADERS if named else {"Authorization": HEADERS["Authorization"]}
    return client.post(
        ENDPOINT, content=body,
        headers={**scope, "Content-Type": content_type, **(headers or {})},
    )


@pytest.mark.parametrize("named", [False, True])
@pytest.mark.parametrize("raw,expected", [
    ('{"ação":"café 😀"}'.encode(), {"ação": "café 😀"}),
    (b'{"x":"\\ud83d\\ude00"}', {"x": "😀"}),
    (b'{"x":"\\u0000"}', {"x": "\x00"}),
    (b"", {}),
    (None, {}),
])
@pytest.mark.parametrize("charset", [None, "utf-8", '"UTF8"'])
def test_valid_parameter_text_reaches_execution_unchanged(client, monkeypatch, named, raw,
                                                         expected, charset):
    execute = Mock(wraps=client.app.state.executor.execute)
    monkeypatch.setattr(client.app.state.executor, "execute", execute)
    response = invoke(client, raw, named=named, envelope_charset=charset,
                      part_type="application/json; charset=utf-8")
    assert response.status_code == 200, response.text
    assert execute.call_args.kwargs["parameters"] == expected


@pytest.mark.parametrize("named", [False, True])
@pytest.mark.parametrize("raw,options,reason", [
    (b'{"PRIVATE":"\xc3\xa7\xff"}', {}, "unicode"),
    (b'{"PRIVATE":"\xf0\x9f"}', {}, "unicode"),
    (b'{"PRIVATE":"\xc0\xaf"}', {}, "unicode"),
    (b'{"PRIVATE":"\xed\xa0\x80"}', {}, "unicode"),
    (b'{"PRIVATE":"x"}', {"envelope_charset": "latin-1"}, "charset"),
    (b'{"PRIVATE":"x"}', {"envelope_charset": "utf-16"}, "charset"),
    (b'{"PRIVATE":"x"}', {"envelope_charset": "unknown-private-charset"}, "charset"),
    (b'{"PRIVATE":"x"}', {"part_type": "application/json; charset=iso-8859-1"}, "charset"),
    (b'{"PRIVATE":"x"}', {"part_type": "application/json; charset=unknown-private"}, "charset"),
    (b'{"PRIVATE":"x"}', {"part_type": 'application/json; charset="utf-8\x00"'}, "charset"),
    (b'{"PRIVATE":"x"}', {"envelope_charset": "latin-1",
                           "part_type": "application/json; charset=utf-8"}, "charset"),
    (b'{"PRIVATE":"x"}', {"envelope_charset": "utf-8",
                           "part_type": "application/json; charset=utf-16"}, "charset"),
    (b'{"PRIVATE":"x"}'.decode().encode("utf-16"), {}, "unicode"),
])
def test_bad_wire_parameters_refuse_before_preparation_and_release_resources(
    client, monkeypatch, named, raw, options, reason,
):
    app = client.app
    app.state.execution_slots = BoundedSemaphore(1)
    forbidden = Mock(side_effect=AssertionError("input preparation must not run"))
    with monkeypatch.context() as patch:
        patch.setattr("acessilia_toolbox.api.rest._operation_input", forbidden)
        patch.setattr("acessilia_toolbox.api.rest._execution_input", forbidden)
        response = invoke(client, raw, named=named, **options)
    assert response.status_code == 400, response.text
    assert response.json()["code"] == "invalid_input"
    assert response.json()["details"] == {"reason": reason}
    assert "PRIVATE" not in response.text and "private" not in response.text
    forbidden.assert_not_called()
    assert app.state.test_calls == []
    assert app.state.operations.get(HEADERS["X-Acessilia-Operation-Id"]) is None
    assert app.state.execution_slots.acquire(blocking=False)
    app.state.execution_slots.release()
    assert invoke(client, b'{"x":1}', named=named).status_code == 200
    assert len(app.state.test_calls) == 1


@pytest.mark.parametrize("location", ["envelope", "part"])
def test_invalid_declared_charset_is_refused_even_for_an_empty_field(client, location):
    options = ({"envelope_charset": "latin-1"} if location == "envelope" else
               {"part_type": "text/plain; charset=latin-1"})
    assert invoke(client, b"", **options).json()["details"]["reason"] == "charset"


def test_envelope_charset_does_not_change_a_request_without_parameters(client):
    assert invoke(client, None, envelope_charset="latin-1").status_code == 200


def test_each_repeated_field_has_valid_wire_bytes_and_last_valid_value_is_used(client, monkeypatch):
    refused = invoke(client, b'{"x":"\xff"}', repeat=b'{"x":1}')
    assert refused.status_code == 400
    execute = Mock(wraps=client.app.state.executor.execute)
    monkeypatch.setattr(client.app.state.executor, "execute", execute)
    accepted = invoke(client, b'{"x":1}', repeat=b'{"x":2}')
    assert accepted.status_code == 200
    assert execute.call_args.kwargs["parameters"] == {"x": 2}


def test_bad_join_does_not_change_the_owner_or_its_request_identity(client):
    first = invoke(client, '{"x":"ç"}'.encode())
    owner = client.app.state.operations.get(HEADERS["X-Acessilia-Operation-Id"])
    identity = owner.request_fingerprint
    assert invoke(client, b'{"x":"\xc3\xa7\xff"}').status_code == 400
    assert owner.state == "finished" and owner.request_fingerprint == identity
    # Literal UTF-8 and its JSON escape encoding describe the same request.
    assert invoke(client, b'{"x":"\\u00e7"}').json() == first.json()
    assert len(client.app.state.test_calls) == 1


def test_authentication_scope_and_capacity_precede_wire_error_reporting(client):
    raw = b'{"x":"\xff"}'
    assert invoke(client, raw, headers={"Authorization": "Bearer wrong"}).status_code == 401
    assert invoke(client, b"{}").status_code == 200
    assert invoke(client, raw, headers={"X-Acessilia-Task-Id": "another-task"}).status_code == 404
    slots = client.app.state.execution_slots = BoundedSemaphore(1)
    assert slots.acquire(blocking=False)
    try:
        response = invoke(client, raw, headers={"X-Acessilia-Operation-Id": "new-op"})
        assert response.status_code == 503
    finally:
        slots.release()


@pytest.mark.parametrize("valid", [True, False])
def test_chunked_multipart_checks_utf8_across_chunks(client, valid):
    raw = '{"x":"😀ç"}'.encode()
    if not valid:
        raw = raw[:-2] + b'\xff"}'
    body, content_type = multipart(raw)

    async def chunks():
        # Splits field headers, boundary delimiters and UTF-8 sequences.
        for offset in range(0, len(body), 3):
            yield body[offset:offset + 3]

    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(client.app),
                                     base_url="http://test") as api:
            return await api.post(ENDPOINT, content=chunks(), headers={
                **HEADERS, "Content-Type": content_type,
            })

    response = asyncio.run(run())
    assert response.status_code == (200 if valid else 400), response.text


@pytest.mark.parametrize("outcome", ["success", "wire", "auth", "binding", "parser"])
def test_spooled_uploads_close_on_success_and_refusal(client, monkeypatch, outcome):
    import starlette.formparsers

    opened = []
    original = starlette.formparsers.SpooledTemporaryFile

    def track(*args, **kwargs):
        stream = original(*args, **kwargs)
        opened.append(stream)
        return stream

    monkeypatch.setattr(starlette.formparsers, "SpooledTemporaryFile", track)
    raw = b'{"x":"\xff"}' if outcome == "wire" else b"{}"
    body, content_type = multipart(raw, payload=b"%PDF-" + b"x" * (1024 * 1024))
    headers = {**HEADERS, "Content-Type": content_type}
    if outcome == "auth":
        headers["Authorization"] = "Bearer wrong"
    elif outcome == "binding":
        body = body.replace(b'\r\n\r\n1\r\n', b'\r\n\r\nnot-an-integer\r\n')
    elif outcome == "parser":
        body = body.replace(b'name="parameters"', b'not-a-name="parameters"')
    response = client.post(ENDPOINT, content=body, headers=headers)
    assert response.status_code == {
        "success": 200, "wire": 400, "auth": 401, "binding": 422, "parser": 400,
    }[outcome], response.text
    assert opened and all(stream.closed for stream in opened)
    # A parser failure can abort before queued file writes reach the spool.
    if outcome != "parser":
        assert all(stream._rolled for stream in opened)


def test_parameter_part_size_limit_still_precedes_json_decoding(client):
    response = invoke(client, json.dumps({"x": "a" * (1024 * 1024)}).encode())
    assert response.status_code == 400
    assert "maximum size" in response.json()["detail"]
    assert client.app.state.test_calls == []


def test_malformed_envelope_charset_keeps_the_framework_body_parse_refusal(client):
    from fastapi.testclient import TestClient

    body, content_type = multipart(b"{}", envelope_charset='"utf-8\x00"')
    response = TestClient(client.app, raise_server_exceptions=False).post(
        ENDPOINT, content=body, headers={**HEADERS, "Content-Type": content_type},
    )
    assert response.status_code == 400
    assert response.json() == {"detail": "There was an error parsing the body"}
    assert client.app.state.test_calls == []


def test_strict_parameter_decoding_does_not_decode_uploaded_document_bytes(client, monkeypatch):
    original = client.app.state.executor.execute
    document = b"%PDF-binary\xff\x00\xed\xa0\x80"
    received = []

    def observe(capability, payload, **kwargs):
        received.append(payload.read())
        payload.seek(0)
        return original(capability, payload, **kwargs)

    monkeypatch.setattr(client.app.state.executor, "execute", observe)
    assert invoke(client, '{"x":"ç"}'.encode(), payload=document).status_code == 200
    assert received == [document]


@pytest.mark.parametrize("failure", ["body-limit", "disconnect"])
def test_interrupted_chunked_upload_closes_its_spooled_file(client, monkeypatch, failure):
    import starlette.formparsers

    from acessilia_toolbox.api.upload_limit import UploadLimitMiddleware

    opened = []
    original = starlette.formparsers.SpooledTemporaryFile

    def track(*args, **kwargs):
        stream = original(*args, **kwargs)
        opened.append(stream)
        return stream

    monkeypatch.setattr(starlette.formparsers, "SpooledTemporaryFile", track)
    body, content_type = multipart(b"{}", payload=b"%PDF-" + b"x" * (1024 * 1024))
    split = body.index(b'name="parameters"') - 40

    async def chunks():
        yield body[:split]
        if failure == "disconnect":
            raise RuntimeError("simulated disconnect")
        yield body[split:]

    async def run():
        app = UploadLimitMiddleware(client.app, max_bytes=len(body) - 1)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app),
                                     base_url="http://test") as api:
            return await api.post(ENDPOINT, content=chunks(), headers={
                **HEADERS, "Content-Type": content_type,
            })

    response = asyncio.run(run())
    assert response.status_code == (400 if failure == "disconnect" else 413)
    if failure == "disconnect":
        assert response.json() == {"detail": "There was an error parsing the body"}
    assert opened and all(stream.closed and stream._rolled for stream in opened)
    assert client.app.state.test_calls == []
