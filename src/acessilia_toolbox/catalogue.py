"""The catalogue's provider versions agree with the manifests and adapters (#190).

Every composition point that builds an executor checks the catalogue first:
the REST app (``create_app``), the MCP server, the CLI, the snapshot recorder
and the contract export. An inconsistent configuration does not start; the
policy is in ``docs/capability-model.md`` (Provider versions).

- **Constraint grammar.** A manifest binds a provider version as a dotted
  numeric minimum (``"1.0.0+"``), a dotted numeric exact version
  (``"1.0.0"``, compared numerically, so ``1.0`` equals ``1.0.0``) or a
  literal exact version (``"1.2b"``, compared as text). Anything else is a
  malformed constraint, reported for every binding whether or not the
  provider is registered.
- **Configured versions.** A registered provider must satisfy its binding. A
  descriptor without a version (``"unknown"``) cannot, so it is refused: a
  manifest that pins a version needs the deployment to state it.
- **Undeclared providers.** A registered provider that implements a
  capability its manifest does not declare stays executable and listed, by
  design (``providers`` versus ``declared_providers`` in the catalogue). The
  manifest states no constraint for it, so none is checked; whether bindings
  should constrain such providers is A11yDevs/acessilia-toolbox#210.
- **Fixed implementations.** An adapter that reports a fixed implementation
  version (``implemented_version``) only accepts a descriptor configured with
  exactly that text, the identity it publishes in the provenance and the
  catalogue. ``1.0`` and ``1.0.0`` satisfy the same constraint but are not the
  same published identity. The text-batch and pure in-process adapters, including homr, declare it.
  Remote service versions remain outside this fixed implementation policy.

This is a static check of the configuration. It does not prove the version a
remote service reports at run time (A11yDevs/acessilia-toolbox#210).
Consumers keep validating the versions they pin (the Acessilia SDK checks the
provenance).

The same check covers pre-cache input validation (#302): a capability version
that declares ``execution.pre_cache_validation`` needs a registered validator in
every configured provider's adapter, and a cacheable version taking a strict
request contract (``artifact/<name>-request@N``) must declare it, so the rule
cannot become optional by omission. Whether or not it is declared, a configured
provider's adapter that takes streaming input must not register a validator for a
version it serves: streamed input cannot be validated before the cache (#306).
"""

from __future__ import annotations

import re
from collections.abc import Callable
from pathlib import Path

import httpx

from acessilia_toolbox.core.capability import CapabilityRegistry
from acessilia_toolbox.core.errors import ConfigurationError
from acessilia_toolbox.core.pre_cache_validation import registers_validator
from acessilia_toolbox.core.provider import (
    ProviderAdapter,
    ProviderDescriptor,
    ProviderRegistry,
    implemented_version_violation,
)
from acessilia_toolbox.core.version_constraints import (
    constraint_problem,
    manifest_provider_constraint,
    satisfies,
    verify_runtime_version,
)
from acessilia_toolbox.providers import ADAPTERS

__all__ = [
    "catalogue_violations",
    "check_catalogue",
    "constraint_problem",
    "load_catalogue",
    "manifest_provider_constraint",
    "satisfies",
    "validation_coverage_violations",
    "verify_runtime_version",
]

#: Input schemas published for a strict request DTO. A cacheable capability
#: version that takes one has rules a cache hit would otherwise skip.
_STRICT_REQUEST_SCHEMA = re.compile(r"artifact/[a-z0-9_-]+-request@[0-9]+")


def _effective_adapter(
    factory: Callable[[ProviderDescriptor], ProviderAdapter], descriptor: ProviderDescriptor
) -> object:
    """The object whose pre-cache flags govern ``descriptor`` (#306).

    A class entry in ``ADAPTERS`` declares ``pre_cache_validated`` and
    ``supports_streaming_input`` on the class itself. A factory entry declares
    them on the adapter instance it builds, not on the factory function, so the
    guard must construct that instance the same way
    ``test_provider_adapter_contracts.py`` does for a non-class factory.
    """
    if isinstance(factory, type):
        return factory
    adapter = factory(descriptor)
    backend = getattr(adapter, "_provider", None)
    client = getattr(backend, "_http", None)
    if isinstance(client, httpx.Client):
        client.close()
    return adapter


def _binding_violations(
    capabilities: CapabilityRegistry, configured: dict[str, ProviderDescriptor]
) -> list[str]:
    violations: list[str] = []
    for manifest in capabilities.manifests():
        label = f"{manifest.id}@{manifest.version}"
        for binding in manifest.providers:
            if binding.version is None:
                continue
            problem = constraint_problem(binding.version)
            if problem is not None:
                violations.append(
                    f"{label} binds {binding.id} to a malformed version "
                    f"{binding.version!r}: {problem}"
                )
                continue
            descriptor = configured.get(binding.id)
            if descriptor is not None and not satisfies(descriptor.version, binding.version):
                violations.append(
                    f"{label} requires {binding.id} {binding.version}, "
                    f"configured {descriptor.version}"
                )
    return violations


def catalogue_violations(
    capabilities: CapabilityRegistry, providers: ProviderRegistry
) -> list[str]:
    """Every disagreement between manifests, descriptors and adapters."""
    configured = {descriptor.id: descriptor for descriptor in providers.descriptors()}
    violations = _binding_violations(capabilities, configured)
    for descriptor in configured.values():
        fixed = getattr(ADAPTERS.get(descriptor.id), "implemented_version", None)
        if isinstance(fixed, str):
            violation = implemented_version_violation(descriptor, fixed)
            if violation is not None:
                violations.append(violation)
    return violations


def validation_coverage_violations(
    capabilities: CapabilityRegistry, providers: ProviderRegistry
) -> list[str]:
    """Every capability version whose pre-cache validation is not covered (#302)
    or is registered by an adapter that cannot run it (#306).

    A provider id without an adapter in ``ADAPTERS`` is skipped: it cannot be
    executed with them, and the executor refuses any adapter that lacks the
    required validator.
    """
    violations: list[str] = []
    effective_adapters: dict[str, object] = {}
    for manifest in capabilities.manifests():
        declared = manifest.execution.pre_cache_validation
        schema = manifest.input.schema_ref
        if (
            not declared
            and manifest.execution.cacheable
            and _STRICT_REQUEST_SCHEMA.fullmatch(schema)
        ):
            violations.append(
                f"{manifest.key} is cacheable and takes the strict request contract "
                f"{schema}: it must declare execution.pre_cache_validation"
            )
        for descriptor in providers.for_capability(manifest.id):
            factory = ADAPTERS.get(descriptor.id)
            if factory is None:
                continue
            adapter = effective_adapters.get(descriptor.id)
            if adapter is None:
                adapter = _effective_adapter(factory, descriptor)
                effective_adapters[descriptor.id] = adapter
            registered = registers_validator(adapter, manifest)
            if registered and getattr(adapter, "supports_streaming_input", False):
                violations.append(
                    f"{manifest.key}: provider {descriptor.id} registers a pre-cache "
                    "validator but takes streaming input, which is not supported"
                )
            elif declared and not registered:
                violations.append(
                    f"{manifest.key} requires pre-cache validation and provider "
                    f"{descriptor.id} registers no validator for it"
                )
    return violations


def check_catalogue(capabilities: CapabilityRegistry, providers: ProviderRegistry) -> None:
    """Refuse a catalogue whose provider versions disagree (#190), that leaves
    required pre-cache validation uncovered (#302) or that registers a validator
    on a streaming-input adapter (#306).
    """
    violations = catalogue_violations(capabilities, providers)
    if violations:
        raise ConfigurationError(
            "provider versions disagree with the catalogue: " + "; ".join(violations)
        )
    uncovered = validation_coverage_violations(capabilities, providers)
    if uncovered:
        raise ConfigurationError(
            "pre-cache input validation is not covered: " + "; ".join(uncovered)
        )


def load_catalogue(
    capabilities_dir: Path, providers_config: Path
) -> tuple[CapabilityRegistry, ProviderRegistry]:
    """Load both registries and check them, for every composition point."""
    capabilities = CapabilityRegistry.from_directory(capabilities_dir)
    providers = ProviderRegistry.from_file(providers_config)
    check_catalogue(capabilities, providers)
    return capabilities, providers
