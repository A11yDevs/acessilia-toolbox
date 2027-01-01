"""Version 2 of the Pandoc exports: a canonical document instead of an AST.

``CanonicalPandocProvider`` adds ``document.export.<format>@2`` to a sidecar adapter whose
version 1 renders an AST the caller built. The gate, the AST and the recovery of refused
formulas are in ``operations.canonical_render``; this module owns the calls to the sidecar,
their time budget and the stored files.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from importlib.metadata import version
from pathlib import PurePath
from time import perf_counter
from typing import Any, BinaryIO, ClassVar, cast

import httpx

from acessilia_toolbox import __version__ as toolbox_version
from acessilia_toolbox.core.errors import (
    InvalidInputError,
    ProviderExecutionError,
    ProviderTimeoutError,
    RenderRejectedError,
    ToolboxError,
    UnsupportedMediaTypeError,
)
from acessilia_toolbox.core.fingerprint import fingerprint_bytes
from acessilia_toolbox.core.input_memory import read_within
from acessilia_toolbox.core.normalization.extraction import BinaryOutput, ExtractionResult
from acessilia_toolbox.core.provider import ValidatedRequest
from acessilia_toolbox.operations.canonical_render import (
    CONTRACT,
    MAX_BYTES,
    REVISION,
    DegradeMath,
    Rejection,
    RenderBackend,
    RenderedFormat,
    RenderRequest,
    compose_render,
    parse_render_request,
    verify_render,
)
from acessilia_toolbox.providers.pandoc_sidecar import PandocSidecarProvider

#: The renderer's refusal of raw TeX or OpenXML, which no formula explains.
_RAW_CONTENT = "blocks are not accepted"


class CanonicalPandocProvider(PandocSidecarProvider):
    """Serves an AST in version 1 and a canonical document in version 2."""

    FORMAT: ClassVar[RenderedFormat]
    #: Time for every render of one version 2 request. No render starts unless its own
    #: limit (the provider's timeout) still fits.
    TOTAL_SECONDS: ClassVar[float]

    pre_cache_validated: ClassVar[frozenset[tuple[str, int]]]
    pre_cache_input_ceiling: ClassVar[Mapping[tuple[str, int], int]]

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
        if capability_version == 1:
            return super().execute(
                capability_id,
                payload,
                filename=filename,
                media_type=media_type,
                parameters=parameters,
            )
        return self.execute_validated(
            self.validate_request(
                capability_id,
                capability_version,
                read_within(payload, MAX_BYTES),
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
                f"unsupported canonical render capability/version: "
                f"{capability_id}@{capability_version}"
            )
        if media_type != "application/json":
            raise UnsupportedMediaTypeError("canonical render requires application/json")
        started = perf_counter()
        # Before the parameters: a caller of version 1 sends both, and has to learn
        # that the body is what changed.
        request = parse_render_request(payload, served=self.FORMAT)
        if parameters:
            raise InvalidInputError(
                "canonical render accepts no execution parameters",
                reason="parameters_not_accepted",
            )
        stem = PurePath(filename or "").stem or "document"
        return ValidatedRequest(
            capability_id, capability_version, (request, stem), perf_counter() - started
        )

    def execute_validated(
        self,
        request: ValidatedRequest,
        *,
        check_cancelled: Callable[[], None] = lambda: None,
    ) -> ExtractionResult:
        export, stem = cast("tuple[RenderRequest, str]", request.value)
        started_at = datetime.now(UTC)
        started = perf_counter() - request.validation_seconds
        deadline = started + self.TOTAL_SECONDS
        toolchain: dict[str, str] = {}
        first_render = True
        recovery_policy = export.authorization.recovery
        recovery_attempts = (
            recovery_policy.max_attempts if isinstance(recovery_policy, DegradeMath) else None
        )
        request_diagnostics = (
            export.format == "pdf_ua"
            and recovery_attempts is not None
            and recovery_attempts >= 2
        )

        def render_document(ast: bytes) -> bytes:
            nonlocal first_render
            diagnose = first_render and request_diagnostics
            first_render = False
            return self._render_canonical(
                client, ast, export,
                math_diagnostics=diagnose,
                recovery_seconds_left=max(0.0, deadline - perf_counter()) if diagnose else None,
                recovery_attempts=recovery_attempts if diagnose else None,
            )

        def read_toolchain() -> dict[str, str]:
            toolchain.update(self._server_versions(client))
            return dict(toolchain)

        try:
            with self._client() as client:
                backend = RenderBackend(
                    provider=self.descriptor.id,
                    render=render_document,
                    toolchain=read_toolchain,
                    renders_left_in_time=lambda: max(
                        0, int((deadline - perf_counter()) // self.descriptor.timeout_seconds)
                    ),
                    check_cancelled=check_cancelled,
                )
                composed, recovery = compose_render(export, backend)
            verify_render(
                export,
                composed.receipt,
                composed.artifact,
                expected_evidence_digest=composed.evidence_digest,
            )
        except ToolboxError:
            raise
        except httpx.HTTPError as exc:
            raise ProviderExecutionError(
                "the renderer did not report its versions", provider=self.descriptor.id
            ) from exc
        except Exception as exc:
            raise ProviderExecutionError(
                "canonical render failed", provider=self.descriptor.id
            ) from exc

        report = recovery.model_dump(mode="json")
        return ExtractionResult(
            document={
                "contract": CONTRACT,
                "source": export.source.model_dump(),
                "format": export.format,
                "profile": export.authorization.profile,
                "recovery": report,
                "artifact": _reference(composed.artifact, self.MEDIA_TYPE),
                "receipt": _reference(composed.receipt, "application/json"),
            },
            backend=self.descriptor.id,
            started_at=started_at,
            completed_at=datetime.now(UTC),
            duration_ms=round((perf_counter() - started) * 1000),
            version=toolchain.get("version") or self.descriptor.version,
            version_verified=bool(toolchain.get("version")),
            reported_components={**toolchain, **_composition_versions()},
            configuration={"provider": self.descriptor.id, "composition": REVISION},
            outputs=(
                BinaryOutput(composed.artifact, self.MEDIA_TYPE, f"{stem}.{self.SUFFIX}"),
                BinaryOutput(composed.receipt, "application/json", f"{stem}.receipt.json"),
            ),
            # A later request can obtain diagnostics that timed out or were unavailable.
            cache_write_allowed=(
                not recovery.inconclusive
                and recovery.stopped_by != "time"
                and (
                    recovery.stopped_by == "complete"
                    or not request_diagnostics
                    or recovery.rejection != "undefined_command"
                )
            ),
        )

    def _render_canonical(
        self,
        client: httpx.Client,
        ast: bytes,
        request: RenderRequest,
        *,
        math_diagnostics: bool = False,
        recovery_seconds_left: float | None = None,
        recovery_attempts: int | None = None,
    ) -> bytes:
        """Render, without repeating the renderer's message, which quotes the document."""
        try:
            return self._render(
                client, ast, "document.ast.json", request.authorization.lang,
                math_diagnostics=math_diagnostics,
                recovery_seconds_left=recovery_seconds_left,
                render_timeout_seconds=self.descriptor.timeout_seconds,
                recovery_attempts=recovery_attempts,
            )
        except RenderRejectedError as exc:
            if _RAW_CONTENT not in exc.message:
                rejection = (
                    "undefined_command"
                    if exc.details.get("rejection") == "undefined_command"
                    else _rejection(exc.message)
                )
                diagnostics = {}
                if (
                    math_diagnostics
                    and rejection == "undefined_command"
                    and (indices := exc.details.get("refused_math_indices"))
                ):
                    diagnostics["refused_math_indices"] = indices
                    diagnostics["refused_math_indices_complete"] = exc.details.get(
                        "refused_math_indices_complete"
                    )
                raise RenderRejectedError(
                    f"{self.LABEL} renderer refused the document's content",
                    reason="renderer_refused_content",
                    rejection=rejection,
                    provider=self.descriptor.id,
                    **diagnostics,
                ) from None
        except ProviderTimeoutError:
            raise ProviderTimeoutError(
                f"{self.LABEL} rendering timed out", provider=self.descriptor.id
            ) from None
        except InvalidInputError:
            pass
        except ProviderExecutionError:
            raise ProviderExecutionError(
                f"{self.LABEL} rendering failed", provider=self.descriptor.id
            ) from None
        raise InvalidInputError(
            f"{self.LABEL} renderer refused the document",
            reason="renderer_refused_document",
            provider=self.descriptor.id,
        )

    def reported_versions(
        self,
        capability_id: str | None = None,
        parameters: Mapping[str, Any] | None = None,
        capability_version: int = 1,
    ) -> dict[str, str] | None:
        reported = super().reported_versions()
        if reported is None or capability_version == 1:
            return reported
        return {**reported, **_composition_versions()}


def _rejection(message: str) -> Rejection:
    if "undefined control sequence" in message.lower():
        return "undefined_command"
    return "render_failed"


def _composition_versions() -> dict[str, str]:
    """What shapes the file and the receipt besides the sidecar's toolchain."""
    return {
        "runtime": toolbox_version,
        "docstruct": version("acessilia-docstruct"),
        "jsonschema": version("jsonschema"),
        "composition": REVISION,
    }


def _reference(content: bytes, media_type: str) -> dict[str, Any]:
    return {
        "artifact_id": fingerprint_bytes(content),
        "media_type": media_type,
        "size_bytes": len(content),
    }


__all__ = ["CanonicalPandocProvider"]
