"""Keep multipart parameter decoding strict without replacing upload parsing."""

from __future__ import annotations

import codecs
from collections.abc import Callable, Coroutine
from contextlib import aclosing
from typing import Any

from fastapi import HTTPException, Request
from fastapi.routing import APIRoute
from python_multipart.multipart import parse_options_header
from starlette.datastructures import Headers
from starlette.formparsers import MultiPartException, MultiPartParser
from starlette.responses import Response

from acessilia_toolbox.core.errors import InvalidInputError


def _uses_utf8(content_type: str) -> bool:
    _, options = parse_options_header(content_type)
    charset = options.get(b"charset")
    if charset is None:
        return True
    try:
        return codecs.lookup(charset.decode("ascii")).name == "utf-8"
    except (LookupError, ValueError):
        return False


class _ParameterFormParser(MultiPartParser):
    """Specialize only bounded text parameter parts; keep normal file spooling."""

    parameter_error: str | None = None

    def on_part_end(self) -> None:
        part = self._current_part
        _, disposition = parse_options_header(part.content_disposition)
        if disposition.get(b"name") != b"parameters" or part.file is not None:
            super().on_part_end()
            return
        # Starlette already bounds each non-file part before this callback.
        # Inspect the original declaration, before its unknown-charset fallback.
        headers = Headers(raw=part.item_headers)
        if not _uses_utf8(self.headers.get("content-type", "")) or not _uses_utf8(
            headers.get("content-type", "")
        ):
            self.parameter_error = "charset"
            value = ""
        else:
            try:
                value = part.data.decode("utf-8")
            except UnicodeError:
                self.parameter_error = "unicode"
                value = ""
        # Do not raise here: authentication, operation scope and admission must
        # still precede a controlled parameter refusal. Never retain bad bytes.
        self.items.append(("parameters", value))


class ParameterFormRoute(APIRoute):
    """Use Starlette's parser lifecycle with strict execution parameter fields."""

    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        handler = super().get_route_handler()
        if self.name != "execute_capability":
            return handler

        async def parameter_form_handler(request: Request) -> Response:
            content_type, _ = parse_options_header(request.headers.get("content-type", ""))
            if content_type != b"multipart/form-data":
                return await handler(request)
            try:
                async with aclosing(request.stream()) as stream:
                    parser = _ParameterFormParser(request.headers, stream)
                    form = await parser.parse()
            except MultiPartException as exc:
                raise HTTPException(status_code=400, detail=exc.message) from exc
            except ValueError as exc:
                # Match FastAPI's body-parse refusal for malformed declarations
                # (for example a NUL in an envelope charset) without echoing it.
                raise HTTPException(
                    status_code=400, detail="There was an error parsing the body",
                ) from exc
            # Cache the parsed form exactly as Request.form() does. FastAPI then
            # reuses it for binding and retains its usual UploadFile cleanup.
            request._form = form
            request.state.parameter_wire_error = parser.parameter_error
            try:
                return await handler(request)
            finally:
                # Also close files if binding/dependencies refuse the request.
                await form.close()

        return parameter_form_handler


def validate_parameter_wire(request: Request) -> None:
    """Refuse a captured wire error at the existing parameter validation point."""
    reason = getattr(request.state, "parameter_wire_error", None)
    if reason is not None:
        raise InvalidInputError(
            "multipart parameters must contain valid UTF-8 bytes and use a UTF-8 charset",
            reason=reason,
        )
