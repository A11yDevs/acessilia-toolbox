"""Shared provider version constraint grammar and runtime verification.

Used statically by ``catalogue.py`` at startup (#190) and dynamically by the
executor before cache reuse and after execution (#210) so declared, queried
and reported versions share a single constraint implementation (P1).
"""

from __future__ import annotations

import re

from acessilia_toolbox.core.capability import CapabilityManifest
from acessilia_toolbox.core.errors import ProviderExecutionError
from acessilia_toolbox.core.provider import ProviderDescriptor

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


def satisfies(version: str, constraint: str) -> bool:
    """Whether ``version`` satisfies a valid manifest constraint."""
    minimum = constraint.endswith("+")
    required = _numeric(constraint.removesuffix("+"))
    if required is None:
        return version == constraint
    actual = _numeric(version)
    if actual is None:
        return False
    width = max(len(actual), len(required))
    actual += (0,) * (width - len(actual))
    required += (0,) * (width - len(required))
    return actual >= required if minimum else actual == required


def manifest_provider_constraint(
    manifest: CapabilityManifest, provider_id: str
) -> str | None:
    """Return the manifest's declared version constraint for ``provider_id``, if any."""
    for binding in manifest.providers:
        if binding.id == provider_id:
            return binding.version
    return None


def verify_runtime_version(
    manifest: CapabilityManifest,
    descriptor: ProviderDescriptor,
    actual_version: str,
    *,
    stage: str,
) -> None:
    """Refuse a runtime provider version that violates the manifest constraint.

    Undeclared providers and bindings without a version carry no constraint.
    """
    constraint = manifest_provider_constraint(manifest, descriptor.id)
    if constraint is None or constraint_problem(constraint) is not None:
        return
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
