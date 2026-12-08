"""Publish the version-1 unicode-repair request/result schemas.

Both schemas are generated from the composition's own Pydantic DTOs
(``acessilia_toolbox.operations.unicode_repair``), like the text-batch
schemas (``export_text_batch_schemas.py``).

Usage:
    python scripts/export_unicode_repair_schemas.py            # rewrite
    python scripts/export_unicode_repair_schemas.py --check    # exit 1 if stale
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from acessilia_toolbox.operations.unicode_repair import UnicodeRepairRequest, UnicodeRepairResult

ROOT = Path(__file__).resolve().parents[1]


def outputs() -> dict[Path, str]:
    files = {}
    for name, model in (
        ("unicode-repair-request", UnicodeRepairRequest),
        ("unicode-repair-result", UnicodeRepairResult),
    ):
        schema = {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "$id": f"urn:a11y-devs:schema:{name}:1.0.0",
            **model.model_json_schema(),
        }
        files[ROOT / "schemas" / f"{name}@1.json"] = (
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
