"""Publish the canonical-export@1 request, receipt and result schemas.

The request schema is generated from the composition's own ``ExportRequest`` DTO.
The receipt has no DTO: the composition returns canonical JSON bytes built from
plain dicts. Its hand-authored schema stays in ``schemas/`` and this script only
keeps the definitions it shares with the request in step. The result is the small
reference envelope of ``document.export.canonical@1``.

Usage:
    python scripts/export_canonical_export_schemas.py            # rewrite
    python scripts/export_canonical_export_schemas.py --check    # exit 1 if stale
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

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
DIALECT = "https://json-schema.org/draft/2020-12/schema"


def _request_schema() -> dict[str, Any]:
    return {
        **ExportRequest.model_json_schema(),
        "$schema": DIALECT,
        "$id": "urn:a11y-devs:schema:canonical-export-request:1.1.0",
    }


def _receipt_schema(request: dict[str, Any]) -> dict[str, Any]:
    schema: dict[str, Any] = json.loads(RECEIPT_PATH.read_text(encoding="utf-8"))
    schema["$id"] = "urn:a11y-devs:schema:canonical-export-receipt:1.1.0"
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


def outputs() -> dict[Path, str]:
    request = _request_schema()
    schemas = {
        REQUEST_PATH: request,
        RECEIPT_PATH: _receipt_schema(request),
        RESULT_PATH: _result_schema(request),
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
