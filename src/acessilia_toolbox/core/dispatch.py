"""Provider resolution and invocation for capability execution.

This module owns the small dispatch layer the executor uses: pick the provider
bound to a capability, build its adapter, read its version probe and invoke the
capability with the version argument the manifest requires.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any, BinaryIO, cast

from acessilia_toolbox.core.capability import CapabilityManifest
from acessilia_toolbox.core.normalization.extraction import ExtractionResult
from acessilia_toolbox.core.provider import (
    ProviderAdapter,
    ProviderDescriptor,
    ProviderRegistry,
)

AdapterFactory = Callable[[ProviderDescriptor], ProviderAdapter]


@dataclass(frozen=True)
class ProviderDispatch:
    """The provider selected for one capability execution."""

    descriptor: ProviderDescriptor
    adapter: ProviderAdapter


def resolve_provider(
    providers: ProviderRegistry,
    adapter_factory: AdapterFactory,
    capability_id: str,
    provider_id: str | None = None,
) -> ProviderDispatch:
    """Resolve the provider and build its adapter, without running it."""
    descriptor = providers.resolve(capability_id, provider_id)
    return ProviderDispatch(descriptor=descriptor, adapter=adapter_factory(descriptor))


def provider_versions(adapter: ProviderAdapter) -> dict[str, str]:
    """Query provider versions, tolerating adapters that cannot report them."""
    try:
        return dict(adapter.versions())
    except Exception:
        return {}


def invoke_provider(
    dispatch: ProviderDispatch,
    manifest: CapabilityManifest,
    payload: bytes | BinaryIO,
    *,
    filename: str,
    media_type: str,
    parameters: Mapping[str, Any] | None,
) -> ExtractionResult:
    """Run the adapter, forwarding the contract version only when it is above 1.

    Version 1 keeps the original call signature; adapters for newer contracts
    receive ``capability_version`` explicitly.
    """
    version_kwargs = (
        {"capability_version": manifest.version} if manifest.version > 1 else {}
    )
    return cast(
        ExtractionResult,
        cast(Any, dispatch.adapter).execute(
            manifest.id,
            payload,
            filename=filename,
            media_type=media_type,
            parameters=parameters,
            **version_kwargs,
        ),
    )
