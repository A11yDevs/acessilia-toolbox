"""Execution-cache reads and writes around the ``ExecutionCache`` port.

Read failures surface before the provider and write failures after it. Cache
adapters own ordinary failure tolerance. The executor adds no retries and only
gives cooperative cancellation precedence over normalized availability/timeout
write errors; unexpected programming and control exceptions propagate unchanged.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any

from pydantic import ValidationError

from acessilia_toolbox.core.artifact import ArtifactStore, ExecutionCache
from acessilia_toolbox.core.capability import CapabilityManifest
from acessilia_toolbox.core.errors import (
    ArtifactNotFoundError,
    InvalidInputError,
    ProviderUnavailableError,
)
from acessilia_toolbox.core.loggers import EXECUTOR_LOGGER
from acessilia_toolbox.core.provider import ProviderDescriptor
from acessilia_toolbox.core.result_builder import CapabilityResult
from acessilia_toolbox.core.version_constraints import (
    has_unverified_components,
    manifest_provider_constraints,
    normalize_version_value,
    satisfies,
)

LOG = EXECUTOR_LOGGER


def read_cached(
    cache: ExecutionCache,
    cache_key: str,
    *,
    store: ArtifactStore | None,
    allow_inline_json: bool,
    manifest: CapabilityManifest | None = None,
    descriptor: ProviderDescriptor | None = None,
    expected_version: str | None = None,
    expected_model_versions: Mapping[str, str] | None = None,
    enforce_version_match: bool = False,
    validate_document: Callable[[CapabilityResult], Any] | None = None,
) -> CapabilityResult | None:
    """Return a servable cached result, or ``None`` to execute the provider."""
    cached = cache.get(cache_key)
    if cached is None:
        return None
    try:
        restored = _restore(cached, cache_key)
    except ValidationError:
        # Cached results from an older contract must not block execution.
        return None
    if not _cached_identity_matches(
        restored,
        manifest=manifest,
        descriptor=descriptor,
        expected_version=expected_version,
        expected_model_versions=expected_model_versions,
        enforce_version_match=enforce_version_match,
    ):
        return None
    # Check the restored document before storage recovery can hide it or rerun
    # the provider. Enforce refuses explicitly and leaves the old entry intact.
    if validate_document is not None:
        restored = restored.model_copy(update={"document": validate_document(restored)})
    return _servable_cached(restored, store=store, allow_inline_json=allow_inline_json)


def _cached_identity_matches(
    restored: CapabilityResult,
    *,
    manifest: CapabilityManifest | None,
    descriptor: ProviderDescriptor | None,
    expected_version: str | None,
    expected_model_versions: Mapping[str, str] | None,
    enforce_version_match: bool,
) -> bool:
    """Reject cached entries whose recorded provenance disagrees with current identity."""
    if descriptor is not None and (
        restored.provider != descriptor.id or restored.provenance.provider != descriptor.id
    ):
        return False
    if manifest is not None and (
        restored.capability != f"{manifest.id}@{manifest.version}"
        or restored.provenance.capability != manifest.id
        or restored.provenance.capability_version != manifest.version
    ):
        return False
    restored_version = normalize_version_value(restored.provenance.provider_version)
    if restored_version is None:
        return False
    if isinstance(restored.document, Mapping):
        extractor = restored.document.get("extractor")
        if isinstance(extractor, Mapping) and "version" in extractor:
            doc_version = normalize_version_value(extractor.get("version"))
            if doc_version != restored_version:
                return False
    if has_unverified_components(restored.provenance.model_versions):
        return False
    if manifest is not None and descriptor is not None:
        for constraint in manifest_provider_constraints(manifest, descriptor.id):
            if not satisfies(restored_version, constraint):
                return False
    if (
        enforce_version_match
        and expected_version is not None
        and restored_version != expected_version
    ):
        return False
    return (
        expected_model_versions is None
        or dict(restored.provenance.model_versions) == dict(expected_model_versions)
    )


def write_cached(cache: ExecutionCache, cache_key: str, result: CapabilityResult) -> None:
    """Persist the result for the next normal call."""
    cache.put(cache_key, result.model_dump(mode="json"))


def _restore(cached: dict[str, Any], cache_key: str) -> CapabilityResult:
    result = CapabilityResult.model_validate(cached)
    result.provenance.cache_hit = True
    result.provenance.cache_key = cache_key
    return result


def _servable_cached(
    result: CapabilityResult,
    *,
    store: ArtifactStore | None,
    allow_inline_json: bool = False,
) -> CapabilityResult | None:
    """Return the cached result to serve, or ``None`` to execute again.

    Every stored reference is checked, including the inline document's JSON,
    so each cache hit costs at least one ``exists`` call (potentially an S3
    round trip). Verified missing objects invalidate the cache. Temporary
    unavailability is different: an inline-only contract can still serve its
    cached JSON, as a copy without the unverified storage location. Required
    binary/by-reference outputs must still be verified. Without a store,
    only an inline JSON reference without storage metadata is allowed.
    """
    if store is None:
        inline_only = len(result.artifacts) <= 1 and all(
            artifact.storage_backend is None and artifact.uri is None
            for artifact in result.artifacts
        )
        return result if inline_only else None
    try:
        if all(store.exists(artifact.artifact_id) for artifact in result.artifacts):
            return result
        return None
    except ProviderUnavailableError as exc:
        if (
            allow_inline_json
            and len(result.artifacts) == 1
            and result.artifacts[0].media_type == "application/json"
        ):
            LOG.info("cached JSON storage unavailable; serving inline: %s", exc.message)
            return _without_storage_location(result)
        LOG.info("required cached outputs could not be verified: %s", exc.message)
        return None
    except (ArtifactNotFoundError, InvalidInputError) as exc:
        LOG.info("cached outputs could not be verified; executing again: %s", exc.message)
        return None


def _without_storage_location(result: CapabilityResult) -> CapabilityResult:
    """Copy a result whose artifacts no longer claim a persisted download."""
    return result.model_copy(
        update={
            "artifacts": [
                artifact.model_copy(update={"storage_backend": None, "uri": None})
                for artifact in result.artifacts
            ]
        }
    )
