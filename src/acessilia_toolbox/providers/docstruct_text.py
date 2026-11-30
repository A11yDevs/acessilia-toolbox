"""Thin adapters for the bounded Docstruct text-batch contracts.

``docstruct-text`` serves ``document.text.normalize@1`` (``norm_fix``) and
``docstruct-repetition`` serves ``document.text.guard_repetition@1``
(``guard_page``). They are separate providers so that each keeps its own
version: a consumer pins a provider version exactly.
"""

from __future__ import annotations

import json
from abc import ABC, abstractmethod
from collections.abc import Mapping
from datetime import UTC, datetime
from importlib.metadata import version
from time import perf_counter
from typing import Any, ClassVar, Generic, TypeVar

from pydantic import BaseModel

from acessilia_toolbox import __version__ as toolbox_version
from acessilia_toolbox.core.errors import (
    ConfigurationError,
    InvalidInputError,
    ProviderExecutionError,
    ProviderTimeoutError,
    UnsupportedMediaTypeError,
    UploadTooLargeError,
)
from acessilia_toolbox.core.normalization.extraction import ExtractionResult
from acessilia_toolbox.core.provider import ProviderDescriptor, ProviderHealth
from acessilia_toolbox.operations.text_batch import MAX_EXECUTION_SECONDS, MAX_PAYLOAD_BYTES
from acessilia_toolbox.operations.text_normalization import (
    NormalizationRequest,
    NormalizationResult,
    normalize_text,
)
from acessilia_toolbox.operations.text_repetition import (
    RepetitionGuardRequest,
    RepetitionGuardResult,
    guard_repetition,
)

CAPABILITY = "document.text.normalize"
VERSION = "1.0.0"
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


def _parse_batch(payload: bytes, model: type[Batch], noun: str, slug: str) -> Batch:
    if len(payload) > MAX_PAYLOAD_BYTES:
        raise UploadTooLargeError(
            f"{noun} input exceeds {MAX_PAYLOAD_BYTES} bytes",
            max_bytes=MAX_PAYLOAD_BYTES,
        )
    try:
        raw = json.loads(
            payload.decode("utf-8"),
            object_pairs_hook=_unique_object,
            parse_constant=_reject_constant,
        )
        return model.model_validate(raw)
    except (ValueError, RecursionError) as exc:
        raise InvalidInputError(f"invalid {slug} request") from exc


def parse_request(payload: bytes) -> NormalizationRequest:
    return _parse_batch(payload, NormalizationRequest, "normalization", "text-normalization")


class _TextBatchProvider(ABC, Generic[RequestT, ResultT]):
    """One bounded text-batch capability, executed in process."""

    capability: ClassVar[str]
    version: ClassVar[str]
    #: The one descriptor version this adapter accepts (#190).
    implemented_version: ClassVar[str]
    label: ClassVar[str]
    slug: ClassVar[str]

    def __init__(self, descriptor: ProviderDescriptor) -> None:
        if descriptor.version != self.implemented_version:
            raise ConfigurationError(
                f"{descriptor.id} implements version {self.implemented_version}, "
                f"configured {descriptor.version} (the published identity must be "
                f"exactly {self.implemented_version})"
            )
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


class DocstructTextProvider(_TextBatchProvider[NormalizationRequest, NormalizationResult]):
    capability = CAPABILITY
    version = VERSION
    implemented_version = VERSION
    label = "text normalization"
    slug = "text-normalization"

    def _parse(self, payload: bytes) -> NormalizationRequest:
        return parse_request(payload)

    def _run(self, request: NormalizationRequest) -> NormalizationResult:
        return normalize_text(request)

    def _algorithms(self) -> dict[str, str]:
        return {"norm_fix": DOCSTRUCT_VERSION}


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
