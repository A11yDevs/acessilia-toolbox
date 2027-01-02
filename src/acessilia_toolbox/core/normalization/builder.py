"""Builds the canonical structured document from a provider extraction.

The document reports what was found (elements, pages) and observations about
it; it does not decide how the document must be processed. Obligations,
admissible methods and their costs are the agentic core's planning policy, so
``obligations`` is always empty (the field stays in schema 1.1.0 for
compatibility and is deprecated).

Observation messages are in English by default and internationalized via
gettext (.po) files in the project locale directory.
"""

from __future__ import annotations

import hashlib
import json
import mimetypes
import re
from collections import Counter
from dataclasses import asdict
from functools import cache
from importlib.resources import files
from pathlib import Path
from typing import Any

from docstruct import __version__ as docstruct_version
from docstruct.geometry import OrientedBox
from docstruct.regions.grouping import CalloutGroupingOptions, CalloutItem, find_callout_groups
from docstruct.tables.ast import normalize_table_ast, rows_from_table_ast

from acessilia_toolbox.core.fingerprint import fingerprint_parameters
from acessilia_toolbox.core.normalization.extraction import ExtractionResult
from acessilia_toolbox.core.normalization.models import (
    BoundingBox,
    ExtractorRun,
    ManifestElement,
    ManifestSummary,
    Observation,
    PageDescriptor,
    ProcessingManifest,
    Provenance,
    SourceDocument,
)

LABEL_TO_TYPE = {
    "title": "title",
    "section_header": "heading",
    "heading": "heading",
    "text": "paragraph",
    "paragraph": "paragraph",
    "list_item": "list_item",
    "table": "table",
    "picture": "picture",
    "image": "picture",
    "formula": "formula",
    "equation": "formula",
    "code": "code",
    "caption": "caption",
    "footnote": "footnote",
    "page_header": "page_header",
    "page_footer": "page_footer",
    "checkbox_selected": "checkbox",
    "checkbox_unselected": "checkbox",
    "key_value_region": "key_value",
    "form": "form",
}

# Observation messages are manifest content; see the module docstring.
#: Element types that need processing: (need kind, observation message).
PROCESSING_NEED_BY_TYPE = {
    "picture": (
        "describe-image",
        "The image must receive a description or be marked as decorative.",
    ),
    "table": (
        "linearize-table",
        "The table must have headers and a verifiable reading order.",
    ),
    "formula": (
        "verbalize-formula",
        "The formula must have an accessible mathematical representation and verbalization.",
    ),
    "code": (
        "preserve-code-semantics",
        "The code block must preserve indentation, language, and literal reading.",
    ),
    "unknown": (
        "review-structure",
        "The unclassified element requires structural inspection.",
    ),
}


# The normalization profile is deliberate; dependency defaults may evolve.
CALLOUT_OPTIONS = CalloutGroupingOptions(
    min_group_size=3,
    min_indent_px=8.0,
    min_indent_ratio=0.015,
    max_vertical_gap=28.0,
    min_overlap_ratio=0.55,
    max_title_length=95,
    min_uppercase_ratio=0.55,
)
NORMALIZATION_VERSION = "callouts-top-left-v1"


@cache
def _default_callout_titles() -> frozenset[str]:
    resource = files("acessilia_toolbox.core.normalization").joinpath("callout-titles.json")
    return frozenset(json.loads(resource.read_text(encoding="utf-8")))


def normalization_versions() -> dict[str, str]:
    """Identity of the local normalizer for structural-result cache/provenance."""
    return {
        "toolbox.normalization": NORMALIZATION_VERSION,
        "toolbox.normalization.config": fingerprint_parameters({
            "callouts": asdict(CALLOUT_OPTIONS), "known_titles": sorted(_default_callout_titles()),
        }),
        "toolbox.docstruct": docstruct_version,
    }


def build_processing_manifest(
    source_path: Path,
    extraction: ExtractionResult,
    *,
    language: str = "pt-BR",
    known_titles: frozenset[str] | None = None,
) -> ProcessingManifest:
    """Build a validated structured document from a provider extraction."""
    source_path = source_path.resolve()
    digest = _sha256(source_path)
    extractor_name = str(extraction.configuration.get("extractor", "")).strip().lower()
    enable_callouts = extractor_name != "pymupdf"
    elements = _build_elements(
        extraction.document, enable_callouts=enable_callouts, known_titles=known_titles
    )
    pages = _build_pages(extraction.document, elements)
    title = _infer_title(source_path, elements)
    observations = _derive_observations(elements)
    element_types = dict(sorted(Counter(e.type for e in elements).items()))

    source = SourceDocument(
        document_id=f"doc-{digest[:16]}",
        filename=source_path.name,
        path=str(source_path),
        media_type=mimetypes.guess_type(source_path.name)[0]
        or "application/octet-stream",
        byte_size=source_path.stat().st_size,
        sha256=digest,
    )

    extractor = ExtractorRun(
        name=extraction.backend,
        version=extraction.version,
        started_at=extraction.started_at,
        completed_at=extraction.completed_at,
        duration_ms=extraction.duration_ms,
        configuration=extraction.configuration,
    )

    return ProcessingManifest(
        manifest_id=f"manifest-{digest[:16]}-r1",
        created_at=extraction.completed_at,
        source=source,
        extractor=extractor,
        title=title,
        language=language,
        pages=pages,
        elements=elements,
        observations=observations,
        summary=ManifestSummary(
            page_count=len(pages),
            element_count=len(elements),
            observation_count=len(observations),
            obligation_count=0,
            element_types=element_types,
        ),
    )


def _build_elements(
    document: Any, *, enable_callouts: bool = True, known_titles: frozenset[str] | None = None
) -> list[ManifestElement]:
    """Build the ManifestElement list from the provider document."""
    elements: list[ManifestElement] = []
    try:
        iterator = document.iterate_items(with_groups=True, traverse_pictures=False)
    except TypeError:
        iterator = document.iterate_items(with_groups=True)

    for reading_order, (item, tree_level) in enumerate(iterator, start=1):
        raw_label = _item_label(item)
        element_type = LABEL_TO_TYPE.get(raw_label, _fallback_type(item, raw_label))
        provenance = _provenance(item)
        page_number = provenance[0].page_number if provenance else None
        hierarchy_level = _hierarchy_level(item, element_type, tree_level)
        metadata = _safe_metadata(item, element_type=element_type)
        source_label = getattr(item, "raw_label", None)
        elements.append(
            ManifestElement(
                id=f"element-{reading_order:06d}",
                type=element_type,
                raw_label=(
                    source_label if isinstance(source_label, str) and source_label else raw_label
                ),
                reading_order=reading_order,
                hierarchy_level=hierarchy_level,
                text=_item_text(item, element_type),
                source_ref=_reference(getattr(item, "self_ref", None)),
                parent_ref=_reference(getattr(item, "parent", None)),
                page_number=page_number,
                confidence=_confidence(item),
                provenance=provenance,
                metadata=metadata,
            )
        )
    by_source_ref = {
        element.source_ref: element.id
        for element in elements
        if element.source_ref is not None
    }
    for element in elements:
        if element.parent_ref is not None:
            element.parent_id = by_source_ref.get(element.parent_ref)
    if enable_callouts:
        _normalize_callout_groups(
            elements, known_titles=known_titles,
            page_heights={
                page.page_number: page.height for page in _build_pages(document, elements)
            },
        )
    return elements


def _normalize_callout_groups(
    elements: list[ManifestElement], *, known_titles: frozenset[str] | None = None,
    page_heights: dict[int, float | None] | None = None,
) -> None:
    """Adapt manifest elements to docstruct's non-merging grouping profile."""
    if known_titles is None:
        known_titles = _default_callout_titles()
    items = [
        CalloutItem(
            id=element.id,
            type=element.type,
            text=element.text or "",
            reading_order=element.reading_order,
            page_number=element.page_number,
            bbox=_element_bbox(element, page_heights or {}),
            enumerated=bool(element.metadata.get("enumerated")),
            grouped=bool(element.metadata.get("callout_id")),
        )
        for element in elements
    ]
    by_id = {element.id: element for element in elements}
    for group in find_callout_groups(items, known_titles=known_titles, options=CALLOUT_OPTIONS):
        members = [by_id[item_id] for item_id in group.element_ids]
        title = members[0]
        _apply_callout_group(
            title, members, callout_id=f"callout-{group.kind}-{title.reading_order:06d}"
        )


def _apply_callout_group(
    title: ManifestElement,
    group: list[ManifestElement],
    *,
    callout_id: str,
) -> None:
    if title.type == "heading":
        original_type = title.type
        title.type = "paragraph"
        title.metadata["original_type"] = original_type
        title.metadata["demoted_from_heading"] = True
    title.metadata["is_callout_title"] = True
    title.metadata["callout_id"] = callout_id
    title.metadata["callout_role"] = "title"
    title.metadata["callout_type"] = "note"
    title.metadata["callout_title"] = title.text or ""

    for item in group[1:]:
        item.metadata["callout_id"] = callout_id
        item.metadata["callout_role"] = "content"
        item.metadata.setdefault("callout_type", "note")
        item.metadata.setdefault("callout_title", title.text or "")


def _element_bbox(
    element: ManifestElement, page_heights: dict[int, float | None],
) -> tuple[float, float, float, float] | None:
    # Provenance may span pages: only compare the box on this element's page.
    for provenance in element.provenance:
        if provenance.page_number != element.page_number or provenance.bbox is None:
            continue
        bbox = provenance.bbox
        return OrientedBox(
            bbox.left, bbox.top, bbox.right, bbox.bottom, bbox.coord_origin,
        ).top_left(page_heights.get(provenance.page_number))
    return None


def _build_pages(document: Any, elements: list[ManifestElement]) -> list[PageDescriptor]:
    by_page: dict[int, list[str]] = {}
    for element in elements:
        if element.page_number is not None:
            by_page.setdefault(element.page_number, []).append(element.id)

    pages: list[PageDescriptor] = []
    raw_pages = getattr(document, "pages", {}) or {}
    for page_number, page in sorted(raw_pages.items(), key=lambda pair: int(pair[0])):
        number = int(page_number)
        size = getattr(page, "size", None)
        pages.append(
            PageDescriptor(
                page_number=number,
                width=_optional_float(getattr(size, "width", None)),
                height=_optional_float(getattr(size, "height", None)),
                element_ids=by_page.get(number, []),
            )
        )

    if not pages:
        page_count = _page_count(document)
        for number in range(1, page_count + 1):
            pages.append(
                PageDescriptor(
                    page_number=number,
                    element_ids=by_page.get(number, []),
                )
            )

    return pages


def _derive_observations(elements: list[ManifestElement]) -> list[Observation]:
    observations: list[Observation] = []

    for element in elements:
        spec = PROCESSING_NEED_BY_TYPE.get(element.type)
        if spec is None:
            continue
        kind, message = spec
        suffix = element.id.removeprefix("element-")
        observations.append(
            Observation(
                id=f"observation-{kind}-{suffix}",
                kind=f"{element.type}-requires-processing",
                severity="warning" if element.type != "code" else "info",
                message=message,
                target_ids=[element.id],
                evidence={
                    "raw_label": element.raw_label,
                    "page_number": element.page_number,
                },
            )
        )

    heading_levels = [
        (element.id, element.hierarchy_level)
        for element in elements
        if element.type == "heading"
    ]
    previous = 0
    for element_id, level in heading_levels:
        if previous and level > previous + 1:
            suffix = element_id.removeprefix("element-")
            observations.append(
                Observation(
                    id=f"observation-heading-gap-{suffix}",
                    kind="heading-hierarchy-gap",
                    severity="error",
                    message=(
                        f"Heading hierarchy skips from level {previous} to level "
                        f"{level}."
                    ),
                    target_ids=[element_id],
                    evidence={"previous_level": previous, "current_level": level},
                )
            )
        previous = level
    return observations


def _item_label(item: Any) -> str:
    label = getattr(item, "label", None)
    if label is None:
        label = getattr(item, "name", None)
    value = getattr(label, "value", label)
    text = str(value or item.__class__.__name__).strip().lower()
    text = text.removeprefix("docitemlabel.").removeprefix("grouplabel.")
    return re.sub(r"[^a-z0-9]+", "_", text).strip("_") or "unknown"


def _fallback_type(item: Any, raw_label: str) -> str:
    class_name = item.__class__.__name__.lower()
    group_labels = {
        "list",
        "ordered_list",
        "chapter",
        "section",
        "sheet",
        "body",
        "unspecified",
    }
    name = getattr(item, "name", None)
    name_label = (
        re.sub(r"[^a-z0-9]+", "_", name.strip().lower()).strip("_")
        if isinstance(name, str)
        else ""
    )
    if "group" in class_name or raw_label in group_labels or name_label in group_labels:
        return "group"
    return "unknown"


def _item_text(item: Any, element_type: str) -> str | None:
    # Docling groups use `name` for structural labels such as "list" and
    # "section". Those names identify the group kind; they are not document
    # content. Keep the fallback for renderable item types that expose content
    # through `name`.
    attributes = ("text", "orig") if element_type == "group" else ("text", "orig", "name")
    for attribute in attributes:
        value = getattr(item, attribute, None)
        if isinstance(value, str) and value.strip():
            if element_type == "code":
                return value.replace("\r\n", "\n").replace("\r", "\n")
            cleaned = value.replace("\r\n", "\n").replace("\r", "\n")
            cleaned = re.sub(
                r"[\u0000-\u0008\u000b\u000c\u000e-\u001f]", "", cleaned
            )
            return cleaned.strip() or None
    return None


def _hierarchy_level(item: Any, element_type: str, tree_level: int) -> int:
    if element_type == "title":
        return 1
    if element_type == "heading":
        explicit = getattr(item, "level", None)
        if isinstance(explicit, int) and explicit >= 1:
            return explicit
        return max(1, int(tree_level))
    return max(0, int(tree_level))


def _provenance(item: Any) -> list[Provenance]:
    records: list[Provenance] = []
    for raw in getattr(item, "prov", None) or []:
        page_number = getattr(raw, "page_no", None)
        if not isinstance(page_number, int) or page_number < 1:
            continue
        bbox = _bbox(getattr(raw, "bbox", None))
        charspan = getattr(raw, "charspan", None)
        char_start = char_end = None
        if isinstance(charspan, (tuple, list)) and len(charspan) == 2:
            char_start, char_end = int(charspan[0]), int(charspan[1])
        records.append(
            Provenance(
                page_number=page_number,
                bbox=bbox,
                char_start=char_start,
                char_end=char_end,
            )
        )
    return records


def _bbox(raw: Any) -> BoundingBox | None:
    if raw is None:
        return None
    try:
        origin = getattr(getattr(raw, "coord_origin", None), "value", None)
        origin_text = str(origin or "UNKNOWN").upper()
        if origin_text not in {"TOPLEFT", "BOTTOMLEFT"}:
            origin_text = "UNKNOWN"
        return BoundingBox(
            left=float(raw.l),
            top=float(raw.t),
            right=float(raw.r),
            bottom=float(raw.b),
            coord_origin=origin_text,
        )
    except (AttributeError, TypeError, ValueError):
        return None


def _reference(raw: Any) -> str | None:
    if raw is None:
        return None
    value = getattr(raw, "cref", raw)
    if isinstance(value, dict):
        value = value.get("$ref") or value.get("cref")
    text = str(value).strip()
    return text or None


def _confidence(item: Any) -> float | None:
    for attribute in ("confidence", "score"):
        value = getattr(item, attribute, None)
        if isinstance(value, (int, float)) and 0 <= float(value) <= 1:
            return float(value)
    return None


def _safe_metadata(item: Any, *, element_type: str | None = None) -> dict[str, Any]:
    metadata: dict[str, Any] = {"docling_class": item.__class__.__name__}
    supplied = getattr(item, "normalization_metadata", None)
    if isinstance(supplied, dict):
        rotation = supplied.get("rotation_degrees")
        if type(rotation) is int and rotation in {0, 90, 180, 270}:
            metadata["rotation_degrees"] = rotation
        confidence_available = supplied.get("confidence_available")
        if isinstance(confidence_available, bool):
            metadata["confidence_available"] = confidence_available
    content_layer = getattr(item, "content_layer", None)
    if content_layer is not None:
        metadata["content_layer"] = str(getattr(content_layer, "value", content_layer))
    enumerated = getattr(item, "enumerated", None)
    if isinstance(enumerated, bool):
        metadata["enumerated"] = enumerated
    marker = getattr(item, "marker", None)
    if isinstance(marker, str) and marker:
        metadata["marker"] = marker

    if element_type == "table":
        table_ast = _extract_table_ast(item)
        if table_ast is not None:
            metadata["table_ast"] = table_ast
            rows = rows_from_table_ast(table_ast)
            if rows:
                metadata["table_row_count"] = len(rows)
                metadata["table_column_count"] = max((len(row) for row in rows), default=0)
            metadata["table_has_header"] = bool(table_ast.get("header"))
            metadata["table_linearization_hint"] = "docling-structured"
    return metadata


def _extract_table_ast(item: Any) -> dict[str, Any] | None:
    raw_candidates: list[Any] = []
    for attr_name in (
        "table_ast",
        "table",
        "table_data",
        "grid",
        "rows",
        "cells",
    ):
        value = getattr(item, attr_name, None)
        if value is not None:
            raw_candidates.append(value)

    for method_name in ("model_dump", "to_dict", "export_to_dict"):
        method = getattr(item, method_name, None)
        if not callable(method):
            continue
        try:
            payload = method()
        except TypeError:
            try:
                payload = method(mode="json")
            except Exception:
                continue
        except Exception:
            continue
        if isinstance(payload, dict):
            raw_candidates.append(payload)
            for nested_key in (
                "table_ast",
                "table",
                "table_data",
                "grid",
                "rows",
                "cells",
            ):
                nested = payload.get(nested_key)
                if nested is not None:
                    raw_candidates.append(nested)

    for candidate in raw_candidates:
        table_ast = normalize_table_ast(candidate)
        if table_ast is not None:
            return table_ast
    return None


def _infer_title(source_path: Path, elements: list[ManifestElement]) -> str:
    titles = [
        (element.text or "").strip()
        for element in elements
        if element.type == "title" and (element.text or "").strip()
    ]
    if titles:
        return titles[0]

    headings = [
        (element.text or "").strip()
        for element in elements
        if element.type == "heading" and (element.text or "").strip()
    ]
    if len(headings) >= 2 and _looks_like_chapter_heading(headings[0]):
        return f"{headings[0]} - {headings[1]}"
    if headings:
        return headings[0]
    return source_path.stem


def _looks_like_chapter_heading(text: str) -> bool:
    normalized = text.strip().upper()
    return bool(re.match(
        r"^(?:"
        r"CAP[ÍI]TULO|CAPITULO|CHAPTER|CHAPITRE|"
        r"KAPITEL|CAPÍTULO|CAPITOLO"
        r")\s+\d+",
        normalized,
    ))


def _page_count(document: Any) -> int:
    num_pages = getattr(document, "num_pages", None)
    if callable(num_pages):
        try:
            return max(0, int(num_pages()))
        except (TypeError, ValueError):
            pass
    return 0


def _optional_float(value: Any) -> float | None:
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    return result if result > 0 else None


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()
