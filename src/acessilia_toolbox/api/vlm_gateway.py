"""OpenAI-compatible chat gateway to the vision-language model servers.

The agentic core describes images and transcribes tables with its own prompts
through an OpenAI-compatible client. Pointing that client here, instead of at
the model server, puts its requests under the same per-provider limiter as the
VLM capabilities, so the server never receives more requests than it has
parallel slots, and the model server's key stays with the Toolbox.

``POST /v1/vlm/chat/completions`` takes a chat-completions body whose
``model`` is the id of an OpenAI-compatible VLM provider (``qwen3-vl-8b``),
waits for one of the provider's slots, and relays the request, streamed or not,
with the provider's own model id and key. The server's answer is returned as
is. A client that disconnects, while waiting or while the server generates,
frees its slot and closes the upstream connection, so llama-server stops the
generation instead of finishing it for nobody.

Every error, the gateway's own included, has the OpenAI shape
``{"error": {"message", "type", "code"}}``: OpenAI-compatible clients such as
Agno read the message only from there, and reported the Toolbox envelope as
"Unknown model error".
"""

from __future__ import annotations

import asyncio
import logging
import threading
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import suppress
from datetime import UTC, datetime
from typing import Annotated, Any, TypeVar

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request, Security
from fastapi.responses import JSONResponse, Response, StreamingResponse
from fastapi.security import HTTPAuthorizationCredentials
from starlette.background import BackgroundTask
from starlette.concurrency import run_in_threadpool

from acessilia_toolbox.api.auth import bearer_scheme, require_api_key
from acessilia_toolbox.api.rest import providers
from acessilia_toolbox.api.schemas import OpenAiErrorResponse, VlmHealthResponse
from acessilia_toolbox.core.errors import (
    InvalidInputError,
    ProviderExecutionError,
    ProviderTimeoutError,
    ProviderUnavailableError,
    ToolboxError,
)
from acessilia_toolbox.core.provider import ProviderDescriptor, ProviderHealth, ProviderRegistry
from acessilia_toolbox.providers import ADAPTERS, create_adapter
from acessilia_toolbox.providers.openai_vlm import CHAT_PATH, OpenAiCompatibleVlmProvider

LOG = logging.getLogger(__name__)

# Authentication runs inside each route, so a 401 has the OpenAI shape too.
# A route added here must call require_api_key itself; a test checks that
# every /v1/vlm route answers 401 without the key.
vlm_router = APIRouter(prefix="/v1/vlm", tags=["vlm"])

# How often a waiting request checks whether its client is still there.
POLL_SECONDS = 0.5

# Status a disconnected client never sees; it only ends the request.
CLIENT_CLOSED_REQUEST = 499

_ERROR_MEANINGS = {
    400: "Invalid body, or the provider is not an OpenAI-compatible VLM",
    401: "Missing or invalid TOOLBOX_API_KEY",
    404: "model names no provider",
    502: "The model server rejected the Toolbox's own key",
    503: "The model server is unreachable",
    504: "No free slot within slot_wait_seconds, or no answer within timeout_seconds",
    500: "Unexpected failure in the gateway",
}

GATEWAY_RESPONSES: dict[int | str, dict[str, Any]] = {
    200: {
        "description": "The server's chat completion, relayed as is; server-sent "
        "events when the body sets stream",
        "content": {"application/json": {}, "text/event-stream": {}},
    },
    **{
        status: {"model": OpenAiErrorResponse, "description": meaning}
        for status, meaning in _ERROR_MEANINGS.items()
    },
    CLIENT_CLOSED_REQUEST: {"description": "The client disconnected; it never sees this status"},
}

CHAT_REQUEST_BODY: dict[str, Any] = {
    "requestBody": {
        "required": True,
        "content": {
            "application/json": {
                "schema": {
                    "type": "object",
                    "description": "OpenAI chat-completions request, relayed as is "
                    "except for model",
                    "required": ["model", "messages"],
                    "properties": {
                        "model": {"type": "string", "description": "VLM provider id"},
                        "messages": {"type": "array", "items": {"type": "object"}},
                        "stream": {"type": "boolean", "default": False},
                    },
                    "additionalProperties": True,
                }
            }
        },
    }
}

T = TypeVar("T")


class _ClientDisconnectedError(Exception):
    pass


# Two paths for one route. /v1/vlm/chat/completions is the OpenAI client's
# (base URL .../v1/vlm, as the core's toolbox client uses it).
# /v1/vlm/v1/chat/completions makes /v1/vlm a model server's root, as the
# OpenAI-compatible provider sees one: it posts {endpoint}/v1/chat/completions
# and checks {endpoint}/health, so a Toolbox whose provider points at another
# Toolbox's /v1/vlm reaches both its chat and its health check. The router is
# shared, so the full Toolbox serves both paths too, not only gateway mode:
# either can be that other Toolbox.
@vlm_router.post("/chat/completions", responses=GATEWAY_RESPONSES, openapi_extra=CHAT_REQUEST_BODY)
@vlm_router.post(
    "/v1/chat/completions",
    responses=GATEWAY_RESPONSES,
    openapi_extra=CHAT_REQUEST_BODY,
    operation_id="chat_completions_server_root",
    summary="Chat Completions (model server root)",
)
async def chat_completions(
    request: Request,
    registry: Annotated[ProviderRegistry, Depends(providers)],
    credentials: Annotated[HTTPAuthorizationCredentials | None, Security(bearer_scheme)],
) -> Response:
    try:
        await require_api_key(credentials)
        return await _relay(request, registry)
    except ToolboxError as error:
        return _openai_error(error.http_status, error.message, error.code)
    except HTTPException as error:
        code = "authorization_failed" if error.status_code == 401 else f"http_{error.status_code}"
        return _openai_error(error.status_code, str(error.detail), code)
    except Exception:
        # Starlette would answer text/plain, which the client reads as
        # "Unknown model error" again.
        LOG.exception("VLM gateway failed")
        return _openai_error(500, "unexpected failure in the VLM gateway", "internal_error")


@vlm_router.get(
    "/health",
    responses={
        200: {"model": VlmHealthResponse, "description": "Every VLM provider answers"},
        401: {"model": OpenAiErrorResponse, "description": _ERROR_MEANINGS[401]},
        503: {"model": VlmHealthResponse, "description": "A VLM provider does not answer"},
    },
)
async def vlm_health(
    registry: Annotated[ProviderRegistry, Depends(providers)],
    credentials: Annotated[HTTPAuthorizationCredentials | None, Security(bearer_scheme)],
) -> Response:
    """Probe the VLM providers this gateway relays to.

    A Toolbox whose ``qwen3-vl-8b`` points at another Toolbox's gateway
    (``{endpoint}/v1/vlm``) checks its health here: the provider probes
    ``{endpoint}/health``, which is this route.
    """
    try:
        await require_api_key(credentials)
    except ToolboxError as error:
        return _openai_error(error.http_status, error.message, error.code)
    except HTTPException as error:
        return _openai_error(error.status_code, str(error.detail), "authorization_failed")

    try:
        probes = [_probe(descriptor) for descriptor in registry.descriptors()]
        # Concurrent: the route answers within the slowest probe, not their
        # sum, which a caller with the same 10 s timeout would read as down.
        checks = [check for check in await asyncio.gather(*probes) if check is not None]
    except Exception:
        LOG.exception("VLM health check failed")
        return _openai_error(500, "unexpected failure in the VLM health check", "internal_error")
    # No VLM provider at all is a misconfigured gateway, not a healthy one.
    healthy = bool(checks) and all(check.healthy for check in checks)
    body = VlmHealthResponse(status="healthy" if healthy else "unhealthy", providers=checks)
    return JSONResponse(status_code=200 if healthy else 503, content=body.model_dump(mode="json"))


async def _probe(descriptor: ProviderDescriptor) -> ProviderHealth | None:
    """One VLM provider's health, or None for a provider that is not a VLM.

    The adapter is built as ``_relay`` builds it, so a VLM registered through
    a factory counts too. One that cannot be built (no ``config.model``, a bad
    ``max_concurrency``) is reported unhealthy with the reason, instead of
    failing the whole route; a build failure of a provider registered as
    another adapter is not this route's to report.
    """
    try:
        adapter = create_adapter(descriptor)
    except Exception as exc:
        registered = ADAPTERS.get(descriptor.id)
        if isinstance(registered, type) and issubclass(registered, OpenAiCompatibleVlmProvider):
            return ProviderHealth(
                provider=descriptor.id,
                healthy=False,
                detail=f"{type(exc).__name__}: {exc}",
                checked_at=datetime.now(UTC),
            )
        return None
    if not isinstance(adapter, OpenAiCompatibleVlmProvider):
        return None
    return await run_in_threadpool(adapter.health)


def _openai_error(status: int, message: str, code: str) -> JSONResponse:
    headers = {"WWW-Authenticate": "Bearer"} if status == 401 else None
    return JSONResponse(
        status_code=status,
        content={"error": {"message": message, "type": code, "code": code}},
        headers=headers,
    )


async def _relay(request: Request, registry: ProviderRegistry) -> Response:
    try:
        body: Any = await request.json()
    except ValueError:
        raise InvalidInputError("request body must be a JSON object") from None
    if not isinstance(body, dict) or not isinstance(body.get("model"), str):
        raise InvalidInputError("request body must be a JSON object with a string model")

    adapter = create_adapter(registry.get(body["model"]))
    if not isinstance(adapter, OpenAiCompatibleVlmProvider):
        raise InvalidInputError(
            f"provider {body['model']} is not an OpenAI-compatible VLM",
            provider=body["model"],
        )
    body["model"] = adapter.config["model"]
    body.update(adapter.required_body)
    stream = body.get("stream") is True
    if "stream" in body:
        # The server would stream a truthy non-boolean that the relay buffers.
        body["stream"] = stream

    if not await _acquire(adapter, request):
        return Response(status_code=CLIENT_CLOSED_REQUEST)
    release = _once(adapter.slots.release)
    try:
        client = adapter.async_client()
    except BaseException:
        release()
        raise

    async def discard() -> None:
        try:
            await client.aclose()
        finally:
            release()

    try:
        upstream = await _unless_disconnected(
            request, client.send(client.build_request("POST", CHAT_PATH, json=body), stream=stream)
        )
        _reject_credentials(upstream, adapter)
    except _ClientDisconnectedError:
        await discard()
        return Response(status_code=CLIENT_CLOSED_REQUEST)
    except httpx.TimeoutException as exc:
        await discard()
        raise ProviderTimeoutError(
            f"{adapter.descriptor.id} did not answer within {adapter.descriptor.timeout_seconds}s",
            provider=adapter.descriptor.id,
        ) from exc
    except httpx.RequestError as exc:
        await discard()
        raise ProviderUnavailableError(
            f"{adapter.descriptor.id} is not reachable at {adapter.base_url}: {exc}",
            provider=adapter.descriptor.id,
        ) from exc
    except BaseException:
        await discard()
        raise

    media_type = upstream.headers.get("content-type")
    if not stream:
        await discard()
        return Response(upstream.content, upstream.status_code, media_type=media_type)

    async def close() -> None:
        try:
            await upstream.aclose()
        finally:
            await discard()

    async def relay() -> AsyncIterator[bytes]:
        try:
            # Decoded bytes: the server's content-encoding is not relayed.
            async for chunk in upstream.aiter_bytes():
                yield chunk
        finally:
            await close()

    # The background task also closes a stream the response never started.
    return StreamingResponse(
        relay(),
        status_code=upstream.status_code,
        media_type=media_type,
        background=BackgroundTask(close),
    )


async def _acquire(adapter: OpenAiCompatibleVlmProvider, request: Request) -> bool:
    """Wait for a slot without blocking the event loop; False if the client left.

    The wait is bounded by the provider's ``slot_wait_seconds``, or by its
    ``timeout_seconds`` when that is unset: a slot can stay taken for a whole
    generation, so the wait needs its own bound. A non-blocking acquire does
    not queue behind a capability thread blocked on the same semaphore, so
    under load the gateway may take a slot first.
    """
    wait = adapter.slot_wait_seconds
    loop = asyncio.get_running_loop()
    deadline = loop.time() + wait
    while not adapter.slots.acquire(blocking=False):
        if await request.is_disconnected():
            return False
        if loop.time() >= deadline:
            raise ProviderTimeoutError(
                f"{adapter.descriptor.id} had no free slot within {wait:g}s",
                provider=adapter.descriptor.id,
            )
        await asyncio.sleep(POLL_SECONDS)
    return True


async def _unless_disconnected(request: Request, call: Awaitable[T]) -> T:
    """Await ``call``, cancelling it if the client disconnects or the request is cancelled."""
    task = asyncio.ensure_future(call)
    try:
        while True:
            done, _ = await asyncio.wait({task}, timeout=POLL_SECONDS)
            if done:
                return task.result()
            if await request.is_disconnected():
                raise _ClientDisconnectedError
    finally:
        if not task.done():
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task


def _reject_credentials(upstream: httpx.Response, adapter: OpenAiCompatibleVlmProvider) -> None:
    # Relayed as is, the server's 401 would read as the caller's Toolbox key
    # being wrong; it is the Toolbox's VLM key.
    if upstream.status_code in (401, 403):
        raise ProviderExecutionError(
            f"{adapter.descriptor.id} rejected the Toolbox's credentials "
            f"(status {upstream.status_code}); check the provider's api_key",
            provider=adapter.descriptor.id,
            status_code=upstream.status_code,
        )


def _once(release: Callable[[], None]) -> Callable[[], None]:
    lock = threading.Lock()
    released = False

    def run() -> None:
        nonlocal released
        with lock:
            if released:
                return
            released = True
        release()

    return run
