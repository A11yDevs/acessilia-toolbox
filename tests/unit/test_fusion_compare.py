"""Four dual-source fusion-comparison operations, published as
``document.fusion.compare@1`` on the shared ``docstruct-fusion`` provider.

A11yDevs/acessilia#1130 (C-05 of the accepted F2/F3 design for #804). Per
decision ``D-F2-3``, ``agreement_route`` is explicitly retired and has no
tests here. Every operation returns evidence and a recommendation only
(no-adoption invariant); this module asserts that shape, not just success.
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
    OperationCancelledError,
    ProviderExecutionError,
    ProviderOutputInvalidError,
    ProviderTimeoutError,
    UnsupportedMediaTypeError,
    UploadTooLargeError,
)
from acessilia_toolbox.core.operations import Operation
from acessilia_toolbox.core.provider import ProviderDescriptor, ProviderRegistry
from acessilia_toolbox.operations import fusion_compare as ops
from acessilia_toolbox.operations.fusion_compare import (
    MAX_REQUEST_BYTES,
    FusionCompareRequestAdapter,
    FusionCompareResultAdapter,
)
from acessilia_toolbox.providers import create_adapter, docstruct_fusion
from acessilia_toolbox.providers.docstruct_fusion import (
    COMPARE_CAPABILITY,
    DocstructFusionProvider,
)

ROOT = Path(__file__).resolve().parents[2]


def descriptor() -> ProviderDescriptor:
    return ProviderRegistry.from_file(ROOT / "providers-config.yaml").resolve(
        COMPARE_CAPABILITY, "docstruct-fusion"
    )


def payload(body: dict[str, Any]) -> bytes:
    return json.dumps(body, ensure_ascii=False).encode("utf-8")


def execute(data: bytes, **kwargs: Any):
    return DocstructFusionProvider(descriptor()).execute(
        COMPARE_CAPABILITY, data, filename="fusion.json", media_type="application/json", **kwargs
    )


def _request_schema() -> dict[str, Any]:
    return json.loads((ROOT / "schemas/fusion-compare-request@1.json").read_text(encoding="utf-8"))


def _result_schema() -> dict[str, Any]:
    return json.loads((ROOT / "schemas/fusion-compare-result@1.json").read_text(encoding="utf-8"))


def box(left: float, top: float, right: float, bottom: float) -> dict[str, Any]:
    return {"left": left, "top": top, "right": right, "bottom": bottom, "coord_origin": "TOPLEFT"}


def element(
    element_id: str,
    text: str | None,
    *,
    reading_order: int,
    page_number: int = 1,
    element_type: str = "paragraph",
    bbox: dict[str, Any] | None = None,
    table_ast: dict[str, Any] | list[Any] | None = None,
) -> dict[str, Any]:
    return {
        "id": element_id,
        "type": element_type,
        "text": text,
        "reading_order": reading_order,
        "page_number": page_number,
        "bbox": bbox,
        "table_ast": table_ast,
    }


def context(**overrides: Any) -> dict[str, Any]:
    base = {
        "document_id": "doc-1",
        "revision": "r1",
        "primary_provider": "docling",
        "secondary_provider": "mineru",
        "input_digest": "sha256:" + "a" * 64,
    }
    base.update(overrides)
    return base


def request_for(
    operation: str,
    pages: list[dict[str, Any]],
    *,
    strategy: str = "default",
    dry_run: bool = False,
) -> dict[str, Any]:
    return {
        "contract": "fusion-compare@1",
        "operation": operation,
        "strategy": strategy,
        "dry_run": dry_run,
        "context": context(),
        "pages": pages,
    }


def page(
    page_number: int, primary: list[dict[str, Any]], secondary: list[dict[str, Any]]
) -> dict[str, Any]:
    return {
        "page_number": page_number,
        "primary_elements": primary,
        "secondary_elements": secondary,
    }


# --- manifest and schema contract --------------------------------------------


def test_manifest_and_schemas_are_published_and_consistent():
    import yaml

    manifest = yaml.safe_load((ROOT / "capabilities/document.fusion.compare.yaml").read_text())
    assert manifest["id"] == "document.fusion.compare"
    assert manifest["version"] == 1
    assert manifest["input"]["schema"] == "artifact/fusion-compare-request@1"
    assert manifest["output"]["schema"] == "artifact/fusion-compare-result@1"
    assert manifest["execution"]["deterministic"] is True
    assert manifest["execution"]["idempotent"] is True
    assert manifest["providers"][0]["id"] == "docstruct-fusion"

    request_schema = _request_schema()
    result_schema = _result_schema()
    jsonschema.Draft202012Validator.check_schema(request_schema)
    jsonschema.Draft202012Validator.check_schema(result_schema)
    assert request_schema["required"] == ["contract", "operation", "strategy", "context", "pages"]
    assert request_schema["properties"]["dry_run"] == {
        "default": False,
        "title": "Dry Run",
        "type": "boolean",
    }
    assert {variant["$ref"].removeprefix("#/$defs/") for variant in result_schema["oneOf"]} == {
        "SkeletonOrderResult",
        "TableSelectResult",
        "RescueOmittedResult",
        "JudgePrefilterResult",
    }
    for result_name in (
        "SkeletonOrderResult",
        "TableSelectResult",
        "RescueOmittedResult",
        "JudgePrefilterResult",
    ):
        assert "dry_run" in result_schema["$defs"][result_name]["properties"]
    assert result_schema["$defs"]["JudgePrefilterPageResult"]["properties"]["reason"]["enum"] == [
        "pages_diverge",
        "pages_agree",
        "empty_candidate",
    ]


def test_schemas_are_generated_from_the_operational_dtos():
    script = ROOT / "scripts/export_fusion_compare_schemas.py"
    spec = importlib.util.spec_from_file_location("export_fusion_compare", script)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    for path, content in module.outputs().items():
        assert path.read_text(encoding="utf-8") == content


# --- dry_run: detection versus application-time evidence ----------------------


def _reorder_fixture() -> list[dict[str, Any]]:
    return [
        page(
            1,
            primary=[
                element("p1", "Alpha", reading_order=1, bbox=box(0, 0, 10, 10)),
                element("p2", "Beta", reading_order=2, bbox=box(0, 20, 10, 30)),
                element("p3", "Gamma", reading_order=3, bbox=box(0, 40, 10, 50)),
            ],
            secondary=[
                element("s1", "Alpha", reading_order=3, bbox=box(0, 0, 10, 10)),
                element("s2", "Beta", reading_order=2, bbox=box(0, 20, 10, 30)),
                element("s3", "Gamma", reading_order=1, bbox=box(0, 40, 10, 50)),
            ],
        )
    ]


def test_dry_run_detection_and_application_return_identical_evidence():
    detection = execute(payload(request_for("skeleton_order", _reorder_fixture(), dry_run=True)))
    application = execute(payload(request_for("skeleton_order", _reorder_fixture(), dry_run=False)))

    assert detection.document["dry_run"] is True
    assert application.document["dry_run"] is False
    # No operation mutates state, so both call sites observe the same evidence.
    assert detection.document["pages"] == application.document["pages"]
    assert detection.document["binding"]["versions"] == application.document["binding"]["versions"]
    # They still keep distinct cache identities.
    assert (
        detection.document["binding"]["request_fingerprint"]
        != application.document["binding"]["request_fingerprint"]
    )


def test_dry_run_is_optional_and_defaults_to_application_semantics():
    without_flag = request_for("judge_prefilter", [])
    without_flag.pop("dry_run")
    jsonschema.validate(without_flag, _request_schema())
    result = execute(payload(without_flag)).document
    assert result["dry_run"] is False


def test_dry_run_enters_the_execution_cache_key():
    runtime = _executor(cache=_executor_cache())
    data_detection = payload(request_for("skeleton_order", _reorder_fixture(), dry_run=True))
    data_application = payload(request_for("skeleton_order", _reorder_fixture(), dry_run=False))

    detection = runtime.execute(
        COMPARE_CAPABILITY, data_detection, filename="fusion.json", media_type="application/json"
    )
    application = runtime.execute(
        COMPARE_CAPABILITY, data_application, filename="fusion.json", media_type="application/json"
    )
    assert detection.provenance.cache_hit is False
    assert application.provenance.cache_hit is False
    assert detection.provenance.cache_key != application.provenance.cache_key


# --- skeleton_order -----------------------------------------------------------


def test_skeleton_order_reorders_primary_to_follow_secondary_skeleton():
    req = request_for(
        "skeleton_order",
        [
            page(
                1,
                primary=[
                    element("p1", "Alpha", reading_order=1, bbox=box(0, 0, 10, 10)),
                    element("p2", "Beta", reading_order=2, bbox=box(0, 20, 10, 30)),
                    element("p3", "Gamma", reading_order=3, bbox=box(0, 40, 10, 50)),
                ],
                secondary=[
                    element("s1", "Alpha", reading_order=3, bbox=box(0, 0, 10, 10)),
                    element("s2", "Beta", reading_order=2, bbox=box(0, 20, 10, 30)),
                    element("s3", "Gamma", reading_order=1, bbox=box(0, 40, 10, 50)),
                ],
            )
        ],
    )
    jsonschema.validate(req, _request_schema())
    result = execute(payload(req)).document
    jsonschema.validate(result, _result_schema())

    assert result["operation"] == "skeleton_order"
    page_result = result["pages"][0]
    assert page_result["status"] == "reordered"
    assert page_result["ordered_ids"] == ["p3", "p2", "p1"]
    assert page_result["matched_count"] == 3
    assert page_result["match_ratio"] == 1.0


def test_skeleton_order_confirms_when_already_matching_secondary():
    req = request_for(
        "skeleton_order",
        [
            page(
                1,
                primary=[
                    element("p1", "Alpha", reading_order=1, bbox=box(0, 0, 10, 10)),
                    element("p2", "Beta", reading_order=2, bbox=box(0, 20, 10, 30)),
                ],
                secondary=[
                    element("s1", "Alpha", reading_order=1, bbox=box(0, 0, 10, 10)),
                    element("s2", "Beta", reading_order=2, bbox=box(0, 20, 10, 30)),
                ],
            )
        ],
    )
    result = execute(payload(req)).document
    page_result = result["pages"][0]
    assert page_result["status"] == "confirmed"
    assert page_result["ordered_ids"] == ["p1", "p2"]


def test_skeleton_order_reports_insufficient_match_below_threshold():
    req = request_for(
        "skeleton_order",
        [
            page(
                1,
                primary=[
                    element("p1", "Unrelated one", reading_order=1),
                    element("p2", "Unrelated two", reading_order=2),
                    element("p3", "Unrelated three", reading_order=3),
                    element("p4", "Matches", reading_order=4),
                ],
                secondary=[
                    element("s1", "Matches", reading_order=1),
                    element("s2", "Something else entirely", reading_order=2),
                ],
            )
        ],
    )
    result = execute(payload(req)).document
    page_result = result["pages"][0]
    assert page_result["status"] == "insufficient_match"
    assert page_result["matched_count"] == 1
    assert page_result["match_ratio"] == 0.25
    assert page_result["ordered_ids"] == ["p1", "p2", "p3", "p4"]


def test_skeleton_order_confirms_single_element_page_without_pairing():
    req = request_for(
        "skeleton_order",
        [page(1, primary=[element("p1", "Solo", reading_order=1)], secondary=[])],
    )
    result = execute(payload(req)).document
    page_result = result["pages"][0]
    assert page_result["status"] == "confirmed"
    assert page_result["matched_count"] == 0
    assert page_result["match_ratio"] == 0.0


# --- table_select --------------------------------------------------------------

SPANNED_TABLE = {"body": [{"cells": [{"text": "a", "rowspan": 2}, {"text": "b"}]}]}
SIMPLE_TABLE = {"rows": [["a", "b"], ["c", "d"]]}
EMPTY_TABLE = {"rows": [["", ""], ["", ""]]}


def test_table_select_prefers_primary_when_it_has_spans():
    req = request_for(
        "table_select",
        [
            page(
                1,
                primary=[
                    element(
                        "pt1",
                        "table text",
                        reading_order=1,
                        element_type="table",
                        bbox=box(0, 0, 10, 10),
                        table_ast=SPANNED_TABLE,
                    )
                ],
                secondary=[
                    element(
                        "st1",
                        "table text",
                        reading_order=1,
                        element_type="table",
                        bbox=box(0, 0, 10, 10),
                        table_ast=SIMPLE_TABLE,
                    )
                ],
            )
        ],
    )
    jsonschema.validate(req, _request_schema())
    result = execute(payload(req)).document
    jsonschema.validate(result, _result_schema())
    item = result["tables"][0]
    assert item["primary_id"] == "pt1"
    assert item["matched_secondary_index"] == 0
    assert item["primary_has_spans"] is True
    assert item["recommended_source"] == "primary"
    assert item["reason"] == "primary-has-spans"


def test_table_select_prefers_primary_when_no_secondary_table_exists():
    req = request_for(
        "table_select",
        [
            page(
                1,
                primary=[
                    element(
                        "pt1",
                        "table text",
                        reading_order=1,
                        element_type="table",
                        table_ast=SIMPLE_TABLE,
                    )
                ],
                secondary=[element("s1", "not a table", reading_order=1)],
            )
        ],
    )
    result = execute(payload(req)).document
    item = result["tables"][0]
    assert item["matched_secondary_index"] is None
    assert item["recommended_source"] == "primary"
    assert item["reason"] == "no-secondary-table"


def test_table_select_prefers_primary_when_secondary_table_does_not_match():
    req = request_for(
        "table_select",
        [
            page(
                1,
                primary=[
                    element(
                        "pt1",
                        "unique primary table content",
                        reading_order=1,
                        element_type="table",
                        table_ast=SIMPLE_TABLE,
                    )
                ],
                secondary=[
                    element(
                        "st1",
                        "totally different secondary table content",
                        reading_order=1,
                        element_type="table",
                        table_ast=SIMPLE_TABLE,
                    )
                ],
            )
        ],
    )
    result = execute(payload(req)).document
    item = result["tables"][0]
    assert item["matched_secondary_index"] is None
    assert item["recommended_source"] == "primary"
    assert item["reason"] == "no-secondary-match"


def test_table_select_prefers_primary_when_matched_secondary_table_is_empty():
    req = request_for(
        "table_select",
        [
            page(
                1,
                primary=[
                    element(
                        "pt1",
                        "table text",
                        reading_order=1,
                        element_type="table",
                        bbox=box(0, 0, 10, 10),
                        table_ast=SIMPLE_TABLE,
                    )
                ],
                secondary=[
                    element(
                        "st1",
                        "table text",
                        reading_order=1,
                        element_type="table",
                        bbox=box(0, 0, 10, 10),
                        table_ast=EMPTY_TABLE,
                    )
                ],
            )
        ],
    )
    result = execute(payload(req)).document
    item = result["tables"][0]
    assert item["matched_secondary_index"] == 0
    assert item["secondary_empty"] is True
    assert item["recommended_source"] == "primary"
    assert item["reason"] == "secondary-table-empty"


def test_table_select_prefers_secondary_when_matched_and_primary_has_no_spans():
    req = request_for(
        "table_select",
        [
            page(
                1,
                primary=[
                    element(
                        "pt1",
                        "table text",
                        reading_order=1,
                        element_type="table",
                        bbox=box(0, 0, 10, 10),
                        table_ast=SIMPLE_TABLE,
                    )
                ],
                secondary=[
                    element(
                        "st1",
                        "table text",
                        reading_order=1,
                        element_type="table",
                        bbox=box(0, 0, 10, 10),
                        table_ast=SIMPLE_TABLE,
                    )
                ],
            )
        ],
    )
    result = execute(payload(req)).document
    item = result["tables"][0]
    assert item["primary_has_spans"] is False
    assert item["recommended_source"] == "secondary"
    assert item["reason"] == "preference-secondary"


def test_table_select_rejects_duplicate_primary_ids_in_response_shape():
    with pytest.raises(ValidationError):
        ops.TableSelectResult(
            contract="fusion-compare@1",
            operation="table_select",
            strategy="default",
            binding=ops.Binding(request_fingerprint="sha256:" + "a" * 64, versions={}),
            tables=(
                ops.TableSelectItem(
                    primary_id="dup",
                    primary_has_spans=False,
                    secondary_empty=False,
                    recommended_source="primary",
                    reason="no-secondary-table",
                ),
                ops.TableSelectItem(
                    primary_id="dup",
                    primary_has_spans=False,
                    secondary_empty=False,
                    recommended_source="primary",
                    reason="no-secondary-table",
                ),
            ),
        )


# --- rescue_omitted -------------------------------------------------------------


def test_rescue_omitted_finds_secondary_only_text_and_anchors_it():
    req = request_for(
        "rescue_omitted",
        [
            page(
                1,
                primary=[
                    element(
                        "p1",
                        "Matched paragraph content here",
                        reading_order=1,
                        bbox=box(0, 0, 10, 10),
                    ),
                ],
                secondary=[
                    element(
                        "s0", "A legitimate rescued sentence before any match.", reading_order=1
                    ),
                    element(
                        "s1",
                        "Matched paragraph content here",
                        reading_order=2,
                        bbox=box(0, 0, 10, 10),
                    ),
                    element(
                        "s2",
                        "Another legitimate rescued sentence after the match.",
                        reading_order=3,
                    ),
                    element("s3", "...", reading_order=4),
                ],
            )
        ],
    )
    jsonschema.validate(req, _request_schema())
    result = execute(payload(req)).document
    jsonschema.validate(result, _result_schema())

    insertions = result["pages"][0]["insertions"]
    assert len(insertions) == 2
    assert insertions[0]["after_primary_id"] is None
    assert insertions[0]["source_element_id"] == "s0"
    assert insertions[0]["secondary_source_index"] == 0
    assert insertions[1]["after_primary_id"] == "p1"
    assert insertions[1]["source_element_id"] == "s2"
    assert insertions[1]["secondary_source_index"] == 2


def test_rescue_omitted_skips_short_or_noise_only_text():
    req = request_for(
        "rescue_omitted",
        [
            page(
                1,
                primary=[element("p1", "Anchor", reading_order=1)],
                secondary=[
                    element("p1", "Anchor", reading_order=1),
                    element("noise", "...", reading_order=2),
                    element("short", "hi", reading_order=3),
                ],
            )
        ],
    )
    result = execute(payload(req)).document
    assert result["pages"][0]["insertions"] == []


# --- judge_prefilter -------------------------------------------------------------


def test_judge_prefilter_flags_divergent_pages():
    req = request_for(
        "judge_prefilter",
        [
            page(
                1,
                primary=[element("p1", "Hello world foo bar baz", reading_order=1)],
                secondary=[
                    element("s1", "Completely different unrelated content here", reading_order=1)
                ],
            )
        ],
    )
    result = execute(payload(req)).document
    page_result = result["pages"][0]
    assert page_result["should_judge"] is True
    assert page_result["reason"] == "pages_diverge"


def test_judge_prefilter_skips_agreeing_pages():
    req = request_for(
        "judge_prefilter",
        [
            page(
                1,
                primary=[element("p1", "Hello world foo bar baz", reading_order=1)],
                secondary=[element("s1", "Hello world foo bar baz", reading_order=1)],
            )
        ],
    )
    result = execute(payload(req)).document
    page_result = result["pages"][0]
    assert page_result["should_judge"] is False
    assert page_result["reason"] == "pages_agree"


def test_judge_prefilter_skips_empty_candidate():
    req = request_for(
        "judge_prefilter",
        [page(1, primary=[], secondary=[element("s1", "Some text", reading_order=1)])],
    )
    result = execute(payload(req)).document
    page_result = result["pages"][0]
    assert page_result["should_judge"] is False
    assert page_result["reason"] == "empty_candidate"


# --- no-adoption invariant / closed schema shape --------------------------------


def test_results_never_carry_mutation_or_adoption_fields():
    req = request_for(
        "skeleton_order",
        [page(1, primary=[element("p1", "Alpha", reading_order=1)], secondary=[])],
    )
    result = execute(payload(req)).document
    forbidden = {"adopted", "applied", "spliced", "replan", "mutation"}
    assert forbidden.isdisjoint(result.keys())
    assert forbidden.isdisjoint(result["pages"][0].keys())


# --- output invariants verified before publishing ---------------------------------


def test_skeleton_order_output_is_an_exact_permutation_of_each_page_primary_ids():
    req = request_for(
        "skeleton_order",
        [
            page(
                1,
                primary=[
                    element("p1", "Alpha", reading_order=1, bbox=box(0, 0, 10, 10)),
                    element("p2", "Unpaired paragraph", reading_order=2),
                    element("p3", "Beta", reading_order=3, bbox=box(0, 20, 10, 30)),
                ],
                secondary=[
                    element("s1", "Beta", reading_order=1, bbox=box(0, 20, 10, 30)),
                    element("s2", "Alpha", reading_order=2, bbox=box(0, 0, 10, 10)),
                ],
            ),
            page(2, primary=[element("q1", "Only", reading_order=1)], secondary=[]),
        ],
    )
    result = execute(payload(req)).document
    page_one, page_two = result["pages"]

    assert sorted(page_one["ordered_ids"]) == ["p1", "p2", "p3"]
    assert page_one["status"] == "reordered"
    # Paired elements take the secondary skeleton order; the unpaired element
    # stays immediately after the last paired element that preceded it.
    assert page_one["ordered_ids"] == ["p3", "p1", "p2"]
    assert page_two["ordered_ids"] == ["q1"]


def test_skeleton_order_permutation_violation_is_provider_output_invalid(monkeypatch):
    req = request_for("skeleton_order", _reorder_fixture())
    monkeypatch.setattr(ops, "ds_skeleton_reading_order", lambda *a, **k: [0, 0, 1])
    with pytest.raises(ProviderOutputInvalidError) as exc_info:
        execute(payload(req))
    assert exc_info.value.http_status == 502
    assert exc_info.value.code == "provider_output_invalid"


def test_skeleton_order_is_invariant_to_input_element_order():
    ordered = _reorder_fixture()
    shuffled_page = ordered[0]
    shuffled = [
        page(
            1,
            primary=[
                shuffled_page["primary_elements"][2],
                shuffled_page["primary_elements"][0],
                shuffled_page["primary_elements"][1],
            ],
            secondary=[
                shuffled_page["secondary_elements"][1],
                shuffled_page["secondary_elements"][0],
                shuffled_page["secondary_elements"][2],
            ],
        )
    ]
    first = execute(payload(request_for("skeleton_order", ordered))).document
    second = execute(payload(request_for("skeleton_order", shuffled))).document
    assert first["pages"] == second["pages"]


def test_rescue_omitted_anchors_resolve_on_their_own_page():
    req = request_for(
        "rescue_omitted",
        [
            page(
                1,
                primary=[element("p1", "First page matched paragraph", reading_order=1)],
                secondary=[
                    element("s1", "First page matched paragraph", reading_order=1),
                    element("s2", "First page rescued sentence to restore.", reading_order=2),
                ],
            ),
            page(
                2,
                primary=[element("p2", "Second page matched paragraph", reading_order=1)],
                secondary=[
                    element("s3", "Second page rescued sentence to restore.", reading_order=1),
                ],
            ),
        ],
    )
    result = execute(payload(req)).document
    page_one, page_two = result["pages"]

    assert [item["after_primary_id"] for item in page_one["insertions"]] == ["p1"]
    # No primary on page 2 precedes the rescue: the anchor is null, never page 1's id.
    assert [item["after_primary_id"] for item in page_two["insertions"]] == [None]
    assert [item["source_element_id"] for item in page_two["insertions"]] == ["s3"]


def test_rescue_omitted_rejects_an_anchor_from_another_page():
    parsed = FusionCompareRequestAdapter.validate_python(
        request_for(
            "rescue_omitted",
            [page(1, primary=[element("p1", "Text", reading_order=1)], secondary=[])],
        )
    )
    bad = ops.RescueInsertion(
        after_primary_id="p-from-another-page", secondary_source_index=0, source_element_id="s9"
    )
    with pytest.raises(ProviderOutputInvalidError):
        ops._verify_rescue_anchors(parsed.pages[0], [bad])


def test_rescue_omitted_rejects_a_source_index_that_does_not_match_its_element():
    parsed = FusionCompareRequestAdapter.validate_python(
        request_for(
            "rescue_omitted",
            [
                page(
                    1,
                    primary=[],
                    secondary=[
                        element("s1", "A legitimately long rescued sentence.", reading_order=1),
                        element(
                            "s2", "Another legitimately long rescued sentence.", reading_order=2
                        ),
                    ],
                )
            ],
        )
    )
    mismatched = ops.RescueInsertion(
        after_primary_id=None, secondary_source_index=0, source_element_id="s2"
    )
    unordered = ops.RescueInsertion(
        after_primary_id=None, secondary_source_index=1, source_element_id="s2"
    )
    with pytest.raises(ProviderOutputInvalidError):
        ops._verify_rescue_anchors(parsed.pages[0], [mismatched])
    with pytest.raises(ProviderOutputInvalidError):
        ops._verify_rescue_anchors(parsed.pages[0], [unordered, unordered])


def test_table_select_index_points_into_the_received_secondary_list():
    req = request_for(
        "table_select",
        [
            page(
                1,
                primary=[
                    element(
                        "pt1",
                        "table text",
                        reading_order=1,
                        element_type="table",
                        bbox=box(0, 0, 10, 10),
                        table_ast=SIMPLE_TABLE,
                    )
                ],
                secondary=[
                    element("s0", "a paragraph before the table", reading_order=1),
                    element(
                        "st1",
                        "table text",
                        reading_order=2,
                        element_type="table",
                        bbox=box(0, 0, 10, 10),
                        table_ast=SIMPLE_TABLE,
                    ),
                ],
            )
        ],
    )
    result = execute(payload(req)).document
    assert result["tables"][0]["matched_secondary_index"] == 1


def test_table_select_rejects_an_index_that_is_not_a_page_table():
    parsed = FusionCompareRequestAdapter.validate_python(
        request_for(
            "table_select",
            [
                page(
                    1,
                    primary=[element("pt1", "table", reading_order=1, element_type="table")],
                    secondary=[element("s0", "not a table", reading_order=1)],
                )
            ],
        )
    )
    bad = ops.TableSelectItem(
        primary_id="pt1",
        matched_secondary_index=0,
        primary_has_spans=False,
        secondary_empty=False,
        recommended_source="secondary",
        reason="preference-secondary",
    )
    with pytest.raises(ProviderOutputInvalidError):
        ops._verify_table_selection(parsed.pages[0], [bad])


# --- degradation is evidence, never an error ---------------------------------------


def test_degraded_pages_report_evidence_instead_of_failing():
    secondaries: list[dict[str, Any]] = []

    order = execute(
        payload(
            request_for(
                "skeleton_order",
                [
                    page(
                        1,
                        primary=[
                            element("p1", "Alpha", reading_order=1),
                            element("p2", "Beta", reading_order=2),
                        ],
                        secondary=secondaries,
                    )
                ],
            )
        )
    ).document
    assert order["pages"][0]["status"] == "insufficient_match"
    assert order["pages"][0]["ordered_ids"] == ["p1", "p2"]
    assert order["pages"][0]["matched_count"] == 0

    tables = execute(
        payload(
            request_for(
                "table_select",
                [
                    page(
                        1,
                        primary=[
                            element(
                                "pt1",
                                "table",
                                reading_order=1,
                                element_type="table",
                                table_ast=SIMPLE_TABLE,
                            )
                        ],
                        secondary=secondaries,
                    )
                ],
            )
        )
    ).document
    assert tables["tables"][0]["recommended_source"] == "primary"
    assert tables["tables"][0]["reason"] == "no-secondary-table"
    assert tables["tables"][0]["matched_secondary_index"] is None

    rescue = execute(
        payload(
            request_for(
                "rescue_omitted",
                [
                    page(
                        1,
                        primary=[element("p1", "Only the primary side here.", reading_order=1)],
                        secondary=secondaries,
                    )
                ],
            )
        )
    ).document
    assert rescue["pages"][0]["insertions"] == []

    judge = execute(
        payload(
            request_for(
                "judge_prefilter",
                [
                    page(
                        1,
                        primary=[element("p1", "Only the primary side here.", reading_order=1)],
                        secondary=secondaries,
                    )
                ],
            )
        )
    ).document
    assert judge["pages"][0]["should_judge"] is False
    assert judge["pages"][0]["reason"] == "empty_candidate"


def test_empty_page_reports_a_zero_match_ratio_and_no_ordering():
    result = execute(
        payload(request_for("skeleton_order", [page(1, primary=[], secondary=[])]))
    ).document
    page_result = result["pages"][0]
    assert page_result["status"] == "confirmed"
    assert page_result["ordered_ids"] == []
    assert page_result["matched_count"] == 0
    assert page_result["match_ratio"] == 0.0


def test_judge_prefilter_reasons_cover_the_closed_enum():
    diverging = execute(
        payload(
            request_for(
                "judge_prefilter",
                [
                    page(
                        1,
                        primary=[element("p1", "Hello world foo bar baz", reading_order=1)],
                        secondary=[
                            element("s1", "Completely different content entirely", reading_order=1)
                        ],
                    )
                ],
            )
        )
    ).document
    agreeing = execute(
        payload(
            request_for(
                "judge_prefilter",
                [
                    page(
                        1,
                        primary=[element("p1", "Hello world foo bar baz", reading_order=1)],
                        secondary=[element("s1", "Hello world foo bar baz", reading_order=1)],
                    )
                ],
            )
        )
    ).document
    empty = execute(
        payload(request_for("judge_prefilter", [page(1, primary=[], secondary=[])]))
    ).document

    reasons = {
        diverging["pages"][0]["reason"],
        agreeing["pages"][0]["reason"],
        empty["pages"][0]["reason"],
    }
    assert reasons == {"pages_diverge", "pages_agree", "empty_candidate"}


# --- typed error paths -----------------------------------------------------------


def test_unknown_strategy_is_invalid_input():
    req = request_for("skeleton_order", [])
    req["strategy"] = "nonexistent"
    with pytest.raises(InvalidInputError):
        execute(payload(req))


def test_malformed_json_and_duplicate_keys_are_invalid_input():
    with pytest.raises(InvalidInputError):
        execute(b"not json")
    with pytest.raises(InvalidInputError):
        execute(b'{"contract": "fusion-compare@1", "contract": "fusion-compare@1"}')
    with pytest.raises(InvalidInputError):
        execute(b'{"value": NaN}')


def test_oversized_payload_is_upload_too_large():
    oversized = payload(
        request_for(
            "rescue_omitted",
            [
                page(
                    1,
                    primary=[],
                    secondary=[element("s1", "a" * MAX_REQUEST_BYTES, reading_order=1)],
                )
            ],
        )
    )
    with pytest.raises(UploadTooLargeError) as exc_info:
        execute(oversized)
    assert exc_info.value.http_status == 413


def test_duplicate_element_ids_across_request_are_invalid_input():
    req = request_for(
        "skeleton_order",
        [
            page(
                1,
                primary=[
                    element("dup", "a", reading_order=1),
                    element("dup", "b", reading_order=2),
                ],
                secondary=[],
            )
        ],
    )
    with pytest.raises(InvalidInputError):
        execute(payload(req))


def test_parameters_media_type_and_unsupported_capability_errors():
    valid = payload(request_for("judge_prefilter", []))
    with pytest.raises(InvalidInputError):
        execute(valid, parameters={"extra": True})
    with pytest.raises(ProviderExecutionError):
        execute(valid, capability_version=2)
    provider = DocstructFusionProvider(descriptor())
    with pytest.raises(UnsupportedMediaTypeError) as exc_info:
        provider.execute(COMPARE_CAPABILITY, valid, filename="x.txt", media_type="text/plain")
    assert exc_info.value.http_status == 415
    with pytest.raises(ProviderExecutionError):
        provider.execute(
            "document.text.normalize", valid, filename="x.json", media_type="application/json"
        )


def test_algorithm_failure_and_timeout_publish_no_partial_result(monkeypatch):
    valid = payload(request_for("judge_prefilter", []))
    original = docstruct_fusion.compare_fusion
    monkeypatch.setattr(docstruct_fusion, "compare_fusion", Mock(side_effect=RuntimeError("boom")))
    with pytest.raises(ProviderExecutionError):
        execute(valid)
    monkeypatch.setattr(docstruct_fusion, "compare_fusion", original)

    clock = iter([0.0, 61.0])
    monkeypatch.setattr(docstruct_fusion, "perf_counter", lambda: next(clock))
    with pytest.raises(ProviderTimeoutError):
        execute(valid)


# --- cancellation propagation ----------------------------------------------------


def _executor_cache() -> Any:
    from tests.unit.test_executor import DictCache

    return DictCache()


def _executor(*, provider: ProviderDescriptor | None = None, **kwargs: Any):
    from acessilia_toolbox.core.executor import CapabilityExecutor

    return CapabilityExecutor(
        CapabilityRegistry.from_directory(ROOT / "capabilities"),
        ProviderRegistry([provider or descriptor()]),
        create_adapter,
        **kwargs,
    )


def test_cancellation_after_computation_prevents_storage_and_cache(monkeypatch):
    operation = Operation("fusion-compare-op", "task", None, COMPARE_CAPABILITY)
    original = docstruct_fusion.compare_fusion

    def cancel_after(request):
        result = original(request)
        operation.cancel_event.set()
        return result

    monkeypatch.setattr(docstruct_fusion, "compare_fusion", cancel_after)
    cache, store = Mock(), Mock()
    cache.get.return_value = None
    valid = payload(request_for("judge_prefilter", []))
    with pytest.raises(OperationCancelledError):
        _executor(cache=cache, store=store).execute(
            COMPARE_CAPABILITY,
            valid,
            filename="fusion.json",
            media_type="application/json",
            operation=operation,
        )
    store.put.assert_not_called()
    cache.put.assert_not_called()


# --- idempotency, determinism and version-based cache invalidation ----------------


def test_idempotency_and_cache_invalidation_on_docstruct_provider_and_strategy_version(
    monkeypatch,
):
    runtime = _executor(cache=_executor_cache())
    data = payload(
        request_for(
            "skeleton_order",
            [
                page(
                    1,
                    primary=[
                        element("p1", "Alpha", reading_order=1, bbox=box(0, 0, 10, 10)),
                        element("p2", "Beta", reading_order=2, bbox=box(0, 20, 10, 30)),
                    ],
                    secondary=[
                        element("s1", "Alpha", reading_order=2, bbox=box(0, 0, 10, 10)),
                        element("s2", "Beta", reading_order=1, bbox=box(0, 20, 10, 30)),
                    ],
                )
            ],
        )
    )

    first = runtime.execute(
        COMPARE_CAPABILITY, data, filename="fusion.json", media_type="application/json"
    )
    repeated = runtime.execute(
        COMPARE_CAPABILITY, data, filename="fusion.json", media_type="application/json"
    )
    assert first.provenance.cache_hit is False
    assert repeated.provenance.cache_hit is True
    assert repeated.provenance.cache_key == first.provenance.cache_key
    assert repeated.document == first.document
    assert (
        first.document["binding"]["request_fingerprint"]
        == repeated.document["binding"]["request_fingerprint"]
    )
    assert first.provenance.model_versions["docstruct"] == importlib.metadata.version(
        "acessilia-docstruct"
    )

    monkeypatch.setattr(docstruct_fusion, "DOCSTRUCT_VERSION", "9.9.9")
    monkeypatch.setattr(ops, "DOCSTRUCT_VERSION", "9.9.9")
    docstruct_upgraded = runtime.execute(
        COMPARE_CAPABILITY, data, filename="fusion.json", media_type="application/json"
    )
    assert docstruct_upgraded.provenance.cache_hit is False
    assert docstruct_upgraded.provenance.cache_key != first.provenance.cache_key
    assert docstruct_upgraded.document["binding"]["versions"]["docstruct"] == "9.9.9"

    monkeypatch.setattr(docstruct_fusion, "VERSION", "1.2.0")
    monkeypatch.setattr(ops, "PROVIDER_VERSION", "1.2.0")
    provider_upgraded = runtime.execute(
        COMPARE_CAPABILITY, data, filename="fusion.json", media_type="application/json"
    )
    assert provider_upgraded.provenance.cache_hit is False
    assert provider_upgraded.provenance.cache_key != docstruct_upgraded.provenance.cache_key
    assert provider_upgraded.document["binding"]["versions"]["docstruct_fusion"] == "1.2.0"

    monkeypatch.setitem(ops.STRATEGY_VERSIONS, "default", "9.9.9")
    strategy_upgraded = runtime.execute(
        COMPARE_CAPABILITY, data, filename="fusion.json", media_type="application/json"
    )
    assert strategy_upgraded.provenance.cache_hit is False
    assert strategy_upgraded.provenance.cache_key != provider_upgraded.provenance.cache_key
    assert strategy_upgraded.document["binding"]["versions"]["strategy"] == "9.9.9"


def test_fusion_candidate_reported_versions_shape_is_unchanged():
    adapter = DocstructFusionProvider(descriptor())
    candidate_reported = adapter.reported_versions()
    assert "strategy" not in candidate_reported
    assert candidate_reported["composition"]
    compare_reported = adapter.reported_versions(capability_id=COMPARE_CAPABILITY)
    assert compare_reported["strategy"] == ops.STRATEGY_VERSIONS["default"]
    assert "composition" not in compare_reported


# --- DTO round-trip --------------------------------------------------------------


def test_request_and_result_dto_round_trip():
    req = request_for(
        "table_select",
        [
            page(
                1,
                primary=[
                    element(
                        "pt1",
                        "table text",
                        reading_order=1,
                        element_type="table",
                        bbox=box(0, 0, 10, 10),
                        table_ast=SIMPLE_TABLE,
                    )
                ],
                secondary=[],
            )
        ],
    )
    parsed = FusionCompareRequestAdapter.validate_python(req)
    dumped = parsed.model_dump(mode="json")
    reparsed = FusionCompareRequestAdapter.validate_python(dumped)
    assert reparsed == parsed

    result = execute(payload(req)).document
    parsed_result = FusionCompareResultAdapter.validate_python(result)
    assert parsed_result.model_dump(mode="json") == result


# --- provider-config consistency across deploy variants and contract --------------


def test_provider_version_is_consistent_across_deploy_variants_and_contract():
    import yaml

    base = yaml.safe_load((ROOT / "providers-config.yaml").read_text())
    base_entry = next(p for p in base["providers"] if p["id"] == "docstruct-fusion")
    assert "document.fusion.compare" in base_entry["capabilities"]

    for variant in (
        "deploy/providers-config.default.yaml",
        "deploy/providers-config.music.yaml",
        "deploy/providers-config.nougat.yaml",
    ):
        derived = yaml.safe_load((ROOT / variant).read_text())
        entry = next(
            (p for p in derived.get("providers", []) if p["id"] == "docstruct-fusion"), None
        )
        if entry is not None:
            assert entry["version"] == base_entry["version"]
            assert "document.fusion.compare" in entry["capabilities"]

    contract = json.loads((ROOT / "contract/toolbox-contract.json").read_text())
    capability_ids = {c["id"] for c in contract["capabilities"]}
    assert "document.fusion.compare" in capability_ids


# --- authenticated REST dispatch and typed error boundary -------------------------


def test_authenticated_rest_dispatch_and_typed_errors(monkeypatch):
    monkeypatch.setattr("acessilia_toolbox.api.auth.TOOLBOX_API_KEY", "fusion-compare-test-key")
    with TestClient(
        create_app(
            CapabilityRegistry.from_directory(ROOT / "capabilities"),
            ProviderRegistry([descriptor()]),
        )
    ) as client:
        endpoint = f"/v1/capabilities/{COMPARE_CAPABILITY}:execute"
        data = payload(
            request_for(
                "judge_prefilter",
                [
                    page(
                        1,
                        primary=[element("p1", "Hello world", reading_order=1)],
                        secondary=[element("s1", "Hello world", reading_order=1)],
                    )
                ],
            )
        )
        files = {"file": ("fusion.json", data, "application/json")}
        assert client.post(endpoint, files=files).status_code == 401

        headers = {"Authorization": "Bearer fusion-compare-test-key"}
        response = client.post(
            endpoint,
            files=files,
            headers=headers,
            data={"version": "1", "provider": "docstruct-fusion"},
        )
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["capability"] == f"{COMPARE_CAPABILITY}@1"
        assert body["provider"] == "docstruct-fusion"
        assert body["document"]["pages"][0]["should_judge"] is False

        bad = client.post(
            endpoint, headers=headers, files={"file": ("bad.json", b"{}", "application/json")}
        )
        assert bad.status_code == 400
        assert bad.json()["code"] == "invalid_input"

        unknown_strategy = request_for("judge_prefilter", [])
        unknown_strategy["strategy"] = "nonexistent"
        mismatch = client.post(
            endpoint,
            headers=headers,
            files={"file": ("bad2.json", payload(unknown_strategy), "application/json")},
        )
        assert mismatch.status_code == 400
        assert mismatch.json()["code"] == "invalid_input"
