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
"""

from __future__ import annotations

import re
from pathlib import Path

from acessilia_toolbox.core.capability import CapabilityRegistry
from acessilia_toolbox.core.errors import ConfigurationError
from acessilia_toolbox.core.provider import ProviderDescriptor, ProviderRegistry
from acessilia_toolbox.providers import ADAPTERS

_NUMERIC = re.compile(r"\d+(?:\.\d+)*")
_LITERAL = re.compile(r"[0-9A-Za-z]+(?:[.\-][0-9A-Za-z]+)*")


def _numeric(version: str) -> tuple[int, ...] | None:
    if not _NUMERIC.fullmatch(version):
        return None
    return tuple(int(part) for part in version.split("."))


def constraint_problem(constraint: str) -> str | None:
    """Why ``constraint`` is malformed, or ``None`` when it is valid."""
    if constraint.endswith("+"):
        return None if _NUMERIC.fullmatch(constraint[:-1]) else "a minimum must be dotted numeric"
    if _NUMERIC.fullmatch(constraint) or _LITERAL.fullmatch(constraint):
        return None
    return "not a dotted numeric or literal version"


def satisfies(configured: str, constraint: str) -> bool:
    """Whether a configured version satisfies a valid constraint."""
    minimum = constraint.endswith("+")
    required = _numeric(constraint.removesuffix("+"))
    if required is None:
        return configured == constraint
    actual = _numeric(configured)
    if actual is None:
        return False
    width = max(len(actual), len(required))
    actual += (0,) * (width - len(actual))
    required += (0,) * (width - len(required))
    return actual >= required if minimum else actual == required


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
        if isinstance(fixed, str) and descriptor.version != fixed:
            violations.append(
                f"{descriptor.id} implements version {fixed}, configured "
                f"{descriptor.version} (the published identity must be exactly {fixed})"
            )
    return violations


def check_catalogue(capabilities: CapabilityRegistry, providers: ProviderRegistry) -> None:
    """Refuse a catalogue whose provider versions disagree (#190)."""
    violations = catalogue_violations(capabilities, providers)
    if violations:
        raise ConfigurationError(
            "provider versions disagree with the catalogue: " + "; ".join(violations)
        )


def load_catalogue(
    capabilities_dir: Path, providers_config: Path
) -> tuple[CapabilityRegistry, ProviderRegistry]:
    """Load both registries and check them, for every composition point."""
    capabilities = CapabilityRegistry.from_directory(capabilities_dir)
    providers = ProviderRegistry.from_file(providers_config)
    check_catalogue(capabilities, providers)
    return capabilities, providers
