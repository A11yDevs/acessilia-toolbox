"""Bounded canonical export composition; Core retains profile/delivery authority.

This internal entry point performs no publication or filesystem writes. Its receipt
must be retained over a trusted channel before artifacts cross another boundary.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass
from importlib.metadata import version
from typing import Any, Literal

import jsonschema
from docstruct.canonical import sanitize_canonical_document
from docstruct.export.filters import strip_internal_audit_blocks
from docstruct.export.html import document_to_html
from docstruct.export.pandoc_ast import build_pandoc_ast
from docstruct.export.txt import document_to_txt_lines
from docstruct.profiles import normalize_profile
from docstruct.schemas import accessible_document_schema
from docstruct.validation import (
    audit_canonical_document,
    validate_against_schema,
    validate_export_profile,
)
from pydantic import Field, ValidationError

from acessilia_toolbox.core.errors import ToolboxError
from acessilia_toolbox.core.fingerprint import canonical_json, fingerprint_bytes
from acessilia_toolbox.operations.text_batch import OperationalDTO
from acessilia_toolbox.providers.pandoc_sidecar import PandocSidecarProvider

CONTRACT = "canonical-export@1"
REVISION = "canonical-export/1.0.0"
DOCSTRUCT_VERSION = "0.6.0"
MAX_BYTES = 1024 * 1024
MAX_RECEIPT_BYTES = 4 * MAX_BYTES
MAX_DEPTH = 64
MEDIA_TYPES = {
    "txt": "text/plain",
    "html": "text/html",
    "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "pdf_ua": "application/pdf",
}
Format = Literal["txt", "html", "docx", "pdf_ua"]
Digest = str


class CanonicalExportError(ToolboxError):
    code = "canonical_input_invalid"
    http_status = 422


class CanonicalAuditError(CanonicalExportError):
    code = "canonical_audit_failed"


class CanonicalSchemaError(CanonicalExportError):
    code = "canonical_schema_invalid"


class CanonicalProfileError(CanonicalExportError):
    code = "canonical_profile_invalid"


class CanonicalBindingError(CanonicalExportError):
    code = "canonical_binding_mismatch"
    http_status = 409


class CanonicalRendererError(CanonicalExportError):
    code = "canonical_renderer_invalid"
    http_status = 502


class SourceBinding(OperationalDTO):
    document_id: str = Field(min_length=1, max_length=256)
    revision: str = Field(min_length=1, max_length=256)
    digest: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")


class AuthorizedOptions(OperationalDTO):
    """Only this explicit option set is supported in the first increment."""

    lang: str = Field(min_length=2, max_length=64)


class Authorization(OperationalDTO):
    profile: Format
    options: AuthorizedOptions
    recovery: Literal["none"]


class ExportRequest(OperationalDTO):
    contract: Literal["canonical-export@1"]
    representation: Literal["docstruct-canonical-mapping"]
    source: SourceBinding
    document: dict[str, Any]
    format: Format
    authorization: Authorization


def encode(value: Any) -> bytes:
    """Contract encoding: sorted keys, compact UTF-8, finite JSON, no NFC pass."""
    return canonical_json(value, allow_nan=False).encode("utf-8")


def digest(value: Any) -> Digest:
    return fingerprint_bytes(encode(value))


def _pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    value: dict[str, Any] = {}
    for key, item in pairs:
        if key in value:
            raise ValueError("duplicate key")
        value[key] = item
    return value


def _depth(value: Any, depth: int = 0) -> None:
    if depth > MAX_DEPTH:
        raise ValueError("JSON depth exceeded")
    if isinstance(value, dict):
        for item in value.values():
            _depth(item, depth + 1)
    elif isinstance(value, list):
        for item in value:
            _depth(item, depth + 1)


def decode(payload: bytes, *, max_bytes: int = MAX_BYTES) -> Any:
    if len(payload) > max_bytes:
        raise CanonicalExportError("Canonical payload exceeds the byte limit.")
    try:
        value = json.loads(payload.decode("utf-8"), object_pairs_hook=_pairs)
        _depth(value)
        encode(value)  # Refuse nonfinite numbers and unpaired surrogates.
        return value
    except (ValueError, TypeError, RecursionError, UnicodeError):
        raise CanonicalExportError("Canonical payload must be bounded strict UTF-8 JSON.") from None


def parse_request(payload: bytes) -> ExportRequest:
    try:
        request = ExportRequest.model_validate(decode(payload))
    except ValidationError:
        raise CanonicalExportError("Unsupported canonical request envelope.") from None
    if request.source.digest != digest(request.document):
        raise CanonicalBindingError("Input document digest does not match the source binding.")
    return request


def _strict(document: Any, schema: dict[str, Any]) -> None:
    try:
        jsonschema.validate(document, schema)
    except jsonschema.ValidationError as error:
        # Paths only expose declared canonical names and indices, never custom keys/values.
        names = {
            "sections",
            "children",
            "blocks",
            "id",
            "type",
            "title",
            "level",
            "language",
            "verbosity",
            "audience",
            "schema_version",
            "rows",
            "text",
        }
        parts = [str(p) if isinstance(p, int) or p in names else "*" for p in error.absolute_path]
        path = "/" + "/".join(parts) if parts else ""
        raise CanonicalSchemaError(
            "Canonical schema validation failed.", path=path[:256], keyword=error.validator
        ) from None


def _prepare(request: ExportRequest) -> tuple[dict[str, Any], dict[str, Any]]:
    if version("acessilia-docstruct") != DOCSTRUCT_VERSION:
        raise CanonicalRendererError("Unsupported Docstruct version.")
    try:
        normalized = sanitize_canonical_document(request.document)
    except (TypeError, ValueError, AttributeError, KeyError, RecursionError):
        raise CanonicalExportError("Canonical normalization failed.") from None
    try:
        audit = audit_canonical_document(normalized)
    except (TypeError, ValueError, AttributeError, KeyError, RecursionError):
        raise CanonicalAuditError("Canonical audit could not inspect the document.") from None
    if audit["BLOCKER"]:
        raise CanonicalAuditError(
            "Canonical audit found blocking findings.",
            findings=[item[0] for item in audit["BLOCKER"]],
        )
    validate_against_schema(normalized, _strict)
    if request.source.document_id != normalized["id"]:
        raise CanonicalBindingError("Document identity does not match the source binding.")
    authority = request.authorization
    if request.format != authority.profile:
        raise CanonicalProfileError("Requested format must match the authorized profile.")
    if authority.options.lang != normalized["language"]:
        raise CanonicalProfileError("Authorized language must match the normalized document.")
    profiled = strip_internal_audit_blocks(normalized, authority.profile)
    if validate_export_profile(authority.profile, profiled):
        raise CanonicalProfileError("Document does not satisfy the authorized profile.")
    normalized_digest = digest(normalized)
    evidence = {
        "contract": CONTRACT,
        "representation": request.representation,
        "source": request.source.model_dump(),
        "normalized_document": normalized,
        "normalized_digest": normalized_digest,
        "schema": {
            "id": accessible_document_schema()["$id"],
            "digest": digest(accessible_document_schema()),
        },
        "provenance": {
            "owner": "A11yDevs/acessilia-toolbox",
            "toolbox_version": version("acessilia-toolbox"),
            "composition_revision": REVISION,
            "docstruct_version": DOCSTRUCT_VERSION,
            "normalization": "docstruct.canonical.sanitize_canonical_document@0.6.0",
            "audit": "docstruct.validation.audit_canonical_document@0.6.0",
            "validation": f"jsonschema@{version('jsonschema')}",
        },
        "format": request.format,
        "authorization": authority.model_dump(),
        "effective_profile": normalize_profile(authority.profile),
        "warnings": [{"message_id": item[0], "parameters": item[1]} for item in audit["WARNING"]],
        "transformations": [
            {
                "algorithm": "docstruct.export.filters.strip_internal_audit_blocks@0.6.0",
                "input_digest": normalized_digest,
                "output_digest": digest(profiled),
            }
        ],
    }
    return profiled, evidence


@dataclass(frozen=True)
class RenderedArtifact:
    content: bytes
    provider: str
    toolchain: dict[str, str]


Renderer = Callable[[Format, bytes, str], RenderedArtifact]


def pandoc_renderer(adapter: PandocSidecarProvider) -> Renderer:
    """Reuse a configured existing sidecar adapter, with no recursive dispatch."""

    def render(output_format: Format, ast: bytes, language: str) -> RenderedArtifact:
        if MEDIA_TYPES[output_format] != adapter.MEDIA_TYPE:
            raise CanonicalRendererError("Renderer does not implement the requested format.")
        result = adapter.execute(
            f"document.export.{output_format}",
            ast,
            filename="document.ast.json",
            media_type="application/json",
            parameters={"lang": language},
        )
        if not result.version_verified or len(result.outputs) != 1:
            raise CanonicalRendererError("Renderer must return one output and verified versions.")
        output = result.outputs[0]
        if output.media_type != MEDIA_TYPES[output_format]:
            raise CanonicalRendererError("Renderer returned an incompatible media type.")
        return RenderedArtifact(output.payload, result.backend, result.reported_components or {})

    return render


def _render_input(
    request: ExportRequest,
    profiled: dict[str, Any],
    evidence: dict[str, Any],
) -> bytes:
    if request.format in {"txt", "html"}:
        if request.format == "txt":
            text = "\n".join(document_to_txt_lines(profiled, profile="txt")).strip()
        else:
            text = document_to_html(profiled, profile="html")
        return text.encode("utf-8")
    ast = build_pandoc_ast(profiled, target_format=request.format)
    ast.pop("source_document", None)
    encoded = encode(ast)
    evidence["transformations"].append(
        {
            "algorithm": f"docstruct.export.pandoc_ast.build_pandoc_ast@0.6.0:{request.format}",
            "input_digest": digest(profiled),
            "output_digest": fingerprint_bytes(encoded),
        }
    )
    return encoded


@dataclass(frozen=True)
class ExportComposition:
    """Receipt and artifact are bytes so later aliases cannot change the verdict."""

    receipt: bytes
    evidence_digest: str
    artifact: bytes


def compose(
    payload: bytes,
    *,
    renderer: Renderer | None = None,
    check_cancelled: Callable[[], None] | None = None,
) -> ExportComposition:
    if check_cancelled is not None:
        check_cancelled()
    request = parse_request(payload)
    profiled, evidence = _prepare(request)
    if check_cancelled is not None:
        check_cancelled()
    render_input = _render_input(request, profiled, evidence)
    if request.format in {"txt", "html"}:
        rendered = RenderedArtifact(render_input, "docstruct", {"docstruct": DOCSTRUCT_VERSION})
    else:
        if renderer is None:
            raise CanonicalRendererError("A configured renderer is required.")
        rendered = renderer(request.format, render_input, request.authorization.options.lang)
        magic = b"PK\x03\x04" if request.format == "docx" else b"%PDF-"
        if (
            not rendered.content.startswith(magic)
            or not rendered.provider
            or not rendered.toolchain
        ):
            raise CanonicalRendererError("Renderer returned invalid bytes or missing provenance.")
    evidence["renderer"] = {
        "provider": rendered.provider,
        "toolchain": rendered.toolchain,
        "input_digest": digest(profiled)
        if request.format in {"txt", "html"}
        else fingerprint_bytes(render_input),
        "output_digest": fingerprint_bytes(rendered.content),
    }
    evidence["artifact"] = {
        "artifact_id": fingerprint_bytes(rendered.content),
        "media_type": MEDIA_TYPES[request.format],
        "size_bytes": len(rendered.content),
    }
    if check_cancelled is not None:
        check_cancelled()
    receipt = encode(evidence)
    if len(receipt) > MAX_RECEIPT_BYTES:
        raise CanonicalRendererError("Canonical receipt exceeds the byte limit.")
    return ExportComposition(receipt, fingerprint_bytes(receipt), rendered.content)


def verify_composition(
    payload: bytes,
    receipt: bytes,
    artifact: bytes,
    *,
    expected_evidence_digest: str,
) -> None:
    """Reject substitutions before a caller publishes or delivers the artifact.

    The expected digest comes from the trusted completed execution, never from
    the candidate receipt itself. This is integrity checking, not attestation.
    """
    if fingerprint_bytes(receipt) != expected_evidence_digest:
        raise CanonicalBindingError("Receipt does not match the retained execution evidence.")
    evidence = decode(receipt, max_bytes=MAX_RECEIPT_BYTES)
    request = parse_request(payload)
    profiled, expected = _prepare(request)
    render_input = _render_input(request, profiled, expected)
    if not isinstance(evidence, dict) or set(evidence) != {*expected, "renderer", "artifact"}:
        raise CanonicalBindingError("Receipt has an incompatible envelope.")
    if any(evidence[key] != value for key, value in expected.items()):
        raise CanonicalBindingError("Receipt does not match the requested canonical composition.")
    expected_artifact = {
        "artifact_id": fingerprint_bytes(artifact),
        "media_type": MEDIA_TYPES[request.format],
        "size_bytes": len(artifact),
    }
    if evidence["artifact"] != expected_artifact:
        raise CanonicalBindingError("Artifact does not match the retained receipt.")
    renderer = evidence["renderer"]
    render_digest = (
        digest(profiled) if request.format in {"txt", "html"} else fingerprint_bytes(render_input)
    )
    if (
        not isinstance(renderer, dict)
        or renderer.get("input_digest") != render_digest
        or (renderer.get("output_digest") != expected_artifact["artifact_id"])
    ):
        raise CanonicalBindingError("Renderer evidence does not match its input and output.")
    if request.format in {"txt", "html"} and artifact != render_input:
        raise CanonicalBindingError("Text artifact does not match the validated document.")
