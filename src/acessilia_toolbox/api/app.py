"""Application factory and configuration."""

from __future__ import annotations

import asyncio
import logging
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from threading import BoundedSemaphore
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from acessilia_toolbox import __version__
from acessilia_toolbox.api import auth
from acessilia_toolbox.api.durable_dispatcher import DurableDispatcher
from acessilia_toolbox.api.rest import (
    MAX_UPLOAD_BYTES,
    SubmitRequest,
    dataset_router,
    public_router,
    router,
)
from acessilia_toolbox.api.upload_limit import UploadLimitMiddleware
from acessilia_toolbox.api.vlm_gateway import vlm_router
from acessilia_toolbox.catalogue import check_catalogue
from acessilia_toolbox.core.artifact import ArtifactStore, ExecutionCache
from acessilia_toolbox.core.capability import CapabilityRegistry
from acessilia_toolbox.core.durable_operations import (
    DurableOperationStore,
    DurableStoreConfig,
    require_supported_sqlite_version,
)
from acessilia_toolbox.core.errors import ConfigurationError, ToolboxError
from acessilia_toolbox.core.executor import CapabilityExecutor
from acessilia_toolbox.core.operations import OperationRegistry
from acessilia_toolbox.core.provider import ProviderDescriptor, ProviderRegistry
from acessilia_toolbox.providers import configure_dataset_mirroring, create_adapter
from acessilia_toolbox.providers.cache import create_cache
from acessilia_toolbox.providers.storage import FALLBACK_MODES, FailoverArtifactStore
from acessilia_toolbox.providers.storage import create_artifact_store as _create_store

LOG = logging.getLogger(__name__)

DEFAULT_CAPABILITIES_DIR = Path("capabilities")
DEFAULT_PROVIDERS_CONFIG = Path("providers-config.yaml")

DURABLE_ASYNC_ENV = "TOOLBOX_DURABLE_ASYNC"
DURABLE_SHUTDOWN_TIMEOUT_ENV = "TOOLBOX_DURABLE_SHUTDOWN_TIMEOUT_S"
DEFAULT_DURABLE_SHUTDOWN_TIMEOUT_S = 30.0

DESCRIPTION = """
Deterministic, stateless capability layer for agentic systems.

Capabilities describe what can be done; providers implement it. The toolbox
executes and normalizes, while goals, planning and provider choice stay with
the agentic core.
""".strip()


def create_app(
    capabilities: CapabilityRegistry | None = None,
    providers: ProviderRegistry | None = None,
    *,
    cache: ExecutionCache | None = None,
    store: ArtifactStore | None = None,
    durable_store: DurableOperationStore | None = None,
    durable_async: bool | None = None,
) -> FastAPI:
    """Build the full Toolbox FastAPI application.

    Omitted registries (``None``) are loaded from the configured directory/file;
    explicitly injected registries—including empty ones—are preserved as given
    without consulting disk configuration.
    """
    auth.ensure_key_configured()

    app = FastAPI(
        lifespan=_durable_dispatcher_lifespan,
        title="Acessilia Toolbox",
        version=__version__,
        description=DESCRIPTION,
        openapi_url="/v1/openapi.json",
        docs_url="/v1/docs",
    )

    app.add_middleware(UploadLimitMiddleware, max_bytes=MAX_UPLOAD_BYTES + 1024 * 1024)

    app.state.capabilities = (
        capabilities
        if capabilities is not None
        else CapabilityRegistry.from_directory(
            Path(os.getenv("TOOLBOX_CAPABILITIES_DIR", DEFAULT_CAPABILITIES_DIR))
        )
    )
    app.state.providers = (
        providers
        if providers is not None
        else ProviderRegistry.from_file(
            Path(os.getenv("TOOLBOX_PROVIDERS_CONFIG", DEFAULT_PROVIDERS_CONFIG))
        )
    )
    # An inconsistent provider configuration never starts (#190).
    check_catalogue(app.state.capabilities, app.state.providers)
    app.state.store = store if store is not None else _store_from(app.state.providers)
    app.state.cache = cache if cache is not None else _cache_from(app.state.providers)

    # Inject store/cache into dataset adapters for mirroring support.
    configure_dataset_mirroring(store=app.state.store, cache=app.state.cache)

    app.state.max_concurrent_executions = max(
        1, int(os.getenv("TOOLBOX_MAX_CONCURRENT_EXECUTIONS", "4"))
    )
    app.state.execution_slots = BoundedSemaphore(app.state.max_concurrent_executions)
    app.state.executor = CapabilityExecutor(
        app.state.capabilities,
        app.state.providers,
        create_adapter,
        cache=app.state.cache,
        store=app.state.store,
    )
    app.state.operations = OperationRegistry.from_env()
    app.state.durable_operations = _durable_store_from(durable_store)
    # Opt-in: the dispatcher (and so ``:submit``) exists only while this is on
    # and the durable store is configured; see ``_durable_dispatcher_lifespan``.
    enabled = (
        durable_async if durable_async is not None else os.getenv(DURABLE_ASYNC_ENV, "") == "1"
    )
    if enabled and app.state.durable_operations is None:
        raise ConfigurationError(
            f"{DURABLE_ASYNC_ENV}=1 requires the durable operational store to be configured"
        )
    app.state.durable_async = enabled
    app.state.durable_dispatcher = None
    app.state.durable_shutdown_timeout_s = _shutdown_timeout_from_env()
    _publish_submit_schema(app)

    @app.exception_handler(ToolboxError)
    async def _toolbox_error(request: Request, error: ToolboxError) -> JSONResponse:
        response = JSONResponse(status_code=error.http_status, content=error.to_payload())
        # Only the authenticated operational dependency may establish identity.
        # Unknown storage and pre-auth errors never get a positive binding from
        # arbitrary exception details.
        authority_id = getattr(request.state, "authority_id", None)
        if authority_id is not None:
            response.headers["X-Acessilia-Authority-Id"] = str(authority_id)
        return response

    app.include_router(public_router)
    app.include_router(router)
    app.include_router(dataset_router)
    app.include_router(vlm_router)

    if not auth.TOOLBOX_API_KEY:
        LOG.warning(
            "%s=1 and no TOOLBOX_API_KEY: all REST endpoints are unauthenticated. "
            "Never use this outside local development.",
            auth.ALLOW_UNAUTHENTICATED_ENV,
        )

    return app


@asynccontextmanager
async def _durable_dispatcher_lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Start the durable dispatcher worker with the app; drain it on shutdown."""
    if not app.state.durable_async:
        yield
        return
    dispatcher = DurableDispatcher(
        app.state.durable_operations,
        app.state.executor,
        max_physical_concurrency=app.state.max_concurrent_executions,
        slots=app.state.execution_slots,
    )
    stop = asyncio.Event()
    worker = asyncio.create_task(dispatcher.run(stop))
    app.state.durable_dispatcher = dispatcher
    try:
        yield
    finally:
        app.state.durable_dispatcher = None
        stop.set()
        timeout = app.state.durable_shutdown_timeout_s
        try:
            await asyncio.wait_for(worker, timeout)
        except TimeoutError:
            # Cancelled mid-drain: unfinished commands keep their durable lease
            # and become recoverable once it expires (no completion is claimed).
            LOG.warning(
                "durable dispatcher drain exceeded %.1fs; cancelled, "
                "in-flight operations remain recoverable from the durable store",
                timeout,
            )


def _publish_submit_schema(app: FastAPI) -> None:
    """Add the manually parsed ``:submit`` body to the published components."""
    build = app.openapi

    def openapi() -> dict[str, Any]:
        cached = app.openapi_schema is not None
        schema = build()
        if not cached:
            schema.setdefault("components", {}).setdefault("schemas", {})["SubmitRequest"] = (
                SubmitRequest.model_json_schema(ref_template="#/components/schemas/{model}")
            )
        return schema

    app.openapi = openapi  # type: ignore[method-assign]


def _shutdown_timeout_from_env() -> float:
    raw = os.getenv(DURABLE_SHUTDOWN_TIMEOUT_ENV)
    if raw is None:
        return DEFAULT_DURABLE_SHUTDOWN_TIMEOUT_S
    try:
        value = float(raw)
    except ValueError:
        value = 0.0
    if not 0 < value < float("inf"):
        raise ConfigurationError(f"{DURABLE_SHUTDOWN_TIMEOUT_ENV} must be a positive number")
    return value


def _store_from(providers: ProviderRegistry) -> ArtifactStore | None:
    fallback_mode = os.getenv("TOOLBOX_ARTIFACT_FALLBACK_MODE", "disabled")
    if fallback_mode not in FALLBACK_MODES:
        raise ConfigurationError("TOOLBOX_ARTIFACT_FALLBACK_MODE must be disabled, local or shared")
    candidates = providers.for_capability("artifact.store")
    if not candidates:
        return None

    def first_available(descriptors: list[ProviderDescriptor]) -> ArtifactStore | None:
        for descriptor in descriptors:
            if _is_unresolved({**descriptor.config, "endpoint": descriptor.endpoint or ""}):
                continue
            try:
                store = _create_store(descriptor)
            except (ConfigurationError, OSError) as exc:
                LOG.warning("artifact store provider %s disabled: %s", descriptor.id, exc)
                continue
            if isinstance(store, ArtifactStore):
                return store
        return None

    s3_candidates = [d for d in candidates if d.transport == "s3"]
    primary = first_available(s3_candidates)
    fallback = first_available([d for d in candidates if d.transport != "s3"])
    if primary is not None and fallback is not None:
        return FailoverArtifactStore(primary, fallback, fallback_mode=fallback_mode)
    if primary is None and fallback is not None:
        # Without S3, filesystem is the primary store, not an outage fallback.
        # Each replica then writes to its own disk unless that path is shared.
        if s3_candidates:
            LOG.warning(
                "S3 artifact store is declared but could not be configured (unresolved "
                "endpoint or startup failure); using the filesystem as the primary store. "
                "Replicas on different hosts need a shared mount at this path."
            )
        else:
            LOG.warning(
                "no S3 artifact store is configured; using the filesystem as the primary "
                "store. Replicas on different hosts need a shared mount at this path."
            )
    return primary or fallback


def _cache_from(providers: ProviderRegistry) -> ExecutionCache | None:
    candidates = [d for d in providers.descriptors() if d.transport == "redis"]
    if not candidates:
        return None
    descriptor = candidates[0]
    if _is_unresolved({"endpoint": descriptor.endpoint or ""}):
        return None
    try:
        return create_cache(descriptor)
    except ConfigurationError as exc:
        LOG.warning("execution cache disabled: %s", exc)
        return None


def _durable_store_from(
    injected: DurableOperationStore | None,
) -> DurableOperationStore | None:
    if injected is not None:
        require_supported_sqlite_version()
        return injected
    config = DurableStoreConfig.from_env()
    if config is None:
        return None
    durable = DurableOperationStore(config)
    durable.initialize()
    return durable


def _is_unresolved(values: dict[str, object]) -> bool:
    return any("${" in str(v) for v in values.values())
