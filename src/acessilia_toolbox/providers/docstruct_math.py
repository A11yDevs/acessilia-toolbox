"""``docstruct-math``: inline math marking over a PDF text layer (C-09, #1132).

``document.math.mark_inline@1`` is served in process by Docstruct's own
inline-math algorithms (``docstruct.text.inline_math``) over the text layer
``document.text.spans`` extracts with PyMuPDF. Both halves of the contract are
decided here, and nowhere else:

- **The request.** The production PDF is the generic execute envelope's
  primary ``artifact_id``, already resolved to bytes, filename and media type
  by the executor; ``pages``, ``policy``, ``elements`` and
  ``overlay_candidates`` are the closed operation parameter object
  (``artifact/inline-math-request@1``). The adapter never reads
  ``ArtifactStore``: it receives bytes and parameters and nothing else (R6
  section 5.2). The page-map fixture (``spans_by_page`` with
  ``coord_origin="TOPLEFT"``) is a test-only route and is refused on the
  execute path, where the production combination is required.
- **The effective input.** 12 MiB, published as
  ``pre_cache_input_ceiling`` so an oversized PDF is refused with
  ``payload_too_large`` (413) before the execution cache, and the parameter
  contract holds on a cache hit too (``pre_cache_validated``).

Errors reuse the published taxonomy: invalid input 400, unsupported media type
415, an unresolved artifact reference 404 ``artifact_not_found`` (raised by the
execute envelope before this adapter is reached), invalid provider output 502,
provider unavailable 503, timeout 504, and cancellation 409
``operation_cancelled``, which stays terminal.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from importlib.metadata import version
from time import perf_counter
from typing import Any, BinaryIO, ClassVar, cast

from acessilia_toolbox import __version__ as toolbox_version
from acessilia_toolbox.core.errors import (
    InvalidInputError,
    ProviderExecutionError,
    ProviderOutputInvalidError,
    ProviderTimeoutError,
    ProviderUnavailableError,
    UnsupportedMediaTypeError,
)
from acessilia_toolbox.core.input_memory import read_within
from acessilia_toolbox.core.normalization.extraction import ExtractionResult
from acessilia_toolbox.core.provider import (
    ProviderDescriptor,
    ProviderHealth,
    ValidatedRequest,
    require_implemented_version,
)
from acessilia_toolbox.operations.inline_math import (
    CONTRACT,
    MAX_INPUT_BYTES,
    InlineMathParameters,
    InlineMathResult,
    mark_inline_math,
    parse_inline_math_parameters,
)
from acessilia_toolbox.providers.pymupdf_pdf import pymupdf_version

CAPABILITY = "document.math.mark_inline"
VERSION = "1.0.0"
#: The one media type the capability opens: a PDF, as ``document.text.spans``.
MEDIA_TYPE = "application/pdf"
#: The parameter keys that only the test-only fixture route accepts.
FIXTURE_KEYS = frozenset({"spans_by_page", "coord_origin"})
#: Wall-clock budget of one call, before the descriptor's own timeout applies.
MAX_EXECUTION_SECONDS = 30.0
DOCSTRUCT_VERSION = version("acessilia-docstruct")


@dataclass(frozen=True)
class InlineMathRequest:
    """One ``document.math.mark_inline@1`` request, complete before the cache.

    ``pdf`` is the effective binary input the execute envelope resolved, so the
    request is decidable without the executor's context: that is what lets the
    validator run before the execution cache is read (#302).
    """

    pdf: bytes
    parameters: InlineMathParameters


def _parse(parameters: object) -> InlineMathParameters:
    """The closed parameter object, refusing the test-only fixture route."""
    if isinstance(parameters, Mapping):
        fixture = sorted(FIXTURE_KEYS & set(parameters))
        if fixture:
            raise InvalidInputError(
                f"the execute route takes the PDF artifact and pages, not {', '.join(fixture)}",
                reason="fixture_fields",
            )
    return parse_inline_math_parameters(parameters)


class DocstructMathProvider:
    """``docstruct-math``: inline math marking over the published text layer."""

    version = VERSION
    implemented_version = VERSION
    #: The parameter contract and the 12 MiB ceiling hold on a cache hit too.
    pre_cache_validated: ClassVar[frozenset[tuple[str, int]]] = frozenset({(CAPABILITY, 1)})
    pre_cache_input_ceiling: ClassVar[Mapping[tuple[str, int], int]] = {
        (CAPABILITY, 1): MAX_INPUT_BYTES
    }

    def __init__(self, descriptor: ProviderDescriptor) -> None:
        require_implemented_version(descriptor, self.implemented_version)
        if pymupdf_version() is None:
            raise ProviderUnavailableError(
                "PyMuPDF (fitz) is not installed. Install it with: pip install pymupdf",
                provider=descriptor.id,
            )
        self.descriptor = descriptor

    def validate_request(
        self,
        capability_id: str,
        capability_version: int,
        payload: bytes,
        *,
        media_type: str,
        parameters: Mapping[str, Any] | None = None,
    ) -> ValidatedRequest:
        """Parse and accept one request before the cache, without opening the PDF."""
        self._require_pair(capability_id, capability_version)
        if media_type != MEDIA_TYPE:
            raise UnsupportedMediaTypeError(
                f"document.math.mark_inline requires {MEDIA_TYPE}",
                provider=self.descriptor.id,
            )
        started = perf_counter()
        data = read_within(payload, MAX_INPUT_BYTES)
        request = InlineMathRequest(pdf=data, parameters=_parse(parameters))
        return ValidatedRequest(
            capability_id, capability_version, request, perf_counter() - started
        )

    def execute_validated(self, request: ValidatedRequest) -> ExtractionResult:
        """Run a request the validator already accepted, without re-parsing it."""
        parsed = cast(InlineMathRequest, request.value)
        started_at = datetime.now(UTC)
        started = perf_counter() - request.validation_seconds
        try:
            result = mark_inline_math(parsed.parameters, pdf=parsed.pdf)
        except (InvalidInputError, ProviderUnavailableError):
            raise
        except Exception as exc:
            # The published taxonomy has one 502 for this capability,
            # ``provider_output_invalid``: an algorithm that cannot produce a
            # result for an accepted request is reported as exactly that, not
            # as an undocumented second code.
            raise ProviderOutputInvalidError(
                "inline math marking produced no valid result",
                provider=self.descriptor.id,
            ) from exc
        return self._extraction(result, started_at=started_at, started=started)

    def execute(
        self,
        capability_id: str,
        payload: bytes | BinaryIO,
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
                read_within(payload, MAX_INPUT_BYTES),
                media_type=media_type,
                parameters=parameters,
            )
        )

    def versions(self) -> dict[str, str]:
        """Component versions, before execution, for the cache identity and provenance."""
        return {
            "provider": self.version,
            "runtime": toolbox_version,
            "docstruct": DOCSTRUCT_VERSION,
            # ``docstruct.text.inline_math`` publishes no version of its own:
            # the distribution that ships it identifies the algorithms (R6 5.4).
            "docstruct_math": DOCSTRUCT_VERSION,
            "pymupdf": pymupdf_version() or "unavailable",
        }

    def health(self) -> ProviderHealth:
        release = pymupdf_version()
        return ProviderHealth(
            provider=self.descriptor.id,
            healthy=release is not None,
            version=release,
            checked_at=datetime.now(UTC),
        )

    def _require_pair(self, capability_id: str, capability_version: int) -> None:
        if capability_id != CAPABILITY or capability_version != 1:
            raise ProviderExecutionError(
                f"unsupported inline math capability/version: {capability_id}@{capability_version}",
                provider=self.descriptor.id,
            )

    def _extraction(
        self, result: InlineMathResult, *, started_at: datetime, started: float
    ) -> ExtractionResult:
        duration = perf_counter() - started
        if duration > min(MAX_EXECUTION_SECONDS, self.descriptor.timeout_seconds):
            raise ProviderTimeoutError(
                "inline math marking exceeded its execution budget",
                provider=self.descriptor.id,
            )
        return ExtractionResult(
            document=result.model_dump(mode="json"),
            backend=self.descriptor.id,
            started_at=started_at,
            completed_at=datetime.now(UTC),
            duration_ms=round(duration * 1000),
            version=self.version,
            configuration={"capability": CAPABILITY, "contract": CONTRACT},
        )


__all__ = [
    "CAPABILITY",
    "DOCSTRUCT_VERSION",
    "MAX_EXECUTION_SECONDS",
    "MEDIA_TYPE",
    "VERSION",
    "DocstructMathProvider",
    "InlineMathRequest",
]
