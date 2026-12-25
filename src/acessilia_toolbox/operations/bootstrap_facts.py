"""Private F1a composition over final structural elements; no public activation.

Call after routing and all identity/heading-changing layout passes. Retained
results require the original request and a digest retained over a trusted channel.
The Core still owns admission, logical identity and obligation projection.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from copy import deepcopy
from importlib.metadata import version
from typing import Any, Literal, cast

from docstruct.fusion.payload import normalize_element_ids
from docstruct.geometry import OrientedBox, ReadingItem, order_reading_items, reading_role
from docstruct.manifest import document_invariant_findings
from docstruct.sections import find_heading_gaps
from pydantic import Field, ValidationError

from acessilia_toolbox.core.errors import ToolboxError
from acessilia_toolbox.core.fingerprint import canonical_json, fingerprint_bytes
from acessilia_toolbox.core.normalization.models import ManifestElement, PageDescriptor
from acessilia_toolbox.operations.text_batch import OperationalDTO

CONTRACT = "bootstrap-facts@1"
REVISION = "bootstrap-facts/1.0.0"
DOCSTRUCT_VERSION = "0.6.5"
MAX_BYTES = 4 * 1024 * 1024
MAX_RESULT_BYTES = 8 * 1024 * 1024
MAX_DEPTH = 32
MAX_ELEMENTS = 20_000
MAX_PAGES = 2_000


class BootstrapFactsError(ToolboxError):
    code = "bootstrap_facts_invalid"
    http_status = 422


class BootstrapBindingError(BootstrapFactsError):
    code = "bootstrap_facts_binding_mismatch"
    http_status = 409


class FinalContext(OperationalDTO):
    document_id: str = Field(min_length=1, max_length=256)
    revision: str = Field(min_length=1, max_length=256)
    input_digest: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    stage: Literal["final-elements"]
    page_routing: Literal["not-requested", "complete"]
    presentation: Literal["not-requested", "complete"]


class BootstrapRequest(OperationalDTO):
    contract: Literal["bootstrap-facts@1"]
    context: FinalContext
    refine_reading_order: bool
    structure: dict[str, Any]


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
        raise BootstrapFactsError("Bootstrap payload exceeds the byte limit.")
    try:
        value = json.loads(payload.decode("utf-8"), object_pairs_hook=_pairs)
        _depth(value)
        encode(value)
        return value
    except (ValueError, TypeError, RecursionError, UnicodeError):
        raise BootstrapFactsError("Bootstrap payload must be bounded strict UTF-8 JSON.") from None


def _versions() -> dict[str, str]:
    installed = version("acessilia-docstruct")
    if installed != DOCSTRUCT_VERSION:
        raise BootstrapFactsError("Unsupported Docstruct runtime version.")
    return {"composition": REVISION, "docstruct": installed}


def _request(payload: bytes) -> BootstrapRequest:
    try:
        request = BootstrapRequest.model_validate(_decode(payload, MAX_BYTES))
    except ValidationError:
        raise BootstrapFactsError("Unsupported bootstrap request or unfinished layout.") from None
    if digest(request.structure) != request.context.input_digest:
        raise BootstrapBindingError("Input structure does not match its context digest.")
    _containers(request.structure)
    return request


def _containers(structure: dict[str, Any]) -> None:
    if set(structure) != {"pages", "elements"}:
        raise BootstrapFactsError("A structural slice must contain only pages and elements.")
    for key, limit in (("pages", MAX_PAGES), ("elements", MAX_ELEMENTS)):
        values = structure[key]
        if not isinstance(values, list) or len(values) > limit:
            raise BootstrapFactsError("Unsupported structural container or count.")
        if any(not isinstance(item, dict) for item in values):
            raise BootstrapFactsError("Structural entries must be objects.")


def _validate_structure(
    structure: dict[str, Any],
) -> tuple[list[PageDescriptor], list[ManifestElement]]:
    _containers(structure)
    try:
        pages = [PageDescriptor.model_validate(p, strict=True) for p in structure["pages"]]
        elements = [ManifestElement.model_validate(e, strict=True) for e in structure["elements"]]
    except ValidationError:
        raise BootstrapFactsError("Invalid structural fields.") from None
    if document_invariant_findings(pages, elements):
        raise BootstrapFactsError("Invalid structural identity or references.")
    by_page: dict[int, list[str]] = {}
    for element in elements:
        if element.page_number is not None:
            by_page.setdefault(element.page_number, []).append(element.id)
    if any(page.element_ids != by_page.get(page.page_number, []) for page in pages):
        raise BootstrapFactsError("Page membership does not match the final elements.")
    return pages, elements


def element_box(element: ManifestElement) -> OrientedBox | None:
    """The element's first provenance box, with its origin."""
    if not element.provenance or element.provenance[0].bbox is None:
        return None
    box = element.provenance[0].bbox
    return OrientedBox(box.left, box.top, box.right, box.bottom, box.coord_origin)


def refined_order(elements: list[ManifestElement]) -> list[str]:
    """Every element id, as Docstruct reads the pages."""
    items = [
        ReadingItem(
            e.id, e.page_number, reading_role(e.type, e.raw_label), element_box(e), e.reading_order
        )
        for e in elements
    ]
    return cast(list[str], order_reading_items(items)) if items else []


def heading_gap_facts(elements: list[ManifestElement]) -> list[dict[str, Any]]:
    """The headings, in reading order, whose level breaks the hierarchy."""
    headings = [
        (e.id, 1 if e.type == "title" else e.hierarchy_level)
        for e in sorted(elements, key=lambda e: e.reading_order)
        if e.type in {"title", "heading"}
    ]
    return [
        {
            "element_id": headings[g.index][0],
            "previous_level": g.previous_level,
            "current_level": g.current_level,
        }
        for g in find_heading_gaps([level for _, level in headings])
    ]


def _key(request: BootstrapRequest, versions: dict[str, str]) -> str:
    return digest({"request": request.model_dump(mode="json"), "versions": versions})


def compose_bootstrap_facts(
    payload: bytes,
    *,
    check_cancelled: Callable[[], None] | None = None,
) -> bytes:
    """Return immutable result bytes; apply no logical effects and persist nothing.

    The caller asserts finalization. This operation does not split slides, choose
    page routes or adopt fusion candidates. A later mutation requires a new call.
    """
    if check_cancelled is not None:
        check_cancelled()
    request = _request(payload)
    versions = _versions()
    # Docstruct deliberately returns a shallow copy when ids already exist.
    # Refining that result must not change the request used for cache identity.
    try:
        structure = normalize_element_ids(deepcopy(request.structure))
    except (TypeError, ValueError, KeyError, AttributeError):
        raise BootstrapFactsError("Invalid fields for structural normalization.") from None
    _, elements = _validate_structure(structure)
    facts: dict[str, Any] = {
        "version": 1,
        "structural_identity": {
            "ids_normalized": True,
            "algorithm_version": f"docstruct-{versions['docstruct']}",
        },
    }
    if check_cancelled is not None:
        check_cancelled()
    if request.refine_reading_order and elements:
        order = refined_order(elements)
        by_id = {e["id"]: e for e in structure["elements"]}
        structure["elements"] = [by_id[key] for key in order]
        ids_by_page: dict[int, list[str]] = {}
        for index, element in enumerate(structure["elements"], start=1):
            element["reading_order"] = index
            if element.get("page_number") is not None:
                ids_by_page.setdefault(element["page_number"], []).append(element["id"])
        for page in structure["pages"]:
            page["element_ids"] = ids_by_page.get(page["page_number"], [])
        facts["reading_order"] = {
            "element_ids": order,
            "algorithm_version": f"docstruct-{versions['docstruct']}",
        }
    _, elements = _validate_structure(structure)
    facts["heading_gaps"] = heading_gap_facts(elements)
    if check_cancelled is not None:
        check_cancelled()
    result = encode(
        {
            "contract": CONTRACT,
            "binding": {
                "request_fingerprint": _key(request, versions),
                "structure_digest": digest(structure),
                "versions": versions,
            },
            "document": structure,
            "bootstrap_facts": facts,
        }
    )
    if len(result) > MAX_RESULT_BYTES:
        raise BootstrapFactsError("Bootstrap result exceeds the byte limit.")
    return result


def verify_bootstrap_facts(
    result: bytes,
    *,
    request_payload: bytes,
    trusted_result_digest: str,
) -> dict[str, Any]:
    """Validate cache/checkpoint linkage without rerunning any document algorithm.

    The digest must come from a trusted retained execution, never from the same
    untrusted result. Core must recheck it against its current context before use.
    """
    request = _request(request_payload)
    value = _decode(result, MAX_RESULT_BYTES)
    if fingerprint_bytes(result) != trusted_result_digest:
        raise BootstrapBindingError("Retained bootstrap result digest mismatch.")
    try:
        versions = _versions()
        if (
            set(value) != {"contract", "binding", "document", "bootstrap_facts"}
            or value["contract"] != CONTRACT
            or value["binding"]
            != {
                "request_fingerprint": _key(request, versions),
                "structure_digest": digest(value["document"]),
                "versions": versions,
            }
        ):
            raise ValueError("binding")
        _, elements = _validate_structure(value["document"])
        facts = value["bootstrap_facts"]
        if (
            type(facts["version"]) is not int
            or facts["version"] != 1
            or facts["structural_identity"]
            != {
                "ids_normalized": True,
                "algorithm_version": f"docstruct-{versions['docstruct']}",
            }
            or facts["structural_identity"]["ids_normalized"] is not True
        ):
            raise ValueError("identity")
        expected_keys = {"version", "structural_identity", "heading_gaps"}
        if request.refine_reading_order and elements:
            expected_keys.add("reading_order")
            if facts["reading_order"] != {
                "element_ids": [e.id for e in elements],
                "algorithm_version": f"docstruct-{versions['docstruct']}",
            } or [e.reading_order for e in elements] != list(range(1, len(elements) + 1)):
                raise ValueError("reading order")
        if set(facts) != expected_keys or not isinstance(facts["heading_gaps"], list):
            raise ValueError("fields")
        headings = {
            e.id: 1 if e.type == "title" else e.hierarchy_level
            for e in elements
            if e.type in {"title", "heading"}
        }
        seen: set[str] = set()
        for gap in facts["heading_gaps"]:
            if (
                set(gap) != {"element_id", "previous_level", "current_level"}
                or gap["element_id"] not in headings
                or gap["element_id"] in seen
                or type(gap["current_level"]) is not int
                or type(gap["previous_level"]) is not int
                or gap["previous_level"] < 0
                or gap["current_level"] != headings[gap["element_id"]]
            ):
                raise ValueError("heading target")
            seen.add(gap["element_id"])
    except (KeyError, TypeError, ValueError, AttributeError):
        raise BootstrapBindingError(
            "Retained facts do not describe this final structure."
        ) from None
    return cast(dict[str, Any], value)
