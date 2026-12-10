"""Private F1b composition: common mono/dual fusion candidate semantics.

Call after primary extraction (and, for dual, the secondary extraction) already
exist. This does not extract, choose page routes, or adopt a fused candidate:
Core keeps the primary/routed result authoritative and decides consumption.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass
from importlib.metadata import version
from typing import Any, Literal, cast

from docstruct.fusion.payload import fuse_extraction_payloads
from docstruct.manifest import document_invariant_findings
from docstruct.policy import FusionPolicy
from pydantic import Field, ValidationError

from acessilia_toolbox.core.errors import ToolboxError
from acessilia_toolbox.core.fingerprint import canonical_json, fingerprint_bytes
from acessilia_toolbox.core.normalization.models import ManifestElement, PageDescriptor
from acessilia_toolbox.operations.text_batch import OperationalDTO

CONTRACT = "fusion-candidate@1"
REVISION = "fusion-candidate/1.0.0"
DOCSTRUCT_VERSION = "0.6.0"
MAX_BYTES = 8 * 1024 * 1024
MAX_RESULT_BYTES = 16 * 1024 * 1024
MAX_DEPTH = 32
MAX_ELEMENTS = 20_000
MAX_PAGES = 2_000

#: Named presets Core may request. The Toolbox owns the technical calibration
#: behind each name; Core never sees or chooses individual FusionPolicy fields.
SUPPORTED_STRATEGIES: dict[str, FusionPolicy] = {"default": FusionPolicy()}


class FusionError(ToolboxError):
    code = "fusion_candidate_invalid"
    http_status = 422


class FusionBindingError(FusionError):
    code = "fusion_candidate_binding_mismatch"
    http_status = 409


class FusionSourceCorruptError(FusionError):
    code = "fusion_candidate_source_corrupt"
    http_status = 422


class FusionSourceMissingError(FusionError):
    code = "fusion_candidate_source_missing"
    http_status = 422


class FusionSourceIncompatibleError(FusionError):
    code = "fusion_candidate_source_incompatible"
    http_status = 422


class FusionStrategyUnsupportedError(FusionError):
    code = "fusion_candidate_strategy_unsupported"
    http_status = 422


class FusionContext(OperationalDTO):
    document_id: str = Field(min_length=1, max_length=256)
    revision: str = Field(min_length=1, max_length=256)
    mode: Literal["mono", "dual"]
    strategy: str = Field(min_length=1, max_length=64)
    input_digest: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")


class SourceArtifact(OperationalDTO):
    provider: str = Field(min_length=1, max_length=64)
    structure: dict[str, Any]


class FusionRequest(OperationalDTO):
    contract: Literal["fusion-candidate@1"]
    context: FusionContext
    primary: SourceArtifact
    secondary: SourceArtifact | None = None


def encode(value: Any) -> bytes:
    """Sorted compact finite UTF-8 JSON, using the existing Toolbox encoding."""
    return canonical_json(value, allow_nan=False).encode("utf-8")


def digest(value: Any) -> str:
    return fingerprint_bytes(encode(value))


def _pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def _depth(value: Any, depth: int = 0) -> None:
    if depth > MAX_DEPTH:
        raise ValueError("JSON depth exceeded")
    if isinstance(value, dict):
        for item in value.values():
            _depth(item, depth + 1)
    elif isinstance(value, list):
        for item in value:
            _depth(item, depth + 1)


def _decode(payload: bytes, limit: int) -> Any:
    if len(payload) > limit:
        raise FusionError("Fusion payload exceeds the byte limit.")
    try:
        value = json.loads(payload.decode("utf-8"), object_pairs_hook=_pairs)
        _depth(value)
        encode(value)
        return value
    except (ValueError, TypeError, RecursionError, UnicodeError):
        raise FusionError("Fusion payload must be bounded strict UTF-8 JSON.") from None


def _versions() -> dict[str, str]:
    installed = version("acessilia-docstruct")
    if installed != DOCSTRUCT_VERSION:
        raise FusionError("Unsupported Docstruct runtime version.")
    return {"composition": REVISION, "docstruct": installed}


def _policy(strategy: str) -> FusionPolicy:
    try:
        return SUPPORTED_STRATEGIES[strategy]
    except KeyError:
        raise FusionStrategyUnsupportedError(f"Unsupported fusion strategy: {strategy!r}") from None


def _containers(structure: dict[str, Any]) -> None:
    if set(structure) != {"pages", "elements"}:
        raise FusionSourceCorruptError("A source artifact must contain only pages and elements.")
    for key, limit in (("pages", MAX_PAGES), ("elements", MAX_ELEMENTS)):
        values = structure[key]
        if not isinstance(values, list) or len(values) > limit:
            raise FusionSourceCorruptError("Unsupported source container or count.")
        if any(not isinstance(item, dict) for item in values):
            raise FusionSourceCorruptError("Source entries must be objects.")


def _validate_structure(
    structure: dict[str, Any],
) -> tuple[list[PageDescriptor], list[ManifestElement]]:
    _containers(structure)
    try:
        pages = [PageDescriptor.model_validate(p, strict=True) for p in structure["pages"]]
        elements = [ManifestElement.model_validate(e, strict=True) for e in structure["elements"]]
    except ValidationError:
        raise FusionSourceCorruptError("Invalid source structural fields.") from None
    if document_invariant_findings(pages, elements):
        raise FusionSourceCorruptError("Invalid source structural identity or references.")
    by_page: dict[int, list[str]] = {}
    for element in elements:
        if element.page_number is not None:
            by_page.setdefault(element.page_number, []).append(element.id)
    if any(page.element_ids != by_page.get(page.page_number, []) for page in pages):
        raise FusionSourceCorruptError("Page membership does not match the source elements.")
    return pages, elements


def _request(payload: bytes) -> FusionRequest:
    try:
        request = FusionRequest.model_validate(_decode(payload, MAX_BYTES))
    except ValidationError:
        raise FusionError("Unsupported fusion request shape.") from None
    bound = {
        "primary": request.primary.model_dump(mode="json"),
        "secondary": request.secondary.model_dump(mode="json") if request.secondary else None,
    }
    if digest(bound) != request.context.input_digest:
        raise FusionBindingError("Input sources do not match their context digest.")
    if request.context.mode == "mono" and request.secondary is not None:
        raise FusionError("A mono request must not carry a secondary source.")
    if request.context.mode == "dual" and request.secondary is None:
        raise FusionSourceMissingError("A dual request requires a secondary source.")
    if (
        request.secondary is not None
        and request.secondary.provider == request.primary.provider
    ):
        raise FusionSourceIncompatibleError(
            "Primary and secondary sources must be distinct providers."
        )
    return request


def _key(request: FusionRequest, versions: dict[str, str]) -> str:
    return digest({"request": request.model_dump(mode="json"), "versions": versions})


def _mono_candidate(
    pages: list[PageDescriptor], elements: list[ManifestElement]
) -> dict[str, Any]:
    return {
        "status": "single-source",
        "document": {
            "pages": [p.model_dump(mode="json") for p in pages],
            "elements": [e.model_dump(mode="json") for e in elements],
        },
        "fusion_stats": {},
        "fusion_evidence": {"pages": []},
    }


def _dual_candidate(
    request: FusionRequest,
    primary_pages: list[PageDescriptor],
    primary_elements: list[ManifestElement],
    secondary_pages: list[PageDescriptor],
    secondary_elements: list[ManifestElement],
    policy: FusionPolicy,
) -> dict[str, Any]:
    primary_numbers = {p.page_number for p in primary_pages}
    secondary_numbers = {p.page_number for p in secondary_pages}
    if not primary_numbers & secondary_numbers:
        raise FusionSourceIncompatibleError("Primary and secondary sources share no page to pair.")
    assert request.secondary is not None
    fused = fuse_extraction_payloads(
        {"document": {"elements": [e.model_dump(mode="json") for e in primary_elements]}},
        {"document": {"elements": [e.model_dump(mode="json") for e in secondary_elements]}},
        primary_provider=request.primary.provider,
        secondary_provider=request.secondary.provider,
        policy=policy,
    )
    return {
        "status": "fused",
        "document": fused["document"],
        "fusion_stats": fused["fusion_stats"],
        "fusion_evidence": fused["fusion_evidence"],
    }


Structure = tuple[list[PageDescriptor], list[ManifestElement]]


@dataclass(frozen=True)
class ParsedFusionCandidate:
    """A request that passed every rule of the ``fusion-candidate@1`` contract."""

    request: FusionRequest
    primary: Structure
    secondary: Structure | None


def parse_fusion_candidate(payload: bytes) -> ParsedFusionCandidate:
    """Decode, bound, bind and validate a request, without composing anything.

    Covers the envelope, the digest binding, the strategy and both source
    structures with their count limits, so a caller can refuse a request before
    it consults any cache.
    """
    request = _request(payload)
    _policy(request.context.strategy)
    return ParsedFusionCandidate(
        request=request,
        primary=_validate_structure(request.primary.structure),
        secondary=(
            _validate_structure(request.secondary.structure)
            if request.context.mode == "dual" and request.secondary is not None
            else None
        ),
    )


def compose_fusion_candidate(
    payload: bytes,
    *,
    check_cancelled: Callable[[], None] | None = None,
) -> bytes:
    """Return immutable candidate bytes; apply no logical effects and persist nothing.

    The candidate is never adopted here. The primary (or already page-routed)
    result stays authoritative; a later, separately authorized consumption
    decides whether and how to use this candidate.
    """
    if check_cancelled is not None:
        check_cancelled()
    return compose_parsed_fusion_candidate(
        parse_fusion_candidate(payload), check_cancelled=check_cancelled
    )


def compose_parsed_fusion_candidate(
    parsed: ParsedFusionCandidate,
    *,
    check_cancelled: Callable[[], None] | None = None,
) -> bytes:
    """``compose_fusion_candidate`` for an already parsed request."""
    request = parsed.request
    versions = _versions()
    policy = _policy(request.context.strategy)
    primary_pages, primary_elements = parsed.primary
    if check_cancelled is not None:
        check_cancelled()

    if request.context.mode == "mono":
        candidate = _mono_candidate(primary_pages, primary_elements)
    else:
        assert parsed.secondary is not None
        secondary_pages, secondary_elements = parsed.secondary
        if check_cancelled is not None:
            check_cancelled()
        candidate = _dual_candidate(
            request,
            primary_pages,
            primary_elements,
            secondary_pages,
            secondary_elements,
            policy,
        )
    if check_cancelled is not None:
        check_cancelled()

    sources: dict[str, Any] = {
        "primary": {
            "provider": request.primary.provider,
            "digest": digest(request.primary.structure),
        },
        "secondary": (
            {
                "provider": request.secondary.provider,
                "digest": digest(request.secondary.structure),
            }
            if request.secondary is not None
            else None
        ),
    }
    result = encode(
        {
            "contract": CONTRACT,
            "binding": {
                "request_fingerprint": _key(request, versions),
                "sources_digest": digest(sources),
                "candidate_digest": digest(candidate),
                "versions": versions,
            },
            "mode": request.context.mode,
            "sources": sources,
            "candidate": candidate,
        }
    )
    if len(result) > MAX_RESULT_BYTES:
        raise FusionError("Fusion candidate result exceeds the byte limit.")
    return result


def _validate_mono_document(document: dict[str, Any]) -> None:
    if set(document) != {"pages", "elements"}:
        raise ValueError("mono document fields")
    _validate_structure(document)


def _validate_fused_document(document: dict[str, Any], page_numbers: set[int]) -> None:
    if set(document) != {"elements"} or not isinstance(document["elements"], list):
        raise ValueError("fused document fields")
    expected_order = 1
    for element in document["elements"]:
        if (
            not isinstance(element, dict)
            or set(element) != {"type", "text", "reading_order", "page", "page_number"}
            or not isinstance(element["type"], str)
            or not isinstance(element["text"], str)
            or element["reading_order"] != expected_order
            or type(element["page_number"]) is not int
            or element["page_number"] - 1 != element["page"]
            or (element["page_number"] not in page_numbers)
        ):
            raise ValueError("fused element")
        expected_order += 1


def verify_fusion_candidate(
    result: bytes,
    *,
    request_payload: bytes,
    trusted_result_digest: str,
) -> dict[str, Any]:
    """Validate cache/checkpoint linkage without recomputing fusion.

    ``trusted_result_digest`` must come from a trusted retained execution,
    never from the same untrusted result. Core must recheck it against its
    current context before consuming this candidate.
    """
    request = _request(request_payload)
    value = _decode(result, MAX_RESULT_BYTES)
    if fingerprint_bytes(result) != trusted_result_digest:
        raise FusionBindingError("Retained fusion candidate digest mismatch.")
    try:
        versions = _versions()
        if (
            set(value) != {"contract", "binding", "mode", "sources", "candidate"}
            or value["contract"] != CONTRACT
            or value["mode"] != request.context.mode
            or value["binding"]
            != {
                "request_fingerprint": _key(request, versions),
                "sources_digest": digest(value["sources"]),
                "candidate_digest": digest(value["candidate"]),
                "versions": versions,
            }
        ):
            raise ValueError("binding")
        primary_pages, _ = _validate_structure(request.primary.structure)
        expected_sources: dict[str, Any] = {
            "primary": {
                "provider": request.primary.provider,
                "digest": digest(request.primary.structure),
            },
            "secondary": (
                {
                    "provider": request.secondary.provider,
                    "digest": digest(request.secondary.structure),
                }
                if request.secondary is not None
                else None
            ),
        }
        if value["sources"] != expected_sources:
            raise ValueError("sources")
        candidate = value["candidate"]
        if request.context.mode == "mono":
            if (
                set(candidate) != {"status", "document", "fusion_stats", "fusion_evidence"}
                or candidate["status"] != "single-source"
                or candidate["fusion_stats"] != {}
                or candidate["fusion_evidence"] != {"pages": []}
            ):
                raise ValueError("mono candidate")
            _validate_mono_document(candidate["document"])
        else:
            secondary_source = cast(SourceArtifact, request.secondary)
            secondary_pages, _ = _validate_structure(secondary_source.structure)
            page_numbers = {p.page_number for p in primary_pages} | {
                p.page_number for p in secondary_pages
            }
            if (
                set(candidate) != {"status", "document", "fusion_stats", "fusion_evidence"}
                or candidate["status"] != "fused"
                or not isinstance(candidate["fusion_stats"], dict)
                or not isinstance(candidate["fusion_evidence"], dict)
                or set(candidate["fusion_evidence"]) != {"pages"}
                or not isinstance(candidate["fusion_evidence"]["pages"], list)
            ):
                raise ValueError("fused candidate")
            _validate_fused_document(candidate["document"], page_numbers)
    except (KeyError, TypeError, ValueError, AttributeError):
        raise FusionBindingError("Retained candidate does not describe these sources.") from None
    return cast(dict[str, Any], value)
