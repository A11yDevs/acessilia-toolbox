"""Thin adapter publishing two ``docstruct-fusion`` compositions as capabilities.

``docstruct-fusion`` serves both ``document.fusion.candidate@1`` and
``document.fusion.compare@1`` (A11yDevs/acessilia-toolbox#1130, C-05 of the
accepted F2/F3 design for #804; OD-05 bumps the shared provider to
``1.1.0``). Each composition keeps its own typed contract:

- ``compose_fusion_candidate`` (``acessilia_toolbox.operations.fusion_candidate``,
  merged in A11yDevs/acessilia-toolbox#266; see ``docs/fusion-candidate-f1b.md``)
  is unchanged. ``FusionError`` and its subclasses are already the toolbox's
  own typed errors (``ToolboxError`` subclasses with their own
  code/http_status), so they propagate unwrapped: wrapping them again here
  would collapse the distinct recovery outcomes the composition deliberately
  defines.
- ``compare_fusion`` (``acessilia_toolbox.operations.fusion_compare``, new in
  this PR) is a pure, pydantic-validated discriminated contract, following
  the ``document.structure.repair@1`` precedent (C-04): this adapter decodes
  and strictly validates the request, wraps unexpected failures in
  ``ProviderExecutionError``, and lets ``ToolboxError`` subclasses (raised by
  validation or by the pure engine) propagate unwrapped.

This adapter adds no retry, fallback or additional execution boundary of its
own for either capability.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from datetime import UTC, datetime
from importlib.metadata import version
from time import perf_counter
from typing import Any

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
    require_implemented_version,
)
from acessilia_toolbox.operations.fusion_candidate import REVISION, compose_fusion_candidate
from acessilia_toolbox.operations.fusion_compare import (
    MAX_EXECUTION_SECONDS,
    MAX_REQUEST_BYTES,
    PROVIDER_VERSION,
    STRATEGY_VERSIONS,
    FusionCompareRequest,
    FusionCompareRequestAdapter,
    compare_fusion,
)

CAPABILITY = "document.fusion.candidate"
COMPARE_CAPABILITY = "document.fusion.compare"
#: One provider version serves both capabilities (OD-05); the composition
#: declares it so the manifest, the configs and the contract cannot drift.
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


def parse_fusion_compare_request(payload: bytes) -> FusionCompareRequest:
    """Decode and strictly validate a UTF-8 JSON fusion-compare request."""
    if len(payload) > MAX_REQUEST_BYTES:
        raise UploadTooLargeError(
            f"fusion compare input exceeds {MAX_REQUEST_BYTES} bytes",
            max_bytes=MAX_REQUEST_BYTES,
        )
    try:
        raw = json.loads(
            payload.decode("utf-8"),
            object_pairs_hook=_unique_object,
            parse_constant=_reject_constant,
        )
        return FusionCompareRequestAdapter.validate_python(raw)
    except (ValueError, RecursionError) as exc:
        raise InvalidInputError("invalid fusion-compare request") from exc


class DocstructFusionProvider:
    """In-process adapter: binds ``fusion-candidate@1`` and ``fusion-compare@1``."""

    implemented_version = VERSION
    version_policy = "fixed"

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
        if capability_id == CAPABILITY:
            return self._execute_candidate(payload, media_type=media_type, parameters=parameters)
        if capability_id == COMPARE_CAPABILITY:
            if capability_version != 1:
                raise ProviderExecutionError(
                    f"unsupported fusion-compare capability/version: "
                    f"{capability_id}@{capability_version}"
                )
            return self._execute_compare(payload, media_type=media_type, parameters=parameters)
        raise ProviderExecutionError(f"unsupported fusion capability: {capability_id}")

    def _execute_candidate(
        self,
        payload: bytes,
        *,
        media_type: str,
        parameters: Mapping[str, Any] | None,
    ) -> ExtractionResult:
        if media_type != "application/json":
            raise UnsupportedMediaTypeError("fusion-candidate requires application/json")
        if parameters:
            raise InvalidInputError("fusion-candidate accepts no execution parameters")

        started_at = datetime.now(UTC)
        started_clock = perf_counter()
        result = compose_fusion_candidate(payload)
        completed_at = datetime.now(UTC)

        return ExtractionResult(
            document=json.loads(result),
            backend=self.descriptor.id,
            started_at=started_at,
            completed_at=completed_at,
            duration_ms=round((perf_counter() - started_clock) * 1000),
            version=VERSION,
            configuration={"capability": CAPABILITY, "composition": REVISION},
        )

    def _execute_compare(
        self,
        payload: bytes,
        *,
        media_type: str,
        parameters: Mapping[str, Any] | None,
    ) -> ExtractionResult:
        if media_type != "application/json":
            raise UnsupportedMediaTypeError("fusion-compare requires application/json")
        if parameters:
            raise InvalidInputError("fusion-compare accepts no execution parameters")

        started_at = datetime.now(UTC)
        started = perf_counter()
        request = parse_fusion_compare_request(payload)
        try:
            result = compare_fusion(request)
        except ToolboxError:
            raise
        except Exception as exc:
            raise ProviderExecutionError(
                "fusion compare failed", provider=self.descriptor.id
            ) from exc

        duration = perf_counter() - started
        if duration > min(MAX_EXECUTION_SECONDS, self.descriptor.timeout_seconds):
            raise ProviderTimeoutError("fusion compare exceeded its execution budget")

        reported = self.reported_versions(capability_id=COMPARE_CAPABILITY)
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
            configuration={"capability": COMPARE_CAPABILITY, "operation": request.operation},
        )

    def reported_versions(
        self,
        *,
        capability_id: str | None = None,
        parameters: Mapping[str, Any] | None = None,
        capability_version: int = 1,
    ) -> dict[str, str]:
        if capability_id == COMPARE_CAPABILITY:
            return {
                "provider": VERSION,
                "runtime": toolbox_version,
                "docstruct": DOCSTRUCT_VERSION,
                "strategy": STRATEGY_VERSIONS["default"],
            }
        return {
            "provider": VERSION,
            "runtime": toolbox_version,
            "docstruct": DOCSTRUCT_VERSION,
            "composition": REVISION,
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
    "COMPARE_CAPABILITY",
    "DocstructFusionProvider",
    "parse_fusion_compare_request",
]
