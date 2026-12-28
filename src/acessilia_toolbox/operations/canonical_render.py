"""DOCX and PDF/UA of a canonical document: contract ``canonical-export@2``.

The document passes the same gate as TXT and HTML (``canonical_export.prepare``). Its
Pandoc AST is built here and rendered by the function the caller supplies. For PDF/UA the
caller can authorize a bounded recovery, which shows as text the formulas the renderer
refuses; the receipt names them.

This composition publishes nothing. The ``pandoc-docx`` and ``pandoc-pdf-ua`` adapters
serve it as ``document.export.docx@2`` and ``document.export.pdf_ua@2``.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Annotated, Any, Literal

from docstruct.export.pandoc_ast import (
    build_pandoc_ast,
    count_math_nodes,
    degrade_math_to_text,
    unconverted_math_indices,
)
from pydantic import Field, ValidationError, model_validator
from pydantic.json_schema import SkipJsonSchema

from acessilia_toolbox.core.errors import (
    InvalidInputError,
    PayloadTooLargeError,
    RenderRejectedError,
)
from acessilia_toolbox.core.fingerprint import fingerprint_bytes
from acessilia_toolbox.operations.canonical_export import (
    DOCSTRUCT_VERSION,
    MEDIA_TYPES,
    CanonicalBindingError,
    CanonicalExportError,
    CanonicalRendererError,
    ExportComposition,
    ObjectMarkers,
    SourceBinding,
    decode,
    digest,
    encode,
    prepare,
)
from acessilia_toolbox.operations.docstruct_envelope import OmittableDTO, omitted
from acessilia_toolbox.operations.pdf_math_recovery import MathRecovery, StopReason
from acessilia_toolbox.operations.text_batch import OperationalDTO

CONTRACT = "canonical-export@2"
REVISION = "canonical-export/2.0.0"
#: Neither format shows a picture, only its description, so a caller sends the document
#: without them. The limit keeps the memory of concurrent requests small.
MAX_BYTES = 16 * 1024 * 1024
MAX_RECEIPT_BYTES = MAX_BYTES + 4 * 1024 * 1024
#: The renderer's own limit (``PDF_UA_MAX_AST_BYTES``), checked before calling it.
MAX_AST_BYTES = 20 * 1024 * 1024
MAX_ARTIFACT_BYTES = 100 * 1024 * 1024
MAX_RECOVERY_ATTEMPTS = 8

RenderedFormat = Literal["docx", "pdf_ua"]
#: Why the renderer refused the document as sent. Closed, because the renderer's own
#: message quotes the document and its working directory.
Rejection = Literal["undefined_command", "render_failed"]


class RenderOptions(OmittableDTO):
    lang: str = Field(min_length=2, max_length=64)
    #: Omitted, no object is marked.
    object_markers: ObjectMarkers | SkipJsonSchema[None] = omitted()


class NoRecovery(OperationalDTO):
    policy: Literal["none"]


class DegradeMath(OperationalDTO):
    """Show as text the formulas the renderer refuses."""

    policy: Literal["degrade_math"]
    #: Renders allowed after the first one.
    max_attempts: int = Field(ge=1, le=MAX_RECOVERY_ATTEMPTS)


class RenderAuthorization(OperationalDTO):
    profile: RenderedFormat
    options: RenderOptions
    recovery: Annotated[NoRecovery | DegradeMath, Field(discriminator="policy")]

    @property
    def lang(self) -> str:
        return self.options.lang

    @property
    def object_markers(self) -> ObjectMarkers | None:
        return self.options.object_markers


class RenderRequest(OperationalDTO):
    contract: Literal["canonical-export@2"]
    representation: Literal["docstruct-canonical-mapping"]
    source: SourceBinding
    document: dict[str, Any]
    format: RenderedFormat
    authorization: RenderAuthorization

    @model_validator(mode="after")
    def recovery_only_for_pdf_ua(self) -> RenderRequest:
        if self.format != "pdf_ua" and isinstance(self.authorization.recovery, DegradeMath):
            raise ValueError("degrade_math applies to pdf_ua only")
        return self


class RecoveryReport(OperationalDTO):
    """What the recovery did. The formulas are 0-based, in document order."""

    attempts: int = Field(ge=0, le=MAX_RECOVERY_ATTEMPTS)
    total_formulas: int = Field(ge=0)
    degraded_formulas: tuple[Annotated[int, Field(ge=0)], ...]
    #: ``complete``: every formula left as text was refused on its own, or none was.
    #: Otherwise the budget that ended the search, and some of them may be valid.
    stopped_by: StopReason
    rejection: Rejection | None


def parse_render_request(payload: bytes, *, served: RenderedFormat) -> RenderRequest:
    try:
        value = decode(payload, max_bytes=MAX_BYTES)
    except CanonicalExportError as exc:
        raise InvalidInputError(exc.message, reason="invalid_json") from None
    if isinstance(value, dict) and "pandoc-api-version" in value:
        raise InvalidInputError(
            f"document.export.{served}@2 takes a canonical document; "
            "request version 1 to render a Pandoc AST",
            reason="pandoc_ast_not_accepted",
        )
    try:
        request = RenderRequest.model_validate(value)
    except ValidationError:
        raise InvalidInputError(
            "unsupported canonical render request", reason="unsupported_request"
        ) from None
    if request.format != served:
        raise InvalidInputError(
            f"document.export.{served}@2 serves {served} only", reason="format_not_served"
        )
    if request.source.digest != digest(request.document):
        raise CanonicalBindingError("Input document digest does not match the source binding.")
    return request


@dataclass(frozen=True)
class RenderBackend:
    """The renderer of one request, bound to its language."""

    provider: str
    #: Raises ``RenderRejectedError``, with a ``rejection`` detail and, when the
    #: renderer names it, a ``formula`` detail (its 0-based position among the AST's
    #: formulas), when it refuses the content of the AST.
    render: Callable[[bytes], bytes]
    #: The versions that shaped the file, read after rendering.
    toolchain: Callable[[], dict[str, str]]
    #: How many renders still fit in the time of the request.
    renders_left_in_time: Callable[[], int]
    check_cancelled: Callable[[], None]


def _transformation(algorithm: str, before: str, after: str) -> dict[str, str]:
    return {"algorithm": algorithm, "input_digest": before, "output_digest": after}


def _source_ast(
    request: RenderRequest, profiled: dict[str, Any], evidence: dict[str, Any]
) -> dict[str, Any]:
    """The AST of the filtered document, recorded in the evidence."""
    ast = build_pandoc_ast(profiled, target_format=request.format)
    evidence["transformations"].append(
        _transformation(
            f"docstruct.export.pandoc_ast.build_pandoc_ast@{DOCSTRUCT_VERSION}:{request.format}",
            digest(profiled),
            fingerprint_bytes(_wire(ast)),
        )
    )
    return ast


def _wire(ast: dict[str, Any]) -> bytes:
    """What the renderer receives: the AST without Docstruct's copy of the document."""
    return encode({key: value for key, value in ast.items() if key != "source_document"})


def _degraded(ast: dict[str, Any], formulas: frozenset[int]) -> bytes:
    wire = {key: value for key, value in ast.items() if key != "source_document"}
    return encode(degrade_math_to_text(wire, indices=formulas))


def _record_degradation(evidence: dict[str, Any], source: bytes, rendered: bytes) -> None:
    evidence["transformations"].append(
        _transformation(
            f"docstruct.export.pandoc_ast.degrade_math_to_text@{DOCSTRUCT_VERSION}",
            fingerprint_bytes(source),
            fingerprint_bytes(rendered),
        )
    )


def _original_formula(
    refusal: RenderRejectedError, degraded: frozenset[int], total: int
) -> int | None:
    """Map a formula position in the rendered AST to its index in the document."""
    position = refusal.details.get("formula")
    if not isinstance(position, int) or isinstance(position, bool) or position < 0:
        return None
    active = [index for index in range(total) if index not in degraded]
    return active[position] if position < len(active) else None


def _render(
    request: RenderRequest, ast: dict[str, Any], backend: RenderBackend
) -> tuple[bytes, RecoveryReport]:
    source = _wire(ast)
    total = count_math_nodes(ast)
    recovery = request.authorization.recovery

    def report(
        attempts: int, degraded: frozenset[int], stopped_by: StopReason, why: Rejection | None
    ) -> RecoveryReport:
        return RecoveryReport(
            attempts=attempts,
            total_formulas=total,
            degraded_formulas=tuple(sorted(degraded)),
            stopped_by=stopped_by,
            rejection=why,
        )

    def send(wire: bytes, degraded: frozenset[int]) -> bytes:
        if len(wire) > MAX_AST_BYTES:
            raise PayloadTooLargeError(f"the Pandoc AST exceeds {MAX_AST_BYTES} bytes")
        # Last, since building a large AST takes time: a render cannot be interrupted.
        backend.check_cancelled()
        try:
            return backend.render(wire)
        except RenderRejectedError as refusal:
            failed = _original_formula(refusal, degraded, total)
            if failed is None:
                refusal.details.pop("formula", None)
            else:
                refusal.details["formula"] = failed
            raise

    failed: object = None
    try:
        return send(source, frozenset()), report(0, frozenset(), "complete", None)
    except RenderRejectedError as refusal:
        if total == 0 or not isinstance(recovery, DegradeMath):
            raise
        rejection = refusal.details["rejection"]
        failed = refusal.details.get("formula")

    initial_refused = (
        frozenset({failed})
        if isinstance(failed, int) and not isinstance(failed, bool)
        else frozenset()
    )
    recovered = MathRecovery(
        lambda degraded: send(_degraded(ast, degraded), degraded),
        total=total,
        suspects=unconverted_math_indices(ast, target_format=request.format),
        max_attempts=recovery.max_attempts,
        renders_left_in_time=backend.renders_left_in_time,
        initial_refused=initial_refused,
    ).run()
    return recovered.content, report(
        recovered.attempts, recovered.degraded, recovered.stopped_by, rejection
    )


def _artifact(request: RenderRequest, content: bytes) -> dict[str, Any]:
    return {
        "artifact_id": fingerprint_bytes(content),
        "media_type": MEDIA_TYPES[request.format],
        "size_bytes": len(content),
    }


def compose_render(
    request: RenderRequest, backend: RenderBackend
) -> tuple[ExportComposition, RecoveryReport]:
    """Validate, render and bind the file to its evidence, for an accepted request."""
    profiled, evidence = prepare(request, revision=REVISION)
    backend.check_cancelled()
    ast = _source_ast(request, profiled, evidence)
    content, recovery = _render(request, ast, backend)
    if len(content) > MAX_ARTIFACT_BYTES:
        raise CanonicalRendererError("Rendered file exceeds the byte limit.")
    rendered_input = _wire(ast)
    if recovery.degraded_formulas:
        degraded = _degraded(ast, frozenset(recovery.degraded_formulas))
        _record_degradation(evidence, rendered_input, degraded)
        rendered_input = degraded
    toolchain = backend.toolchain()
    magic = b"PK\x03\x04" if request.format == "docx" else b"%PDF-"
    if not content.startswith(magic) or not toolchain:
        raise CanonicalRendererError("Renderer returned invalid bytes or missing provenance.")
    evidence["recovery"] = recovery.model_dump(mode="json")
    evidence["renderer"] = {
        "provider": backend.provider,
        "toolchain": toolchain,
        "input_digest": fingerprint_bytes(rendered_input),
        "output_digest": fingerprint_bytes(content),
    }
    evidence["artifact"] = _artifact(request, content)
    backend.check_cancelled()
    receipt = encode(evidence)
    if len(receipt) > MAX_RECEIPT_BYTES:
        raise CanonicalRendererError("Canonical receipt exceeds the byte limit.")
    return ExportComposition(receipt, fingerprint_bytes(receipt), content), recovery


def verify_render(
    request: RenderRequest, receipt: bytes, artifact: bytes, *, expected_evidence_digest: str
) -> None:
    """Refuse a receipt or file that is not the one composed for this request.

    Everything but the rendering is computed again, including the AST with the formulas
    the receipt says were shown as text. The expected digest comes from the trusted
    execution, never from the candidate receipt.
    """
    if fingerprint_bytes(receipt) != expected_evidence_digest:
        raise CanonicalBindingError("Receipt does not match the retained execution evidence.")
    evidence = decode(receipt, max_bytes=MAX_RECEIPT_BYTES)
    profiled, expected = prepare(request, revision=REVISION)
    ast = _source_ast(request, profiled, expected)
    if not isinstance(evidence, dict) or set(evidence) != {
        *expected, "recovery", "renderer", "artifact"
    }:
        raise CanonicalBindingError("Receipt has an incompatible envelope.")
    formulas = _verified_formulas(request, ast, evidence["recovery"])
    rendered_input = _wire(ast)
    if formulas:
        degraded = _degraded(ast, formulas)
        _record_degradation(expected, rendered_input, degraded)
        rendered_input = degraded
    if any(evidence[key] != value for key, value in expected.items()):
        raise CanonicalBindingError("Receipt does not match the requested canonical composition.")
    if evidence["artifact"] != _artifact(request, artifact):
        raise CanonicalBindingError("Artifact does not match the retained receipt.")
    renderer = evidence["renderer"]
    if (
        not isinstance(renderer, dict)
        or renderer.get("input_digest") != fingerprint_bytes(rendered_input)
        or renderer.get("output_digest") != evidence["artifact"]["artifact_id"]
    ):
        raise CanonicalBindingError("Renderer evidence does not match its input and output.")


def _verified_formulas(
    request: RenderRequest, ast: dict[str, Any], candidate: Any
) -> frozenset[int]:
    """The degraded formulas of a report that this request could have produced."""
    try:
        report = RecoveryReport.model_validate_json(encode(candidate))
    except ValidationError:
        raise CanonicalBindingError("Receipt has an invalid recovery report.") from None
    formulas = frozenset(report.degraded_formulas)
    policy = request.authorization.recovery
    allowed = policy.max_attempts if isinstance(policy, DegradeMath) else 0
    recovered = report.attempts > 0
    if (
        report.total_formulas != count_math_nodes(ast)
        or report.attempts > allowed
        or recovered != bool(formulas)
        or recovered != (report.rejection is not None)
        or list(report.degraded_formulas) != sorted(formulas)
        or any(index >= report.total_formulas for index in formulas)
    ):
        raise CanonicalBindingError("Recovery report does not match the request.")
    return formulas


__all__ = [
    "CONTRACT",
    "MAX_ARTIFACT_BYTES",
    "MAX_AST_BYTES",
    "MAX_BYTES",
    "MAX_RECEIPT_BYTES",
    "MAX_RECOVERY_ATTEMPTS",
    "REVISION",
    "DegradeMath",
    "NoRecovery",
    "RecoveryReport",
    "Rejection",
    "RenderBackend",
    "RenderRequest",
    "RenderedFormat",
    "compose_render",
    "parse_render_request",
    "verify_render",
]
