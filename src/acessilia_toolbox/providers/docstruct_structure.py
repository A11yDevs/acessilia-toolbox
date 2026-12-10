"""In-process adapter for ``document.structure.repair@1`` (``docstruct-structure``).

Binds :mod:`acessilia_toolbox.operations.structure_repair` to the capability
catalogue and provider registry under a dedicated ``docstruct-structure``
provider id (A11yDevs/acessilia#1119, C-04; ADR-0032 item 6).

Reports ``provider``, ``runtime``, ``docstruct`` and ``composition`` via
``reported_versions()``; ``ExtractionResult.reported_components`` carries
``runtime``, ``docstruct`` and ``composition`` while the provider version is
reported as ``ExtractionResult.version``, so any version bump in the provider,
runtime, composition or pinned Docstruct package enters the execution cache key and provenance.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from datetime import UTC, datetime
from importlib.metadata import version
from time import perf_counter
from typing import Any, ClassVar, cast

from acessilia_toolbox import __version__ as toolbox_version
from acessilia_toolbox.core.errors import (
    InvalidInputError,
    ProviderExecutionError,
    ProviderTimeoutError,
    ToolboxError,
    UnsupportedMediaTypeError,
    UploadTooLargeError,
)
from acessilia_toolbox.core.normalization.extraction import ExtractionResult
from acessilia_toolbox.core.provider import (
    ProviderDescriptor,
    ProviderHealth,
    ValidatedRequest,
    require_implemented_version,
)
from acessilia_toolbox.operations.structure_repair import (
    COMPOSITION,
    MAX_EXECUTION_SECONDS,
    MAX_REQUEST_BYTES,
    PROVIDER_VERSION,
    StructureRepairRequest,
    StructureRepairRequestAdapter,
    repair_structure,
)

CAPABILITY = "document.structure.repair"
VERSION = PROVIDER_VERSION
DOCSTRUCT_VERSION = version("acessilia-docstruct")


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON object key")
        result[key] = value
    return result


def _reject_constant(value: str) -> None:
    raise ValueError("non-finite JSON constant")


def parse_structure_repair_request(payload: bytes) -> StructureRepairRequest:
    """Decode and strictly validate a UTF-8 JSON structure-repair request."""
    if len(payload) > MAX_REQUEST_BYTES:
        raise UploadTooLargeError(
            f"structure repair input exceeds {MAX_REQUEST_BYTES} bytes",
            max_bytes=MAX_REQUEST_BYTES,
        )
    try:
        raw = json.loads(
            payload.decode("utf-8"),
            object_pairs_hook=_unique_object,
            parse_constant=_reject_constant,
        )
        return StructureRepairRequestAdapter.validate_python(raw)
    except (ValueError, RecursionError) as exc:
        raise InvalidInputError("invalid structure-repair request") from exc


class DocstructStructureProvider:
    """In-process provider serving ``document.structure.repair@1``."""

    implemented_version = VERSION
    version_policy = "fixed"
    pre_cache_validated: ClassVar[frozenset[tuple[str, int]]] = frozenset({(CAPABILITY, 1)})

    def __init__(self, descriptor: ProviderDescriptor) -> None:
        require_implemented_version(descriptor, self.implemented_version)
        self.descriptor = descriptor

    def execute(
        self,
        capability_id: str,
        payload: bytes,
        *,
        filename: str,
        media_type: str,
        parameters: Mapping[str, Any] | None = None,
        capability_version: int = 1,
    ) -> ExtractionResult:
        return self.execute_validated(
            self.validate_request(
                capability_id,
                capability_version,
                payload,
                media_type=media_type,
                parameters=parameters,
            )
        )

    def validate_request(
        self,
        capability_id: str,
        capability_version: int,
        payload: bytes,
        *,
        media_type: str,
        parameters: Mapping[str, Any] | None = None,
    ) -> ValidatedRequest:
        if capability_id != CAPABILITY or capability_version != 1:
            raise ProviderExecutionError(
                f"unsupported structure-repair capability/version: "
                f"{capability_id}@{capability_version}"
            )
        if media_type != "application/json":
            raise UnsupportedMediaTypeError("structure repair requires application/json")
        if parameters:
            raise InvalidInputError("structure repair accepts no execution parameters")

        started = perf_counter()
        request = parse_structure_repair_request(payload)
        return ValidatedRequest(
            capability_id, capability_version, request, perf_counter() - started
        )

    def execute_validated(self, request: ValidatedRequest) -> ExtractionResult:
        repair = cast("StructureRepairRequest", request.value)
        started_at = datetime.now(UTC)
        started = perf_counter() - request.validation_seconds
        try:
            result = repair_structure(repair)
        except ToolboxError:
            raise
        except Exception as exc:
            raise ProviderExecutionError(
                "structure repair failed", provider=self.descriptor.id
            ) from exc

        duration = perf_counter() - started
        if duration > min(MAX_EXECUTION_SECONDS, self.descriptor.timeout_seconds):
            raise ProviderTimeoutError("structure repair exceeded its execution budget")

        reported = self.reported_versions()
        reported_components = {key: value for key, value in reported.items() if key != "provider"}
        return ExtractionResult(
            document=result.model_dump(mode="json"),
            backend=self.descriptor.id,
            started_at=started_at,
            completed_at=datetime.now(UTC),
            duration_ms=round(duration * 1000),
            version=reported["provider"],
            version_verified=True,
            reported_components=reported_components,
            configuration={
                "capability": request.capability_id,
                "operation": repair.operation,
            },
        )

    def reported_versions(self) -> dict[str, str]:
        return {
            "provider": VERSION,
            "runtime": toolbox_version,
            "docstruct": DOCSTRUCT_VERSION,
            "composition": COMPOSITION,
        }

    def versions(self) -> dict[str, str]:
        return self.reported_versions()

    def health(self) -> ProviderHealth:
        return ProviderHealth(
            provider=self.descriptor.id,
            healthy=True,
            version=VERSION,
            checked_at=datetime.now(UTC),
        )


__all__ = [
    "CAPABILITY",
    "DOCSTRUCT_VERSION",
    "VERSION",
    "DocstructStructureProvider",
    "parse_structure_repair_request",
]
