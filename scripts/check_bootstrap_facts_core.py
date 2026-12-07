"""Focused offline differential with the Core consumer merged in PR 1104.

Run with Toolbox's locked environment, a separately prepared Core source tree and
the Core's SDK source/dependencies. This script never downloads or edits those
trees. Only this optional development script imports Core; the runtime does not.
"""

from __future__ import annotations

import argparse
import copy
import hashlib
import json
import sys
import tempfile
from collections import Counter
from contextlib import ExitStack
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

CORE_COMMIT = "bfeff85f5f78ed5e32cb54f799ab39b152d280f4"
CORE_BLOBS = {
    "manifest/builder.py": "cef883431e927f5d62b75809640af5e985f15938",
    "manifest/toolbox_bootstrap_facts.py": "76b951d63023047394040d4c0716399c2b60ccbe",
}
ROOT = Path(__file__).resolve().parents[1]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--core-source", type=Path, required=True)
    parser.add_argument("--sdk-source", type=Path, required=True)
    parser.add_argument("--core-dependencies", type=Path)
    args = parser.parse_args()
    for relative, expected in CORE_BLOBS.items():
        data = (args.core_source / "acessilia_core" / relative).read_bytes()
        actual = hashlib.sha1(b"blob " + str(len(data)).encode() + b"\0" + data).hexdigest()
        if actual != expected:
            parser.error(f"Core consumer differs from {CORE_COMMIT}: {relative}")
    sys.path[:0] = [str(ROOT / "src"), str(args.core_source), str(args.sdk_source)]
    if args.core_dependencies:
        sys.path.append(str(args.core_dependencies))

    from acessilia_core.manifest import builder
    from docstruct.fusion.payload import apply_page_routes

    from acessilia_toolbox.core.fingerprint import fingerprint_bytes
    from acessilia_toolbox.operations import bootstrap_facts as bf

    cases = json.loads((ROOT / "tests/fixtures/bootstrap_facts/positive.json").read_text())["cases"]
    now = datetime(2026, 12, 7, tzinfo=UTC)
    comparisons = []
    with tempfile.TemporaryDirectory(prefix="f1a-parity-") as temporary:
        source = Path(temporary) / "fixture.pdf"
        source.write_bytes(b"Synthetic source identity; no renderer or PDF parser is used.")

        def envelope(structure):
            return {
                "document": {
                    "manifest_id": "fixture-manifest",
                    "created_at": now.isoformat(),
                    "title": "Fixture",
                    "language": "en",
                    "source": {},
                    "extractor": {},
                    **copy.deepcopy(structure),
                    "observations": [],
                    "obligations": [],
                    "summary": {
                        "page_count": len(structure["pages"]),
                        "element_count": len(structure["elements"]),
                        "observation_count": 0,
                        "obligation_count": 0,
                        "element_types": dict(Counter(e["type"] for e in structure["elements"])),
                    },
                }
            }

        def build(value, *, refine, presentation=False):
            extraction = SimpleNamespace(
                document=copy.deepcopy(value),
                version="fixture-1",
                started_at=now,
                completed_at=now,
                duration_ms=0,
                configuration={"toolbox_provider": "fixture"},
            )
            return builder.build_processing_manifest(
                source,
                extraction,
                language="en",
                refine_reading_order=refine,
                presentation=presentation,
            )

        def compare(name, initial, *, refine, presentation=False, routing=False):
            baseline = build(initial, refine=refine, presentation=presentation)
            # Slide facts have to run AFTER all Core layout mutations. This is
            # a staged integration seam, not a claim that current Core calls it.
            structure = (
                {
                    "pages": [p.model_dump(mode="json") for p in baseline.pages],
                    "elements": [e.model_dump(mode="json") for e in baseline.elements],
                }
                if presentation
                else {k: copy.deepcopy(initial["document"][k]) for k in ("pages", "elements")}
            )
            request = bf.encode(
                {
                    "contract": bf.CONTRACT,
                    "context": {
                        "document_id": "fixture",
                        "revision": "r1",
                        "input_digest": bf.digest(structure),
                        "stage": "final-elements",
                        "page_routing": "complete" if routing else "not-requested",
                        "presentation": "complete" if presentation else "not-requested",
                    },
                    "refine_reading_order": refine,
                    "structure": structure,
                }
            )
            payload = bf.compose_bootstrap_facts(request)
            verified = bf.verify_bootstrap_facts(
                payload,
                request_payload=request,
                trusted_result_digest=fingerprint_bytes(payload),
            )
            supplied = copy.deepcopy(initial)
            supplied["document"].update(verified["document"])
            supplied["document"]["summary"] = baseline.summary.model_dump(mode="json")
            supplied["bootstrap_facts"] = verified["bootstrap_facts"]

            def forbidden(*args, **kwargs):
                raise AssertionError("Facts-present Core recomputed a retired bootstrap algorithm")

            with ExitStack() as guards:
                for symbol in (
                    "normalize_element_ids",
                    "order_reading_items",
                    "reading_role",
                    "find_heading_gaps",
                ):
                    guards.enter_context(patch.object(builder, symbol, forbidden))
                actual = build(supplied, refine=refine)
                checkpoint = actual.model_dump_json()
                restored = type(actual).model_validate_json(checkpoint)
                assert restored.model_dump(mode="json") == actual.model_dump(mode="json")
            assert actual.model_dump(mode="json") == baseline.model_dump(mode="json"), name
            comparisons.append(name)
            return baseline, payload, request

        for case in cases[:4]:
            compare(
                case["name"],
                envelope(case["structure"]),
                refine=case["refine"],
                routing=case["routing"] == "complete",
            )

        # Exercise the actual pinned Core slide splitter and presentation pass.
        split_structure = {
            "pages": [
                {"page_number": 1, "element_ids": ["cross-slide"]},
                {"page_number": 2, "element_ids": []},
            ],
            "elements": [
                {
                    "id": "cross-slide",
                    "type": "paragraph",
                    "raw_label": "text",
                    "hierarchy_level": 0,
                    "reading_order": 1,
                    "page_number": 1,
                    "text": "First slide\nSecond slide",
                    "provenance": [
                        {"page_number": 1, "char_start": 0, "char_end": 11},
                        {"page_number": 2, "char_start": 12, "char_end": 24},
                    ],
                }
            ],
        }
        baseline, _, _ = compare(
            "actual-slide-splitting", envelope(split_structure), refine=True, presentation=True
        )
        ids = {e.id for e in baseline.elements}
        assert "cross-slide" not in ids
        assert {"element-slide-0001-visual", "element-slide-0002-visual"} <= ids
        replaced_parts = {
            key for e in baseline.elements for key in e.metadata.get("replaced_element_ids", [])
        }
        assert {"cross-slide-part-1", "cross-slide-part-2"} <= replaced_parts

        # Exercise Docstruct's real routing without adopting a fused candidate.
        primary = envelope(cases[3]["structure"])
        primary["document"]["elements"][1]["id"] = "primary-page2"
        primary["document"]["pages"][1]["element_ids"] = ["primary-page2"]
        routed, replaced = apply_page_routes(
            primary,
            envelope(cases[3]["structure"]),
            [{"page_number": 2, "stats": {"route": "mineru"}}],
            secondary_provider="mineru",
        )
        assert replaced[2][0]["id"] == "primary-page2"
        assert routed["document"]["elements"][1]["id"] == "mineru-secondary-page2-heading"
        compare("actual-dual-page-routing", routed, refine=True, routing=True)
    print(f"Core {CORE_COMMIT}: {len(comparisons)} full-manifest differentials passed.")
    print("Compared ids, pages, order, content, metadata, observations, obligations and summary.")
    print("Actual slide and routing algorithms ran; facts-present retired calls were forbidden.")
    print(
        "No public extraction activation, network, live provider, or durable lifecycle exercised."
    )


if __name__ == "__main__":
    main()
