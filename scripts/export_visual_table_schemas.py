"""Publish the visual-context and table-normalize request/result schemas.

All six are generated from the compositions' own discriminated Pydantic DTOs
(``acessilia_toolbox.operations.visual_context`` and ``.table_normalize``):
version 1 of each capability plus the version-2 table-normalize pair.

Usage:
    python scripts/export_visual_table_schemas.py            # rewrite
    python scripts/export_visual_table_schemas.py --check    # exit 1 if stale
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from acessilia_toolbox.operations.table_normalize import (
    TableNormalizeRequestAdapter,
    TableNormalizeResultAdapter,
    TableNormalizeV2RequestAdapter,
    TableNormalizeV2ResultAdapter,
)
from acessilia_toolbox.operations.visual_context import (
    VisualContextRequestAdapter,
    VisualContextResultAdapter,
)

ROOT = Path(__file__).resolve().parents[1]


def outputs() -> dict[Path, str]:
    files: dict[Path, str] = {}
    pairs: tuple[tuple[str, int, Any], ...] = (
        ("visual-context-request", 1, VisualContextRequestAdapter),
        ("visual-context-result", 1, VisualContextResultAdapter),
        ("table-normalize-request", 1, TableNormalizeRequestAdapter),
        ("table-normalize-result", 1, TableNormalizeResultAdapter),
        ("table-normalize-request", 2, TableNormalizeV2RequestAdapter),
        ("table-normalize-result", 2, TableNormalizeV2ResultAdapter),
    )
    for name, version, adapter in pairs:
        schema = {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "$id": f"urn:a11y-devs:schema:{name}:{version}.0.0",
            "type": "object",
            **adapter.json_schema(),
        }
        files[ROOT / "schemas" / f"{name}@{version}.json"] = (
            json.dumps(schema, indent=2, ensure_ascii=False) + "\n"
        )
    return files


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
