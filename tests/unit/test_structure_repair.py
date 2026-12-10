"""Bounded structural repair through its published contract and real executor.

A11yDevs/acessilia#1119 (C-04 phase 1 of the accepted F2/F3 design for #804).
"""

from __future__ import annotations

import importlib.metadata
import importlib.util
import json
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import jsonschema
import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from acessilia_toolbox.api.app import create_app
from acessilia_toolbox.core.capability import CapabilityRegistry
from acessilia_toolbox.core.errors import (
    InvalidInputError,
    ProviderExecutionError,
    ProviderOutputInvalidError,
    ProviderTimeoutError,
    UnsupportedMediaTypeError,
    UploadTooLargeError,
)
from acessilia_toolbox.core.provider import ProviderDescriptor, ProviderRegistry
from acessilia_toolbox.operations import structure_repair as ops
from acessilia_toolbox.operations.structure_repair import (
    MAX_BLOCKS,
    MAX_REQUEST_BYTES,
    StructureRepairRequestAdapter,
    StructureRepairResultAdapter,
    repair_structure,
)
from acessilia_toolbox.providers import create_adapter, docstruct_structure
from acessilia_toolbox.providers.docstruct_structure import (
    CAPABILITY,
    DocstructStructureProvider,
)

ROOT = Path(__file__).resolve().parents[2]


def descriptor() -> ProviderDescriptor:
    return ProviderRegistry.from_file(ROOT / "providers-config.yaml").resolve(
        CAPABILITY, "docstruct-structure"
    )


def payload(body: dict[str, Any]) -> bytes:
    return json.dumps(body, ensure_ascii=False).encode("utf-8")


def execute(data: bytes, **kwargs: Any):
    return DocstructStructureProvider(descriptor()).execute(
        CAPABILITY, data, filename="structure.json", media_type="application/json", **kwargs
    )


def box(left: float, top: float, right: float, bottom: float) -> dict[str, Any]:
    return {"left": left, "top": top, "right": right, "bottom": bottom, "coord_origin": "TOPLEFT"}


def block(
    block_id: str,
    text: str,
    *,
    block_type: str = "paragraph",
    role: str | None = None,
    bbox: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {"id": block_id, "type": block_type, "role": role, "text": text, "bbox": bbox}


def _request_schema() -> dict[str, Any]:
    path = ROOT / "schemas/structure-repair-request@1.json"
    return json.loads(path.read_text(encoding="utf-8"))


def _result_schema() -> dict[str, Any]:
    return json.loads((ROOT / "schemas/structure-repair-result@1.json").read_text(encoding="utf-8"))


# --- repair_headings and detect_heading_gaps --------------------------------


def test_repair_headings_clamps_gaps_and_demotes_secondary_title():
    req = {
        "contract": "structure-repair@1",
        "operation": "repair_headings",
        "dry_run": False,
        "headings": [
            {"id": "t1", "type": "title", "hierarchy_level": 1},
            {"id": "h2", "type": "heading", "hierarchy_level": 4},
            {"id": "t2", "type": "title", "hierarchy_level": 1},
            {"id": "h4", "type": "heading", "hierarchy_level": 3},
        ],
    }
    jsonschema.validate(req, _request_schema())
    result = execute(payload(req)).document
    jsonschema.validate(result, _result_schema())

    assert result["operation"] == "repair_headings"
    assert result["dry_run"] is False
    assert result["changed"] is True
    assert result["gaps_before"] == [
        {"element_id": "h2", "previous_level": 1, "current_level": 4},
        {"element_id": "t2", "previous_level": 4, "current_level": 1},
        {"element_id": "h4", "previous_level": 1, "current_level": 3},
    ]
    assert result["updates"] == [
        {"id": "t1", "new_level": 1, "demote_title_to_heading": False, "changed": False},
        {"id": "h2", "new_level": 2, "demote_title_to_heading": False, "changed": True},
        {"id": "t2", "new_level": 2, "demote_title_to_heading": True, "changed": True},
        {"id": "h4", "new_level": 3, "demote_title_to_heading": False, "changed": False},
    ]


def test_repair_headings_valid_hierarchy_and_empty_input_are_no_ops():
    clean = {
        "contract": "structure-repair@1",
        "operation": "repair_headings",
        "dry_run": False,
        "headings": [
            {"id": "t1", "type": "title", "hierarchy_level": 1},
            {"id": "h1", "type": "heading", "hierarchy_level": 2},
            {"id": "h2", "type": "heading", "hierarchy_level": 3},
        ],
    }
    res = execute(payload(clean)).document
    assert res["changed"] is False
    assert res["gaps_before"] == []
    assert all(not u["changed"] for u in res["updates"])

    empty = {
        "contract": "structure-repair@1",
        "operation": "repair_headings",
        "dry_run": True,
        "headings": [],
    }
    res_empty = execute(payload(empty)).document
    assert res_empty["changed"] is False
    assert res_empty["updates"] == []
    assert res_empty["gaps_before"] == []


def test_detect_heading_gaps_treats_title_as_effective_level_one():
    req = {
        "contract": "structure-repair@1",
        "operation": "detect_heading_gaps",
        "dry_run": True,
        "headings": [
            {"id": "t1", "type": "title", "hierarchy_level": 0},
            {"id": "h1", "type": "heading", "hierarchy_level": 4},
        ],
    }
    jsonschema.validate(req, _request_schema())
    result = execute(payload(req)).document
    jsonschema.validate(result, _result_schema())

    assert result["changed"] is True
    assert result["heading_gaps"] == [{"element_id": "h1", "previous_level": 1, "current_level": 4}]

    clean_req = {**req, "headings": [{"id": "t1", "type": "title", "hierarchy_level": 0}]}
    clean = execute(payload(clean_req)).document
    assert clean["changed"] is False
    assert clean["heading_gaps"] == []


# --- extract_line_numbers ---------------------------------------------------


def test_extract_line_numbers_pulls_arithmetic_marginal_numbers():
    verse_text = (
        "When forty winters shall besiege thy brow and dig deep trenches in thy beauty's field 5\n"
        "Thy youth's proud livery so gazed on now will be a totter'd weed of small worth held 10\n"
        "Then being asked where all thy beauty lies where all the treasure of thy lusty days 15"
    )
    req = {
        "contract": "structure-repair@1",
        "operation": "extract_line_numbers",
        "dry_run": False,
        "blocks": [
            block("b1", verse_text, bbox=box(0.1, 0.1, 0.9, 0.4)),
            block("b2", "Short prose without marginal numbering."),
        ],
    }
    jsonschema.validate(req, _request_schema())
    result = execute(payload(req)).document
    jsonschema.validate(result, _result_schema())

    assert result["changed"] is True
    by_id = {item["id"]: item for item in result["results"]}
    assert by_id["b1"]["changed"] is True
    assert by_id["b1"]["line_numbers"] == ["5", "10", "15"]
    assert " 5" not in by_id["b1"]["text"]
    assert " 15" not in by_id["b1"]["text"]
    assert by_id["b2"]["changed"] is False
    assert by_id["b2"]["line_numbers"] == []
    assert by_id["b2"]["text"] == "Short prose without marginal numbering."


# --- chunk_verse (including split_box_rows) ---------------------------------


def test_chunk_verse_splits_records_with_proportional_bboxes():
    records_text = "\n".join(
        f"Chapter {i}: Detailed table of contents entry title ...... {i * 10}" for i in range(1, 12)
    )
    req = {
        "contract": "structure-repair@1",
        "operation": "chunk_verse",
        "dry_run": False,
        "max_chars": 200,
        "kind": "records",
        "blocks": [
            block("toc", records_text, bbox=box(0.1, 0.2, 0.9, 0.8)),
            block("prose", "A single short paragraph."),
        ],
    }
    jsonschema.validate(req, _request_schema())
    result = execute(payload(req)).document
    jsonschema.validate(result, _result_schema())

    assert result["changed"] is True
    assert len(result["splits"]) == 1
    [split] = result["splits"]
    assert split["id"] == "toc"
    assert len(split["chunks"]) >= 2
    assert sum(chunk["line_count"] for chunk in split["chunks"]) == 11
    # split_box_rows partitions [0.2, 0.8] proportionally across chunks.
    assert split["chunks"][0]["bbox"][0] == pytest.approx(0.1)
    assert split["chunks"][0]["bbox"][1] == pytest.approx(0.2)
    assert split["chunks"][0]["bbox"][2] == pytest.approx(0.9)
    assert split["chunks"][-1]["bbox"][3] == pytest.approx(0.8)
    for left, right in zip(split["chunks"], split["chunks"][1:], strict=False):
        assert left["bbox"][3] == pytest.approx(right["bbox"][1])


def test_chunk_verse_respects_kind_records_vs_all_and_none_bbox():
    poem = "\n".join(
        [
            "In Xanadu did Kubla Khan a stately pleasure dome decree",
            "Where Alph the sacred river ran through caverns measureless",
            "Down to a sunless sea so twice five miles of fertile ground",
            "With walls and towers were girdled round and there were gardens",
            "Bright with sinuous rills where blossomed many an incense tree",
            "And here were forests ancient as the hills enfolding sunny spots",
        ]
    )
    records_req = {
        "contract": "structure-repair@1",
        "operation": "chunk_verse",
        "dry_run": False,
        "max_chars": 150,
        "kind": "records",
        "blocks": [block("poem", poem, bbox=None)],
    }
    assert execute(payload(records_req)).document["changed"] is False
    assert execute(payload(records_req)).document["splits"] == []

    all_req = {**records_req, "kind": "all"}
    all_res = execute(payload(all_req)).document
    assert all_res["changed"] is True
    assert len(all_res["splits"]) == 1
    assert all(chunk["bbox"] is None for chunk in all_res["splits"][0]["chunks"])


# --- join_tail and atomic target_ids validation -----------------------------


def test_join_tail_joins_top_page_number_and_skips_bottom_with_keep():
    req = {
        "contract": "structure-repair@1",
        "operation": "join_tail",
        "dry_run": False,
        "position_mode": "auto",
        "mode": "end",
        "max_len": 50,
        "k": 3,
        "bot": "keep",
        "pages": [
            {
                "page_number": 1,
                "target_ids": ["p1-h", "p1-n"],
                "blocks": [
                    block(
                        "p1-body",
                        "A long body paragraph that does not fit in the short tail." * 2,
                    ),
                    block("p1-h", "Running Header", block_type="page_header", role="header"),
                    block(
                        "p1-n",
                        "12",
                        block_type="page_number",
                        role="page_number",
                        bbox=box(0.8, 0.05, 0.9, 0.08),
                    ),
                ],
            },
            {
                "page_number": 2,
                "target_ids": ["p2-h", "p2-n"],
                "blocks": [
                    block(
                        "p2-body",
                        "Another long body paragraph that exceeds max_len easily." * 2,
                    ),
                    block("p2-h", "Running Header", block_type="page_header", role="header"),
                    block(
                        "p2-n",
                        "13",
                        block_type="page_number",
                        role="page_number",
                        bbox=box(0.8, 0.92, 0.9, 0.96),
                    ),
                ],
            },
        ],
    }
    jsonschema.validate(req, _request_schema())
    result = execute(payload(req)).document
    jsonschema.validate(result, _result_schema())

    assert result["changed"] is True
    p1, p2 = result["page_plans"]
    assert p1 == {
        "page_number": 1,
        "position": "top",
        "changed": True,
        "survivor_id": "p1-h",
        "removed_ids": ["p1-n"],
        "joined_text": "Running Header 12",
        "before_count": 3,
        "after_count": 2,
    }
    assert p2 == {
        "page_number": 2,
        "position": "bot",
        "changed": False,
        "survivor_id": None,
        "removed_ids": [],
        "joined_text": None,
        "before_count": 3,
        "after_count": 3,
    }


def test_join_tail_position_mode_none_uses_mode_any():
    req = {
        "contract": "structure-repair@1",
        "operation": "join_tail",
        "dry_run": False,
        "position_mode": "none",
        "mode": "any",
        "max_len": 50,
        "k": 3,
        "bot": "keep",
        "pages": [
            {
                "page_number": 1,
                "target_ids": ["f1", "f2"],
                "blocks": [
                    block("body", "Long body text that stays outside the short trailing tail." * 2),
                    block("f1", "Short note A"),
                    block("f2", "Short note B"),
                ],
            }
        ],
    }
    result = execute(payload(req)).document
    assert result["changed"] is True
    assert result["page_plans"][0]["position"] is None
    assert result["page_plans"][0]["survivor_id"] == "f1"
    assert result["page_plans"][0]["removed_ids"] == ["f2"]
    assert result["page_plans"][0]["joined_text"] == "Short note A Short note B"


def test_join_tail_atomic_target_mismatch_fails_without_partial_effect():
    # Page 1 is valid; page 2 would remove "p2-n" which is NOT in target_ids.
    # The whole call must fail atomically with InvalidInputError and no partial plan.
    req = {
        "contract": "structure-repair@1",
        "operation": "join_tail",
        "dry_run": False,
        "position_mode": "none",
        "mode": "end",
        "max_len": 50,
        "k": 3,
        "bot": "keep",
        "pages": [
            {
                "page_number": 1,
                "target_ids": ["p1-h", "p1-n"],
                "blocks": [
                    block("p1-body", "Long body paragraph on page one well beyond max_len." * 2),
                    block("p1-h", "Header One"),
                    block("p1-n", "1"),
                ],
            },
            {
                "page_number": 2,
                "target_ids": ["p2-h"],
                "blocks": [
                    block("p2-body", "Long body paragraph on page two well beyond max_len." * 2),
                    block("p2-h", "Header Two"),
                    block("p2-n", "2"),
                ],
            },
        ],
    }
    with pytest.raises(InvalidInputError) as exc_info:
        execute(payload(req))
    assert exc_info.value.http_status == 400
    assert exc_info.value.code == "invalid_input"
    assert exc_info.value.details == {
        "reason": "tailjoin_target_mismatch",
        "page_number": 2,
        "survivor_id": "p2-h",
        "removed_ids": ["p2-n"],
        "unexpected_removed_ids": ["p2-n"],
    }


def test_join_tail_atomic_survivor_outside_target_ids_fails_without_partial_effect():
    # Page 1 is valid. On page 2 every removed id ("p2-n") is in target_ids, but the
    # survivor ("p2-h") is not: the whole call must fail atomically with the same
    # typed mismatch and no partial plan (parity with Core's _plan_page_tailjoin).
    req = {
        "contract": "structure-repair@1",
        "operation": "join_tail",
        "dry_run": False,
        "position_mode": "none",
        "mode": "end",
        "max_len": 50,
        "k": 3,
        "bot": "keep",
        "pages": [
            {
                "page_number": 1,
                "target_ids": ["p1-h", "p1-n"],
                "blocks": [
                    block("p1-body", "Long body paragraph on page one well beyond max_len." * 2),
                    block("p1-h", "Header One"),
                    block("p1-n", "1"),
                ],
            },
            {
                "page_number": 2,
                "target_ids": ["p2-n"],
                "blocks": [
                    block("p2-body", "Long body paragraph on page two well beyond max_len." * 2),
                    block("p2-h", "Header Two"),
                    block("p2-n", "2"),
                ],
            },
        ],
    }
    with pytest.raises(InvalidInputError) as exc_info:
        execute(payload(req))
    assert exc_info.value.http_status == 400
    assert exc_info.value.code == "invalid_input"
    assert exc_info.value.details == {
        "reason": "tailjoin_target_mismatch",
        "page_number": 2,
        "survivor_id": "p2-h",
        "removed_ids": ["p2-n"],
        "unexpected_removed_ids": [],
        "unexpected_survivor_id": "p2-h",
    }


# --- xycut_order and permutation invariant ----------------------------------


def test_xycut_order_reorders_two_columns_as_exact_permutation():
    req = {
        "contract": "structure-repair@1",
        "operation": "xycut_order",
        "dry_run": False,
        "pages": [
            {
                "page_number": 1,
                "items": [
                    # Interleaved left/right column boxes in wrong reading order.
                    {"id": "r1", "bbox": [0.55, 0.10, 0.95, 0.30]},
                    {"id": "l1", "bbox": [0.05, 0.10, 0.45, 0.30]},
                    {"id": "r2", "bbox": [0.55, 0.40, 0.95, 0.60]},
                    {"id": "l2", "bbox": [0.05, 0.40, 0.45, 0.60]},
                ],
            },
            {
                "page_number": 2,
                "items": [
                    {"id": "only", "bbox": [0.1, 0.1, 0.9, 0.2]},
                ],
            },
        ],
    }
    jsonschema.validate(req, _request_schema())
    result = execute(payload(req)).document
    jsonschema.validate(result, _result_schema())

    assert result["changed"] is True
    p1, p2 = result["page_orders"]
    assert p1["page_number"] == 1
    assert p1["changed"] is True
    assert p1["ordered_ids"] == ["l1", "l2", "r1", "r2"]
    assert sorted(p1["ordered_ids"]) == sorted(["r1", "l1", "r2", "l2"])
    assert p2 == {"page_number": 2, "changed": False, "ordered_ids": ["only"]}


def test_xycut_order_non_permutation_from_engine_is_rejected_with_502(monkeypatch):
    monkeypatch.setattr(ops, "ds_xycut_order", lambda boxes: [0, 0])
    req = {
        "contract": "structure-repair@1",
        "operation": "xycut_order",
        "dry_run": False,
        "pages": [
            {
                "page_number": 1,
                "items": [
                    {"id": "a", "bbox": [0.0, 0.0, 0.4, 0.4]},
                    {"id": "b", "bbox": [0.6, 0.0, 1.0, 0.4]},
                ],
            }
        ],
    }
    with pytest.raises(ProviderOutputInvalidError) as exc_info:
        execute(payload(req))
    assert exc_info.value.http_status == 502
    assert exc_info.value.code == "provider_output_invalid"


# --- dry_run parity, immutability and DTO round-trip ------------------------


@pytest.mark.parametrize(
    "base_request",
    [
        {
            "contract": "structure-repair@1",
            "operation": "repair_headings",
            "headings": [
                {"id": "t1", "type": "title", "hierarchy_level": 1},
                {"id": "h1", "type": "heading", "hierarchy_level": 4},
            ],
        },
        {
            "contract": "structure-repair@1",
            "operation": "extract_line_numbers",
            "blocks": [block("b1", "short text")],
        },
        {
            "contract": "structure-repair@1",
            "operation": "chunk_verse",
            "max_chars": 200,
            "kind": "all",
            "blocks": [block("b1", "a\nb\nc")],
        },
        {
            "contract": "structure-repair@1",
            "operation": "join_tail",
            "position_mode": "none",
            "mode": "end",
            "max_len": 50,
            "k": 3,
            "bot": "keep",
            "pages": [
                {
                    "page_number": 1,
                    "target_ids": ["h", "n"],
                    "blocks": [
                        block("body", "Long body text beyond fifty characters in length." * 2),
                        block("h", "Header"),
                        block("n", "4"),
                    ],
                }
            ],
        },
        {
            "contract": "structure-repair@1",
            "operation": "xycut_order",
            "pages": [
                {
                    "page_number": 1,
                    "items": [
                        {"id": "r1", "bbox": [0.55, 0.1, 0.95, 0.3]},
                        {"id": "l1", "bbox": [0.05, 0.1, 0.45, 0.3]},
                    ],
                }
            ],
        },
        {
            "contract": "structure-repair@1",
            "operation": "detect_heading_gaps",
            "headings": [
                {"id": "t1", "type": "title", "hierarchy_level": 1},
                {"id": "h1", "type": "heading", "hierarchy_level": 4},
            ],
        },
    ],
    ids=lambda r: r["operation"],
)
def test_dry_run_uses_same_engine_without_side_effects_and_round_trips(base_request):
    req_dry = StructureRepairRequestAdapter.validate_python({**base_request, "dry_run": True})
    req_apply = StructureRepairRequestAdapter.validate_python({**base_request, "dry_run": False})

    before_dry = req_dry.model_dump()
    res_dry = repair_structure(req_dry)
    res_apply = repair_structure(req_apply)
    assert req_dry.model_dump() == before_dry

    dumped_dry = res_dry.model_dump(mode="json")
    dumped_apply = res_apply.model_dump(mode="json")
    assert dumped_dry["dry_run"] is True
    assert dumped_apply["dry_run"] is False
    # Fingerprint distinguishes dry_run; discriminated payload and changed match identically.
    assert (
        dumped_dry["binding"]["request_fingerprint"]
        != (dumped_apply["binding"]["request_fingerprint"])
    )
    payload_dry = {k: v for k, v in dumped_dry.items() if k not in ("dry_run", "binding")}
    payload_apply = {k: v for k, v in dumped_apply.items() if k not in ("dry_run", "binding")}
    assert payload_dry == payload_apply

    # Strict DTO round-trip for both request and result.
    assert StructureRepairResultAdapter.validate_json(res_dry.model_dump_json()) == res_dry
    assert StructureRepairResultAdapter.validate_json(res_apply.model_dump_json()) == res_apply


# --- invalid input, finite numbers, limits and errors -----------------------


@pytest.mark.parametrize(
    "data",
    [
        b"{}",
        b"[]",
        b'{"operation":',
        b"\xff",
        # Wrong contract version
        b'{"contract":"structure-repair@2","operation":"repair_headings","dry_run":true,"headings":[]}',
        # Unknown operation
        b'{"contract":"structure-repair@1","operation":"skeleton_order","dry_run":true}',
        # Additional property forbidden
        b'{"contract":"structure-repair@1","operation":"repair_headings","dry_run":true,"headings":[],"extra":1}',
        # Duplicate JSON key
        b'{"contract":"structure-repair@1","operation":"repair_headings","dry_run":true,"dry_run":false,"headings":[]}',
        # Non-finite JSON constant (NaN / Infinity)
        b'{"contract":"structure-repair@1","operation":"xycut_order","dry_run":true,"pages":[{"page_number":1,"items":[{"id":"a","bbox":[NaN,0,1,1]}]}]}',
        b'{"contract":"structure-repair@1","operation":"xycut_order","dry_run":true,"pages":[{"page_number":1,"items":[{"id":"a","bbox":[Infinity,0,1,1]}]}]}',
        # Duplicate heading ids
        b'{"contract":"structure-repair@1","operation":"repair_headings","dry_run":true,"headings":[{"id":"h1","type":"heading","hierarchy_level":1},{"id":"h1","type":"heading","hierarchy_level":2}]}',
        # Duplicate page_number
        b'{"contract":"structure-repair@1","operation":"xycut_order","dry_run":true,"pages":[{"page_number":1,"items":[]},{"page_number":1,"items":[]}]}',
        # Bool passed for int hierarchy_level (strict mode)
        b'{"contract":"structure-repair@1","operation":"repair_headings","dry_run":true,"headings":[{"id":"h1","type":"heading","hierarchy_level":true}]}',
        # Unpaired UTF-16 surrogate
        b'{"contract":"structure-repair@1","operation":"extract_line_numbers","dry_run":true,"blocks":[{"id":"b1","type":"paragraph","text":"\\ud800"}]}',
    ],
)
def test_invalid_requests_fail_before_the_algorithm(monkeypatch, data):
    algorithm = Mock()
    monkeypatch.setattr(docstruct_structure, "repair_structure", algorithm)
    with pytest.raises(InvalidInputError):
        execute(data)
    algorithm.assert_not_called()


def test_python_non_finite_floats_are_rejected_by_strict_dto():
    with pytest.raises(ValidationError):
        StructureRepairRequestAdapter.validate_python(
            {
                "contract": "structure-repair@1",
                "operation": "xycut_order",
                "dry_run": True,
                "pages": [
                    {
                        "page_number": 1,
                        "items": [{"id": "a", "bbox": [float("inf"), 0.0, 1.0, 1.0]}],
                    }
                ],
            }
        )


def test_block_and_byte_limits_are_enforced():
    headings = [{"id": f"h{i}", "type": "heading", "hierarchy_level": 2} for i in range(MAX_BLOCKS)]
    ok = execute(
        payload(
            {
                "contract": "structure-repair@1",
                "operation": "detect_heading_gaps",
                "dry_run": True,
                "headings": headings,
            }
        )
    ).document
    assert ok["operation"] == "detect_heading_gaps"

    headings.append({"id": "overflow", "type": "heading", "hierarchy_level": 2})
    with pytest.raises(InvalidInputError):
        execute(
            payload(
                {
                    "contract": "structure-repair@1",
                    "operation": "detect_heading_gaps",
                    "dry_run": True,
                    "headings": headings,
                }
            )
        )

    # Multi-page aggregate limit across pages (2,500 + 2,501 > 5,000).
    with pytest.raises(InvalidInputError):
        execute(
            payload(
                {
                    "contract": "structure-repair@1",
                    "operation": "xycut_order",
                    "dry_run": True,
                    "pages": [
                        {
                            "page_number": 1,
                            "items": [
                                {"id": f"a{i}", "bbox": [0.0, 0.0, 0.5, 0.5]} for i in range(2500)
                            ],
                        },
                        {
                            "page_number": 2,
                            "items": [
                                {"id": f"b{i}", "bbox": [0.0, 0.0, 0.5, 0.5]} for i in range(2501)
                            ],
                        },
                    ],
                }
            )
        )

    # 8 MiB serialized payload limit.
    oversized = payload(
        {
            "contract": "structure-repair@1",
            "operation": "extract_line_numbers",
            "dry_run": True,
            "blocks": [block("big", "a" * MAX_REQUEST_BYTES)],
        }
    )
    with pytest.raises(UploadTooLargeError) as exc_info:
        execute(oversized)
    assert exc_info.value.http_status == 413


def test_parameters_media_type_and_version_errors():
    valid = payload(
        {
            "contract": "structure-repair@1",
            "operation": "repair_headings",
            "dry_run": True,
            "headings": [],
        }
    )
    with pytest.raises(InvalidInputError):
        execute(valid, parameters={"extra": True})
    with pytest.raises(ProviderExecutionError):
        execute(valid, capability_version=2)
    provider = DocstructStructureProvider(descriptor())
    with pytest.raises(ProviderExecutionError):
        provider.execute(
            "document.text.normalize", valid, filename="x.json", media_type="application/json"
        )
    with pytest.raises(UnsupportedMediaTypeError) as exc_info:
        provider.execute(CAPABILITY, valid, filename="x.txt", media_type="text/plain")
    assert exc_info.value.http_status == 415


def test_algorithm_failure_and_timeout_publish_no_partial_result(monkeypatch):
    valid = payload(
        {
            "contract": "structure-repair@1",
            "operation": "repair_headings",
            "dry_run": True,
            "headings": [],
        }
    )
    original = docstruct_structure.repair_structure
    monkeypatch.setattr(
        docstruct_structure, "repair_structure", Mock(side_effect=RuntimeError("boom"))
    )
    with pytest.raises(ProviderExecutionError):
        execute(valid)
    monkeypatch.setattr(docstruct_structure, "repair_structure", original)
    # Half the time in parsing, half in the algorithm: the budget covers both.
    clock = iter([0.0, 15.5, 100.0, 115.5])
    monkeypatch.setattr(docstruct_structure, "perf_counter", lambda: next(clock))
    with pytest.raises(ProviderTimeoutError):
        execute(valid)


# --- schema freshness, idempotency, provenance and cache invalidation -------


def test_schemas_are_generated_from_the_operational_dtos():
    script = ROOT / "scripts/export_structure_repair_schemas.py"
    spec = importlib.util.spec_from_file_location("export_structure_repair", script)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    for path, content in module.outputs().items():
        assert path.read_text(encoding="utf-8") == content


def _executor(*, provider: ProviderDescriptor | None = None, **kwargs: Any):
    from acessilia_toolbox.core.executor import CapabilityExecutor

    return CapabilityExecutor(
        CapabilityRegistry.from_directory(ROOT / "capabilities"),
        ProviderRegistry([provider or descriptor()]),
        create_adapter,
        **kwargs,
    )


def test_reported_versions_and_components_include_docstruct_and_provider():
    adapter = DocstructStructureProvider(descriptor())
    reported = adapter.reported_versions()
    assert reported["provider"] == docstruct_structure.VERSION
    assert reported["docstruct"] == importlib.metadata.version("acessilia-docstruct")
    assert reported["composition"] == ops.COMPOSITION
    assert "runtime" in reported

    extraction = execute(
        payload(
            {
                "contract": "structure-repair@1",
                "operation": "repair_headings",
                "dry_run": True,
                "headings": [],
            }
        )
    )
    assert extraction.version == docstruct_structure.VERSION
    assert extraction.reported_components is not None
    assert extraction.reported_components["docstruct"] == importlib.metadata.version(
        "acessilia-docstruct"
    )
    assert extraction.reported_components["composition"] == ops.COMPOSITION
    assert "provider" not in extraction.reported_components


def test_idempotency_and_cache_invalidation_on_docstruct_and_provider_version(monkeypatch):
    from tests.unit.test_executor import DictCache

    runtime = _executor(cache=DictCache())
    data = payload(
        {
            "contract": "structure-repair@1",
            "operation": "repair_headings",
            "dry_run": False,
            "headings": [
                {"id": "t1", "type": "title", "hierarchy_level": 1},
                {"id": "h1", "type": "heading", "hierarchy_level": 4},
            ],
        }
    )

    first = runtime.execute(
        CAPABILITY, data, filename="structure.json", media_type="application/json"
    )
    repeated = runtime.execute(
        CAPABILITY, data, filename="structure.json", media_type="application/json"
    )
    assert first.provenance.cache_hit is False
    assert repeated.provenance.cache_hit is True
    assert repeated.provenance.cache_key == first.provenance.cache_key
    assert repeated.document == first.document
    assert first.provenance.provider_version == docstruct_structure.VERSION
    assert first.provenance.model_versions["docstruct"] == importlib.metadata.version(
        "acessilia-docstruct"
    )

    # Bump docstruct version -> cache key invalidated, provenance and binding updated.
    monkeypatch.setattr(docstruct_structure, "DOCSTRUCT_VERSION", "9.9.9")
    monkeypatch.setattr(ops, "DOCSTRUCT_VERSION", "9.9.9")
    docstruct_upgraded = runtime.execute(
        CAPABILITY, data, filename="structure.json", media_type="application/json"
    )
    assert docstruct_upgraded.provenance.cache_hit is False
    assert docstruct_upgraded.provenance.cache_key != first.provenance.cache_key
    assert docstruct_upgraded.provenance.model_versions["docstruct"] == "9.9.9"
    assert docstruct_upgraded.document["binding"]["versions"]["docstruct"] == "9.9.9"

    # Bump provider version -> cache key invalidated again, provenance updated.
    monkeypatch.setattr(docstruct_structure, "VERSION", "1.1.0")
    monkeypatch.setattr(ops, "PROVIDER_VERSION", "1.1.0")
    provider_upgraded = runtime.execute(
        CAPABILITY, data, filename="structure.json", media_type="application/json"
    )
    assert provider_upgraded.provenance.cache_hit is False
    assert provider_upgraded.provenance.cache_key != docstruct_upgraded.provenance.cache_key
    assert provider_upgraded.provenance.provider_version == "1.1.0"
    assert provider_upgraded.document["binding"]["versions"]["provider"] == "1.1.0"


# --- authenticated REST dispatch and typed error boundary -------------------


def test_authenticated_rest_dispatch_and_typed_errors(monkeypatch):
    monkeypatch.setattr("acessilia_toolbox.api.auth.TOOLBOX_API_KEY", "structure-repair-test-key")
    with TestClient(
        create_app(
            CapabilityRegistry.from_directory(ROOT / "capabilities"),
            ProviderRegistry([descriptor()]),
        )
    ) as client:
        endpoint = f"/v1/capabilities/{CAPABILITY}:execute"
        data = payload(
            {
                "contract": "structure-repair@1",
                "operation": "xycut_order",
                "dry_run": True,
                "pages": [
                    {
                        "page_number": 1,
                        "items": [
                            {"id": "r1", "bbox": [0.55, 0.1, 0.95, 0.3]},
                            {"id": "l1", "bbox": [0.05, 0.1, 0.45, 0.3]},
                        ],
                    }
                ],
            }
        )
        files = {"file": ("structure.json", data, "application/json")}
        assert client.post(endpoint, files=files).status_code == 401

        headers = {"Authorization": "Bearer structure-repair-test-key"}
        response = client.post(
            endpoint,
            files=files,
            headers=headers,
            data={"version": "1", "provider": "docstruct-structure"},
        )
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["capability"] == f"{CAPABILITY}@1"
        assert body["provider"] == "docstruct-structure"
        assert body["document"]["page_orders"][0]["ordered_ids"] == ["l1", "r1"]

        # Typed invalid input
        bad = client.post(
            endpoint, headers=headers, files={"file": ("bad.json", b"{}", "application/json")}
        )
        assert bad.status_code == 400
        assert bad.json()["code"] == "invalid_input"

        # Typed atomic join_tail mismatch
        mismatch_data = payload(
            {
                "contract": "structure-repair@1",
                "operation": "join_tail",
                "dry_run": False,
                "position_mode": "none",
                "mode": "end",
                "max_len": 50,
                "k": 3,
                "bot": "keep",
                "pages": [
                    {
                        "page_number": 1,
                        "target_ids": ["h1"],
                        "blocks": [
                            block("body", "Long body text beyond max_len on page one." * 2),
                            block("h1", "Header"),
                            block("n1", "7"),
                        ],
                    }
                ],
            }
        )
        mismatch = client.post(
            endpoint,
            headers=headers,
            files={"file": ("mismatch.json", mismatch_data, "application/json")},
        )
        assert mismatch.status_code == 400
        assert mismatch.json()["code"] == "invalid_input"
        assert mismatch.json()["details"]["reason"] == "tailjoin_target_mismatch"
