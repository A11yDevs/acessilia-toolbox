"""Requests and drivers shared by the C-10 capability tests (A11yDevs/acessilia#1135)."""

from __future__ import annotations

import json
from copy import deepcopy
from pathlib import Path
from typing import Any

import jsonschema

from acessilia_toolbox.core.provider import ProviderDescriptor, ProviderRegistry
from acessilia_toolbox.providers import create_adapter

ROOT = Path(__file__).resolve().parents[2]

VISUAL = "document.visual.context"
TABLES = "document.table.normalize"
PROVIDERS = {VISUAL: "docstruct-visual", TABLES: "docstruct-tables"}
SCHEMAS = {VISUAL: "visual-context", TABLES: "table-normalize"}
OPERATIONS = {
    "analyze_ownership": VISUAL,
    "deduplicate_description": VISUAL,
    "check_formula_reading": VISUAL,
    "assess_garble": TABLES,
    "backfill_from_text": TABLES,
    "normalize_structured": TABLES,
    "compare_reread": TABLES,
}


def descriptor(capability: str) -> ProviderDescriptor:
    return ProviderRegistry.from_file(ROOT / "providers-config.yaml").resolve(
        capability, PROVIDERS[capability]
    )


def payload(body: Any) -> bytes:
    return json.dumps(body, ensure_ascii=False).encode("utf-8")


def schema(capability: str, kind: str) -> dict[str, Any]:
    path = ROOT / f"schemas/{SCHEMAS[capability]}-{kind}@1.json"
    return json.loads(path.read_text(encoding="utf-8"))


def execute_bytes(capability: str, data: bytes, **kwargs: Any):
    kwargs.setdefault("media_type", "application/json")
    return create_adapter(descriptor(capability)).execute(
        capability, data, filename="request.json", **kwargs
    )


def run(body: dict[str, Any]) -> dict[str, Any]:
    """Execute one valid request, holding both sides to the published schemas."""
    capability = OPERATIONS[body["operation"]]
    jsonschema.validate(body, schema(capability, "request"))
    document = execute_bytes(capability, payload(body)).document
    jsonschema.validate(document, schema(capability, "result"))
    return document


def flags(**overrides: Any) -> dict[str, Any]:
    return {
        "injected_picture": False,
        "has_slide_role": False,
        "enumerated": False,
        "furniture": False,
        "artifact_nature": None,
        "inspection_artifact_nature": None,
        **overrides,
    }


def element(
    element_id: str,
    element_type: str = "paragraph",
    text: str | None = None,
    *,
    page: int | None = 1,
    box: tuple[float, float, float, float] | None = None,
    origin: str = "TOPLEFT",
    raw_label: str | None = None,
    **metadata: Any,
) -> dict[str, Any]:
    bbox = None
    if box is not None:
        left, top, right, bottom = box
        bbox = {
            "page_number": page or 1,
            "left": left,
            "top": top,
            "right": right,
            "bottom": bottom,
            "coord_origin": origin,
        }
    return {
        "id": element_id,
        "type": element_type,
        "raw_label": element_type if raw_label is None else raw_label,
        "text": text,
        "page_number": page,
        "bbox": bbox,
        "metadata_flags": flags(**metadata),
    }


def ownership_request(
    elements: list[dict[str, Any]],
    *,
    pages: list[dict[str, Any]] | None = None,
    **media: Any,
) -> dict[str, Any]:
    return {
        "contract": "visual-context@1",
        "operation": "analyze_ownership",
        "media_facts": {
            "document_artifact": False,
            "scene_artifact": False,
            "artifact_nature": None,
            **media,
        },
        "pages": [{"page_number": 1, "width": 100, "height": 200}] if pages is None else pages,
        "elements": elements,
    }


def dedup_request(description: str = "A red square.", **overrides: Any) -> dict[str, Any]:
    return {
        "contract": "visual-context@1",
        "operation": "deduplicate_description",
        "description": description,
        "scene_text": [],
        "surrounding_text": [],
        "mentioned_elements": [],
        "described": True,
        "classified_as_logo": None,
        "collapse_repetition": False,
        **overrides,
    }


def table_request(operation: str, **fields: Any) -> dict[str, Any]:
    return {"contract": "table-normalize@1", "operation": operation, **fields}


def cell(text: str, **overrides: Any) -> dict[str, Any]:
    return {
        "text": text,
        "header": False,
        "scope": "none",
        "rowspan": 1,
        "colspan": 1,
        **overrides,
    }


def ast(*rows: list[str], **extra: Any) -> dict[str, Any]:
    return {"body": [{"cells": [{"text": text} for text in row]} for row in rows], **extra}


def structured_request(
    rows: list[list[dict[str, Any]]] | None = None,
    *,
    table_ast: dict[str, Any] | None = None,
    **overrides: Any,
) -> dict[str, Any]:
    body = table_request(
        "normalize_structured",
        id="t1",
        caption=None,
        notes=[],
        warnings=[],
        verify_linearizable=True,
    )
    if rows is not None:
        body["structured_rows"] = [{"cells": row} for row in rows]
    if table_ast is not None:
        body["table_ast"] = table_ast
    return {**body, **overrides}


_SAMPLES: dict[str, dict[str, Any]] = {
    "analyze_ownership": ownership_request(
        [
            element("pic", "picture", box=(0, 0, 100, 200)),
            element("t", text="ZECA", box=(10, 10, 20, 20)),
        ]
    ),
    "deduplicate_description": dedup_request(
        scene_text=["ZECA"], surrounding_text=["Some context"], mentioned_elements=["sign"]
    ),
    "check_formula_reading": {
        "contract": "visual-context@1",
        "operation": "check_formula_reading",
        "latex": r"x = y \tag{1}",
        "text_layer": "x = y (1)",
    },
    "assess_garble": table_request(
        "assess_garble",
        placeholder_text="Table detected",
        tables=[
            {
                "id": "t1",
                "text": "a|b\nc|d",
                "table_ast": ast(["a", "b"], metadata={"warnings": []}),
            }
        ],
    ),
    "backfill_from_text": table_request("backfill_from_text", id="t1", text="a|b\nc|d"),
    "normalize_structured": structured_request([[cell("A", header=True)], [cell("1")]]),
    "compare_reread": table_request(
        "compare_reread",
        id="t1",
        misread_ast=ast(["alpha", "beta"]),
        candidate_rows=[["alpha", "beta"]],
    ),
}


def sample(operation: str) -> dict[str, Any]:
    return deepcopy(_SAMPLES[operation])
