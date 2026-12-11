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
"""

from __future__ import annotations

import inspect
import re
from collections.abc import Mapping, Set
from typing import Any, BinaryIO, cast

from acessilia_toolbox.core.capability import CapabilityManifest
from acessilia_toolbox.core.dispatch import ProviderDispatch
from acessilia_toolbox.core.errors import ConfigurationError, ToolboxError
from acessilia_toolbox.core.input_memory import check_in_memory_size, read_in_memory
from acessilia_toolbox.core.loggers import EXECUTOR_LOGGER
from acessilia_toolbox.core.operations import CancellableOperation, ensure_not_cancelled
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
    if getattr(adapter, "supports_streaming_input", False):
        raise ConfigurationError(
            f"provider {provider_id} cannot validate {manifest.key} before the cache: "
            "streamed input is not supported",
            capability=manifest.id,
            provider=provider_id,
        )

    try:
        if isinstance(payload, bytes):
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
