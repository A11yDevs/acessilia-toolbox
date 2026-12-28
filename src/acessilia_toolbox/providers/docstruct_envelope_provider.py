"""In-process adapter shared by the C-10 docstruct providers.

It binds one composition to the catalogue and enforces the execution boundary:
media type, parameters, the pinned docstruct release, the typed errors and the
time budget. Cancellation is observed by the executor around this call
(``OperationCancelledError``, HTTP 409); no partial result is ever published.

The envelope is parsed once, in ``validate_request``, and handed to
``execute_validated``: both capabilities are cacheable and take a strict request
contract, so the request is validated before the execution cache is read and the
execution never decodes it again (#302).
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from time import perf_counter
from typing import Any, ClassVar, NamedTuple, cast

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
    ValidatedRequest,
    require_implemented_version,
)
from acessilia_toolbox.operations import docstruct_envelope
from acessilia_toolbox.operations.docstruct_envelope import (
    MAX_EXECUTION_SECONDS,
    PINNED_DOCSTRUCT_VERSION,
    PROVIDER_VERSION,
    parse_envelope,
)


class ParsedEnvelope(NamedTuple):
    """One request as ``validate_request`` hands it to ``execute_validated``."""

    #: The request JSON as received, which the composition's binding covers.
    raw: dict[str, Any]
    #: The validated DTO the composition runs on.
    request: Any


class DocstructEnvelopeProvider:
    """Base of the providers serving one strict-envelope docstruct capability."""

    #: A provider whose results change alone names its own version here.
    implemented_version = PROVIDER_VERSION
    version_policy = "fixed"

    capability: ClassVar[str]
    label: ClassVar[str]
    composition: ClassVar[str]
    #: The request adapter of each capability version this adapter serves.
    request_adapters: ClassVar[Mapping[int, TypeAdapter[Any]]]
    #: The capability versions whose request this adapter validates before the cache.
    pre_cache_validated: ClassVar[frozenset[tuple[str, int]]]
    #: Whether a refused request's error lists the invalid fields.
    names_invalid_fields: ClassVar[bool] = False

    def max_request_bytes(self) -> int | None:
        """The capability's own byte limit, or ``None`` for the shared one."""
        return None

    def check_request(self, request: Any) -> None:
        """Refuse a valid request over a limit its schema cannot state.

        Runs before the cache is read. None by default.
        """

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
        # PR 304 ruling (#308): a client error ``validate_request`` can reach
        # from the request and the Toolbox contract alone wins over the
        # unsupported-Docstruct runtime fault below, so the pin is not checked
        # here. ``execute_validated`` checks it right after, for this direct
        # call on a valid body and for the executor path that calls it
        # without passing through here.
        return self.execute_validated(
            self.validate_request(
                capability_id,
                capability_version,
                payload,
                media_type=media_type,
                parameters=parameters,
            )
        )

    def request_adapter_for(self, capability_version: int) -> TypeAdapter[Any]:
        """The adapter of one served version; an unserved version is a provider error."""
        try:
            return self.request_adapters[capability_version]
        except KeyError:
            raise ProviderExecutionError(
                f"unsupported {self.label} capability/version: "
                f"{self.capability}@{capability_version}"
            ) from None

    def validate_request(
        self,
        capability_id: str,
        capability_version: int,
        payload: bytes,
        *,
        media_type: str,
        parameters: Mapping[str, Any] | None = None,
    ) -> ValidatedRequest:
        """Decode and strictly validate one request, once, before the cache is read."""
        started = perf_counter()
        if capability_id != self.capability:
            raise ProviderExecutionError(
                f"unsupported {self.label} capability/version: {capability_id}@{capability_version}"
            )
        adapter = self.request_adapter_for(capability_version)
        if media_type != "application/json":
            raise UnsupportedMediaTypeError(f"{self.label} requires application/json")
        if parameters:
            raise InvalidInputError(f"{self.label} accepts no execution parameters")

        raw, request = parse_envelope(
            payload,
            adapter,
            self.label,
            max_bytes=self.max_request_bytes(),
            name_fields=self.names_invalid_fields,
        )
        self.check_request(request)
        return ValidatedRequest(
            capability_id,
            capability_version,
            ParsedEnvelope(raw, request),
            perf_counter() - started,
        )

    def execute_validated(self, request: ValidatedRequest) -> ExtractionResult:
        """Run a request ``validate_request`` already parsed and accepted."""
        self._require_pinned()
        envelope = cast("ParsedEnvelope", request.value)
        started_at = datetime.now(UTC)
        started = perf_counter() - request.validation_seconds
        budget = min(MAX_EXECUTION_SECONDS, self.descriptor.timeout_seconds)

        def check_deadline() -> None:
            if perf_counter() - started > budget:
                raise ProviderTimeoutError(f"{self.label} exceeded its execution budget")

        try:
            result = self.run(envelope.request, envelope.raw, check_deadline)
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
            configuration=self.configuration(request.capability_id, envelope.request),
        )

    def configuration(self, capability_id: str, request: Any) -> dict[str, Any]:
        return {"capability": capability_id, "operation": request.operation}

    def reported_versions(self) -> dict[str, str]:
        return {
            "provider": self.implemented_version,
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
            version=self.implemented_version,
            checked_at=datetime.now(UTC),
        )

    def _pinned(self) -> bool:
        return docstruct_envelope.DOCSTRUCT_VERSION == PINNED_DOCSTRUCT_VERSION

    def _require_pinned(self) -> None:
        """Refuse to run on a docstruct release these compositions are not defined over."""
        if not self._pinned():
            raise ProviderUnavailableError(
                f"{self.label} requires docstruct {PINNED_DOCSTRUCT_VERSION}",
                provider=self.descriptor.id,
            )


__all__ = ["DocstructEnvelopeProvider", "ParsedEnvelope"]
