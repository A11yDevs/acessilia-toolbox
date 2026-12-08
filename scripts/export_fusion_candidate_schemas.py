"""Publish the fusion-candidate@1 request/result schemas.

The composition (``acessilia_toolbox.operations.fusion_candidate``, merged in
A11yDevs/acessilia-toolbox#266) is unchanged; this only publishes its
existing contract as the schemas for the new ``document.fusion.candidate@1``
capability. The request schema is generated from the composition's own
``FusionRequest`` DTO, like the text-batch schemas
(``export_text_batch_schemas.py``). The result has no DTO — the composition
returns canonical JSON bytes built from plain dicts, by design (see
docs/fusion-candidate-f1b.md) — so its schema is hand-authored here, reusing
the canonical ``PageDescriptor``/``ManifestElement`` definitions already
published in ``structured-document@1.json`` instead of duplicating them.

Usage:
    python scripts/export_fusion_candidate_schemas.py            # rewrite
    python scripts/export_fusion_candidate_schemas.py --check    # exit 1 if stale
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from acessilia_toolbox.operations.fusion_candidate import FusionRequest

ROOT = Path(__file__).resolve().parents[1]
SCHEMAS = ROOT / "schemas"
REQUEST_PATH = SCHEMAS / "fusion-candidate-request@1.json"
RESULT_PATH = SCHEMAS / "fusion-candidate-result@1.json"


def _request_schema() -> dict[str, Any]:
    return {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "$id": "urn:a11y-devs:schema:fusion-candidate-request:1.0.0",
        **FusionRequest.model_json_schema(),
    }


def _canonical_defs() -> dict[str, Any]:
    manifest = json.loads((SCHEMAS / "structured-document@1.json").read_text(encoding="utf-8"))
    defs = manifest["$defs"]
    return {
        "BoundingBox": defs["BoundingBox"],
        "Provenance": defs["Provenance"],
        "PageDescriptor": defs["PageDescriptor"],
        "ManifestElement": defs["ManifestElement"],
    }


def _result_schema() -> dict[str, Any]:
    defs = _canonical_defs()

    defs["SourceRef"] = {
        "type": "object",
        "additionalProperties": False,
        "required": ["provider", "digest"],
        "properties": {
            "provider": {"type": "string", "minLength": 1},
            "digest": {"type": "string", "pattern": "^sha256:[0-9a-f]{64}$"},
        },
    }
    defs["Binding"] = {
        "type": "object",
        "additionalProperties": False,
        "required": ["request_fingerprint", "sources_digest", "candidate_digest", "versions"],
        "properties": {
            "request_fingerprint": {"type": "string", "pattern": "^sha256:[0-9a-f]{64}$"},
            "sources_digest": {"type": "string", "pattern": "^sha256:[0-9a-f]{64}$"},
            "candidate_digest": {"type": "string", "pattern": "^sha256:[0-9a-f]{64}$"},
            "versions": {
                "type": "object",
                "additionalProperties": False,
                "required": ["composition", "docstruct"],
                "properties": {
                    "composition": {"type": "string", "minLength": 1},
                    "docstruct": {"type": "string", "minLength": 1},
                },
            },
        },
    }
    defs["Sources"] = {
        "type": "object",
        "additionalProperties": False,
        "required": ["primary", "secondary"],
        "properties": {
            "primary": {"$ref": "#/$defs/SourceRef"},
            "secondary": {"anyOf": [{"$ref": "#/$defs/SourceRef"}, {"type": "null"}]},
        },
    }
    defs["MonoDocument"] = {
        "type": "object",
        "additionalProperties": False,
        "required": ["pages", "elements"],
        "properties": {
            "pages": {"type": "array", "items": {"$ref": "#/$defs/PageDescriptor"}},
            "elements": {"type": "array", "items": {"$ref": "#/$defs/ManifestElement"}},
        },
    }
    defs["FusedElement"] = {
        "type": "object",
        "additionalProperties": False,
        "required": ["type", "text", "reading_order", "page", "page_number"],
        "properties": {
            "type": {"type": "string", "minLength": 1},
            "text": {"type": "string"},
            "reading_order": {"type": "integer", "minimum": 1},
            "page": {"type": "integer", "minimum": 0},
            "page_number": {"type": "integer", "minimum": 1},
        },
    }
    defs["FusedDocument"] = {
        "type": "object",
        "additionalProperties": False,
        "required": ["elements"],
        "properties": {
            "elements": {"type": "array", "items": {"$ref": "#/$defs/FusedElement"}},
        },
    }
    defs["EvidencePage"] = {
        "type": "object",
        "additionalProperties": False,
        "required": ["page_number", "stats"],
        "properties": {
            "page_number": {"type": "integer", "minimum": 1},
            # Docstruct's own per-page fusion statistics; an open shape by
            # design (see docs/fusion-candidate-f1b.md). This contract does
            # not own or constrain the fusion library's internal metrics.
            "stats": {"type": "object"},
        },
    }
    defs["MonoCandidate"] = {
        "type": "object",
        "additionalProperties": False,
        "required": ["status", "document", "fusion_stats", "fusion_evidence"],
        "properties": {
            "status": {"const": "single-source"},
            "document": {"$ref": "#/$defs/MonoDocument"},
            "fusion_stats": {"const": {}},
            "fusion_evidence": {
                "type": "object",
                "additionalProperties": False,
                "required": ["pages"],
                "properties": {"pages": {"const": []}},
            },
        },
    }
    defs["DualCandidate"] = {
        "type": "object",
        "additionalProperties": False,
        "required": ["status", "document", "fusion_stats", "fusion_evidence"],
        "properties": {
            "status": {"const": "fused"},
            "document": {"$ref": "#/$defs/FusedDocument"},
            # Docstruct's own aggregate fusion statistics; open shape, as above.
            "fusion_stats": {"type": "object"},
            "fusion_evidence": {
                "type": "object",
                "additionalProperties": False,
                "required": ["pages"],
                "properties": {
                    "pages": {"type": "array", "items": {"$ref": "#/$defs/EvidencePage"}},
                },
            },
        },
    }
    defs["MonoResult"] = {
        "type": "object",
        "additionalProperties": False,
        "required": ["contract", "binding", "mode", "sources", "candidate"],
        "properties": {
            "contract": {"const": "fusion-candidate@1"},
            "binding": {"$ref": "#/$defs/Binding"},
            "mode": {"const": "mono"},
            "sources": {
                "allOf": [
                    {"$ref": "#/$defs/Sources"},
                    {"properties": {"secondary": {"const": None}}},
                ],
            },
            "candidate": {"$ref": "#/$defs/MonoCandidate"},
        },
    }
    defs["DualResult"] = {
        "type": "object",
        "additionalProperties": False,
        "required": ["contract", "binding", "mode", "sources", "candidate"],
        "properties": {
            "contract": {"const": "fusion-candidate@1"},
            "binding": {"$ref": "#/$defs/Binding"},
            "mode": {"const": "dual"},
            "sources": {
                "allOf": [
                    {"$ref": "#/$defs/Sources"},
                    {"properties": {"secondary": {"$ref": "#/$defs/SourceRef"}}},
                ],
            },
            "candidate": {"$ref": "#/$defs/DualCandidate"},
        },
    }
    return {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "$id": "urn:a11y-devs:schema:fusion-candidate-result:1.0.0",
        "$comment": "Generated by scripts/export_fusion_candidate_schemas.py; do not edit by hand.",
        "title": "FusionCandidateResult",
        "description": (
            "fusion-candidate@1 result envelope (A11yDevs/acessilia-toolbox#266): "
            "a mono single-source candidate or a dual fused candidate, never both."
        ),
        "type": "object",
        "oneOf": [{"$ref": "#/$defs/MonoResult"}, {"$ref": "#/$defs/DualResult"}],
        "$defs": defs,
    }


def outputs() -> dict[Path, str]:
    return {
        REQUEST_PATH: json.dumps(_request_schema(), indent=2, ensure_ascii=False) + "\n",
        RESULT_PATH: json.dumps(_result_schema(), indent=2, ensure_ascii=False) + "\n",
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
