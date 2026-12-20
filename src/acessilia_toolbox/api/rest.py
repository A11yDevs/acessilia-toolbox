"""REST facade over the capability registry."""

from __future__ import annotations

import contextlib
import logging
import os
import tempfile
from collections.abc import Iterator, Mapping
from typing import Annotated, Any, BinaryIO, cast
from urllib.parse import quote

import httpx
from fastapi import APIRouter, Depends, File, Form, Header, Query, Request, Response, UploadFile
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from starlette.concurrency import run_in_threadpool

from acessilia_toolbox import __version__
from acessilia_toolbox.api import auth
from acessilia_toolbox.api.auth import require_api_key
from acessilia_toolbox.api.blocking import run_blocking
from acessilia_toolbox.api.durable_dispatcher import DurableDispatcher
from acessilia_toolbox.api.durable_wiring import (
    AUTHORITY_ID_EXPECTED_HEADER,
    AUTHORITY_ID_HEADER,
    LEGACY_AUTHORITY_ID_EXPECTED_HEADER,
    OPERATIONS_PROFILE,
    OPERATIONS_PROFILE_HEADER,
    admit_and_run,
    cancel_via_durable_store,
    replay_response,
    status_payload,
)
from acessilia_toolbox.api.operation_identity import (
    artifact_identity,
    execution_binding,
    request_fingerprint,
    upload_identity,
)
from acessilia_toolbox.api.parameter_form import (
    PARAMETER_FIELD,
    ParameterFormRoute,
    strict_parameter_form,
    validate_parameter_wire,
)
from acessilia_toolbox.api.parameters import (
    MAX_PARAMETER_BYTES,
    MAX_PARAMETER_DEPTH,
    MAX_PARAMETER_NODES,
)
from acessilia_toolbox.api.parameters import parse_parameters as _parse_parameters
from acessilia_toolbox.api.schemas import (
    CapabilityDetail,
    CapabilitySummary,
    ErrorResponse,
    ExecutionResponse,
    HealthResponse,
    OperationCancelResponse,
    OutputValidationSnapshot,
    ReadinessChecks,
    ReadinessResponse,
    StorageReadinessDetails,
    UploadLimitResponse,
)
from acessilia_toolbox.core.artifact import ArtifactRef, ArtifactReference, reference_of
from acessilia_toolbox.core.capability import CapabilityRegistry
from acessilia_toolbox.core.dataset_bindings import DATASET_REST_BINDINGS
from acessilia_toolbox.core.durable_operations import DurableOperationStore
from acessilia_toolbox.core.durable_operations_policy import (
    OperationAuthorityUnavailableError,
    OperationConflictError,
    validate_identifier,
)
from acessilia_toolbox.core.errors import (
    AuthorizationError,
    CapabilityNotFoundError,
    DatasetNotFoundError,
    InvalidInputError,
    OperationCancelledError,
    OperationNotFoundError,
    ProviderUnavailableError,
    UnsupportedMediaTypeError,
    UploadTooLargeError,
)
from acessilia_toolbox.core.executor import CapabilityExecutor
from acessilia_toolbox.core.operations import (
    Operation,
    OperationRegistry,
    ensure_not_cancelled,
)
from acessilia_toolbox.core.pddl import (
    capability_action,
    domain_fragment,
    predicates_list,
)
from acessilia_toolbox.core.provider import ProviderHealth, ProviderRegistry
from acessilia_toolbox.operations.math_recognize import (
    CAPABILITY_ID as SUBMIT_CAPABILITY_ID,
)
from acessilia_toolbox.operations.math_recognize import (
    CAPABILITY_VERSION as SUBMIT_CAPABILITY_VERSION,
)
from acessilia_toolbox.providers import create_adapter

# Public router: endpoints that do not require authentication.
public_router = APIRouter(prefix="/v1")

# Authenticated router: every endpoint requires a valid API key.
router = APIRouter(
    prefix="/v1",
    dependencies=[Depends(require_api_key)],
    route_class=ParameterFormRoute,
)

def _dataset_admission(request: Request) -> Iterator[None]:
    """Give every dedicated dataset request one shared execution slot."""
    slots = request.app.state.execution_slots
    if not slots.acquire(blocking=False):
        raise ProviderUnavailableError("execution capacity exhausted; retry later")
    try:
        yield
    finally:
        slots.release()


# Dataset router: authenticated dataset access endpoints.
dataset_router = APIRouter(
    prefix="/v1/datasets",
    dependencies=[Depends(require_api_key), Depends(_dataset_admission)],
    tags=["datasets"],
)

ERROR_RESPONSES: dict[int | str, dict[str, Any]] = {
    400: {"model": ErrorResponse},
    404: {"model": ErrorResponse},
    409: {"model": ErrorResponse},
    415: {"model": ErrorResponse},
    500: {"model": ErrorResponse},
    502: {"model": ErrorResponse},
    503: {"model": ErrorResponse},
    504: {"model": ErrorResponse},
}

UPLOAD_ERROR_RESPONSES: dict[int | str, dict[str, Any]] = {
    **ERROR_RESPONSES,
    # Keep the published document stable across HTTPStatus phrase changes.
    413: {"model": ErrorResponse | UploadLimitResponse, "description": "Content Too Large"},
}

MAX_UPLOAD_BYTES = 200 * 1024 * 1024
LOG = logging.getLogger(__name__)

#: Operation headers are additive: a client that omits them keeps the legacy
#: one-request behaviour and no cancellable state is retained.
OPERATION_ID_HEADER = "X-Acessilia-Operation-Id"
TASK_ID_HEADER = "X-Acessilia-Task-Id"
ATTEMPT_ID_HEADER = "X-Acessilia-Attempt-Id"


def operations(request: Request) -> OperationRegistry:
    registry: OperationRegistry = request.app.state.operations
    return registry


def durable_store(request: Request) -> DurableOperationStore | None:
    """The opt-in durable operational store, or ``None`` when not configured.

    When present, execution/cancellation for requests carrying an
    ``operation_id`` are driven by this store instead of the process-local
    ``OperationRegistry`` (#255); see ``acessilia_toolbox.api.durable_wiring``.
    """
    store: DurableOperationStore | None = getattr(
        request.state, "bound_durable_store", getattr(request.app.state, "durable_operations", None)
    )
    return store


def operational_authority(
    request: Request,
    response: Response,
    expected: Annotated[str | None, Header(alias=AUTHORITY_ID_EXPECTED_HEADER)] = None,
    alias: Annotated[str | None, Header(alias=LEGACY_AUTHORITY_ID_EXPECTED_HEADER)] = None,
    profile: Annotated[str | None, Header(alias=OPERATIONS_PROFILE_HEADER)] = None,
) -> None:
    """Runs after authentication, before preparation, against the admitting store."""
    if expected is not None and alias is not None and expected != alias:
        raise InvalidInputError("conflicting expected authority headers")
    expected = expected if expected is not None else alias
    request.state.expected_authority_id = expected
    if profile is not None and profile != OPERATIONS_PROFILE:
        raise InvalidInputError("unsupported operations profile")
    if (
        profile == OPERATIONS_PROFILE
        and request.method == "POST"
        and request.url.path.endswith(":cancel")
        and expected is None
    ):
        # Candidate cancellation must name the previously observed store BEFORE
        # mutation. Legacy callers retain their optional-header contract.
        raise InvalidInputError(
            "expected authority is required for candidate cancellation",
            field="expected_authority_id",
        )
    if (
        request.url.path.endswith(":execute")
        and request.headers.get(OPERATION_ID_HEADER) is None
        and expected is None
        and profile is None
    ):
        return
    store = durable_store(request)
    request.state.bound_durable_store = store
    if store is None:
        if (
            expected is not None
            or profile is not None
            or (request.method == "GET" and "/operations/" in request.url.path)
        ):
            raise OperationAuthorityUnavailableError("durable operational authority is unavailable")
        return
    if not auth.TOOLBOX_API_KEY:
        raise AuthorizationError("durable operational routes require an API key")
    authority_id = store.operational_identity()
    request.state.authority_id = authority_id
    response.headers[AUTHORITY_ID_HEADER] = authority_id
    store.operational_identity(expected)


@router.get(
    "/operations/authority",
    dependencies=[Depends(operational_authority)],
    responses=ERROR_RESPONSES,
    tags=["operations"],
)
def get_operational_authority(request: Request) -> dict[str, str]:
    return {
        "contract_version": OPERATIONS_PROFILE,
        "authority_id": request.state.authority_id,
    }


@router.get(
    "/operations/{operation_id}",
    dependencies=[Depends(operational_authority)],
    responses=ERROR_RESPONSES,
    tags=["operations"],
)
def get_operation_status(
    operation_id: str,
    request: Request,
    task_id: Annotated[str | None, Header(alias=TASK_ID_HEADER)] = None,
) -> dict[str, Any]:
    store = durable_store(request)
    assert store is not None
    record = store.get_operation(
        operation_id,
        task_id=validate_identifier(task_id, "task_id"),
        expected_authority_id=request.state.expected_authority_id,
    )
    store.reconcile()
    record = store.get_operation(
        operation_id,
        task_id=validate_identifier(task_id, "task_id"),
        expected_authority_id=request.state.expected_authority_id,
    )
    return status_payload(record)


@router.get(
    "/operations/{operation_id}/result",
    dependencies=[Depends(operational_authority)],
    responses=ERROR_RESPONSES,
    tags=["operations"],
)
def get_operation_result(
    operation_id: str,
    request: Request,
    task_id: Annotated[str | None, Header(alias=TASK_ID_HEADER)] = None,
) -> dict[str, Any]:
    store = durable_store(request)
    assert store is not None
    task_id = validate_identifier(task_id, "task_id")
    expected = request.state.expected_authority_id
    result = replay_response(
        store, operation_id, task_id=task_id, expected_authority_id=expected,
        runner=executor(request),
    )
    status = status_payload(
        store.get_operation(operation_id, task_id=task_id, expected_authority_id=expected)
    )
    return {
        **result.model_dump(mode="json"),
        **{
            key: status[key]
            for key in (
                "contract_version",
                "authority_id",
                "operation_id",
                "capability_version",
                "attempt",
                "retention",
            )
        },
    }


class SubmitRequest(BaseModel):
    """ADR-0044 ``OperationSubmitRequest``: closed, immutable artifact reference."""

    model_config = ConfigDict(extra="forbid")

    artifact_id: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    provider: str | None = None
    version: int | None = Field(default=None, ge=1)
    parameters: dict[str, Any] | None = None
    language: str = "pt-BR"
    no_cache: bool = False


SUBMIT_POLL_AFTER_MS = 1000


@router.post(
    "/capabilities/{capability_id}:submit",
    dependencies=[Depends(operational_authority)],
    status_code=202,
    responses=ERROR_RESPONSES,
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {
                "application/json": {"schema": {"$ref": "#/components/schemas/SubmitRequest"}}
            },
        }
    },
    tags=["operations"],
)
async def submit_capability(
    capability_id: str,
    request: Request,
    response: Response,
    operation_id: Annotated[str | None, Header(alias=OPERATION_ID_HEADER)] = None,
    task_id: Annotated[str | None, Header(alias=TASK_ID_HEADER)] = None,
) -> dict[str, Any]:
    """Admit a durable asynchronous operation without executing it (#322, ADR-0044).

    Fresh admission is ``202``; an identical replay inside the retention window
    is ``200`` with ``deduplicated: true`` and never re-executes. Only the
    ``math.recognize@2`` slice of the durable dispatcher is submittable.
    """
    durable = durable_store(request)
    dispatcher: DurableDispatcher | None = getattr(request.app.state, "durable_dispatcher", None)
    if durable is None or dispatcher is None:
        raise OperationAuthorityUnavailableError("durable asynchronous submission is not enabled")
    bound_operation_id = validate_identifier(operation_id, "operation_id")
    bound_task_id = validate_identifier(task_id, "task_id")
    media_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    if media_type != "application/json":
        raise UnsupportedMediaTypeError("submit requires Content-Type: application/json")
    expected_authority_id = request.state.expected_authority_id
    if expected_authority_id is None:
        expected_authority_id = durable.authority_id
    try:
        body = SubmitRequest.model_validate_json(await request.body())
    except ValidationError as exc:
        first = exc.errors()[0]
        field = ".".join(str(part) for part in first["loc"]) or None
        raise InvalidInputError(
            f"invalid submit request: {first['msg']}", field=field
        ) from None
    manifest = capabilities(request).get(capability_id, body.version)
    if (manifest.id, manifest.version) != (SUBMIT_CAPABILITY_ID, SUBMIT_CAPABILITY_VERSION):
        raise CapabilityNotFoundError(
            f"{capability_id}@{manifest.version} does not support asynchronous submission"
        )
    descriptor = providers(request).resolve(manifest.id, body.provider)
    record = await dispatcher.submit(
        operation_id=bound_operation_id,
        task_id=bound_task_id,
        provider_id=descriptor.id,
        input_artifact_id=body.artifact_id,
        expected_authority_id=expected_authority_id,
        parameters=body.parameters,
        language=body.language,
        no_cache=body.no_cache,
    )
    response.headers[AUTHORITY_ID_HEADER] = record.authority_id
    response.headers["Location"] = f"/v1/operations/{quote(record.operation_id, safe='')}"
    payload = status_payload(record)
    payload["deduplicated"] = record.deduplicated
    if not record.terminal:
        payload["poll_after_ms"] = SUBMIT_POLL_AFTER_MS
        response.headers["Retry-After"] = str(max(1, SUBMIT_POLL_AFTER_MS // 1000))
    if record.deduplicated:
        response.status_code = 200
    return payload


@router.get(
    "/diagnostics/output-validation", response_model=OutputValidationSnapshot, tags=["diagnostics"]
)
def output_validation_diagnostics(request: Request) -> dict[str, Any]:
    """Process-local, payload-free counters for observe/enforce rollout."""
    runner: CapabilityExecutor = request.app.state.executor
    return runner.output_validation.snapshot()


def _begin_operation(
    request: Request,
    *,
    capability_id: str,
    operation_id: str | None,
    task_id: str | None,
    attempt_id: str | None,
) -> tuple[Operation | None, bool]:
    if operation_id is None:
        return None, True
    return operations(request).begin(
        operation_id,
        task_id=task_id,
        attempt_id=attempt_id,
        capability_id=capability_id,
    )


def _record_failure(
    request: Request,
    operation: Operation | None,
    error: BaseException,
    *,
    execution_started: bool,
) -> None:
    if operation is None:
        return
    if execution_started or isinstance(error, OperationCancelledError):
        operations(request).finish(operation, "failed", error=error)
    else:
        operations(request).release(operation, error=error)
    if operation.state == "cancelled" and isinstance(error, Exception):
        # Honor the terminal decision for HTTP errors too. Control exceptions
        # still propagate to the owner's runtime after cleanup.
        raise OperationCancelledError(
            "operation was cancelled", operation_id=operation.operation_id
        ) from None


def _commit_success(request: Request, operation: Operation | None, result: Any) -> None:
    if operation is not None:
        final = operations(request).finish(operation, "finished", result=result)
        if final == "cancelled":
            raise OperationCancelledError(
                "operation was cancelled", operation_id=operation.operation_id
            )


def _release_operation(
    request: Request,
    operation: Operation | None,
    error: BaseException,
) -> None:
    """Forget an operation refused before execution, so a retry is admitted."""
    if operation is None:
        return
    operations(request).release(operation, error=error)


async def _join_operation(operation: Operation, request: Request, fingerprint: str) -> Any:
    """Wait for the owner request and return its result, without a new slot.

    A retry with the same ``operation_id`` must not run the provider again.
    Async notifications leave the worker pool available to the owner and cancel
    route, including while the owner's request identity is still being prepared.
    """
    if not operation.request_ready.is_set():
        await operations(request).wait_for(operation, request_ready=True)
    operations(request).check_request(operation, fingerprint)
    if not operation.terminal:
        await operations(request).wait_for(operation)
    if operation.cancel_requested or operation.state == "cancelled":
        raise OperationCancelledError(
            "operation was cancelled", operation_id=operation.operation_id
        )
    error = operation.error
    if error is not None:
        raise error
    return operation.result


async def _operation_input(
    file: UploadFile | None,
    artifact_id: str | None,
    *,
    default_filename: str | None = "upload",
) -> dict[str, Any]:
    if file is not None and artifact_id:
        raise InvalidInputError("provide either a file or an artifact_id, not both")
    if file is not None:
        await _check_upload_stream(file)
        return await run_blocking(
            upload_identity, file, max_bytes=MAX_UPLOAD_BYTES, default_filename=default_filename
        )
    if artifact_id:
        return artifact_identity(artifact_id)
    raise InvalidInputError("a file or an artifact_id is required")


def capabilities(request: Request) -> CapabilityRegistry:
    registry: CapabilityRegistry = request.app.state.capabilities
    return registry


def providers(request: Request) -> ProviderRegistry:
    registry: ProviderRegistry = request.app.state.providers
    return registry


def executor(request: Request) -> CapabilityExecutor:
    instance: CapabilityExecutor = request.app.state.executor
    return instance


@public_router.get("/health", response_model=HealthResponse, tags=["health"])
def health() -> HealthResponse:
    return HealthResponse(
        status="healthy",
        version=__version__,
        git_commit=os.getenv("GIT_COMMIT", ""),
        image_tag=os.getenv("IMAGE_TAG", ""),
    )


@public_router.get(
    "/ready",
    response_model=ReadinessResponse,
    responses={
        400: {"model": ErrorResponse, "description": "Invalid provider"},
        503: {"model": ReadinessResponse, "description": "Service unavailable"},
    },
    tags=["health"],
)
def ready(request: Request, provider: str | None = None) -> JSONResponse:
    from acessilia_toolbox.providers.storage import storage_readiness

    checks = {"catalog": False, "structure": False, "storage": False}
    ready_provider = (os.getenv("TOOLBOX_READY_PROVIDER") or "docling").strip() or "docling"
    if provider is not None and provider != ready_provider:
        raise InvalidInputError(
            "the public readiness route only checks TOOLBOX_READY_PROVIDER",
            provider=ready_provider,
        )
    try:
        request.app.state.capabilities.get("document.structure.extract")
        checks["catalog"] = True
    except Exception:
        LOG.warning("readiness capability catalog check failed", exc_info=True)
    try:
        descriptor = request.app.state.providers.resolve(
            "document.structure.extract",
            ready_provider,
        )
        if descriptor.transport == "http" and descriptor.endpoint:
            with httpx.Client(base_url=descriptor.endpoint, timeout=2.0) as client:
                response = client.get(descriptor.health_path)
                checks["structure"] = response.status_code == 200
                if not checks["structure"]:
                    LOG.warning(
                        "readiness structural provider %s returned HTTP %s",
                        ready_provider,
                        response.status_code,
                    )
        else:
            health = create_adapter(descriptor).health()
            checks["structure"] = health.healthy
            if not checks["structure"]:
                LOG.warning(
                    "readiness structural provider %s is unhealthy: %s",
                    ready_provider,
                    health.detail or "provider reported unhealthy",
                )
    except Exception:
        LOG.warning(
            "readiness structural provider check failed for %s",
            ready_provider,
            exc_info=True,
        )
    storage_details = None
    try:
        storage_status = storage_readiness(request.app.state.store)
        checks["storage"] = storage_status.ready
    except Exception:
        LOG.warning("readiness storage check failed", exc_info=True)
    else:
        # Optional diagnostics must not change the observed write availability.
        try:
            storage_details = StorageReadinessDetails.model_validate(
                storage_status, from_attributes=True
            )
        except Exception:
            LOG.warning("readiness storage diagnosis validation failed", exc_info=True)
    durable_ready = True
    durable_target = getattr(request.app.state, "durable_operations", None)
    if durable_target is not None:
        from acessilia_toolbox.core.durable_operations import (
            DurableStoreConfig,
            check_durable_store_readiness,
        )

        try:
            durable_status = (
                check_durable_store_readiness(durable_target)
                if isinstance(durable_target, DurableStoreConfig)
                else durable_target.readiness()
            )
            durable_ready = durable_status.ready
            if not durable_ready:
                LOG.warning(
                    "readiness durable operational store check failed: reason=%s detail=%s",
                    durable_status.reason,
                    durable_status.detail,
                )
        except Exception:
            durable_ready = False
            LOG.warning("readiness durable operational store check failed", exc_info=True)
    healthy = all(checks.values()) and durable_ready
    payload = ReadinessResponse(
        status="ready" if healthy else "unavailable",
        checks=ReadinessChecks(**checks),
        storage=storage_details,
    )
    return JSONResponse(payload.model_dump(mode="json"), status_code=200 if healthy else 503)


@router.get("/capabilities", response_model=list[CapabilitySummary], tags=["capabilities"])
def list_capabilities(
    registry: Annotated[CapabilityRegistry, Depends(capabilities)],
    provider_registry: Annotated[ProviderRegistry, Depends(providers)],
) -> list[CapabilitySummary]:
    latest = {manifest.key for manifest in registry.latest()}
    return [
        CapabilitySummary.of(
            manifest,
            _registered(provider_registry, manifest.id),
            latest=manifest.key in latest,
        )
        for manifest in registry.manifests()
    ]


@router.get(
    "/capabilities/{capability_id}",
    response_model=CapabilityDetail,
    responses=ERROR_RESPONSES,
    tags=["capabilities"],
)
def get_capability(
    capability_id: str,
    registry: Annotated[CapabilityRegistry, Depends(capabilities)],
    provider_registry: Annotated[ProviderRegistry, Depends(providers)],
    version: int | None = None,
) -> CapabilityDetail:
    manifest = registry.get(capability_id, version)
    return CapabilityDetail.of(
        manifest,
        _registered(provider_registry, manifest.id),
        latest=manifest.version == registry.get(capability_id).version,
    )


def _registered(registry: ProviderRegistry, capability_id: str) -> list[str]:
    """Providers registered here for a capability; what a client can execute."""
    return [descriptor.id for descriptor in registry.for_capability(capability_id)]


@router.post(
    "/capabilities/{capability_id}:execute",
    dependencies=[Depends(operational_authority)],
    response_model=ExecutionResponse,
    responses=UPLOAD_ERROR_RESPONSES,
    tags=["capabilities"],
)
@strict_parameter_form
async def execute_capability(
    capability_id: str,
    runner: Annotated[CapabilityExecutor, Depends(executor)],
    request: Request,
    response: Response,
    file: Annotated[UploadFile | None, File(description="Document to process")] = None,
    artifact_id: Annotated[str | None, Form(description="Stored input")] = None,
    provider: Annotated[str | None, Form()] = None,
    parameters: Annotated[
        str | None,
        Form(
            alias=PARAMETER_FIELD,
            description=(
                "Strict UTF-8 field in multipart or URL-encoded forms (only UTF-8 charsets); "
                "JSON object with unique keys, "
                "finite numbers, UTF-8 encodable decoded strings, at most "
                f"{MAX_PARAMETER_DEPTH} container levels, {MAX_PARAMETER_BYTES} encoded "
                f"bytes and {MAX_PARAMETER_NODES} decoded values"
            ),
        ),
    ] = None,
    language: Annotated[str, Form()] = "pt-BR",
    version: Annotated[int | None, Form()] = None,
    no_cache: Annotated[bool, Form(description="Skip execution cache")] = False,
    operation_id: Annotated[str | None, Header(alias=OPERATION_ID_HEADER)] = None,
    task_id: Annotated[str | None, Header(alias=TASK_ID_HEADER)] = None,
    attempt_id: Annotated[str | None, Header(alias=ATTEMPT_ID_HEADER)] = None,
    expected_authority_id: Annotated[str | None, Header(alias=AUTHORITY_ID_EXPECTED_HEADER)] = None,
) -> ExecutionResponse:
    durable = durable_store(request)
    if operation_id is not None and durable is not None:
        try:
            result = await _execute_capability_durable(
                request,
                runner,
                capability_id,
                file=file,
                artifact_id=artifact_id,
                provider=provider,
                parameters=parameters,
                language=language,
                version=version,
                no_cache=no_cache,
                operation_id=operation_id,
                task_id=task_id,
                expected_authority_id=request.state.expected_authority_id,
            )
        except OperationConflictError as exc:
            if request.headers.get(OPERATIONS_PROFILE_HEADER) == OPERATIONS_PROFILE:
                raise
            raise InvalidInputError(exc.message) from None
        response.headers[AUTHORITY_ID_HEADER] = durable.authority_id
        return result
    slots = request.app.state.execution_slots
    operation, owner = _begin_operation(
        request,
        capability_id=capability_id,
        operation_id=operation_id,
        task_id=task_id,
        attempt_id=attempt_id,
    )
    if owner and not slots.acquire(blocking=False):
        error = ProviderUnavailableError("execution capacity exhausted; retry later")
        _release_operation(request, operation, error)
        raise error
    execution_started = False
    admission = contextlib.ExitStack()
    try:
        if operation is not None and not owner:
            admission.enter_context(operations(request).joining(operation))
        validate_parameter_wire(request)
        parsed = _parse_parameters(parameters)
        if operation is not None:
            with operations(request).preparing():
                source = await _operation_input(file, artifact_id)
                fingerprint, provider, version = execution_binding(
                    capabilities(request),
                    providers(request),
                    capability_id=capability_id,
                    provider_id=provider,
                    capability_version=version,
                    source=source,
                    parameters=parsed,
                    language=language,
                    no_cache=no_cache,
                )
            if not owner:
                return cast(
                    ExecutionResponse, await _join_operation(operation, request, fingerprint)
                )
            ensure_not_cancelled(operation)
            operations(request).bind_request(operation, fingerprint)
        with contextlib.ExitStack() as stack:
            payload, filename, media_type = await _execution_input(
                runner,
                stack,
                file,
                artifact_id,
                capability_id=capability_id,
                upload_checked=operation is not None,
            )
            ensure_not_cancelled(operation)
            execution_started = True
            result = await _execute_prepared(
                runner,
                capability_id,
                payload,
                filename,
                media_type,
                provider,
                parsed,
                language,
                version,
                no_cache,
                operation=operation,
            )
        ensure_not_cancelled(operation)
        if operation is not None:
            # The owner keeps its execution slot until snapshot work drains.
            # This bounds serialization concurrency without blocking the loop.
            await run_blocking(_commit_success, request, operation, result)
        return result
    except BaseException as exc:
        if owner:
            _record_failure(request, operation, exc, execution_started=execution_started)
        raise
    finally:
        admission.close()
        if owner:
            slots.release()


async def _execute_capability_durable(
    request: Request,
    runner: CapabilityExecutor,
    capability_id: str,
    *,
    file: UploadFile | None,
    artifact_id: str | None,
    provider: str | None,
    parameters: str | None,
    language: str,
    version: int | None,
    no_cache: bool,
    operation_id: str,
    task_id: str | None,
    expected_authority_id: str | None,
) -> ExecutionResponse:
    """Admission/execution/cancellation driven by the durable store (#255).

    Mirrors the legacy owner path's input resolution (``_operation_input``,
    ``_execution_input``) exactly, but delegates identity, idempotent replay,
    ownership and terminal commit to ``DurableOperationStore`` instead of
    ``OperationRegistry``: see ``acessilia_toolbox.api.durable_wiring``.
    """
    durable = durable_store(request)
    assert durable is not None  # caller already checked
    bound_task_id = validate_identifier(task_id, "task_id")
    validate_parameter_wire(request)
    parsed = _parse_parameters(parameters)
    manifest = capabilities(request).get(capability_id, version)
    descriptor = providers(request).resolve(manifest.id, provider)
    source = await _operation_input(file, artifact_id)
    with contextlib.ExitStack() as stack:

        async def prepare_input() -> tuple[bytes | BinaryIO, str, str]:
            return await _execution_input(
                runner,
                stack,
                file,
                artifact_id,
                capability_id=capability_id,
                upload_checked=True,
            )

        return await admit_and_run(
            durable=durable,
            runner=runner,
            slots=request.app.state.execution_slots,
            max_physical_concurrency=request.app.state.max_concurrent_executions,
            capability_id=capability_id,
            provider_id=descriptor.id,
            capability_version=manifest.version,
            contract_binding={
                **manifest.identity_binding(),
                **({"uploaded_input": dict(source)} if source.get("kind") != "artifact" else {}),
            },
            provider_binding=descriptor.model_dump(mode="json"),
            operation_id=operation_id,
            task_id=bound_task_id,
            source=source,
            prepare_input=prepare_input,
            parameters=parsed,
            language=language,
            no_cache=no_cache,
            expected_authority_id=expected_authority_id,
        )


async def _execution_input(
    runner: CapabilityExecutor,
    stack: contextlib.ExitStack,
    file: UploadFile | None,
    artifact_id: str | None,
    *,
    capability_id: str,
    upload_checked: bool = False,
) -> tuple[bytes | BinaryIO, str, str]:
    payload: bytes | BinaryIO
    if file is not None and not artifact_id:
        if not upload_checked:
            await _check_upload_stream(file)
        payload, filename, media_type = (
            file.file,
            file.filename or "upload",
            file.content_type or "application/octet-stream",
        )
    elif artifact_id and file is None:
        payload = stack.enter_context(tempfile.TemporaryFile())  # noqa: SIM115
        ref = await run_blocking(
            runner.retrieve_artifact_to, artifact_id, payload, max_bytes=MAX_UPLOAD_BYTES
        )
        filename, media_type = ref.filename or "artifact", ref.media_type
    else:
        payload, filename, media_type = await _resolve_input(runner, file, artifact_id)
    if isinstance(payload, bytes) and len(payload) > MAX_UPLOAD_BYTES:
        raise InvalidInputError(
            f"upload exceeds {MAX_UPLOAD_BYTES} bytes", capability=capability_id
        )
    return payload, filename, media_type


async def _execute_prepared(
    runner: CapabilityExecutor,
    capability_id: str,
    payload: bytes | BinaryIO,
    filename: str,
    media_type: str,
    provider: str | None,
    parameters: Mapping[str, Any],
    language: str,
    version: int | None,
    no_cache: bool,
    *,
    operation: Operation | None = None,
) -> ExecutionResponse:

    result = await run_blocking(
        runner.execute,
        capability_id,
        payload,
        filename=filename,
        media_type=media_type,
        provider_id=provider,
        capability_version=version,
        parameters=parameters,
        language=language,
        no_cache=no_cache,
        operation=operation,
    )
    return ExecutionResponse(
        status=result.status,
        capability=result.capability,
        provider=result.provider,
        artifacts=result.artifacts,
        document=result.document,
        provenance=result.provenance,
    )


@router.post(
    "/operations/{operation_id}:cancel",
    dependencies=[Depends(operational_authority)],
    response_model=OperationCancelResponse,
    responses=ERROR_RESPONSES,
    tags=["operations"],
)
def cancel_operation(
    operation_id: str,
    request: Request,
    response: Response,
    task_id: Annotated[str | None, Header(alias=TASK_ID_HEADER)] = None,
    expected_authority_id: Annotated[str | None, Header(alias=AUTHORITY_ID_EXPECTED_HEADER)] = None,
) -> OperationCancelResponse:
    """Request cancellation; never claim the provider stopped computing.

    ``cancel_requested`` is an acknowledgment, not confirmation.  The original
    execution reports ``cancelled`` when cancellation wins the terminal
    transition. Already-started artifact/cache writes may remain; an existing
    successful or failed terminal outcome is left intact.
    """
    durable = durable_store(request)
    if durable is not None:
        result = cancel_via_durable_store(
            durable,
            operation_id,
            task_id=validate_identifier(task_id, "task_id"),
            expected_authority_id=request.state.expected_authority_id,
        )
        response.headers[AUTHORITY_ID_HEADER] = durable.authority_id
        if request.headers.get(OPERATIONS_PROFILE_HEADER) == OPERATIONS_PROFILE:
            record = durable.get_operation(
                operation_id,
                task_id=validate_identifier(task_id, "task_id"),
                expected_authority_id=request.state.expected_authority_id,
            )
            return JSONResponse(  # type: ignore[return-value]
                content={
                    key: value
                    for key, value in status_payload(record).items()
                    if key
                    in {
                        "contract_version",
                        "authority_id",
                        "operation_id",
                        "state",
                        "cancel_requested",
                        "terminal",
                        "physical_execution",
                    }
                },
                headers={AUTHORITY_ID_HEADER: record.authority_id},
            )
        return result
    try:
        operation = operations(request).cancel(operation_id, task_id=task_id)
    except OperationNotFoundError:
        raise
    return OperationCancelResponse(
        operation_id=operation.operation_id,
        state=operation.state,
        cancel_requested=operation.cancel_requested,
    )


@router.post(
    "/artifacts",
    response_model=ArtifactReference,
    responses=UPLOAD_ERROR_RESPONSES,
    tags=["artifacts"],
)
async def store_artifact(
    runner: Annotated[CapabilityExecutor, Depends(executor)],
    file: Annotated[UploadFile, File(description="Content to store")],
    request: Request,
    operation_id: Annotated[str | None, Header(alias=OPERATION_ID_HEADER)] = None,
    task_id: Annotated[str | None, Header(alias=TASK_ID_HEADER)] = None,
    attempt_id: Annotated[str | None, Header(alias=ATTEMPT_ID_HEADER)] = None,
) -> ArtifactReference:
    """Store the upload; return ``artifact/reference@1``, as ``artifact.store`` declares.

    The stored record (with ``uri`` and ``filename``) stays readable on
    ``GET /v1/artifacts/{id}/metadata``.
    """
    if operation_id is not None and durable_store(request) is not None:
        raise OperationAuthorityUnavailableError(
            "identified artifact uploads are unsupported by the durable REST pilot; "
            "upload input without operation headers before identified capability execution",
            admission_committed=False,
            refusal_stage="pre_admission",
        )
    slots = request.app.state.execution_slots
    operation, owner = _begin_operation(
        request,
        capability_id="artifact.store",
        operation_id=operation_id,
        task_id=task_id,
        attempt_id=attempt_id,
    )
    if owner and not slots.acquire(blocking=False):
        error = ProviderUnavailableError("execution capacity exhausted")
        _release_operation(request, operation, error)
        raise error
    execution_started = False
    admission = contextlib.ExitStack()
    try:
        if operation is not None and not owner:
            admission.enter_context(operations(request).joining(operation))
        if operation is not None:
            with operations(request).preparing():
                source = await _operation_input(file, None, default_filename=None)
                fingerprint = request_fingerprint({"route": "artifact.store", "input": source})
            if not owner:
                return cast(
                    ArtifactReference, await _join_operation(operation, request, fingerprint)
                )
            ensure_not_cancelled(operation)
            operations(request).bind_request(operation, fingerprint)
        else:
            await _check_upload_stream(file)
        # A cancel observed before the store starts writes nothing. One that
        # arrives while the store runs cannot be undone: artifacts are
        # content-addressed and shared by every upload of the same bytes, so
        # the object is kept and only the reference is withheld.
        ensure_not_cancelled(operation)
        execution_started = True
        stored = await run_blocking(
            runner.store_artifact_stream,
            file.file,
            media_type=file.content_type or "application/octet-stream",
            filename=file.filename,
        )
        reference = reference_of(stored)
        ensure_not_cancelled(operation)
        if operation is not None:
            await run_blocking(_commit_success, request, operation, reference)
        return reference
    except BaseException as exc:
        if owner:
            _record_failure(request, operation, exc, execution_started=execution_started)
        raise
    finally:
        admission.close()
        if owner:
            slots.release()


@router.get("/artifacts/{artifact_id}", responses=ERROR_RESPONSES, tags=["artifacts"])
def retrieve_artifact(
    artifact_id: str,
    runner: Annotated[CapabilityExecutor, Depends(executor)],
) -> Response:
    payload, ref = runner.retrieve_artifact(artifact_id)
    headers = {"ETag": ref.artifact_id}
    if ref.filename:
        clean = "".join(char for char in ref.filename if ord(char) >= 32 and ord(char) != 127)
        encoded = quote(clean, safe="")
        fallback = (
            "".join(char for char in clean if ord(char) < 127 and char not in '"/\\') or "artifact"
        )
        headers["Content-Disposition"] = (
            f"attachment; filename=\"{fallback}\"; filename*=UTF-8''{encoded}"
        )
    return Response(content=payload, media_type=ref.media_type, headers=headers)


@router.get(
    "/artifacts/{artifact_id}/metadata",
    response_model=ArtifactRef,
    responses=ERROR_RESPONSES,
    tags=["artifacts"],
)
def artifact_metadata(
    artifact_id: str,
    runner: Annotated[CapabilityExecutor, Depends(executor)],
) -> ArtifactRef:
    return runner.stat_artifact(artifact_id)


@router.get("/providers", tags=["providers"])
def list_providers(
    registry: Annotated[ProviderRegistry, Depends(providers)],
) -> list[dict[str, Any]]:
    return [descriptor.public_payload() for descriptor in registry.descriptors()]


@router.get("/providers/{provider_id}", responses=ERROR_RESPONSES, tags=["providers"])
def get_provider(
    provider_id: str,
    registry: Annotated[ProviderRegistry, Depends(providers)],
) -> dict[str, Any]:
    return registry.get(provider_id).public_payload()


@router.get(
    "/providers/{provider_id}/health",
    response_model=ProviderHealth,
    responses=ERROR_RESPONSES,
    tags=["providers"],
)
def provider_health(
    provider_id: str,
    registry: Annotated[ProviderRegistry, Depends(providers)],
) -> ProviderHealth:
    return create_adapter(registry.get(provider_id)).health()


async def _check_upload_stream(file: UploadFile) -> None:
    if file.size is not None:
        if file.size > MAX_UPLOAD_BYTES:
            raise UploadTooLargeError(f"upload exceeds {MAX_UPLOAD_BYTES} bytes")
        if not file.size:
            raise InvalidInputError("empty payload")
        await run_blocking(file.file.seek, 0)
        return
    size = 0
    while chunk := await run_blocking(file.file.read, 1024 * 1024):
        size += len(chunk)
        if size > MAX_UPLOAD_BYTES:
            raise UploadTooLargeError(f"upload exceeds {MAX_UPLOAD_BYTES} bytes")
    if not size:
        raise InvalidInputError("empty payload")
    await run_blocking(file.file.seek, 0)


async def _read_upload(file: UploadFile) -> bytes:
    if file.size is not None and file.size > MAX_UPLOAD_BYTES:
        raise UploadTooLargeError(f"upload exceeds {MAX_UPLOAD_BYTES} bytes")
    payload = await file.read(MAX_UPLOAD_BYTES + 1)
    if len(payload) > MAX_UPLOAD_BYTES:
        raise UploadTooLargeError(f"upload exceeds {MAX_UPLOAD_BYTES} bytes")
    return payload


async def _resolve_input(
    runner: CapabilityExecutor,
    file: UploadFile | None,
    artifact_id: str | None,
) -> tuple[bytes, str, str]:
    """Accept either a direct upload or a reference to stored content."""
    if file is not None and artifact_id:
        raise InvalidInputError("provide either a file or an artifact_id, not both")
    if file is not None:
        return (
            await _read_upload(file),
            file.filename or "upload",
            file.content_type or "application/octet-stream",
        )
    if artifact_id:
        payload, ref = await run_in_threadpool(
            runner.retrieve_artifact, artifact_id, max_bytes=MAX_UPLOAD_BYTES
        )
        return payload, ref.filename or "artifact", ref.media_type
    raise InvalidInputError("a file or an artifact_id is required")


# ---------------------------------------------------------------------------
# Dataset endpoints
# ---------------------------------------------------------------------------


def _execute_dataset_operation(
    runner: CapabilityExecutor,
    providers: ProviderRegistry,
    capability: str,
    parameters: dict[str, Any],
) -> Any:
    """Execute the operation without a separate read of the requested revision."""
    binding = DATASET_REST_BINDINGS[capability]
    for provider in providers.for_capability(capability):
        try:
            return runner.execute(
                capability,
                b"{}",
                capability_version=binding.capability_version,
                filename="query.json",
                media_type="application/json",
                provider_id=provider.id,
                parameters=parameters,
            ).document
        except DatasetNotFoundError:
            continue
    dataset_id = parameters["dataset_id"]
    raise DatasetNotFoundError(f"unknown dataset '{dataset_id}'", dataset=dataset_id)


@dataset_router.get(
    "",
    response_model=list[dict[str, Any]],
    openapi_extra=DATASET_REST_BINDINGS["dataset.list"].openapi(),
)
def list_datasets(
    runner: Annotated[CapabilityExecutor, Depends(executor)],
    providers: Annotated[ProviderRegistry, Depends(providers)],
) -> list[dict[str, Any]]:
    """List all datasets available through the toolbox (all providers)."""
    datasets: list[dict[str, Any]] = []
    seen: set[str] = set()
    for provider_id in (d.id for d in providers.for_capability("dataset.list")):
        result = runner.execute(
            "dataset.list",
            b"{}",
            capability_version=DATASET_REST_BINDINGS["dataset.list"].capability_version,
            filename="query.json",
            media_type="application/json",
            provider_id=provider_id,
        )
        for ds in result.document:
            if ds.get("id") not in seen:
                seen.add(ds.get("id"))
                datasets.append(ds)
    return datasets


@dataset_router.get(
    "/{dataset_id}",
    response_model=dict[str, Any],
    openapi_extra=DATASET_REST_BINDINGS["dataset.describe"].openapi(),
)
def describe_dataset(
    dataset_id: str,
    runner: Annotated[CapabilityExecutor, Depends(executor)],
    providers: Annotated[ProviderRegistry, Depends(providers)],
    revision: str | None = Query(None, description="Git/HF revision to pin"),
) -> dict[str, Any]:
    """Get detailed metadata about a specific dataset."""
    result = _execute_dataset_operation(
        runner, providers, "dataset.describe",
        {"dataset_id": dataset_id, "revision": revision},
    )
    return result  # type: ignore[no-any-return]


@dataset_router.get(
    "/{dataset_id}/splits",
    response_model=list[dict[str, Any]],
    openapi_extra=DATASET_REST_BINDINGS["dataset.list_splits"].openapi(),
)
def list_dataset_splits(
    dataset_id: str,
    runner: Annotated[CapabilityExecutor, Depends(executor)],
    providers: Annotated[ProviderRegistry, Depends(providers)],
    revision: str | None = Query(None, description="Git/HF revision to pin"),
) -> list[dict[str, Any]]:
    """List available splits for a dataset."""
    result = _execute_dataset_operation(
        runner, providers, "dataset.list_splits",
        {"dataset_id": dataset_id, "revision": revision},
    )
    return result  # type: ignore[no-any-return]


@dataset_router.get(
    "/{dataset_id}/splits/{split}/items",
    response_model=list[dict[str, Any]],
    openapi_extra=DATASET_REST_BINDINGS["dataset.list_items"].openapi(),
)
def list_dataset_items(
    dataset_id: str,
    split: str,
    runner: Annotated[CapabilityExecutor, Depends(executor)],
    providers: Annotated[ProviderRegistry, Depends(providers)],
    revision: str | None = Query(None, description="Git/HF revision to pin"),
    limit: int = Query(100, ge=1, le=1000),
    offset: int = Query(0, ge=0),
) -> list[dict[str, Any]]:
    """List items in a dataset split with pagination."""
    result = _execute_dataset_operation(
        runner, providers, "dataset.list_items",
        {
            "dataset_id": dataset_id,
            "split": split,
            "revision": revision,
            "limit": limit,
            "offset": offset,
        },
    )
    return result  # type: ignore[no-any-return]


@dataset_router.get(
    "/{dataset_id}/splits/{split}/items/{item_id}",
    response_model=dict[str, Any],
    openapi_extra=DATASET_REST_BINDINGS["dataset.get_item"].openapi(),
)
def get_dataset_item(
    dataset_id: str,
    split: str,
    item_id: str,
    runner: Annotated[CapabilityExecutor, Depends(executor)],
    providers: Annotated[ProviderRegistry, Depends(providers)],
    revision: str | None = Query(None, description="Git/HF revision to pin"),
) -> dict[str, Any]:
    """Get a full item with artifact references and annotations."""
    result = _execute_dataset_operation(
        runner, providers, "dataset.get_item",
        {
            "dataset_id": dataset_id,
            "split": split,
            "item_id": item_id,
            "revision": revision,
        },
    )
    return result  # type: ignore[no-any-return]


@dataset_router.get(
    "/{dataset_id}/splits/{split}/items/{item_id}/artifacts/{path:path}",
    response_class=Response,
    openapi_extra=DATASET_REST_BINDINGS["dataset.get_artifact"].openapi(),
    responses={
        200: {
            "description": "Raw dataset artifact bytes",
            "content": {
                "application/octet-stream": {"schema": {"type": "string", "format": "binary"}},
            },
            "headers": {
                "X-Dataset-Revision": {
                    "description": "Immutable commit SHA used to retrieve the artifact",
                    "schema": {"type": "string"},
                },
                "X-Dataset-Requested-Revision": {
                    "description": "Revision parameter supplied by the caller",
                    "schema": {"type": "string"},
                },
            },
        }
    },
)
def get_dataset_artifact(
    dataset_id: str,
    split: str,
    item_id: str,
    path: str,
    runner: Annotated[CapabilityExecutor, Depends(executor)],
    providers: Annotated[ProviderRegistry, Depends(providers)],
    revision: str | None = Query(None, description="Git/HF revision to pin"),
) -> Response:
    """Retrieve the raw bytes of a dataset artifact."""
    doc = _execute_dataset_operation(
        runner, providers, "dataset.get_artifact",
        {
            "dataset_id": dataset_id,
            "split": split,
            "item_id": item_id,
            "artifact_path": path,
            "revision": revision,
        },
    )
    payload = bytes.fromhex(doc["payload"])
    media_type = doc.get("media_type", "application/octet-stream")
    headers = {}
    if doc.get("revision"):
        headers["X-Dataset-Revision"] = str(doc["revision"])
    if doc.get("requested_revision"):
        headers["X-Dataset-Requested-Revision"] = str(doc["requested_revision"])
    return Response(content=payload, media_type=media_type, headers=headers)


@dataset_router.get(
    "/{dataset_id}/splits/{split}/sample",
    response_model=list[dict[str, Any]],
    openapi_extra=DATASET_REST_BINDINGS["dataset.sample"].openapi(),
)
def sample_dataset(
    dataset_id: str,
    split: str,
    runner: Annotated[CapabilityExecutor, Depends(executor)],
    providers: Annotated[ProviderRegistry, Depends(providers)],
    revision: str | None = Query(None, description="Git/HF revision to pin"),
    n: int = Query(5, ge=1, le=100),
) -> list[dict[str, Any]]:
    """Get a random sample of items from a dataset split."""
    result = _execute_dataset_operation(
        runner, providers, "dataset.sample",
        {"dataset_id": dataset_id, "split": split, "revision": revision, "n": n},
    )
    return result  # type: ignore[no-any-return]


@dataset_router.post(
    "/{dataset_id}/sync",
    response_model=list[dict[str, Any]],
    openapi_extra=DATASET_REST_BINDINGS["dataset.sync"].openapi(),
)
def sync_dataset(
    dataset_id: str,
    runner: Annotated[CapabilityExecutor, Depends(executor)],
    providers: Annotated[ProviderRegistry, Depends(providers)],
    revision: str | None = Query(None, description="Git/HF revision to pin"),
    split: str | None = Query(None, description="Sync only this split"),
) -> list[dict[str, Any]]:
    """Re-mirror all artifacts for a dataset to the local artifact store.

    Requires mirroring to be enabled in the provider configuration.
    """
    result = _execute_dataset_operation(
        runner, providers, "dataset.sync",
        {
            "dataset_id": dataset_id,
            "revision": revision,
            "split": split,
        },
    )
    return result  # type: ignore[no-any-return]


#: The planning routes answer PDDL text, or fail closed with an ``ErrorResponse``
#: (``planning_not_representable``, 422) when a manifest has no planning meaning.
PDDL_TEXT: dict[str, Any] = {"content": {"text/plain": {"schema": {"type": "string"}}}}
PLANNING_ERROR_RESPONSES: dict[int | str, dict[str, Any]] = {
    200: {**PDDL_TEXT, "description": "PDDL text"},
    422: {
        "model": ErrorResponse,
        "description": "A capability has no PDDL representation; details.capabilities "
        "lists each one with its reason",
    },
}


@router.get(
    "/planning/domain",
    tags=["planning"],
    response_class=Response,
    responses=PLANNING_ERROR_RESPONSES,
)
def planning_domain(
    registry: Annotated[CapabilityRegistry, Depends(capabilities)],
) -> Response:
    return Response(
        content=domain_fragment(registry.latest()),
        media_type="text/plain",
    )


@router.get(
    "/planning/capabilities/{capability_id}",
    tags=["planning"],
    response_class=Response,
    responses={
        **PLANNING_ERROR_RESPONSES,
        404: {"model": ErrorResponse},
        # ``?version=`` that is not an integer still gets FastAPI's validation error.
        422: {
            "description": PLANNING_ERROR_RESPONSES[422]["description"]
            + ", or the query is invalid (HTTPValidationError)",
            "content": {
                "application/json": {
                    "schema": {
                        "anyOf": [
                            {"$ref": "#/components/schemas/ErrorResponse"},
                            {"$ref": "#/components/schemas/HTTPValidationError"},
                        ]
                    }
                }
            },
        },
    },
)
def planning_capability_action(
    capability_id: str,
    registry: Annotated[CapabilityRegistry, Depends(capabilities)],
    version: int | None = None,
) -> Response:
    return Response(
        content=capability_action(registry.get(capability_id, version)),
        media_type="text/plain",
    )


@router.get(
    "/planning/predicates",
    tags=["planning"],
    responses={422: PLANNING_ERROR_RESPONSES[422]},
)
def planning_predicates(
    registry: Annotated[CapabilityRegistry, Depends(capabilities)],
) -> list[str]:
    return predicates_list(registry)
