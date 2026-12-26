"""Provider descriptors, adapter protocol and registry.

Providers are external and replaceable. The toolbox holds their topology
and binds them to capabilities; it never embeds their runtimes.
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, BinaryIO, ClassVar, Literal, Protocol, runtime_checkable

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from acessilia_toolbox.core.errors import (
    ConfigurationError,
    ProviderNotBoundError,
    ProviderNotFoundError,
)

# `${VAR}` and `${VAR:-default}`. The default keeps a provider entry usable when
# the deployment does not override the endpoint (Docker Compose service name).
ENV_PLACEHOLDER = re.compile(r"\$\{([A-Z_][A-Z0-9_]*)(?::-([^}]*))?\}")

# ``in_process`` promises that the provider leaves nothing running when its call returns or
# raises: no detached thread, task or subprocess, and no job on a service. The physical slot
# of a call that raised is released on that promise.
Transport = Literal["http", "s3", "redis", "in_process"]

# Config keys whose values must never reach a response or a log line.
SECRET_KEY_HINTS = ("key", "secret", "token", "password", "credential")
REDACTED = "***"


class ProviderDescriptor(BaseModel):
    """Static registration data for one provider."""

    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=1)
    version: str = "unknown"
    transport: Transport = "http"
    endpoint: str | None = None
    capabilities: list[str] = Field(default_factory=list)
    health_path: str = "/health"
    media_types: list[str] = Field(default_factory=list)
    timeout_seconds: float = Field(default=600.0, gt=0)
    config: dict[str, Any] = Field(default_factory=dict)

    @field_validator("capabilities")
    @classmethod
    def _require_capabilities(cls, value: list[str]) -> list[str]:
        if not value:
            raise ValueError("provider must declare at least one capability")
        return value

    def implements(self, capability_id: str) -> bool:
        return capability_id in self.capabilities

    def public_payload(self) -> dict[str, Any]:
        """Descriptor view safe to expose over REST/MCP."""
        payload = self.model_dump(mode="json", exclude={"config"})
        payload["config"] = {
            key: (REDACTED if _is_secret(key) else value)
            for key, value in self.config.items()
        }
        return payload


class ProviderHealth(BaseModel):
    model_config = ConfigDict(extra="forbid")

    provider: str
    healthy: bool
    version: str | None = None
    detail: str | None = None
    checked_at: datetime


class _ProviderMetadata(Protocol):
    """Shared structural metadata without runtime protocol checks."""

    descriptor: ProviderDescriptor

    def versions(self) -> dict[str, str]:
        """Query component versions before execution for cache identity."""
        ...

    def health(self) -> ProviderHealth: ...


@runtime_checkable
class ProviderAdapter(_ProviderMetadata, Protocol):
    """Contract every provider adapter fulfils.

    Adapters stay thin: transport plus shape mapping. Normalization into the
    canonical structure belongs to the core.

    Every registered adapter must accept bytes. Streaming adds support for
    caller-owned file streams; it does not replace byte input. Version
    forwarding is another optional extension. A single-version, byte-only
    adapter does not need to implement those wider signatures.

    The legacy runtime check only verifies member presence. It cannot establish
    any input signature or optional extension support. The extension protocols
    deliberately do not inherit this runtime-checkable interface, but their
    execute signatures still satisfy its byte-input baseline.
    """

    def execute(
        self,
        capability_id: str,
        payload: bytes,
        *,
        filename: str,
        media_type: str,
        parameters: Mapping[str, Any] | None = None,
    ) -> Any: ...


class StreamingProviderAdapter(_ProviderMetadata, Protocol):
    """An adapter accepting both bytes and caller-owned file streams.

    The executor's input preparation checks ``supports_streaming_input`` before
    retaining a stream. This protocol is for static checks only: runtime
    isinstance/issubclass checks cannot establish extension support.
    """

    supports_streaming_input: bool

    def execute(
        self,
        capability_id: str,
        payload: bytes | BinaryIO,
        *,
        filename: str,
        media_type: str,
        parameters: Mapping[str, Any] | None = None,
    ) -> Any: ...


class VersionedProviderAdapter(_ProviderMetadata, Protocol):
    """Static contract for a byte-input adapter accepting a capability version."""

    def execute(
        self,
        capability_id: str,
        payload: bytes,
        *,
        filename: str,
        media_type: str,
        parameters: Mapping[str, Any] | None = None,
        capability_version: int = 1,
    ) -> Any: ...


class VersionedStreamingProviderAdapter(
    StreamingProviderAdapter, VersionedProviderAdapter, Protocol
):
    """Static contract combining versions and caller-owned streams."""

    def execute(
        self,
        capability_id: str,
        payload: bytes | BinaryIO,
        *,
        filename: str,
        media_type: str,
        parameters: Mapping[str, Any] | None = None,
        capability_version: int = 1,
    ) -> Any: ...


@dataclass(frozen=True)
class ValidatedRequest:
    """A request body that its adapter has already parsed and accepted.

    Opaque to the executor, which only carries it from ``validate_request`` to
    ``execute_validated``: ``value`` is the adapter's own request DTO.
    """

    capability_id: str
    capability_version: int
    value: object
    #: Time spent parsing, so the adapter's execution budget still covers it.
    validation_seconds: float = 0.0


class PreCacheValidatingAdapter(_ProviderMetadata, Protocol):
    """An adapter whose request contract is checked before the cache is read.

    ``pre_cache_validated`` names the ``(capability id, version)`` pairs it
    validates. For those, the executor calls ``validate_request`` before it
    reads or writes the execution cache and, on a miss, ``execute_validated``
    with the result: the body is parsed once and ``execute`` is not called.

    ``validate_request`` applies the rules of the request contract only,
    including its size and depth limits, and raises the capability's typed
    ``ToolboxError`` for a rejected request. It never calls the provider's
    runtime and always returns a ``ValidatedRequest``: there is no "not
    checked" answer for a pair the adapter declares.

    A validator that declares a ``filename`` keyword receives the request's
    filename; the executor passes it only to a signature that accepts it, so a
    body that carries everything keeps its original call.

    Bytes only, scoped to the declared pairs: their input is materialized before
    this call, while every other registration on the same adapter keeps its
    transport.

    An adapter can additionally publish ``pre_cache_input_ceiling``, a
    ``{(capability id, version): bytes}`` map naming the byte ceiling its
    contract declares. It is optional and read defensively, so it is not a
    protocol member: above a declared ceiling the refusal is
    ``PayloadTooLargeError`` at any size, and a pair without an entry falls back
    to the deployment's in-memory budget.
    """

    pre_cache_validated: ClassVar[frozenset[tuple[str, int]]]

    def validate_request(
        self,
        capability_id: str,
        capability_version: int,
        payload: bytes,
        *,
        media_type: str,
        parameters: Mapping[str, Any] | None = None,
    ) -> ValidatedRequest: ...

    def execute_validated(self, request: ValidatedRequest) -> Any: ...


def _parse_enabled(value: Any, *, source: str) -> bool:
    """The ``enabled`` switch of an entry: a boolean, or the text a variable holds."""
    if isinstance(value, bool):
        return value
    lowered = str(value).strip().lower()
    if lowered in {"1", "true"}:
        return True
    if lowered in {"0", "false"}:
        return False
    raise ConfigurationError(
        f"provider 'enabled' must be true or false, got {value!r}: {source}", source=source
    )


class ProviderRegistry:
    """Index of registered providers and the capabilities they implement."""

    def __init__(self, descriptors: Sequence[ProviderDescriptor] | None = None) -> None:
        self._by_id: dict[str, ProviderDescriptor] = {}
        for descriptor in descriptors or []:
            self.register(descriptor)

    def register(self, descriptor: ProviderDescriptor) -> None:
        if descriptor.id in self._by_id:
            raise ConfigurationError(
                f"duplicate provider {descriptor.id}", provider=descriptor.id
            )
        self._by_id[descriptor.id] = descriptor

    @classmethod
    def from_file(cls, path: Path, *, include_disabled: bool = False) -> ProviderRegistry:
        """Load the registry; an entry with ``enabled: false`` is left out.

        ``include_disabled`` keeps those entries, for the published contract,
        which describes every provider a deployment may turn on.
        """
        if not path.is_file():
            raise ConfigurationError(
                f"provider configuration not found: {path}", path=str(path)
            )
        try:
            raw: Any = yaml.safe_load(path.read_text(encoding="utf-8"))
        except yaml.YAMLError as exc:
            raise ConfigurationError(
                f"invalid YAML in {path}: {exc}", path=str(path)
            ) from exc
        return cls.from_mapping(
            raw or {}, source=str(path), include_disabled=include_disabled
        )

    @classmethod
    def from_mapping(
        cls,
        raw: Mapping[str, Any],
        *,
        source: str = "<memory>",
        include_disabled: bool = False,
    ) -> ProviderRegistry:
        entries = raw.get("providers")
        if not isinstance(entries, list):
            raise ConfigurationError(
                f"provider configuration must contain a 'providers' list: {source}",
                source=source,
            )

        registry = cls()
        for entry in entries:
            if not isinstance(entry, dict):
                raise ConfigurationError(
                    f"each provider entry must be a mapping: {source}", source=source
                )
            fields = expand_env(entry)
            enabled = _parse_enabled(fields.pop("enabled", True), source=source)
            try:
                descriptor = ProviderDescriptor.model_validate(fields)
            except ValidationError as exc:
                raise ConfigurationError(
                    f"invalid provider entry in {source}: {exc}", source=source
                ) from exc
            if enabled or include_disabled:
                registry.register(descriptor)
        return registry

    def get(self, provider_id: str) -> ProviderDescriptor:
        try:
            return self._by_id[provider_id]
        except KeyError:
            raise ProviderNotFoundError(
                f"unknown provider {provider_id}", provider=provider_id
            ) from None

    def for_capability(self, capability_id: str) -> list[ProviderDescriptor]:
        return [d for d in self.descriptors() if d.implements(capability_id)]

    def resolve(self, capability_id: str, provider_id: str | None = None) -> ProviderDescriptor:
        """Pick a provider for a capability.

        Selection is technical only. Choosing between providers on semantic
        grounds is the agent's call, so an ambiguous request is not guessed.
        """
        if provider_id is not None:
            descriptor = self.get(provider_id)
            if not descriptor.implements(capability_id):
                raise ProviderNotBoundError(
                    f"provider {provider_id} does not implement {capability_id}",
                    provider=provider_id,
                    capability=capability_id,
                )
            return descriptor

        candidates = self.for_capability(capability_id)
        if not candidates:
            raise ProviderNotFoundError(
                f"no provider implements {capability_id}", capability=capability_id
            )
        if len(candidates) > 1:
            raise ProviderNotBoundError(
                f"{capability_id} has several providers; name one explicitly",
                capability=capability_id,
                providers=[d.id for d in candidates],
            )
        return candidates[0]

    def descriptors(self) -> list[ProviderDescriptor]:
        return sorted(self._by_id.values(), key=lambda d: d.id)

    def __len__(self) -> int:
        return len(self._by_id)

    def __contains__(self, provider_id: object) -> bool:
        return provider_id in self._by_id


def implemented_version_violation(descriptor: ProviderDescriptor, version: str) -> str | None:
    """Describe a fixed identity disagreement for both catalogue and constructors."""
    if descriptor.version != version:
        return (
            f"{descriptor.id} implements version {version}, "
            f"configured {descriptor.version} (the published identity must be "
            f"exactly {version})"
        )
    return None


def require_implemented_version(descriptor: ProviderDescriptor, version: str) -> None:
    """Refuse a descriptor that differs from a fixed adapter's published identity."""
    violation = implemented_version_violation(descriptor, version)
    if violation is not None:
        raise ConfigurationError(violation)


def _is_secret(key: str) -> bool:
    lowered = key.lower()
    return any(hint in lowered for hint in SECRET_KEY_HINTS)


def expand_env(value: Any) -> Any:
    """Resolve `${VAR}` and `${VAR:-default}` placeholders.

    An unset or empty variable falls back to its inline default when one is
    given, as in the shell: a `KEY=` line left in an env file must not replace
    a default with an empty value.
    Without a default it is kept as-is so the registry stays loadable even
    when optional providers are not configured; the placeholder then fails
    naturally when the provider is actually used.
    """
    if isinstance(value, str):

        def _replace(match: re.Match[str]) -> str:
            name, default = match.group(1), match.group(2)
            resolved = os.environ.get(name)
            if default is not None and not resolved:
                return default
            if resolved is not None:
                return resolved
            return match.group(0)

        return ENV_PLACEHOLDER.sub(_replace, value)
    if isinstance(value, dict):
        return {key: expand_env(item) for key, item in value.items()}
    if isinstance(value, list):
        return [expand_env(item) for item in value]
    return value
