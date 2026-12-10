"""Publish the version-1 fusion-compare request/result schemas.

Both schemas are generated from the composition's own discriminated Pydantic
DTOs (``acessilia_toolbox.operations.fusion_compare``), like the
structure-repair and text-batch schemas.

Usage:
    python scripts/export_fusion_compare_schemas.py            # rewrite
    python scripts/export_fusion_compare_schemas.py --check    # exit 1 if stale
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from acessilia_toolbox.operations.fusion_compare import (
    FusionCompareRequestAdapter,
    FusionCompareResultAdapter,
)

ROOT = Path(__file__).resolve().parents[1]

#: The published error semantics of the contract (section 7, as amended in
#: A11yDevs/acessilia-toolbox#290: the 12 MiB ceiling is a transport-style
#: refusal, not a payload defect).
DESCRIPTIONS: dict[str, str] = {
    "fusion-compare-request": (
        "A request serialized above 12 MiB is refused with 413 upload_too_large and "
        "max_bytes in the details, like the sibling in-process capabilities; a request "
        "within that ceiling that is structurally or semantically invalid is 400 "
        "invalid_input with a stable reason."
    ),
    "fusion-compare-result": (
        "Every result is total: an output that violates this contract is 502 "
        "provider_output_invalid and a cancelled operation is 409 operation_cancelled; "
        "no partial result is published."
    ),
}


def outputs() -> dict[Path, str]:
    files: dict[Path, str] = {}
    pairs: tuple[tuple[str, Any], ...] = (
        ("fusion-compare-request", FusionCompareRequestAdapter),
        ("fusion-compare-result", FusionCompareResultAdapter),
    )
    for name, adapter in pairs:
        schema = {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "$id": f"urn:a11y-devs:schema:{name}:1.0.0",
            "type": "object",
            "description": DESCRIPTIONS[name],
            **adapter.json_schema(),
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
