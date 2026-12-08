"""Provider resolution and invocation for capability execution.

This module owns the small dispatch layer the executor uses: pick the provider
bound to a capability, build its adapter, read its version probe and invoke the
capability with the version argument the manifest requires.
"""

from __future__ import annotations

import inspect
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
from acessilia_toolbox.core.version_constraints import (
    VersionTrust,
    has_unverified_components,
    normalize_version_value,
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

    Explicitly separates fixed local adapter identities, verified live probes,
    explicitly declared operator-pinned versions (e.g. OpenAI-compatible VLM
    weights), and unavailable/unknown probes (#210).
    """

    queried_version: str | None
    components: dict[str, str]
    trust: VersionTrust
    uses_reported_probe: bool = False

    @property
    def verified(self) -> bool:
        """Whether the version is reliable enough to enforce manifest constraints.

        Note: includes explicitly declared operator-pinned policies (``declared``)
        alongside ``fixed`` and live ``verified`` probes; callers distinguishing
        live remote proof from operator declarations should inspect ``trust``.
        """
        return self.trust in ("fixed", "verified", "declared")

    @property
    def cache_eligible(self) -> bool:
        """Whether pre-execution identity is complete and safe for cache reuse."""
        return (
            self.queried_version is not None
            and self.trust in ("fixed", "verified", "declared")
            and not has_unverified_components(self.components)
        )


def provider_versions(adapter: ProviderAdapter) -> dict[str, str]:
    """Query provider versions, tolerating adapters that cannot report them."""
    try:
        return dict(adapter.versions())
    except Exception:
        return {}


def _reported_versions_kwargs(
    reported_fn: Callable[..., Any],
    capability_id: str | None,
    parameters: Mapping[str, Any] | None,
    capability_version: int,
) -> dict[str, Any]:
    """Pick the richest keyword set ``reported_fn``'s signature can bind.

    Matches by binding candidate keyword sets to ``reported_fn``'s signature
    (``inspect.signature(...).bind``, which handles ``**kwargs`` and
    keyword-only parameters), from most to least specific. This never invokes
    ``reported_fn``, so a ``TypeError`` here is strictly a binding mismatch,
    never a failure from the callable's own body. A callable whose signature
    cannot be inspected (``TypeError``/``ValueError`` from
    ``inspect.signature``, e.g. some C-implemented callables) falls back to
    the legacy zero-argument shape.
    """
    candidates: tuple[dict[str, Any], ...] = (
        {
            "capability_id": capability_id,
            "parameters": parameters,
            "capability_version": capability_version,
        },
        {"capability_id": capability_id, "parameters": parameters},
        {},
    )
    try:
        signature = inspect.signature(reported_fn)
    except (TypeError, ValueError):
        return {}
    for kwargs in candidates:
        try:
            signature.bind(**kwargs)
        except TypeError:
            continue
        return kwargs
    return {}


def _invoke_reported_versions(
    reported_fn: Callable[..., Any],
    capability_id: str | None,
    parameters: Mapping[str, Any] | None,
    capability_version: int,
) -> Any:
    """Call ``reported_fn`` with the richest call shape its signature supports.

    Shape selection is purely signature-based; any ``TypeError`` raised by
    ``reported_fn`` itself propagates unmodified so a genuine internal failure
    fails the version probe closed instead of silently retrying with fewer
    arguments (#282).
    """
    kwargs = _reported_versions_kwargs(
        reported_fn, capability_id, parameters, capability_version
    )
    return reported_fn(**kwargs)


def query_provider_versions(
    adapter: ProviderAdapter,
    *,
    capability_id: str | None = None,
    parameters: Mapping[str, Any] | None = None,
    capability_version: int = 1,
) -> ProviderVersionProbe:
    """Query pre-execution provider versions with explicit reliability tracking.

    Adapters declare their reliability via ``version_policy`` (``"fixed"``,
    ``"verified"``, or ``"declared"``) and/or implement ``reported_versions()``
    which returns ``None`` when their live version endpoint fails. Reuses the
    single existing version query without adding startup or extra probes.
    ``capability_version`` lets an adapter report different components per
    contract version (for example, a version that absorbs local preparation
    reports the preparation's version so its cache key and provenance differ
    from an older, unprepared contract version); adapters that do not accept
    the keyword fall back transparently.
    """
    reported_fn = getattr(adapter, "reported_versions", None)
    uses_reported_probe = callable(reported_fn)
    declared_policy = getattr(adapter, "version_policy", None)
    has_fixed_version = isinstance(getattr(adapter, "implemented_version", None), str)

    if uses_reported_probe:
        trust_on_success: VersionTrust = "verified"
    elif declared_policy == "declared":
        trust_on_success = "declared"
    elif declared_policy == "fixed" or has_fixed_version:
        trust_on_success = "fixed"
    elif declared_policy == "verified":
        # Adapter declared verified policy without implementing reported_versions().
        return ProviderVersionProbe(
            queried_version=None,
            components={},
            trust="unavailable",
            uses_reported_probe=False,
        )
    else:
        # Unannotated test stubs or simple local adapters using versions().
        # Registered production adapters are enforced to declare version_policy.
        trust_on_success = "fixed"

    try:
        raw = (
            _invoke_reported_versions(
                reported_fn, capability_id, parameters, capability_version
            )
            if callable(reported_fn)
            else adapter.versions()
        )
    except Exception:
        return ProviderVersionProbe(
            queried_version=None,
            components={},
            trust="unavailable",
            uses_reported_probe=uses_reported_probe,
        )
    if not isinstance(raw, Mapping):
        return ProviderVersionProbe(
            queried_version=None,
            components={},
            trust="unavailable",
            uses_reported_probe=uses_reported_probe,
        )
    raw_provider = raw.get("provider")
    queried = normalize_version_value(raw_provider)
    components: dict[str, str] = {}
    for key, value in raw.items():
        if key == "provider":
            continue
        if isinstance(value, str):
            cleaned = value.strip()
            if cleaned:
                components[str(key)] = cleaned
            elif uses_reported_probe:
                components[str(key)] = "unknown"
        elif uses_reported_probe:
            components[str(key)] = "unknown"
    if queried is None:
        return ProviderVersionProbe(
            queried_version=None,
            components=components,
            trust="unavailable",
            uses_reported_probe=uses_reported_probe,
        )
    return ProviderVersionProbe(
        queried_version=queried,
        components=components,
        trust=trust_on_success,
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
