"""Thin adapters for the bounded Docstruct text-batch contracts.

``docstruct-text`` serves ``document.text.normalize@1`` (``norm_fix``) and,
since 1.1.0, ``document.text.repair_unicode@1`` (``unicode_repair`` +
``negation_overlay``); ``docstruct-repetition`` serves
``document.text.guard_repetition@1`` (``guard_page``) under its own,
independently versioned provider id: a consumer pins a provider version
exactly.
"""

from __future__ import annotations

import json
from abc import ABC, abstractmethod
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from importlib.metadata import version
from time import perf_counter
from typing import Any, ClassVar, Generic, TypeVar

from pydantic import BaseModel, ValidationError

from acessilia_toolbox import __version__ as toolbox_version
from acessilia_toolbox.core.errors import (
    InvalidInputError,
    ProviderExecutionError,
    ProviderTimeoutError,
    UnsupportedMediaTypeError,
    UploadTooLargeError,
)
from acessilia_toolbox.core.normalization.extraction import ExtractionResult
from acessilia_toolbox.core.provider import (
    ProviderDescriptor,
    ProviderHealth,
    require_implemented_version,
)
from acessilia_toolbox.operations.text_batch import MAX_EXECUTION_SECONDS, MAX_PAYLOAD_BYTES
from acessilia_toolbox.operations.text_normalization import (
    NormalizationRequest,
    normalize_text,
)
from acessilia_toolbox.operations.text_repetition import (
    RepetitionGuardRequest,
    RepetitionGuardResult,
    guard_repetition,
)
from acessilia_toolbox.operations.unicode_repair import (
    MAX_REQUEST_BYTES as UNICODE_REPAIR_MAX_BYTES,
)
from acessilia_toolbox.operations.unicode_repair import (
    TABLE_AST_DEPTH_ERROR,
    UnicodeRepairRequest,
    repair_unicode,
)

CAPABILITY = "document.text.normalize"
UNICODE_REPAIR_CAPABILITY = "document.text.repair_unicode"
#: ``docstruct-text`` has served ``document.text.normalize`` since 1.0.0;
#: 1.1.0 adds ``document.text.repair_unicode`` alongside it, so a consumer
#: pinned to ``1.0.0+`` for normalize keeps working unchanged. 1.1.1 is a
#: cache-identity bump, not a contract change: the provider version enters the
#: execution cache key, so it makes results produced before the unicode-repair
#: ``table_ast`` depth limit unreachable (#294). Both capabilities share this
#: provider, so their warm entries are orphaned together.
VERSION = "1.1.1"
REPETITION_CAPABILITY = "document.text.guard_repetition"
REPETITION_VERSION = "1.0.0"

Batch = TypeVar("Batch", bound=BaseModel)
RequestT = TypeVar("RequestT", bound=BaseModel)
ResultT = TypeVar("ResultT", bound=BaseModel)
DOCSTRUCT_VERSION = version("acessilia-docstruct")


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON object key")
        result[key] = value
    return result


def _reject_constant(value: str) -> None:
    raise ValueError("non-finite JSON constant")


def _invalid_request(slug: str, exc: Exception) -> InvalidInputError:
    """Map a parse failure, naming only the one reason it may disclose.

    Every other failure keeps the generic message: the exception text can carry
    input, and the depth reason is a fixed, published string.
    """
    message = f"invalid {slug} request"
    if isinstance(exc, ValidationError) and any(
        error["msg"].endswith(TABLE_AST_DEPTH_ERROR)
        for error in exc.errors(include_input=False, include_url=False)
    ):
        return InvalidInputError(f"{message}: {TABLE_AST_DEPTH_ERROR}", reason="depth")
    return InvalidInputError(message)


def _parse_batch(
    payload: bytes, model: type[Batch], noun: str, slug: str, *, max_bytes: int = MAX_PAYLOAD_BYTES
) -> Batch:
    if len(payload) > max_bytes:
        raise UploadTooLargeError(
            f"{noun} input exceeds {max_bytes} bytes",
            max_bytes=max_bytes,
        )
    try:
        raw = json.loads(
            payload.decode("utf-8"),
            object_pairs_hook=_unique_object,
            parse_constant=_reject_constant,
        )
        return model.model_validate(raw)
    except (ValueError, RecursionError) as exc:
        raise _invalid_request(slug, exc) from exc


def parse_request(payload: bytes) -> NormalizationRequest:
    return _parse_batch(payload, NormalizationRequest, "normalization", "text-normalization")


def parse_unicode_repair_request(payload: bytes) -> UnicodeRepairRequest:
    return _parse_batch(
        payload,
        UnicodeRepairRequest,
        "unicode repair",
        "unicode-repair",
        max_bytes=UNICODE_REPAIR_MAX_BYTES,
    )


class _TextBatchProvider(ABC, Generic[RequestT, ResultT]):
    """One bounded text-batch capability, executed in process."""

    capability: ClassVar[str]
    version: ClassVar[str]
    #: The one descriptor version this adapter accepts (#190).
    implemented_version: ClassVar[str]
    label: ClassVar[str]
    slug: ClassVar[str]

    def __init__(self, descriptor: ProviderDescriptor) -> None:
        require_implemented_version(descriptor, self.implemented_version)
        self.descriptor = descriptor

    @abstractmethod
    def _parse(self, payload: bytes) -> RequestT:
        """Parse the JSON payload into the capability's request DTO."""

    @abstractmethod
    def _run(self, request: RequestT) -> ResultT:
        """Run the in-process algorithm over the parsed request."""

    @abstractmethod
    def _algorithms(self) -> dict[str, str]:
        """Algorithm versions that should enter the cache key and provenance."""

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
        if capability_id != self.capability or capability_version != 1:
            raise ProviderExecutionError(f"unsupported {self.slug} capability/version")
        if media_type != "application/json":
            raise UnsupportedMediaTypeError(f"{self.label} requires application/json")
        if parameters:
            raise InvalidInputError(f"{self.label} accepts no execution parameters")
        started_at, started = datetime.now(UTC), perf_counter()
        request = self._parse(payload)
        try:
            result = self._run(request)
        except Exception as exc:
            raise ProviderExecutionError(
                f"{self.label} failed", provider=self.descriptor.id
            ) from exc
        duration = perf_counter() - started
        if duration > min(MAX_EXECUTION_SECONDS, self.descriptor.timeout_seconds):
            raise ProviderTimeoutError(f"{self.label} exceeded its execution budget")
        return ExtractionResult(
            document=result.model_dump(mode="json"),
            backend=self.descriptor.id,
            started_at=started_at,
            completed_at=datetime.now(UTC),
            duration_ms=round(duration * 1000),
            version=self.version,
            configuration={"capability": self.capability},
        )

    def versions(self) -> dict[str, str]:
        return {
            "provider": self.version,
            "runtime": toolbox_version,
            "docstruct": DOCSTRUCT_VERSION,
            **self._algorithms(),
        }

    def health(self) -> ProviderHealth:
        return ProviderHealth(
            provider=self.descriptor.id,
            healthy=True,
            version=self.version,
            checked_at=datetime.now(UTC),
        )


class DocstructTextProvider:
    """``docstruct-text``: ``document.text.normalize`` and, since 1.1.0,
    ``document.text.repair_unicode``, under one provider id.

    Unlike :class:`_TextBatchProvider`'s single-capability adapters, this
    provider dispatches on ``capability_id`` itself: the two capabilities
    have different request/result DTOs, so they cannot share one generic
    ``_parse``/``_run`` pair, but they do share version reporting and the
    timing/timeout wrapper, factored into ``_run_capability``.
    """

    version = VERSION
    implemented_version = VERSION

    def __init__(self, descriptor: ProviderDescriptor) -> None:
        require_implemented_version(descriptor, self.implemented_version)
        self.descriptor = descriptor

    def _run_capability(
        self,
        capability_id: str,
        payload: bytes,
        *,
        media_type: str,
        parameters: Mapping[str, Any] | None,
        capability_version: int,
        label: str,
        parse: Callable[[bytes], BaseModel],
        run: Callable[[Any], BaseModel],
    ) -> ExtractionResult:
        if capability_version != 1:
            raise ProviderExecutionError(f"unsupported {label} capability/version")
        if media_type != "application/json":
            raise UnsupportedMediaTypeError(f"{label} requires application/json")
        if parameters:
            raise InvalidInputError(f"{label} accepts no execution parameters")
        started_at, started = datetime.now(UTC), perf_counter()
        request = parse(payload)
        try:
            result = run(request)
        except Exception as exc:
            raise ProviderExecutionError(f"{label} failed", provider=self.descriptor.id) from exc
        duration = perf_counter() - started
        if duration > min(MAX_EXECUTION_SECONDS, self.descriptor.timeout_seconds):
            raise ProviderTimeoutError(f"{label} exceeded its execution budget")
        return ExtractionResult(
            document=result.model_dump(mode="json"),
            backend=self.descriptor.id,
            started_at=started_at,
            completed_at=datetime.now(UTC),
            duration_ms=round(duration * 1000),
            version=self.version,
            configuration={"capability": capability_id},
        )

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
            return self._run_capability(
                capability_id,
                payload,
                media_type=media_type,
                parameters=parameters,
                capability_version=capability_version,
                label="text normalization",
                parse=parse_request,
                run=normalize_text,
            )
        if capability_id == UNICODE_REPAIR_CAPABILITY:
            return self._run_capability(
                capability_id,
                payload,
                media_type=media_type,
                parameters=parameters,
                capability_version=capability_version,
                label="unicode repair",
                parse=parse_unicode_repair_request,
                run=repair_unicode,
            )
        raise ProviderExecutionError(f"unsupported docstruct-text capability: {capability_id!r}")

    def versions(self) -> dict[str, str]:
        return {
            "provider": self.version,
            "runtime": toolbox_version,
            "docstruct": DOCSTRUCT_VERSION,
            "norm_fix": DOCSTRUCT_VERSION,
            "unicode_repair": DOCSTRUCT_VERSION,
            "negation_overlay": DOCSTRUCT_VERSION,
        }

    def health(self) -> ProviderHealth:
        return ProviderHealth(
            provider=self.descriptor.id,
            healthy=True,
            version=self.version,
            checked_at=datetime.now(UTC),
        )


class DocstructRepetitionProvider(
    _TextBatchProvider[RepetitionGuardRequest, RepetitionGuardResult]
):
    capability = REPETITION_CAPABILITY
    version = REPETITION_VERSION
    implemented_version = REPETITION_VERSION
    label = "repetition guard"
    slug = "repetition-guard"

    def _parse(self, payload: bytes) -> RepetitionGuardRequest:
        return _parse_batch(payload, RepetitionGuardRequest, self.label, self.slug)

    def _run(self, request: RepetitionGuardRequest) -> RepetitionGuardResult:
        return guard_repetition(request)

    def _algorithms(self) -> dict[str, str]:
        return {"guard_page": DOCSTRUCT_VERSION}
