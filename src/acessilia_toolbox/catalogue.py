"""The catalogue's provider versions agree with the manifests and adapters (#190).

Two checks run when the Toolbox builds its catalogue (``create_app``) and when
the contract is exported, so an inconsistent configuration never starts:

- A capability manifest may bind a provider version: ``"1.0.0+"`` is a
  minimum, a version without ``+`` is exact. The configured descriptor must
  satisfy it. A provider the deployment does not register (an optional
  sidecar that is off) is not checked.
- An adapter that reports a fixed implementation version
  (``implemented_version``, as the in-process text-batch providers do) only
  accepts a descriptor configured with that version, so the catalogue, the
  executed implementation, the provenance and the cache identity agree.

Consumers keep validating the versions they pin (the Acessilia SDK checks the
provenance); this makes the Toolbox's own catalogue truthful as well.
"""

from __future__ import annotations

from acessilia_toolbox.core.capability import CapabilityRegistry
from acessilia_toolbox.core.errors import ConfigurationError
from acessilia_toolbox.core.provider import ProviderRegistry
from acessilia_toolbox.providers import ADAPTERS


def _parse(version: str) -> tuple[int, ...]:
    parts = version.split(".")
    if not parts or not all(part.isdigit() for part in parts):
        raise ValueError(f"not a dotted numeric version: {version!r}")
    return tuple(int(part) for part in parts)


def _satisfies(configured: str, constraint: str) -> bool:
    minimum = constraint.endswith("+")
    required = _parse(constraint.removesuffix("+"))
    try:
        actual = _parse(configured)
    except ValueError:
        return False
    width = max(len(actual), len(required))
    actual += (0,) * (width - len(actual))
    required += (0,) * (width - len(required))
    return actual >= required if minimum else actual == required


def catalogue_violations(
    capabilities: CapabilityRegistry, providers: ProviderRegistry
) -> list[str]:
    """Every disagreement between manifests, descriptors and adapters."""
    configured = {descriptor.id: descriptor for descriptor in providers.descriptors()}
    violations: list[str] = []
    for manifest in capabilities.manifests():
        for binding in manifest.providers:
            descriptor = configured.get(binding.id)
            if binding.version and descriptor is not None and not _satisfies(
                descriptor.version, binding.version
            ):
                violations.append(
                    f"{manifest.id}@{manifest.version} requires {binding.id} "
                    f"{binding.version}, configured {descriptor.version}"
                )
    for descriptor in configured.values():
        fixed = getattr(ADAPTERS.get(descriptor.id), "implemented_version", None)
        if isinstance(fixed, str) and descriptor.version != fixed:
            violations.append(
                f"{descriptor.id} implements version {fixed}, configured {descriptor.version}"
            )
    return violations


def check_catalogue(capabilities: CapabilityRegistry, providers: ProviderRegistry) -> None:
    """Refuse a catalogue whose provider versions disagree (#190)."""
    violations = catalogue_violations(capabilities, providers)
    if violations:
        raise ConfigurationError(
            "provider versions disagree with the catalogue: " + "; ".join(violations)
        )
