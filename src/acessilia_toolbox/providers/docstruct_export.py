"""``docstruct-export``: serves ``document.export.canonical@1`` for TXT and HTML.

A thin adapter over ``acessilia_toolbox.operations.canonical_export``. The envelope
and the input digest are validated once, before the execution cache is read; the
canonical gate and the rendering run in ``execute_validated``. Large requests take
turns, since rendering one needs several times its size in memory. The composition is
verified before anything is handed to the executor, which stores the rendered file
and the receipt as artifacts and returns only their references.

``CanonicalExportError`` and its subclasses are typed errors already, so they
propagate unwrapped. There is no retry, fallback or automatic repair.
"""

from __future__ import annotations

import threading
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from datetime import UTC, datetime
from importlib.metadata import version
from pathlib import PurePath
from time import perf_counter
from typing import Any, ClassVar, cast

from acessilia_toolbox import __version__ as toolbox_version
from acessilia_toolbox.core.errors import (
    InvalidInputError,
    ProviderExecutionError,
    ProviderTimeoutError,
    ProviderUnavailableError,
    ToolboxError,
    UnsupportedMediaTypeError,
)
from acessilia_toolbox.core.fingerprint import fingerprint_bytes
from acessilia_toolbox.core.normalization.extraction import BinaryOutput, ExtractionResult
from acessilia_toolbox.core.provider import (
    ProviderDescriptor,
    ProviderHealth,
    ValidatedRequest,
    require_implemented_version,
)
from acessilia_toolbox.operations.canonical_export import (
    CONTRACT,
    DOCSTRUCT_VERSION,
    MAX_BYTES,
    MEDIA_TYPES,
    REVISION,
    ExportRequest,
    compose_request,
    parse_request,
    verify_request_composition,
)

CAPABILITY = "document.export.canonical"
VERSION = "1.0.0"
SERVED_FORMATS = frozenset({"txt", "html"})
#: A request above this size is parsed and rendered one at a time in the process.
#: An HTML export peaks at about six times its request, so four simultaneous
#: exports at the limit would otherwise need more than 2 GiB.
LARGE_REQUEST_BYTES = 16 * 1024 * 1024
_LARGE_TURN = threading.Lock()


class DocstructExportProvider:
    """In-process adapter publishing the TXT and HTML canonical exports."""

    implemented_version = VERSION
    version_policy = "fixed"
    pre_cache_validated: ClassVar[frozenset[tuple[str, int]]] = frozenset({(CAPABILITY, 1)})
    pre_cache_input_ceiling: ClassVar[Mapping[tuple[str, int], int]] = {(CAPABILITY, 1): MAX_BYTES}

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
                filename=filename,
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
        filename: str | None = None,
    ) -> ValidatedRequest:
        if (capability_id, capability_version) not in self.pre_cache_validated:
            raise ProviderExecutionError(
                f"unsupported canonical export capability/version: "
                f"{capability_id}@{capability_version}"
            )
        if media_type != "application/json":
            raise UnsupportedMediaTypeError("canonical export requires application/json")
        if parameters:
            raise InvalidInputError(
                "canonical export accepts no execution parameters",
                reason="parameters_not_accepted",
            )
        with self._turn(len(payload), self.descriptor.timeout_seconds) as remaining_wait:
            # The wait for a turn is not execution time.
            started = perf_counter()
            request = parse_request(payload)
            validation_seconds = perf_counter() - started
        if request.format not in SERVED_FORMATS:
            raise InvalidInputError(
                f"{CAPABILITY}@1 serves txt and html only", reason="format_not_served"
            )
        stem = PurePath(filename or "").stem or "document"
        return ValidatedRequest(
            capability_id,
            capability_version,
            (request, stem, len(payload), remaining_wait),
            validation_seconds,
        )

    def execute_validated(self, request: ValidatedRequest) -> ExtractionResult:
        export, stem, size, wait = cast(
            "tuple[ExportRequest, str, int, float]", request.value
        )
        with self._turn(size, wait):
            return self._compose(export, stem, request.validation_seconds)

    @contextmanager
    def _turn(self, size: int, wait: float) -> Iterator[float]:
        """Hold the process's single turn while a large request is worked on.

        Yields what is left of ``wait``. Validating and composing a request share
        one allowance, so it never waits longer than the provider's timeout.
        """
        if size <= LARGE_REQUEST_BYTES:
            yield wait
            return
        asked = perf_counter()
        if not _LARGE_TURN.acquire(timeout=wait):
            raise ProviderUnavailableError(
                "another large canonical export is still running; retry later",
                provider=self.descriptor.id,
            )
        try:
            yield max(0.0, wait - (perf_counter() - asked))
        finally:
            _LARGE_TURN.release()

    def _compose(
        self, export: ExportRequest, stem: str, validation_seconds: float
    ) -> ExtractionResult:
        started_at = datetime.now(UTC)
        started = perf_counter() - validation_seconds
        try:
            composed = compose_request(export)
            verify_request_composition(
                export,
                composed.receipt,
                composed.artifact,
                expected_evidence_digest=composed.evidence_digest,
            )
        except ToolboxError:
            raise
        except Exception as exc:
            raise ProviderExecutionError(
                "canonical export failed", provider=self.descriptor.id
            ) from exc
        duration = perf_counter() - started
        if duration > self.descriptor.timeout_seconds:
            raise ProviderTimeoutError(
                "canonical export exceeded its execution budget", provider=self.descriptor.id
            )

        media_type = MEDIA_TYPES[export.format]
        reported = self.reported_versions()
        return ExtractionResult(
            document={
                "contract": CONTRACT,
                "source": export.source.model_dump(),
                "format": export.format,
                "profile": export.authorization.profile,
                "artifact": _reference(composed.artifact, media_type),
                "receipt": _reference(composed.receipt, "application/json"),
            },
            backend=self.descriptor.id,
            started_at=started_at,
            completed_at=datetime.now(UTC),
            duration_ms=round(duration * 1000),
            version=reported["provider"],
            version_verified=True,
            reported_components={k: v for k, v in reported.items() if k != "provider"},
            configuration={"capability": CAPABILITY, "composition": REVISION},
            outputs=(
                BinaryOutput(composed.artifact, media_type, f"{stem}.{export.format}"),
                BinaryOutput(composed.receipt, "application/json", f"{stem}.receipt.json"),
            ),
        )

    def reported_versions(self) -> dict[str, str]:
        """Every version the receipt records, so a cached receipt never outlives one."""
        return {
            "provider": VERSION,
            "runtime": toolbox_version,
            "docstruct": version("acessilia-docstruct"),
            "jsonschema": version("jsonschema"),
            "composition": REVISION,
        }

    def versions(self) -> dict[str, str]:
        return self.reported_versions()

    def health(self) -> ProviderHealth:
        return ProviderHealth(
            provider=self.descriptor.id,
            healthy=version("acessilia-docstruct") == DOCSTRUCT_VERSION,
            version=VERSION,
            checked_at=datetime.now(UTC),
        )


def _reference(content: bytes, media_type: str) -> dict[str, Any]:
    return {
        "artifact_id": fingerprint_bytes(content),
        "media_type": media_type,
        "size_bytes": len(content),
    }


__all__ = ["CAPABILITY", "DocstructExportProvider"]
