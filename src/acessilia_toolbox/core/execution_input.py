"""Input preparation shared by execution and cache-key computation.

The effective input is fingerprinted, materialized within the configured memory
budget when the adapter or auto-orientation needs bytes, optionally rotated,
and bound to a deterministic cache key. This runs before the cache lookup so a
recovered orientation provider can replace a degraded cached result.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, BinaryIO, cast

from acessilia_toolbox.core.cache import compute_cache_key
from acessilia_toolbox.core.capability import CapabilityManifest
from acessilia_toolbox.core.dispatch import (
    AdapterFactory,
    ProviderDispatch,
    provider_versions,
    resolve_provider,
)
from acessilia_toolbox.core.errors import ToolboxError
from acessilia_toolbox.core.fingerprint import (
    fingerprint_bytes,
    fingerprint_parameters,
    fingerprint_stream,
)
from acessilia_toolbox.core.input_memory import check_in_memory_size, read_in_memory
from acessilia_toolbox.core.loggers import EXECUTOR_LOGGER
from acessilia_toolbox.core.normalization.builder import normalization_versions
from acessilia_toolbox.core.preprocessing import (
    OrientationResult,
    detect_and_orient_image,
    is_supported_image,
    orientation_payload,
)
from acessilia_toolbox.core.provider import ProviderRegistry

LOG = EXECUTOR_LOGGER


@dataclass(frozen=True)
class PreparedInput:
    """Everything the provider and the cache key need from the request input."""

    payload: bytes | BinaryIO
    input_fingerprint: str
    orientation: OrientationResult | None
    cache_key: str
    versions: dict[str, str]


def prepare_execution_input(
    payload: bytes | BinaryIO,
    *,
    manifest: CapabilityManifest,
    dispatch: ProviderDispatch,
    providers: ProviderRegistry,
    adapter_factory: AdapterFactory,
    filename: str,
    media_type: str,
    parameters: Mapping[str, Any] | None,
    language: str,
) -> PreparedInput:
    """Prepare the effective provider input and its deterministic cache key.

    The order is part of the contract: fingerprint, versions, bounded
    materialization and orientation all happen before the caller reads the
    cache. Provider versions are read before execution and the provenance uses
    the version the provider reports after it; they stay separate.
    """
    descriptor = dispatch.descriptor
    adapter = dispatch.adapter
    needs_bytes = not getattr(adapter, "supports_streaming_input", False) or bool(
        parameters and parameters.get("auto_rotate") and is_supported_image(media_type)
    )
    if isinstance(payload, bytes):
        input_fingerprint = fingerprint_bytes(payload)
    else:
        payload.seek(0)
        input_fingerprint = fingerprint_stream(payload)
        payload.seek(0)
    versions = provider_versions(adapter)
    provider_version = versions.pop("provider", descriptor.version)
    if manifest.output.schema_ref == "artifact/structured-document@1":
        # Local postprocessing can change even when the provider stays put.
        # Bind structural outputs only; unrelated capability keys are unchanged.
        versions.update(normalization_versions())
    if needs_bytes:
        if isinstance(payload, bytes):
            check_in_memory_size(len(payload))
        else:
            payload = read_in_memory(payload)

    execution_payload: bytes | BinaryIO = payload
    orientation: OrientationResult | None = None
    preprocessing: dict[str, Any] | None = None
    auto_rotate = bool(parameters and parameters.get("auto_rotate", False))
    if auto_rotate and is_supported_image(media_type):
        preprocessing = {
            "version": 1,
            "provider": None,
            "original_input_fingerprint": input_fingerprint,
        }
        orient_adapter = None
        try:
            orient_dispatch = resolve_provider(
                providers, adapter_factory, "image.page.orient"
            )
            orient_adapter = orient_dispatch.adapter
            orient_desc = orient_dispatch.descriptor
            preprocessing.update(
                provider=orient_desc.id,
                provider_version=orient_desc.version,
                model_versions=provider_versions(orient_adapter),
                configuration_hash=fingerprint_parameters(
                    {"endpoint": orient_desc.endpoint, "config": orient_desc.config}
                ),
                parameters={"return_image": True},
            )
        except ToolboxError as exc:
            # Orientation is an optional preprocessing step: a deployment
            # without the provider still extracts, just without rotating.
            LOG.info(
                "auto_rotate requested but image.page.orient is unavailable: %s",
                exc.message,
            )
        except Exception:
            LOG.warning(
                "auto_rotate requested but the orientation provider could not be built",
                exc_info=True,
            )
        execution_payload, orientation = detect_and_orient_image(
            cast(bytes, payload), media_type=media_type, orient_provider=orient_adapter
        )
        if orientation.auto_rotated:
            # The rotated bytes are the real input, so they replace the
            # fingerprint; otherwise the cache could serve a stale result.
            input_fingerprint = fingerprint_bytes(execution_payload)
        # Confidence is audit metadata, not a change to extraction input.
        preprocessing["orientation"] = orientation_payload(
            orientation, include_confidence=False
        )

    # Cache the effective input and preprocessing context. Running orientation
    # first also lets a recovered provider replace a degraded cached result.
    cache_key = compute_cache_key(
        capability_id=manifest.id,
        capability_version=manifest.version,
        provider_id=descriptor.id,
        provider_version=provider_version,
        input_fingerprints=[input_fingerprint],
        parameters=parameters,
        model_versions=versions,
        filename=filename,
        media_type=media_type,
        language=language,
        preprocessing=preprocessing,
    )
    return PreparedInput(
        payload=execution_payload,
        input_fingerprint=input_fingerprint,
        orientation=orientation,
        cache_key=cache_key,
        versions=versions,
    )
