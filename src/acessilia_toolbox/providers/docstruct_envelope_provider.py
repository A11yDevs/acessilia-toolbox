"""In-process adapter shared by the C-10 docstruct providers.

It binds one composition to the catalogue and enforces the execution boundary:
media type, parameters, the pinned docstruct release, the typed errors and the
time budget. Cancellation is observed by the executor around this call
(``OperationCancelledError``, HTTP 409); no partial result is ever published.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from time import perf_counter
from typing import Any, ClassVar

from pydantic import BaseModel, TypeAdapter, ValidationError

from acessilia_toolbox import __version__ as toolbox_version
from acessilia_toolbox.core.errors import (
    InvalidInputError,
    ProviderExecutionError,
    ProviderOutputInvalidError,
    ProviderTimeoutError,
    ProviderUnavailableError,
    ToolboxError,
    UnsupportedMediaTypeError,
)
from acessilia_toolbox.core.normalization.extraction import ExtractionResult
from acessilia_toolbox.core.provider import (
    ProviderDescriptor,
    ProviderHealth,
    require_implemented_version,
)
from acessilia_toolbox.operations import docstruct_envelope
from acessilia_toolbox.operations.docstruct_envelope import (
    MAX_EXECUTION_SECONDS,
    PINNED_DOCSTRUCT_VERSION,
    PROVIDER_VERSION,
    parse_envelope,
)


class DocstructEnvelopeProvider:
    """Base of the providers serving one strict-envelope docstruct capability."""

    implemented_version = PROVIDER_VERSION
    version_policy = "fixed"

    capability: ClassVar[str]
    label: ClassVar[str]
    composition: ClassVar[str]
    request_adapter: ClassVar[TypeAdapter[Any]]

    def __init__(self, descriptor: ProviderDescriptor) -> None:
        require_implemented_version(descriptor, self.implemented_version)
        self.descriptor = descriptor

    def run(
        self, request: Any, raw: Mapping[str, Any], check_deadline: Callable[[], None]
    ) -> BaseModel:
        raise NotImplementedError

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
            raise ProviderExecutionError(
                f"unsupported {self.label} capability/version: "
                f"{capability_id}@{capability_version}"
            )
        if media_type != "application/json":
            raise UnsupportedMediaTypeError(f"{self.label} requires application/json")
        if parameters:
            raise InvalidInputError(f"{self.label} accepts no execution parameters")
        if not self._pinned():
            raise ProviderUnavailableError(
                f"{self.label} requires docstruct {PINNED_DOCSTRUCT_VERSION}",
                provider=self.descriptor.id,
            )

        started_at = datetime.now(UTC)
        started = perf_counter()
        budget = min(MAX_EXECUTION_SECONDS, self.descriptor.timeout_seconds)

        def check_deadline() -> None:
            if perf_counter() - started > budget:
                raise ProviderTimeoutError(f"{self.label} exceeded its execution budget")

        raw, request = parse_envelope(payload, self.request_adapter, self.label)
        try:
            result = self.run(request, raw, check_deadline)
            document = result.model_dump(mode="json")
        except ToolboxError:
            raise
        except ValidationError as exc:
            raise ProviderOutputInvalidError(
                f"{self.label} result violates its contract", provider=self.descriptor.id
            ) from exc
        except Exception as exc:
            raise ProviderExecutionError(
                f"{self.label} failed", provider=self.descriptor.id
            ) from exc
        check_deadline()

        reported = self.reported_versions()
        return ExtractionResult(
            document=document,
            backend=self.descriptor.id,
            started_at=started_at,
            completed_at=datetime.now(UTC),
            duration_ms=round((perf_counter() - started) * 1000),
            version=reported["provider"],
            version_verified=True,
            reported_components={k: v for k, v in reported.items() if k != "provider"},
            configuration={"capability": capability_id, "operation": request.operation},
        )

    def reported_versions(self) -> dict[str, str]:
        return {
            "provider": PROVIDER_VERSION,
            "runtime": toolbox_version,
            "docstruct": docstruct_envelope.DOCSTRUCT_VERSION,
            "composition": self.composition,
        }

    def versions(self) -> dict[str, str]:
        return self.reported_versions()

    def health(self) -> ProviderHealth:
        return ProviderHealth(
            provider=self.descriptor.id,
            healthy=self._pinned(),
            version=PROVIDER_VERSION,
            checked_at=datetime.now(UTC),
        )

    def _pinned(self) -> bool:
        return docstruct_envelope.DOCSTRUCT_VERSION == PINNED_DOCSTRUCT_VERSION


__all__ = ["DocstructEnvelopeProvider"]
