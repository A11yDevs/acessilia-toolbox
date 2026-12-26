"""Publish the canonical-export@1 and @2 request, receipt and result schemas.

The request schema is generated from the composition's own ``ExportRequest`` DTO.
The receipt has no DTO: the composition returns canonical JSON bytes built from
plain dicts. Its hand-authored schema stays in ``schemas/`` and this script only
keeps the definitions it shares with the request in step. The result is the small
reference envelope of ``document.export.canonical@1``. Version 2 (DOCX and PDF/UA) follows the
same structure: its receipt is version 1's, with its own request and the recovery report.

Usage:
    python scripts/export_canonical_export_schemas.py            # rewrite
    python scripts/export_canonical_export_schemas.py --check    # exit 1 if stale
"""

from __future__ import annotations

import argparse
import copy
import json
import sys
from pathlib import Path
from typing import Any

from acessilia_toolbox.operations import canonical_render
from acessilia_toolbox.operations.canonical_export import (
    CONTRACT,
    MAX_RECEIPT_BYTES,
    MEDIA_TYPES,
    ExportRequest,
)
from acessilia_toolbox.providers.docstruct_export import SERVED_FORMATS

ROOT = Path(__file__).resolve().parents[1]
SCHEMAS = ROOT / "schemas"
REQUEST_PATH = SCHEMAS / "canonical-export-request@1.json"
RECEIPT_PATH = SCHEMAS / "canonical-export-receipt@1.json"
RESULT_PATH = SCHEMAS / "canonical-export-result@1.json"
RENDER_FORMATS = ("docx", "pdf_ua")
DIALECT = "https://json-schema.org/draft/2020-12/schema"


def _request_schema() -> dict[str, Any]:
    return {
        **ExportRequest.model_json_schema(),
        "$schema": DIALECT,
        "$id": "urn:a11y-devs:schema:canonical-export-request:1.2.0",
    }


def _receipt_schema(request: dict[str, Any]) -> dict[str, Any]:
    schema: dict[str, Any] = json.loads(RECEIPT_PATH.read_text(encoding="utf-8"))
    schema["$id"] = "urn:a11y-devs:schema:canonical-export-receipt:1.2.0"
    # The profile's filter, the object markers and the AST.
    schema["properties"]["transformations"].update(minItems=1, maxItems=3)
    schema["$defs"] = request["$defs"]
    return schema


def _reference(media_type: str, *, minimum: int, maximum: int | None = None) -> dict[str, Any]:
    size: dict[str, Any] = {"type": "integer", "minimum": minimum}
    if maximum is not None:
        size["maximum"] = maximum
    return {
        "type": "object",
        "additionalProperties": False,
        "required": ["artifact_id", "media_type", "size_bytes"],
        "properties": {
            "artifact_id": {"type": "string", "pattern": "^sha256:[0-9a-f]{64}$"},
            "media_type": {"const": media_type},
            "size_bytes": size,
        },
    }


def _result_schema(request: dict[str, Any]) -> dict[str, Any]:
    formats = sorted(SERVED_FORMATS)
    return {
        "title": "CanonicalExportResult",
        "description": (
            "References to the rendered file and to its receipt, both stored as artifacts. "
            "receipt.artifact_id is the evidence digest: the SHA-256 of the receipt bytes."
        ),
        "type": "object",
        "additionalProperties": False,
        "required": ["contract", "source", "format", "profile", "artifact", "receipt"],
        "properties": {
            "contract": {"const": CONTRACT},
            "source": {"$ref": "#/$defs/SourceBinding"},
            "format": {"enum": formats},
            "profile": {"enum": formats},
            "artifact": {"type": "object"},
            "receipt": _reference("application/json", minimum=1, maximum=MAX_RECEIPT_BYTES),
        },
        "oneOf": [
            {
                "properties": {
                    "format": {"const": name},
                    "profile": {"const": name},
                    "artifact": _reference(MEDIA_TYPES[name], minimum=0),
                }
            }
            for name in formats
        ],
        "$defs": {"SourceBinding": request["$defs"]["SourceBinding"]},
        "$schema": DIALECT,
        "$id": "urn:a11y-devs:schema:canonical-export-result:1.0.0",
    }


def _render_request_schema() -> dict[str, Any]:
    return {
        **canonical_render.RenderRequest.model_json_schema(),
        "allOf": [
            {
                "if": {"properties": {"format": {"const": "docx"}}},
                "then": {
                    "properties": {
                        "authorization": {
                            "properties": {
                                "recovery": {"properties": {"policy": {"const": "none"}}}
                            }
                        }
                    }
                },
            }
        ],
        "$schema": DIALECT,
        "$id": "urn:a11y-devs:schema:canonical-export-request:2.1.0",
    }


def _render_receipt_schema(receipt: dict[str, Any], request: dict[str, Any]) -> dict[str, Any]:
    schema = copy.deepcopy(receipt)
    schema["$id"] = "urn:a11y-devs:schema:canonical-export-receipt:2.1.0"
    schema["$defs"] = {
        **request["$defs"],
        "RecoveryReport": canonical_render.RecoveryReport.model_json_schema(),
    }
    properties = schema["properties"]
    properties["contract"] = {"const": canonical_render.CONTRACT}
    properties["authorization"] = {"$ref": "#/$defs/RenderAuthorization"}
    properties["format"] = {"enum": list(RENDER_FORMATS)}
    properties["artifact"]["properties"]["media_type"] = {
        "enum": [MEDIA_TYPES[name] for name in RENDER_FORMATS]
    }
    # The profile's filter, the object markers, the AST and, after a recovery, the
    # formulas shown as text.
    properties["transformations"].update(minItems=2, maxItems=4)
    properties["recovery"] = {"$ref": "#/$defs/RecoveryReport"}
    schema["required"].append("recovery")
    return schema


def _render_result_schema(request: dict[str, Any]) -> dict[str, Any]:
    maximum = canonical_render.MAX_RECEIPT_BYTES
    return {
        "title": "CanonicalRenderResult",
        "description": (
            "References to the rendered file and to its receipt, both stored as artifacts, "
            "and the formulas the file shows as text. receipt.artifact_id is the evidence "
            "digest: the SHA-256 of the receipt bytes."
        ),
        "type": "object",
        "additionalProperties": False,
        "required": [
            "contract", "source", "format", "profile", "recovery", "artifact", "receipt",
        ],
        "properties": {
            "contract": {"const": canonical_render.CONTRACT},
            "source": {"$ref": "#/$defs/SourceBinding"},
            "format": {"enum": list(RENDER_FORMATS)},
            "profile": {"enum": list(RENDER_FORMATS)},
            "recovery": {"$ref": "#/$defs/RecoveryReport"},
            "artifact": {"type": "object"},
            "receipt": _reference("application/json", minimum=1, maximum=maximum),
        },
        "oneOf": [
            {
                "properties": {
                    "format": {"const": name},
                    "profile": {"const": name},
                    "artifact": _reference(
                        MEDIA_TYPES[name],
                        minimum=1,
                        maximum=canonical_render.MAX_ARTIFACT_BYTES,
                    ),
                }
            }
            for name in RENDER_FORMATS
        ],
        "$defs": {
            "SourceBinding": request["$defs"]["SourceBinding"],
            "RecoveryReport": canonical_render.RecoveryReport.model_json_schema(),
        },
        "$schema": DIALECT,
        "$id": "urn:a11y-devs:schema:canonical-export-result:2.0.0",
    }


def outputs() -> dict[Path, str]:
    request = _request_schema()
    receipt = _receipt_schema(request)
    render_request = _render_request_schema()
    schemas = {
        REQUEST_PATH: request,
        RECEIPT_PATH: receipt,
        RESULT_PATH: _result_schema(request),
        SCHEMAS / "canonical-export-request@2.json": render_request,
        SCHEMAS / "canonical-export-receipt@2.json": _render_receipt_schema(
            receipt, render_request
        ),
        SCHEMAS / "canonical-export-result@2.json": _render_result_schema(render_request),
    }
    return {
        path: json.dumps(schema, indent=2, ensure_ascii=False) + "\n"
        for path, schema in schemas.items()
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args(argv)
    for path, content in outputs().items():
        if args.check:
            if not path.is_file() or path.read_text(encoding="utf-8") != content:
                print(f"stale: {path.relative_to(ROOT)}", file=sys.stderr)
                return 1
        else:
            path.write_text(content, encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
