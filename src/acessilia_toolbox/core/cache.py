"""Deterministic execution cache keys.

The key binds a result to everything that could change it. Upgrading a
provider or a model therefore yields a new key instead of silently reusing
an incompatible cached result.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from acessilia_toolbox.core.fingerprint import canonical_json, fingerprint_bytes


def compute_cache_key(
    *,
    capability_id: str,
    capability_version: int,
    provider_id: str,
    provider_version: str,
    input_fingerprints: Sequence[str],
    parameters: Mapping[str, object] | None = None,
    model_versions: Mapping[str, str] | None = None,
    filename: str = "",
    media_type: str = "",
    language: str = "",
    preprocessing: Mapping[str, object] | None = None,
    provider_options: Mapping[str, object] | None = None,
    version_trust: str | None = None,
) -> str:
    """Derive a stable key from the full execution context.

    Input order is preserved: for capabilities taking several inputs the
    ordering is part of the request's meaning. Optional preprocessing binds
    the key to the orientation provider and decision as well as its output.
    Optional provider_options binds the key to effective adapter options
    merged from descriptor configuration and request parameters. Optional
    version_trust separates verified runtime entries from legacy unverified
    cache keys (#210).
    """
    context: dict[str, object] = {
        "schema_version": 2,
        "capability": f"{capability_id}@{capability_version}",
        "provider": f"{provider_id}@{provider_version}",
        "inputs": list(input_fingerprints),
        "parameters": dict(parameters or {}),
        "models": dict(model_versions or {}),
        "filename": filename,
        "media_type": media_type,
        "language": language,
    }
    if preprocessing is not None:
        context["preprocessing"] = dict(preprocessing)
    if provider_options:
        context["provider_options"] = dict(provider_options)
    if version_trust is not None:
        context["version_trust"] = version_trust
    material = canonical_json(context)
    return fingerprint_bytes(material.encode("utf-8"))
