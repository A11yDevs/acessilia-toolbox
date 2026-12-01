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
from acessilia_toolbox.core.provider import (
    ProviderAdapter,
    ProviderDescriptor,
    ProviderRegistry,
    StreamingProviderAdapter,
    VersionedProviderAdapter,
    VersionedStreamingProviderAdapter,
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


@dataclass(frozen=True)
class ProviderVersionProbe:
    """Result of querying a provider's runtime version before execution.

    Distinguishes a verified queried version from an unavailable or unknown
    probe so the executor never treats a configured descriptor version as
    proof of a remote service's live version (#210).
    """

    queried_version: str | None
    components: dict[str, str]
    verified: bool
    uses_reported_probe: bool = False


def provider_versions(adapter: ProviderAdapter) -> dict[str, str]:
    """Query provider versions, tolerating adapters that cannot report them."""
    try:
        return dict(adapter.versions())
    except Exception:
        return {}


def query_provider_versions(adapter: ProviderAdapter) -> ProviderVersionProbe:
    """Query pre-execution provider versions while tracking probe reliability.

    Remote HTTP adapters that implement ``reported_versions()`` return
    ``None`` when their live version endpoint fails, reusing the single
    existing version query without adding extra probes.
    """
    reported_fn = getattr(adapter, "reported_versions", None)
    uses_reported_probe = callable(reported_fn)
    try:
        raw = reported_fn() if callable(reported_fn) else adapter.versions()
    except Exception:
        return ProviderVersionProbe(
            queried_version=None,
            components={},
            verified=False,
            uses_reported_probe=uses_reported_probe,
        )
    if not isinstance(raw, Mapping):
        return ProviderVersionProbe(
            queried_version=None,
            components={},
            verified=False,
            uses_reported_probe=uses_reported_probe,
        )
    components = {str(k): str(v) for k, v in raw.items()}
    queried = components.pop("provider", "").strip()
    if not queried or queried.lower() == "unknown":
        return ProviderVersionProbe(
            queried_version=None,
            components=components,
            verified=False,
            uses_reported_probe=uses_reported_probe,
        )
    return ProviderVersionProbe(
        queried_version=queried,
        components=components,
        verified=True,
        uses_reported_probe=uses_reported_probe,
    )


def invoke_provider(
    dispatch: ProviderDispatch,
    manifest: CapabilityManifest,
    payload: bytes | BinaryIO,
    *,
    filename: str,
    media_type: str,
    parameters: Mapping[str, Any] | None,
) -> Any:
    """Run the adapter, forwarding the contract version only when it is above 1.

    Version 1 keeps the original call signature; adapters for newer contracts
    receive ``capability_version`` explicitly. The adapter contract returns an
    untyped document; output-schema validation belongs to #117.
    """
    # Preparation already materializes streams for byte-only adapters. Version
    # support comes from the selected manifest, not runtime signature inspection.
    # Narrow casts describe just those existing optional extensions; the common
    # adapter call remains checked without casting the whole adapter to Any.
    if manifest.version > 1:
        if isinstance(payload, bytes):
            return cast(VersionedProviderAdapter, dispatch.adapter).execute(
                manifest.id,
                payload,
                filename=filename,
                media_type=media_type,
                parameters=parameters,
                capability_version=manifest.version,
            )
        return cast(VersionedStreamingProviderAdapter, dispatch.adapter).execute(
            manifest.id,
            payload,
            filename=filename,
            media_type=media_type,
            parameters=parameters,
            capability_version=manifest.version,
        )
    if not isinstance(payload, bytes):
        return cast(StreamingProviderAdapter, dispatch.adapter).execute(
            manifest.id,
            payload,
            filename=filename,
            media_type=media_type,
            parameters=parameters,
        )
    return dispatch.adapter.execute(
        manifest.id,
        payload,
        filename=filename,
        media_type=media_type,
        parameters=parameters,
    )
