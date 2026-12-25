"""Request-contract validation that runs before the execution cache (#302).

A cache hit never reaches the provider, so a rule that only the adapter's
parser knows (a size or depth limit, a strict DTO) would not apply to a warm
entry. The executor therefore asks the selected adapter to validate the request
after resolving the provider and before it fingerprints, probes or reads the
cache. The executor learns nothing about the DTO: the adapter parses, and gets
its own parsed value back for the execution on a miss.

A capability version declares the coverage mandatory with
``execution.pre_cache_validation``; an adapter registers a validator with
``pre_cache_validated`` (see ``core.provider.PreCacheValidatingAdapter``). A
declared validator runs whether or not the manifest requires one, and for
``no_cache`` and non-cacheable requests too, so a request is judged the same way
on every path. An adapter whose validator declares a ``filename`` parameter
receives the request's filename: a binary-content capability needs it to
answer, and it is not part of the body (A11yDevs/acessilia-toolbox#1131).

Materialization is scoped to those pairs, never to a whole adapter: a provider
can serve capability versions that stream (a deployment upload cap governs
them) alongside one whose contract must be decided before the cache. Only the
declared pairs are read into memory, so the transport and the effective accepted
input of the other registrations are untouched (A11yDevs/acessilia-toolbox#311,
RV-01). A pair may also publish its own byte ceiling with
``pre_cache_input_ceiling``; the refusal is then ``payload_too_large``, the
capability's limit, which stays distinct from the deployment's
``upload_too_large`` (RV-02).
"""

from __future__ import annotations

import inspect
import re
from collections.abc import Mapping, Set
from typing import Any, BinaryIO, cast

from acessilia_toolbox.core.capability import CapabilityManifest
from acessilia_toolbox.core.dispatch import ProviderDispatch
from acessilia_toolbox.core.errors import (
    ConfigurationError,
    OperationCancelledError,
    ToolboxError,
)
from acessilia_toolbox.core.input_memory import (
    check_in_memory_size,
    read_in_memory,
    read_within,
)
from acessilia_toolbox.core.loggers import EXECUTOR_LOGGER
from acessilia_toolbox.core.operations import (
    CancellableOperation,
    ensure_not_cancelled,
    mark_provider_returned,
)
from acessilia_toolbox.core.provider import PreCacheValidatingAdapter, ValidatedRequest

LOG = EXECUTOR_LOGGER
REJECTION_EVENT = "pre_cache_validation_rejected"
#: A ``reason`` detail is logged only when it has the shape of a fixed code, so
#: nothing taken from the request body reaches the log.
_REASON_CODE = re.compile(r"[a-z][a-z0-9_]{0,63}")


def registers_validator(adapter: object, manifest: CapabilityManifest) -> bool:
    """Whether the adapter, or adapter class, validates this capability version.

    Only a real set is a declaration, so a double that answers every attribute
    does not claim a validator it lacks.
    """
    declared = getattr(adapter, "pre_cache_validated", None)
    return isinstance(declared, Set) and (manifest.id, manifest.version) in declared


def declared_ceiling(adapter: object, manifest: CapabilityManifest) -> int | None:
    """The input ceiling this capability version publishes before the cache.

    ``pre_cache_input_ceiling`` maps a ``(capability id, version)`` pair to the
    byte limit of its published contract. A pair without an entry is unbounded
    by its own contract and falls back to the deployment's in-memory budget.
    """
    declared = getattr(adapter, "pre_cache_input_ceiling", None)
    if not isinstance(declared, Mapping):
        return None
    limit = declared.get((manifest.id, manifest.version))
    return limit if isinstance(limit, int) and not isinstance(limit, bool) else None


def requires_materialized_input(adapter: object, manifest: CapabilityManifest) -> bool:
    """Whether this capability version needs its input as bytes before the cache.

    A validated pair always does: ``validate_request`` parses bytes. A pair that
    publishes its own ceiling does too, so the ceiling is decided before the
    cache even when no DTO is parsed.
    """
    return registers_validator(adapter, manifest) or declared_ceiling(adapter, manifest) is not None


def _validator_kwargs(
    validator: Any,
    *,
    media_type: str,
    parameters: Mapping[str, Any] | None,
    filename: str | None,
) -> dict[str, Any]:
    """The keyword set ``validate_request`` accepts.

    ``filename`` goes only to a validator that declares it. The rule is the
    explicit parameter, not a catch-all: a body that carries everything keeps
    its published call, and a wrapper cannot claim a value it would not use.
    """
    kwargs: dict[str, Any] = {"media_type": media_type, "parameters": parameters}
    try:
        declared = inspect.signature(validator).parameters
    except (TypeError, ValueError):
        return kwargs
    if "filename" in declared:
        kwargs["filename"] = filename
    return kwargs


def validate_before_cache(
    dispatch: ProviderDispatch,
    manifest: CapabilityManifest,
    payload: bytes | BinaryIO,
    *,
    media_type: str,
    parameters: Mapping[str, Any] | None,
    operation: CancellableOperation | None,
    filename: str | None = None,
) -> tuple[bytes | BinaryIO, ValidatedRequest | None]:
    """Return the payload to execute and, when validated, its parsed request.

    Without a registered validator the payload comes back untouched, unless the
    manifest requires one, which is a configuration error. With one, a stream is
    materialized within the in-memory limit and the same bytes are returned.
    """
    adapter = dispatch.adapter
    provider_id = dispatch.descriptor.id
    if not registers_validator(adapter, manifest):
        if manifest.execution.pre_cache_validation:
            raise ConfigurationError(
                f"{manifest.key} requires pre-cache validation and provider "
                f"{provider_id} registers no validator for it",
                capability=manifest.id,
                provider=provider_id,
            )
        return payload, None
    ceiling = declared_ceiling(adapter, manifest)

    try:
        if ceiling is not None:
            # The capability publishes its own limit, which is what governs a
            # declared pair: over it is payload_too_large, never the deployment
            # upload code, whatever the in-memory budget is (RV-02).
            payload = read_within(payload, ceiling)
        elif isinstance(payload, bytes):
            check_in_memory_size(len(payload))
        else:
            payload = read_in_memory(payload)
        adaptive = cast(PreCacheValidatingAdapter, adapter)
        request = adaptive.validate_request(
            manifest.id,
            manifest.version,
            payload,
            **_validator_kwargs(
                adaptive.validate_request,
                media_type=media_type,
                parameters=parameters,
                filename=filename,
            ),
        )
    except Exception as exc:
        # Cancellation wins over the refusal; an unexpected failure keeps its
        # own type and is never reported as invalid input.
        ensure_not_cancelled(operation)
        if isinstance(exc, ToolboxError) and 400 <= exc.http_status < 500:
            _log_rejection(manifest, provider_id, exc, operation)
        raise
    ensure_not_cancelled(operation)
    if not isinstance(request, ValidatedRequest) or (
        request.capability_id,
        request.capability_version,
    ) != (manifest.id, manifest.version):
        raise ConfigurationError(
            f"provider {provider_id} returned no validated request for {manifest.key}",
            capability=manifest.id,
            provider=provider_id,
        )
    return payload, request


def execute_validated(
    dispatch: ProviderDispatch,
    request: ValidatedRequest,
    operation: CancellableOperation | None,
) -> Any:
    """Run a validated request, letting an adapter that makes several calls stop early.

    An ``execute_validated`` that declares ``check_cancelled`` receives a function that
    raises once the operation is cancelled. It must call it only while none of its own
    calls is running, so the cancellation also proves that the execution is over.
    """
    run = cast(PreCacheValidatingAdapter, dispatch.adapter).execute_validated
    try:
        declared = inspect.signature(run).parameters
    except (TypeError, ValueError):
        return run(request)
    if "check_cancelled" not in declared:
        return run(request)

    def check_cancelled() -> None:
        try:
            ensure_not_cancelled(operation)
        except OperationCancelledError:
            mark_provider_returned(operation)
            raise

    return cast(Any, run)(request, check_cancelled=check_cancelled)


def _log_rejection(
    manifest: CapabilityManifest,
    provider_id: str,
    error: ToolboxError,
    operation: CancellableOperation | None,
) -> None:
    """One record per rejection: identifiers and a code, never the input."""
    reason = error.details.get("reason")
    if not isinstance(reason, str) or not _REASON_CODE.fullmatch(reason):
        reason = error.code
    fields = {
        "event": REJECTION_EVENT,
        "capability_id": manifest.id,
        "capability_version": manifest.version,
        "provider": provider_id,
        "reason": reason,
        "stage": "pre_cache_validation",
        "cache_lookup_skipped": True,
        "operation_id": operation.operation_id if operation is not None else None,
    }
    LOG.warning(
        "%s capability_id=%s capability_version=%s provider=%s reason=%s "
        "stage=%s cache_lookup_skipped=true operation_id=%s",
        REJECTION_EVENT,
        manifest.id,
        manifest.version,
        provider_id,
        reason,
        fields["stage"],
        fields["operation_id"],
        extra=fields,
    )
