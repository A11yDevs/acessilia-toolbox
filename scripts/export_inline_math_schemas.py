"""Publish the version-1 inline-math request/result schemas (C-09, #1132).

Both schemas are generated from the capability's own Pydantic DTOs
(``acessilia_toolbox.operations.inline_math``), like the unicode-repair and
text-batch schemas, with the two shapes pydantic cannot express on its own:

- ``spans_by_page`` is keyed by page number, so its ``additionalProperties``
  value schema becomes ``patternProperties``, unknown keys are refused and at
  least one page is required (R6 section 5.2);
- ``binding.versions`` must carry the four components the cache identity binds
  (``docstruct``, ``docstruct_math``, ``pymupdf``, ``span_source_digest``), so
  their names are published as ``required`` keys (R6 section 5.3).

Usage:
    python scripts/export_inline_math_schemas.py            # rewrite
    python scripts/export_inline_math_schemas.py --check    # exit 1 if stale
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from acessilia_toolbox.operations.inline_math import (
    InlineMathParameters,
    InlineMathResult,
)

ROOT = Path(__file__).resolve().parents[1]
PAGE_KEY_PATTERN = "^[1-9]\\d*$"


def _page_map(schema: dict[str, Any]) -> None:
    """Key ``spans_by_page`` by page number, refusing any other key or none."""
    fixture = schema["properties"]["spans_by_page"]
    for branch in fixture.get("anyOf", [fixture]):
        page = branch.get("additionalProperties")
        if not isinstance(page, dict):
            continue
        branch.pop("additionalProperties")
        branch["patternProperties"] = {PAGE_KEY_PATTERN: page}
        branch["additionalProperties"] = False
        # The DTO refuses an empty map; the published contract must too.
        branch["minProperties"] = 1


def outputs() -> dict[Path, str]:
    files: dict[Path, str] = {}
    for name, model in (
        ("inline-math-request", InlineMathParameters),
        ("inline-math-result", InlineMathResult),
    ):
        schema = {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "$id": f"urn:a11y-devs:schema:{name}:1.0.0",
            **model.model_json_schema(),
        }
        if name == "inline-math-request":
            _page_map(schema)
        files[ROOT / "schemas" / f"{name}@1.json"] = (
            json.dumps(schema, indent=2, ensure_ascii=False) + "\n"
        )
    return files


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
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
