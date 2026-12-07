"""Shared provider version constraint grammar and runtime verification.

Used statically by ``catalogue.py`` at startup (#190) and dynamically by the
executor before cache reuse and after execution (#210) so declared, queried
and reported versions share a single constraint implementation (P1).
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any, Literal

from acessilia_toolbox.core.capability import CapabilityManifest
from acessilia_toolbox.core.errors import ConfigurationError, ProviderExecutionError
from acessilia_toolbox.core.provider import ProviderDescriptor

VersionTrust = Literal["fixed", "verified", "declared", "unavailable"]

_NUMERIC = re.compile(r"\d+(?:\.\d+)*")
_LITERAL = re.compile(r"[0-9A-Za-z]+(?:[.\-][0-9A-Za-z]+)*")
_UNVERIFIED_SENTINELS = frozenset({"unknown", "unavailable", "none"})


def normalize_version_value(raw: Any) -> str | None:
    """Return a clean non-empty version string, or ``None`` if absent/sentinel.

    Rejects non-string JSON types (``None``, numbers, booleans, lists, dicts),
    blank/whitespace strings, and unverified sentinels (``unknown``,
    ``unavailable``, ``none``) so malformed upstream metadata never looks like
    valid version evidence (#210).
    """
    if not isinstance(raw, str):
        return None
    cleaned = raw.strip()
    if not cleaned or cleaned.lower() in _UNVERIFIED_SENTINELS:
        return None
    return cleaned


def has_unverified_components(components: Mapping[str, str] | None) -> bool:
    """Whether any component/model identity value is blank or an unverified sentinel."""
    if not components:
        return False
    return any(normalize_version_value(value) is None for value in components.values())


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


def satisfies(version: str, constraint: str) -> bool:
    """Whether ``version`` satisfies a valid manifest constraint."""
    normalized = normalize_version_value(version)
    if normalized is None:
        return False
    minimum = constraint.endswith("+")
    required = _numeric(constraint.removesuffix("+"))
    if required is None:
        return normalized == constraint
    actual = _numeric(normalized)
    if actual is None:
        return False
    width = max(len(actual), len(required))
    actual += (0,) * (width - len(actual))
    required += (0,) * (width - len(required))
    return actual >= required if minimum else actual == required


def manifest_provider_constraints(
    manifest: CapabilityManifest, provider_id: str
) -> list[str]:
    """Return all declared version constraints for ``provider_id`` in ``manifest``."""
    return [
        binding.version
        for binding in manifest.providers
        if binding.id == provider_id and binding.version is not None
    ]


def manifest_provider_constraint(
    manifest: CapabilityManifest, provider_id: str
) -> str | None:
    """Return the first declared version constraint for ``provider_id``, if any."""
    constraints = manifest_provider_constraints(manifest, provider_id)
    return constraints[0] if constraints else None


def verify_runtime_version(
    manifest: CapabilityManifest,
    descriptor: ProviderDescriptor,
    actual_version: str,
    *,
    stage: str,
) -> None:
    """Refuse a runtime provider version that violates any manifest constraint.

    Undeclared providers and bindings without a version carry no constraint.
    Malformed constraints in programmatic registries fail loudly with
    ``ConfigurationError`` rather than being silently ignored.
    """
    for constraint in manifest_provider_constraints(manifest, descriptor.id):
        problem = constraint_problem(constraint)
        if problem is not None:
            raise ConfigurationError(
                f"{manifest.key} binds {descriptor.id} to a malformed version "
                f"{constraint!r}: {problem}",
                provider=descriptor.id,
                capability=manifest.key,
                required_version=constraint,
            )
        if not satisfies(actual_version, constraint):
            raise ProviderExecutionError(
                f"{manifest.key} requires {descriptor.id} {constraint}, "
                f"but provider reported {actual_version} (configured {descriptor.version})",
                provider=descriptor.id,
                capability=manifest.key,
                required_version=constraint,
                declared_version=descriptor.version,
                reported_version=actual_version,
                stage=stage,
            )
