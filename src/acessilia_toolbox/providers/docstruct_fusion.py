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
  defines. The Docstruct runtime version is checked in
  ``compose_parsed_fusion_candidate``, after ``parse_fusion_candidate`` has
  validated the envelope, the strategy and both source structures, so an
  invalid request reports its own code (422) rather than the runtime's
  ``fusion_candidate_invalid``.
- ``compare_fusion`` (``acessilia_toolbox.operations.fusion_compare``, new
  with this capability) is a pure, pydantic-validated discriminated contract.
  ``validate_request`` bounds and strictly decodes the request and verifies
  ``context.input_digest`` over the ``pages`` value exactly as sent; the
  Docstruct pin is checked afterwards, at the start of ``execute_validated``.
  A request defect therefore wins over the pin refusal: an invalid request is
  ``invalid_input`` (400) or ``upload_too_large`` (413) even when the installed
  Docstruct is outside the pin, and only a request that passes validation is
  ``provider_unavailable`` (503). Unexpected failures are wrapped in
  ``ProviderExecutionError``, and ``ToolboxError`` subclasses (raised by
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
from typing import Any, ClassVar, cast

from pydantic import ValidationError

from acessilia_toolbox import __version__ as toolbox_version
from acessilia_toolbox.core.errors import (
    InvalidInputError,
    ProviderExecutionError,
    ProviderTimeoutError,
    ToolboxError,
    UnsupportedMediaTypeError,
    UploadTooLargeError,
)
from acessilia_toolbox.core.fingerprint import canonical_json
from acessilia_toolbox.core.normalization.extraction import ExtractionResult
from acessilia_toolbox.core.provider import (
    ProviderDescriptor,
    ProviderHealth,
    ValidatedRequest,
    require_implemented_version,
)
from acessilia_toolbox.operations.fusion_candidate import (
    REVISION,
    ParsedFusionCandidate,
    compose_parsed_fusion_candidate,
    parse_fusion_candidate,
)
from acessilia_toolbox.operations.fusion_compare import (
    COMPOSITION as COMPARE_COMPOSITION,
)
from acessilia_toolbox.operations.fusion_compare import (
    MAX_EXECUTION_SECONDS,
    MAX_JSON_DEPTH,
    MAX_REQUEST_BYTES,
    PROVIDER_VERSION,
    FusionCompareRequest,
    FusionCompareRequestAdapter,
    compare_fusion,
    pages_digest,
    require_docstruct_pin,
    require_supported_strategy,
    strategy_version,
    validation_details,
)

CAPABILITY = "document.fusion.candidate"
COMPARE_CAPABILITY = "document.fusion.compare"
#: One provider version serves both capabilities (OD-05); the composition
#: declares it so the manifest, the configs and the contract cannot drift.
VERSION = PROVIDER_VERSION
DOCSTRUCT_VERSION = version("acessilia-docstruct")


class _DuplicateJSONKeyError(ValueError):
    """A JSON object repeated a key; each invalid-input class reports its own reason."""


class _NonFiniteJSONConstantError(ValueError):
    """A JSON body carried NaN or Infinity."""


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise _DuplicateJSONKeyError("duplicate JSON object key")
        result[key] = value
    return result


def _reject_constant(value: str) -> None:
    raise _NonFiniteJSONConstantError("non-finite JSON constant")


def _check_depth(value: Any, depth: int = 0) -> None:
    if depth > MAX_JSON_DEPTH:
        raise ValueError("JSON depth exceeded")
    if isinstance(value, dict):
        for item in value.values():
            _check_depth(item, depth + 1)
    elif isinstance(value, list):
        for item in value:
            _check_depth(item, depth + 1)


def parse_fusion_compare_request(payload: bytes) -> FusionCompareRequest:
    """Decode, bound, bind and strictly validate a UTF-8 JSON compare request.

    A serialized request over 12 MiB is ``upload_too_large`` (413), matching the
    sibling in-process capabilities and the approved amendment to contract
    section 7 (804-c05-pr290-byte-limit-ruling.md, Option A): the recovery is to
    split the batch, not to correct the payload. A request that fits the limit
    and is structurally or semantically invalid is ``invalid_input`` (400) with
    a stable ``reason`` in the details.
    """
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
    except _DuplicateJSONKeyError as exc:
        raise InvalidInputError(
            "invalid fusion-compare request", reason="duplicate_json_key"
        ) from exc
    except _NonFiniteJSONConstantError as exc:
        raise InvalidInputError(
            "invalid fusion-compare request", reason="non_finite_number"
        ) from exc
    except (ValueError, UnicodeError, RecursionError) as exc:
        raise InvalidInputError("invalid fusion-compare request", reason="malformed_json") from exc

    try:
        _check_depth(raw)
    except ValueError as exc:
        raise InvalidInputError("invalid fusion-compare request", reason="json_too_deep") from exc

    try:
        # Rejects non-finite numbers and unpaired surrogates before validation.
        canonical_json(raw, allow_nan=False).encode("utf-8")
    except (TypeError, ValueError, UnicodeError) as exc:
        raise InvalidInputError("invalid fusion-compare request", reason="malformed_json") from exc

    try:
        request = FusionCompareRequestAdapter.validate_python(raw)
    except ValidationError as exc:
        reason, errors = validation_details(exc)
        raise InvalidInputError(
            "invalid fusion-compare request", reason=reason, errors=errors
        ) from exc

    require_supported_strategy(request.strategy)
    if pages_digest(raw.get("pages")) != request.context.input_digest:
        raise InvalidInputError(
            "fusion compare pages do not match context.input_digest",
            reason="input_digest_mismatch",
        )
    return request


class DocstructFusionProvider:
    """In-process adapter: binds ``fusion-candidate@1`` and ``fusion-compare@1``."""

    implemented_version = VERSION
    version_policy = "fixed"
    pre_cache_validated: ClassVar[frozenset[tuple[str, int]]] = frozenset(
        {(CAPABILITY, 1), (COMPARE_CAPABILITY, 1)}
    )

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
        request: ParsedFusionCandidate | FusionCompareRequest
        started = perf_counter()
        if capability_id == CAPABILITY:
            if media_type != "application/json":
                raise UnsupportedMediaTypeError("fusion-candidate requires application/json")
            if parameters:
                raise InvalidInputError("fusion-candidate accepts no execution parameters")
            request = parse_fusion_candidate(payload)
        elif capability_id == COMPARE_CAPABILITY:
            if capability_version != 1:
                raise ProviderExecutionError(
                    f"unsupported fusion-compare capability/version: "
                    f"{capability_id}@{capability_version}"
                )
            if media_type != "application/json":
                raise UnsupportedMediaTypeError("fusion-compare requires application/json")
            if parameters:
                raise InvalidInputError(
                    "fusion-compare accepts no execution parameters",
                    reason="parameters_not_accepted",
                )
            request = parse_fusion_compare_request(payload)
        else:
            raise ProviderExecutionError(f"unsupported fusion capability: {capability_id}")
        return ValidatedRequest(
            capability_id, capability_version, request, perf_counter() - started
        )

    def execute_validated(self, request: ValidatedRequest) -> ExtractionResult:
        if request.capability_id == CAPABILITY:
            return self._execute_candidate(request)
        return self._execute_compare(request)

    def _execute_candidate(self, validated: ValidatedRequest) -> ExtractionResult:
        started_at = datetime.now(UTC)
        started_clock = perf_counter() - validated.validation_seconds
        result = compose_parsed_fusion_candidate(cast("ParsedFusionCandidate", validated.value))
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

    def _execute_compare(self, validated: ValidatedRequest) -> ExtractionResult:
        require_docstruct_pin()
        request = cast("FusionCompareRequest", validated.value)
        started_at = datetime.now(UTC)
        started = perf_counter() - validated.validation_seconds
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
            configuration={"capability": COMPARE_CAPABILITY, "operation": request.operation},
        )

    def reported_versions(
        self,
        *,
        capability_id: str | None = None,
        parameters: Mapping[str, Any] | None = None,
        capability_version: int = 1,
    ) -> dict[str, str]:
        """Every version that must invalidate this provider's cache entries.

        One provider serves both capabilities, so the report carries both
        compositions and the compare strategy revision (ADR-0032 item 6). The
        side effect is a one-time cache invalidation for
        ``document.fusion.candidate@1``, whose schema and binding do not change.
        """
        return {
            "provider": VERSION,
            "runtime": toolbox_version,
            "docstruct": DOCSTRUCT_VERSION,
            "composition": REVISION,
            "fusion_compare_composition": COMPARE_COMPOSITION,
            "fusion_compare_strategy": strategy_version("default"),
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
