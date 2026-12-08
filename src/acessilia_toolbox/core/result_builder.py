"""Normalization, storage and result/provenance construction for execution.

The builder keeps the current branch on the provider return type: plain
``dict``/``list`` documents bypass normalization, while any other document is
staged from the bytes the provider actually saw and normalized through the
processing-manifest builder. It also keeps the JSON-first artifact order and
the inline-JSON fallback for a storage outage. Both branches validate a private
snapshot of the published JSON before storing or returning it.
"""

from __future__ import annotations

import shutil
import tempfile
from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path
from typing import Any, BinaryIO

from pydantic import BaseModel, ConfigDict, Field

from acessilia_toolbox.core.artifact import ArtifactRef, ArtifactStore, require_store
from acessilia_toolbox.core.capability import CapabilityManifest
from acessilia_toolbox.core.errors import ProviderTimeoutError, ProviderUnavailableError
from acessilia_toolbox.core.fingerprint import fingerprint_parameters
from acessilia_toolbox.core.loggers import EXECUTOR_LOGGER
from acessilia_toolbox.core.normalization import build_processing_manifest
from acessilia_toolbox.core.normalization.extraction import ExtractionResult
from acessilia_toolbox.core.operations import CancellableOperation, ensure_not_cancelled
from acessilia_toolbox.core.output_validation import OutputValidator
from acessilia_toolbox.core.preprocessing import OrientationResult, orientation_payload
from acessilia_toolbox.core.provenance import ExecutionProvenance
from acessilia_toolbox.core.provider import ProviderDescriptor
from acessilia_toolbox.core.version_constraints import normalize_version_value

LOG = EXECUTOR_LOGGER


def effective_reported_version(extraction: ExtractionResult) -> str:
    """Single source of truth for envelope and manifest extractor version (#210)."""
    if not getattr(extraction, "version_verified", True):
        return "unknown"
    return normalize_version_value(extraction.version) or "unknown"


class CapabilityResult(BaseModel):
    """Normalized execution result returned to consumers."""

    model_config = ConfigDict(extra="forbid")

    status: str = "succeeded"
    capability: str
    provider: str
    document: Any
    provenance: ExecutionProvenance
    artifacts: list[ArtifactRef] = Field(default_factory=list)


def build_result(
    *,
    store: ArtifactStore | None,
    manifest: CapabilityManifest,
    descriptor: ProviderDescriptor,
    extraction: ExtractionResult,
    execution_payload: bytes | BinaryIO,
    filename: str,
    language: str,
    input_fingerprint: str,
    parameters: Mapping[str, Any] | None,
    versions: Mapping[str, str],
    orientation: OrientationResult | None,
    cache_key: str | None,
    operation: CancellableOperation | None,
    output_validation: OutputValidator,
) -> CapabilityResult:
    """Normalize the provider output, persist its artifacts and build provenance."""
    provenance_version = effective_reported_version(extraction)
    # Capabilities that return a plain dict or list (e.g. pdf.split,
    # dataset.list) skip the processing-manifest builder and use the
    # document directly.
    if isinstance(extraction.document, (dict, list)):
        document_payload = extraction.document
        artifact_suffix = f"{Path(filename).stem}.json"
    else:
        manifest_extraction = (
            replace(extraction, version=provenance_version)
            if extraction.version != provenance_version
            else extraction
        )
        # The builder reads the source from disk to derive size and digest, so
        # the in-memory payload is staged under its original name.
        with tempfile.TemporaryDirectory() as staging:
            source = Path(staging) / filename
            # Stage the bytes the provider actually saw, so `source.sha256`
            # matches the rotated input when auto-rotate applied.
            if isinstance(execution_payload, bytes):
                source.write_bytes(execution_payload)
            else:
                execution_payload.seek(0)
                with source.open("wb") as staged:
                    shutil.copyfileobj(execution_payload, staged, length=1024 * 1024)
            document = build_processing_manifest(source, manifest_extraction, language=language)
        document_payload = document.model_dump(mode="json", by_alias=True)
        artifact_suffix = f"{Path(filename).stem}.structured-document.json"

    ensure_not_cancelled(operation)
    checked = output_validation.check(
        manifest, descriptor.id, document_payload, source="fresh", operation=operation,
    )
    document_payload, serialized = checked.document, checked.serialized
    ensure_not_cancelled(operation)

    artifacts: list[ArtifactRef] = []
    if store is not None:
        try:
            document_ref = store.put(
                serialized,
                media_type="application/json",
                filename=artifact_suffix,
            )
        except ProviderUnavailableError:
            ensure_not_cancelled(operation)
            if manifest.output.by_reference or extraction.outputs:
                raise
            # Inline results remain usable during a storage outage. The
            # reference never claims a persisted download, but the result is
            # still cached: while storage stays down the cache hit is served
            # inline, and once it recovers the missing object invalidates the
            # entry, so the next execution publishes and replaces it.
            LOG.warning("JSON artifact storage unavailable; returning inline result")
            document_ref = ArtifactRef.of(serialized, media_type="application/json")
        except ProviderTimeoutError:
            ensure_not_cancelled(operation)
            raise
        artifacts.append(document_ref)
    else:
        artifacts.append(ArtifactRef.of(serialized, media_type="application/json"))
    if extraction.outputs:
        # Binary outputs only travel by reference: the cache and the
        # response keep the artifact id, never the bytes.
        artifact_store = require_store(store)
        for output in extraction.outputs:
            ensure_not_cancelled(operation)
            try:
                ref = artifact_store.put(
                    output.payload, media_type=output.media_type, filename=output.filename
                )
            except (ProviderUnavailableError, ProviderTimeoutError):
                ensure_not_cancelled(operation)
                raise
            artifacts.append(ref)

    # Completed/in-flight writes are not rolled back: content may have other owners.
    ensure_not_cancelled(operation)

    return CapabilityResult(
        capability=manifest.key,
        provider=descriptor.id,
        document=document_payload,
        artifacts=artifacts,
        provenance=ExecutionProvenance(
            capability=manifest.id,
            capability_version=manifest.version,
            provider=descriptor.id,
            provider_version=provenance_version,
            input_fingerprints=[input_fingerprint],
            output_fingerprints=[artifact.artifact_id for artifact in artifacts],
            parameters_hash=fingerprint_parameters(parameters),
            model_versions=versions,
            orientation=orientation_payload(orientation),
            started_at=extraction.started_at,
            completed_at=extraction.completed_at,
            duration_ms=extraction.duration_ms,
            cache_key=cache_key,
        ),
    )
