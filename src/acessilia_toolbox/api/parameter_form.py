"""Keep execution parameter bytes strict while retaining framework form parsing."""

from __future__ import annotations

import codecs
from collections.abc import Callable, Coroutine
from contextlib import aclosing
from typing import Any, TypeVar
from urllib.parse import unquote_plus, unquote_to_bytes

from fastapi import Request
from fastapi.routing import APIRoute
from python_multipart.multipart import parse_options_header
from starlette.datastructures import FormData, Headers
from starlette.exceptions import HTTPException
from starlette.formparsers import FormParser, MultiPartException, MultiPartParser
from starlette.responses import Response

from acessilia_toolbox.core.errors import InvalidInputError

PARAMETER_FIELD = "parameters"
_STRICT_FORM_MARKER = "_toolbox_strict_parameter_form"
_Endpoint = TypeVar("_Endpoint", bound=Callable[..., Any])


def strict_parameter_form(endpoint: _Endpoint) -> _Endpoint:
    """Explicitly opt a form endpoint into wire validation, independent of its name."""
    setattr(endpoint, _STRICT_FORM_MARKER, True)
    return endpoint


def _uses_utf8(content_type: str) -> bool:
    _, options = parse_options_header(content_type)
    charset = options.get(b"charset")
    if charset is None:
        return True
    try:
        return codecs.lookup(charset.decode("ascii")).name == "utf-8"
    except (LookupError, ValueError):
        return False


class _ParameterBytes:
    parameter_error: str | None = None

    def parameter_text(self, raw: bytes | bytearray, *, utf8: bool) -> str:
        if not utf8:
            self.parameter_error = "charset"
        else:
            try:
                return raw.decode("utf-8")
            except UnicodeError:
                self.parameter_error = "unicode"
        # Capture rather than raise: auth, operation scope and admission precede
        # reporting the error. A later valid occurrence cannot erase the error.
        return ""


class _ParameterFormParser(_ParameterBytes, MultiPartParser):
    """Specialize only bounded text parameter parts; keep normal file spooling."""

    def on_part_end(self) -> None:
        part = self._current_part
        # Preserve the framework's bookkeeping for every part, then replace only
        # the parameter value. Parent recovery decoding is discarded for this field.
        super().on_part_end()
        _, disposition = parse_options_header(part.content_disposition)
        if part.file is not None or (
            part.field_name != PARAMETER_FIELD
            and disposition.get(b"name") != PARAMETER_FIELD.encode("ascii")
        ):
            return
        # Starlette already bounds each non-file part before this callback.
        # Inspect the original declaration, before its unknown-charset fallback.
        headers = Headers(raw=part.item_headers)
        value = self.parameter_text(part.data, utf8=(
            _uses_utf8(self.headers.get("content-type", ""))
            and _uses_utf8(headers.get("content-type", ""))
        ))
        self.items[-1] = (part.field_name, value)


class _UrlencodedParameterParser(_ParameterBytes, FormParser):
    """Observe bounded callbacks, delegating form framing/limits to Starlette."""

    def on_field_start(self) -> None:
        super().on_field_start()
        self._parameter_name = bytearray()
        self._parameter_value = bytearray()
        self._is_parameter: bool | None = None

    def on_field_name(self, data: bytes, start: int, end: int) -> None:
        super().on_field_name(data, start, end)
        self._parameter_name.extend(data[start:end])

    def _targets_parameters(self) -> bool:
        if self._is_parameter is None:
            # Match the name used by the framework's binding, including %70...
            self._is_parameter = (
                unquote_plus(self._parameter_name.decode("latin-1")) == PARAMETER_FIELD
            )
        return self._is_parameter

    def on_field_data(self, data: bytes, start: int, end: int) -> None:
        super().on_field_data(data, start, end)
        if self._targets_parameters():
            self._parameter_value.extend(data[start:end])

    def on_field_end(self) -> None:
        super().on_field_end()
        if self._targets_parameters():
            raw = unquote_to_bytes(bytes(self._parameter_value).replace(b"+", b" "))
            self._parameter_values.append(self.parameter_text(
                raw, utf8=_uses_utf8(self.headers.get("content-type", "")),
            ))

    async def parse(self) -> FormData:
        self._parameter_values: list[str] = []
        form = await super().parse()
        values = iter(self._parameter_values)
        return FormData([
            (name, next(values) if name == PARAMETER_FIELD else value)
            for name, value in form.multi_items()
        ])


class ParameterFormRoute(APIRoute):
    """Use Starlette's parser lifecycle with strict execution parameter fields."""

    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        handler = super().get_route_handler()
        if not getattr(self.endpoint, _STRICT_FORM_MARKER, False):
            return handler

        async def parameter_form_handler(request: Request) -> Response:
            form = None
            try:
                content_type, _ = parse_options_header(request.headers.get("content-type", ""))
                if content_type in {b"multipart/form-data", b"application/x-www-form-urlencoded"}:
                    async with aclosing(request.stream()) as stream:
                        parser_type = (
                            _ParameterFormParser if content_type == b"multipart/form-data"
                            else _UrlencodedParameterParser
                        )
                        parser = parser_type(request.headers, stream)
                        form = await parser.parse()
            except MultiPartException as exc:
                raise HTTPException(status_code=400, detail=exc.message) from exc
            except HTTPException:
                raise
            except Exception as exc:
                # Match FastAPI's parsing boundary, including header/stream errors.
                # Endpoint execution is outside this try; controls still propagate.
                raise HTTPException(
                    status_code=400, detail="There was an error parsing the body",
                ) from exc
            if form is not None:
                # FastAPI reuses the form and registers its close on the request
                # exit stack, AFTER request-scoped dependency teardown. Never close
                # eagerly here. Failed parsing owns/cleans its partial spools.
                request._form = form
                request.state.parameter_wire_error = parser.parameter_error
            return await handler(request)

        return parameter_form_handler


def validate_parameter_wire(request: Request) -> None:
    """Refuse a captured wire error at the existing parameter validation point."""
    reason = getattr(request.state, "parameter_wire_error", None)
    if reason is not None:
        raise InvalidInputError(
            "form parameters must contain valid UTF-8 bytes and use a UTF-8 charset",
            reason=reason,
        )
