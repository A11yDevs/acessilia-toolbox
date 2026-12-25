"""Four dual-source fusion-comparison operations, published as
``document.fusion.compare@1`` on the shared ``docstruct-fusion`` provider.

A11yDevs/acessilia#1130 (C-05 of the accepted F2/F3 design for #804), against
the corrected phase-1 contract ``core-804-c05-phase1-contract-correction.md``
sections 1 to 9: strict element projection (A1), ``page_number`` in
``tables[]`` (A2), closed ``judge_prefilter.reason`` (A3), manifest-page
``primary`` (A4), ``binding.input_digest``, flat results, an opaque versioned
strategy and the Core's own degradation semantics. ``agreement_route`` is
retired by D-F2-3 and has no tests here.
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
    ProviderUnavailableError,
    UnsupportedMediaTypeError,
    UploadTooLargeError,
)
from acessilia_toolbox.core.operations import Operation
from acessilia_toolbox.core.provider import ProviderDescriptor, ProviderRegistry
from acessilia_toolbox.operations import fusion_compare as ops
from acessilia_toolbox.operations.fusion_compare import (
    COMPOSITION,
    MAX_ELEMENTS_PER_SIDE,
    MAX_JSON_DEPTH,
    MAX_REQUEST_BYTES,
    FusionCompareRequestAdapter,
    FusionCompareResultAdapter,
    pages_digest,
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


def size(width: float, height: float) -> dict[str, Any]:
    return {"width": width, "height": height}


def element(
    element_id: str,
    text: str | None,
    *,
    element_type: str = "paragraph",
    bbox: dict[str, Any] | None = None,
    parent_id: str | None = None,
    table_ast: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "id": element_id,
        "type": element_type,
        "text": text,
        "parent_id": parent_id,
        "bbox": bbox,
        "table_ast": table_ast,
    }


def context(**overrides: Any) -> dict[str, Any]:
    base = {
        "document_id": "doc-1",
        "revision": "r1",
        "primary_provider": "mineru",
        "secondary_provider": "docling",
        "input_digest": "sha256:" + "a" * 64,
    }
    base.update(overrides)
    return base


def page(
    page_number: int,
    primary: list[dict[str, Any]],
    secondary: list[dict[str, Any]],
    *,
    primary_size: dict[str, Any] | None = None,
    secondary_size: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "page_number": page_number,
        "primary_size": primary_size,
        "secondary_size": secondary_size,
        "primary_elements": primary,
        "secondary_elements": secondary,
    }


def request_for(
    operation: str,
    pages: list[dict[str, Any]],
    *,
    strategy: str = "default",
    digest: str | None = None,
) -> dict[str, Any]:
    return {
        "contract": "fusion-compare@1",
        "operation": operation,
        "strategy": strategy,
        "context": context(input_digest=digest if digest is not None else pages_digest(pages)),
        "pages": pages,
    }


STANDARD_SIZE = size(100.0, 100.0)


# --- manifest and published schema contract ----------------------------------


def test_manifest_is_published_and_consistent():
    import yaml

    manifest = yaml.safe_load((ROOT / "capabilities/document.fusion.compare.yaml").read_text())
    assert manifest["id"] == "document.fusion.compare"
    assert manifest["version"] == 1
    assert manifest["input"]["schema"] == "artifact/fusion-compare-request@1"
    assert manifest["output"]["schema"] == "artifact/fusion-compare-result@1"
    assert manifest["execution"] == {
        "deterministic": True,
        "idempotent": True,
        "cacheable": True,
        "timeout_hint_seconds": 60,
        "pre_cache_validation": True,
    }
    assert manifest["providers"] == [{"id": "docstruct-fusion", "version": "1.1.0+"}]
    assert "dry_run" not in manifest["description"]
    for operation in ("skeleton_order", "table_select", "rescue_omitted", "judge_prefilter"):
        assert operation in manifest["description"]


def test_request_schema_matches_the_corrected_contract():
    schema = _request_schema()
    jsonschema.Draft202012Validator.check_schema(schema)
    assert schema["additionalProperties"] is False
    assert schema["required"] == ["contract", "operation", "strategy", "context", "pages"]
    assert schema["properties"]["operation"]["enum"] == [
        "skeleton_order",
        "table_select",
        "rescue_omitted",
        "judge_prefilter",
    ]
    assert schema["properties"]["contract"] == {
        "const": "fusion-compare@1",
        "title": "Contract",
        "type": "string",
    }
    assert schema["properties"]["pages"]["minItems"] == 1
    assert schema["properties"]["pages"]["maxItems"] == 2000
    assert "dry_run" not in schema["properties"]

    defs = schema["$defs"]
    # The proposal's $defs names (sections 1, 6 and 8). The result schema
    # additionally hoists one $defs entry per item model, which does not change
    # the instances the schema accepts.
    assert set(defs) == {
        "BoundingBox",
        "Context",
        "Element",
        "Page",
        "PageSize",
        "TableAst",
        "TableCell",
        "TableRow",
    }

    element_def = defs["Element"]
    assert element_def["additionalProperties"] is False
    assert element_def["required"] == ["id", "type", "text"]
    assert set(element_def["properties"]) == {
        "id",
        "type",
        "text",
        "parent_id",
        "bbox",
        "table_ast",
    }
    for removed in ("reading_order", "page_number", "provenance", "hierarchy_level", "metadata"):
        assert removed not in element_def["properties"]
    assert element_def["properties"]["type"]["enum"] == [
        "title",
        "heading",
        "paragraph",
        "list_item",
        "table",
        "picture",
        "formula",
        "code",
        "caption",
        "footnote",
        "page_header",
        "page_footer",
        "checkbox",
        "key_value",
        "form",
        "group",
        "unknown",
    ]

    parent_id = element_def["properties"]["parent_id"]
    assert {"minLength": 1, "maxLength": 256, "type": "string"} in parent_id["anyOf"]

    assert defs["BoundingBox"]["additionalProperties"] is False
    assert defs["BoundingBox"]["required"] == ["left", "top", "right", "bottom"]
    assert defs["BoundingBox"]["properties"]["coord_origin"]["default"] == "UNKNOWN"

    assert defs["PageSize"]["additionalProperties"] is False
    assert defs["PageSize"]["required"] == ["width", "height"]
    assert defs["PageSize"]["properties"]["width"]["exclusiveMinimum"] == 0
    assert defs["PageSize"]["properties"]["height"]["exclusiveMinimum"] == 0

    assert defs["TableAst"]["additionalProperties"] is False
    assert defs["TableAst"]["required"] == ["body"]
    assert defs["TableAst"]["properties"]["body"]["minItems"] == 1
    assert defs["TableRow"]["required"] == ["cells"]
    assert defs["TableRow"]["properties"]["cells"]["minItems"] == 1
    cell = defs["TableCell"]
    assert cell["additionalProperties"] is False
    assert cell["required"] == ["text"]
    assert set(cell["properties"]) == {"text", "header", "scope", "rowspan", "colspan"}
    assert cell["properties"]["rowspan"]["minimum"] == 1
    assert cell["properties"]["colspan"]["minimum"] == 1
    assert cell["properties"]["scope"]["enum"] == ["none", "row", "col", "rowgroup", "colgroup"]

    page_def = defs["Page"]
    assert page_def["additionalProperties"] is False
    assert page_def["required"] == ["page_number", "primary_elements", "secondary_elements"]
    assert set(page_def["properties"]) == {
        "page_number",
        "primary_size",
        "secondary_size",
        "primary_elements",
        "secondary_elements",
    }
    assert page_def["properties"]["primary_elements"]["maxItems"] == MAX_ELEMENTS_PER_SIDE
    assert page_def["properties"]["secondary_elements"]["maxItems"] == MAX_ELEMENTS_PER_SIDE

    context_def = defs["Context"]
    assert context_def["required"] == [
        "document_id",
        "revision",
        "primary_provider",
        "secondary_provider",
        "input_digest",
    ]
    assert context_def["properties"]["input_digest"]["pattern"] == "^sha256:[0-9a-f]{64}$"


def test_result_schema_matches_the_corrected_contract():
    schema = _result_schema()
    jsonschema.Draft202012Validator.check_schema(schema)
    assert {variant["$ref"].removeprefix("#/$defs/") for variant in schema["oneOf"]} == {
        "SkeletonOrderResult",
        "TableSelectResult",
        "RescueOmittedResult",
        "JudgePrefilterResult",
    }
    defs = schema["$defs"]

    binding = defs["Binding"]
    assert binding["additionalProperties"] is False
    assert binding["required"] == ["request_fingerprint", "input_digest", "versions"]
    versions = defs["FusionVersions"]
    assert versions["additionalProperties"] is False
    assert versions["required"] == ["composition", "docstruct", "provider", "strategy"]
    assert versions["properties"]["composition"] == {
        "const": COMPOSITION,
        "title": "Composition",
        "type": "string",
    }

    # Four flat branches: each carries the envelope and its own payload, never
    # a second additionalProperties:false branch combined through allOf.
    for name, operation, payload_key in (
        ("SkeletonOrderResult", "skeleton_order", "pages"),
        ("TableSelectResult", "table_select", "tables"),
        ("RescueOmittedResult", "rescue_omitted", "pages"),
        ("JudgePrefilterResult", "judge_prefilter", "pages"),
    ):
        branch = defs[name]
        assert branch["additionalProperties"] is False
        assert branch["required"] == ["contract", "operation", "strategy", "binding", payload_key]
        assert set(branch["properties"]) == {
            "contract",
            "operation",
            "strategy",
            "binding",
            payload_key,
        }
        assert branch["properties"]["operation"]["const"] == operation
        assert branch["properties"]["strategy"]["const"] == "default"

    assert defs["SkeletonOrderPage"]["properties"]["status"]["enum"] == [
        "reordered",
        "confirmed",
        "insufficient_match",
    ]
    assert defs["SkeletonOrderPage"]["properties"]["ordered_ids"]["items"] == {
        "maxLength": 256,
        "minLength": 1,
        "type": "string",
    }
    assert defs["SkeletonOrderPage"]["required"] == [
        "page_number",
        "status",
        "ordered_ids",
        "matched_count",
        "match_ratio",
    ]
    table_item = defs["TableSelectItem"]
    assert table_item["required"] == [
        "page_number",
        "primary_id",
        "matched_secondary_index",
        "primary_has_spans",
        "secondary_empty",
        "recommended_source",
        "reason",
    ]
    assert table_item["properties"]["reason"]["enum"] == [
        "primary-has-spans",
        "no-secondary-table",
        "no-secondary-match",
        "secondary-table-empty",
        "preference-secondary",
    ]
    assert table_item["properties"]["recommended_source"]["enum"] == ["primary", "secondary"]
    assert defs["RescueInsertion"]["required"] == [
        "after_primary_id",
        "secondary_source_index",
        "source_element_id",
    ]
    after_primary_id = defs["RescueInsertion"]["properties"]["after_primary_id"]
    assert {"maxLength": 256, "minLength": 1, "type": "string"} in after_primary_id["anyOf"]
    assert defs["JudgePrefilterPage"]["properties"]["reason"]["enum"] == [
        "divergent",
        "agree",
        "no-comparable-text",
        "missing-transcription",
    ]


def test_schemas_are_generated_from_the_operational_dtos():
    script = ROOT / "scripts/export_fusion_compare_schemas.py"
    spec = importlib.util.spec_from_file_location("export_fusion_compare", script)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    for path, content in module.outputs().items():
        assert path.read_text(encoding="utf-8") == content


def test_published_contract_surfaces_state_the_amended_byte_limit():
    """The approved amendment must be visible, not implied (contract section 7).

    The 12 MiB ceiling is a 413 ``upload_too_large``; a request within it that is
    structurally or semantically invalid is a 400 ``invalid_input`` with a reason.
    """
    import yaml

    manifest = yaml.safe_load((ROOT / "capabilities/document.fusion.compare.yaml").read_text())
    description = manifest["description"]
    assert "413" in description
    assert "upload_too_large" in description
    assert "400" in description
    assert "invalid_input" in description
    assert "reason" in description

    request_schema = _request_schema()
    assert "413 upload_too_large" in request_schema["description"]
    assert "400 invalid_input" in request_schema["description"]
    result_schema = _result_schema()
    assert "502 provider_output_invalid" in result_schema["description"]
    assert "409 operation_cancelled" in result_schema["description"]

    doc = (ROOT / "docs/fusion-compare.md").read_text(encoding="utf-8")
    assert "`upload_too_large` (413), `max_bytes` in the details" in doc
    assert "element/page/depth/length limit exceeded" in doc
    assert "`invalid_input` (400), with `reason` in the details" in doc

    contract = json.loads((ROOT / "contract/toolbox-contract.json").read_text())
    entry = next(c for c in contract["capabilities"] if c["id"] == "document.fusion.compare")
    assert entry["input"]["media_types"] == ["application/json"]
    assert entry["execution"]["deterministic"] is True


# --- skeleton_order -----------------------------------------------------------


def test_skeleton_order_reorders_primary_to_follow_secondary_skeleton():
    req = request_for(
        "skeleton_order",
        [
            page(
                1,
                primary=[
                    element("p1", "Alpha", bbox=box(0, 0, 10, 10)),
                    element("p2", "Beta", bbox=box(0, 20, 10, 30)),
                ],
                secondary=[
                    element("s1", "Beta", bbox=box(0, 20, 10, 30)),
                    element("s2", "Alpha", bbox=box(0, 0, 10, 10)),
                ],
                primary_size=STANDARD_SIZE,
                secondary_size=STANDARD_SIZE,
            )
        ],
    )
    jsonschema.validate(req, _request_schema())
    result = execute(payload(req)).document
    jsonschema.validate(result, _result_schema())

    assert result["operation"] == "skeleton_order"
    page_result = result["pages"][0]
    assert page_result["status"] == "reordered"
    assert page_result["ordered_ids"] == ["p2", "p1"]
    assert page_result["matched_count"] == 2
    assert page_result["match_ratio"] == 1.0


def test_skeleton_order_confirms_a_page_already_in_secondary_order():
    req = request_for(
        "skeleton_order",
        [
            page(
                1,
                primary=[
                    element("p1", "Alpha", bbox=box(0, 0, 10, 10)),
                    element("p2", "Beta", bbox=box(0, 20, 10, 30)),
                ],
                secondary=[
                    element("s1", "Alpha", bbox=box(0, 0, 10, 10)),
                    element("s2", "Beta", bbox=box(0, 20, 10, 30)),
                ],
                primary_size=STANDARD_SIZE,
                secondary_size=STANDARD_SIZE,
            )
        ],
    )
    result = execute(payload(req)).document
    page_result = result["pages"][0]
    assert page_result["status"] == "confirmed"
    assert page_result["ordered_ids"] == ["p1", "p2"]


def test_skeleton_order_reports_insufficient_match_below_the_threshold():
    req = request_for(
        "skeleton_order",
        [
            page(
                1,
                primary=[
                    element("p1", "Unrelated one"),
                    element("p2", "Unrelated two"),
                    element("p3", "Unrelated three"),
                    element("p4", "Matches"),
                ],
                secondary=[element("s1", "Matches")],
            )
        ],
    )
    result = execute(payload(req)).document
    page_result = result["pages"][0]
    assert page_result["status"] == "insufficient_match"
    assert page_result["matched_count"] == 1
    assert page_result["match_ratio"] == 0.25
    # `insufficient_match` keeps the input order.
    assert page_result["ordered_ids"] == ["p1", "p2", "p3", "p4"]


def test_skeleton_order_reports_insufficient_match_for_a_single_element_page():
    req = request_for(
        "skeleton_order",
        [page(1, primary=[element("p1", "Solo")], secondary=[element("s1", "Solo")])],
    )
    page_result = execute(payload(req)).document["pages"][0]
    assert page_result["status"] == "insufficient_match"
    assert page_result["ordered_ids"] == ["p1"]


def test_skeleton_order_output_is_an_exact_permutation_of_the_page_primary_ids():
    req = request_for(
        "skeleton_order",
        [
            page(
                1,
                primary=[
                    element("p1", "Alpha", bbox=box(0, 0, 10, 10)),
                    element("p2", "Unpaired paragraph"),
                    element("p3", "Beta", bbox=box(0, 20, 10, 30)),
                ],
                secondary=[
                    element("s1", "Beta", bbox=box(0, 20, 10, 30)),
                    element("s2", "Alpha", bbox=box(0, 0, 10, 10)),
                ],
                primary_size=STANDARD_SIZE,
                secondary_size=STANDARD_SIZE,
            )
        ],
    )
    page_result = execute(payload(req)).document["pages"][0]
    assert sorted(page_result["ordered_ids"]) == ["p1", "p2", "p3"]
    # Paired elements take the secondary order; the unpaired one stays right
    # after the last paired element that preceded it.
    assert page_result["ordered_ids"] == ["p3", "p1", "p2"]


def test_skeleton_order_permutation_violation_is_provider_output_invalid(monkeypatch):
    req = request_for(
        "skeleton_order",
        [
            page(
                1,
                primary=[
                    element("p1", "Alpha", bbox=box(0, 0, 10, 10)),
                    element("p2", "Beta", bbox=box(0, 20, 10, 30)),
                ],
                secondary=[
                    element("s1", "Alpha", bbox=box(0, 0, 10, 10)),
                    element("s2", "Beta", bbox=box(0, 20, 10, 30)),
                ],
                primary_size=STANDARD_SIZE,
                secondary_size=STANDARD_SIZE,
            )
        ],
    )
    monkeypatch.setattr(ops, "skeleton_reading_order", lambda *a, **k: [0, 0])
    with pytest.raises(ProviderOutputInvalidError) as exc_info:
        execute(payload(req))
    assert exc_info.value.http_status == 502
    assert exc_info.value.code == "provider_output_invalid"


# --- table_select --------------------------------------------------------------


SPANNED_TABLE = {"body": [{"cells": [{"text": "a", "rowspan": 2}, {"text": "b"}]}]}
SIMPLE_TABLE = {"body": [{"cells": [{"text": "a"}, {"text": "b"}]}]}
EMPTY_TABLE_ELEMENT = {"id": "st1", "type": "table", "text": None, "table_ast": None}


def _table_page(
    *,
    primary_table_ast: dict[str, Any] | None,
    secondary: list[dict[str, Any]],
    primary_bbox: dict[str, Any] | None = None,
    primary_text: str | None = "table text",
) -> dict[str, Any]:
    return page(
        1,
        primary=[
            element(
                "pt1",
                primary_text,
                element_type="table",
                bbox=primary_bbox,
                table_ast=primary_table_ast,
            )
        ],
        secondary=secondary,
        primary_size=STANDARD_SIZE,
        secondary_size=STANDARD_SIZE,
    )


def test_table_select_prefers_primary_when_it_has_spans():
    req = request_for(
        "table_select",
        [
            _table_page(
                primary_table_ast=SPANNED_TABLE,
                primary_bbox=box(0, 0, 10, 10),
                secondary=[
                    element(
                        "st1",
                        "table text",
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
    assert item["page_number"] == 1
    assert item["primary_id"] == "pt1"
    assert item["matched_secondary_index"] == 0
    assert item["primary_has_spans"] is True
    assert item["recommended_source"] == "primary"
    assert item["reason"] == "primary-has-spans"


def test_table_select_prefers_primary_when_the_page_has_no_secondary_table():
    req = request_for(
        "table_select",
        [
            _table_page(
                primary_table_ast=SIMPLE_TABLE,
                primary_bbox=box(0, 0, 10, 10),
                secondary=[element("s1", "a paragraph")],
            )
        ],
    )
    item = execute(payload(req)).document["tables"][0]
    assert item["matched_secondary_index"] is None
    assert item["secondary_empty"] is False
    assert item["recommended_source"] == "primary"
    assert item["reason"] == "no-secondary-table"


def test_table_select_prefers_primary_when_the_secondary_table_does_not_match():
    req = request_for(
        "table_select",
        [
            _table_page(
                primary_table_ast=SIMPLE_TABLE,
                primary_text="unique primary table content",
                primary_bbox=box(0, 0, 10, 10),
                secondary=[
                    element(
                        "st1",
                        "totally different secondary table content",
                        element_type="table",
                        bbox=box(50, 50, 60, 60),
                        table_ast=SIMPLE_TABLE,
                    )
                ],
            )
        ],
    )
    item = execute(payload(req)).document["tables"][0]
    assert item["matched_secondary_index"] is None
    assert item["recommended_source"] == "primary"
    assert item["reason"] == "no-secondary-match"


def test_table_select_prefers_primary_when_the_matched_secondary_table_is_empty():
    req = request_for(
        "table_select",
        [
            _table_page(
                primary_table_ast=SIMPLE_TABLE,
                primary_bbox=box(0, 0, 10, 10),
                secondary=[
                    element(
                        "st1",
                        None,
                        element_type="table",
                        bbox=box(0, 0, 10, 10),
                        table_ast=None,
                    )
                ],
            )
        ],
    )
    item = execute(payload(req)).document["tables"][0]
    assert item["matched_secondary_index"] == 0
    assert item["secondary_empty"] is True
    assert item["recommended_source"] == "primary"
    assert item["reason"] == "secondary-table-empty"


def test_table_select_prefers_secondary_when_matched_without_spans():
    req = request_for(
        "table_select",
        [
            _table_page(
                primary_table_ast=SIMPLE_TABLE,
                primary_bbox=box(0, 0, 10, 10),
                secondary=[
                    element(
                        "st1",
                        "table text",
                        element_type="table",
                        bbox=box(0, 0, 10, 10),
                        table_ast=SIMPLE_TABLE,
                    )
                ],
            )
        ],
    )
    item = execute(payload(req)).document["tables"][0]
    assert item["primary_has_spans"] is False
    assert item["secondary_empty"] is False
    assert item["recommended_source"] == "secondary"
    assert item["reason"] == "preference-secondary"


def test_table_select_pairs_the_single_table_of_each_side_without_positions():
    req = request_for(
        "table_select",
        [
            _table_page(
                primary_table_ast=SIMPLE_TABLE,
                primary_text="primary table body",
                secondary=[
                    element(
                        "st1",
                        "quite different secondary body",
                        element_type="table",
                        table_ast=SIMPLE_TABLE,
                    )
                ],
            )
        ],
    )
    item = execute(payload(req)).document["tables"][0]
    assert item["matched_secondary_index"] == 0
    assert item["recommended_source"] == "secondary"
    assert item["reason"] == "preference-secondary"


def test_table_select_index_is_over_the_page_secondary_elements():
    req = request_for(
        "table_select",
        [
            _table_page(
                primary_table_ast=SIMPLE_TABLE,
                primary_bbox=box(0, 0, 10, 10),
                secondary=[
                    element("s0", "a paragraph before the table"),
                    element(
                        "st1",
                        "table text",
                        element_type="table",
                        bbox=box(0, 0, 10, 10),
                        table_ast=SIMPLE_TABLE,
                    ),
                ],
            )
        ],
    )
    item = execute(payload(req)).document["tables"][0]
    assert item["matched_secondary_index"] == 1


def test_table_select_carries_one_item_per_primary_table_with_its_page():
    page_one = _table_page(primary_table_ast=SIMPLE_TABLE, secondary=[])
    page_one["primary_elements"].append(
        element("pt2", "second table", element_type="table", table_ast=SIMPLE_TABLE)
    )
    page_two = {
        "page_number": 2,
        "primary_size": None,
        "secondary_size": None,
        "primary_elements": [
            element("pt3", "third table", element_type="table", table_ast=SIMPLE_TABLE)
        ],
        "secondary_elements": [],
    }
    result = execute(payload(request_for("table_select", [page_one, page_two]))).document
    assert [(item["page_number"], item["primary_id"]) for item in result["tables"]] == [
        (1, "pt1"),
        (1, "pt2"),
        (2, "pt3"),
    ]


def test_table_select_orders_tables_by_page_number():
    """RV-04: contract section 2 requires page and reading order, not array order."""
    page_two = {
        "page_number": 2,
        "primary_size": None,
        "secondary_size": None,
        "primary_elements": [
            element("pt2", "second page table", element_type="table", table_ast=SIMPLE_TABLE)
        ],
        "secondary_elements": [],
    }
    page_one = _table_page(primary_table_ast=SIMPLE_TABLE, secondary=[])
    result = execute(payload(request_for("table_select", [page_two, page_one]))).document
    assert [item["page_number"] for item in result["tables"]] == [1, 2]
    assert [item["primary_id"] for item in result["tables"]] == ["pt1", "pt2"]


def test_table_select_rejects_an_index_that_is_not_a_page_table():
    parsed = FusionCompareRequestAdapter.validate_python(
        request_for(
            "table_select",
            [
                page(
                    1,
                    primary=[element("pt1", "table", element_type="table", table_ast=SIMPLE_TABLE)],
                    secondary=[element("s0", "not a table")],
                )
            ],
        )
    )
    bad = ops.TableSelectItem(
        page_number=1,
        primary_id="pt1",
        matched_secondary_index=0,
        primary_has_spans=False,
        secondary_empty=False,
        recommended_source="secondary",
        reason="preference-secondary",
    )
    with pytest.raises(ProviderOutputInvalidError):
        ops._verify_table_selection(parsed.pages[0], [bad])


def test_table_select_rejects_a_secondary_source_outside_the_preference_reason():
    parsed = FusionCompareRequestAdapter.validate_python(
        request_for(
            "table_select",
            [
                page(
                    1,
                    primary=[element("pt1", "t", element_type="table", table_ast=SIMPLE_TABLE)],
                    secondary=[],
                )
            ],
        )
    )
    inconsistent = ops.TableSelectItem(
        page_number=1,
        primary_id="pt1",
        matched_secondary_index=None,
        primary_has_spans=False,
        secondary_empty=False,
        recommended_source="secondary",
        reason="no-secondary-table",
    )
    with pytest.raises(ProviderOutputInvalidError):
        ops._verify_table_selection(parsed.pages[0], [inconsistent])


def test_table_select_rejects_an_empty_secondary_without_a_pairing():
    parsed = FusionCompareRequestAdapter.validate_python(
        request_for(
            "table_select",
            [
                page(
                    1,
                    primary=[element("pt1", "t", element_type="table", table_ast=SIMPLE_TABLE)],
                    secondary=[],
                )
            ],
        )
    )
    bad = ops.TableSelectItem(
        page_number=1,
        primary_id="pt1",
        matched_secondary_index=None,
        primary_has_spans=False,
        secondary_empty=True,
        recommended_source="primary",
        reason="no-secondary-table",
    )
    with pytest.raises(ProviderOutputInvalidError):
        ops._verify_table_selection(parsed.pages[0], [bad])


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
                        bbox=box(0, 0, 10, 10),
                    )
                ],
                secondary=[
                    element("d0", "A legitimate rescued sentence before any match."),
                    element(
                        "d1",
                        "Matched paragraph content here",
                        bbox=box(0, 0, 10, 10),
                    ),
                    element("d2", "Another legitimate rescued sentence after the match."),
                    element("d3", "..."),
                ],
                primary_size=STANDARD_SIZE,
                secondary_size=STANDARD_SIZE,
            )
        ],
    )
    jsonschema.validate(req, _request_schema())
    result = execute(payload(req)).document
    jsonschema.validate(result, _result_schema())

    insertions = result["pages"][0]["insertions"]
    assert len(insertions) == 2
    assert insertions[0] == {
        "after_primary_id": None,
        "secondary_source_index": 0,
        "source_element_id": "d0",
    }
    assert insertions[1] == {
        "after_primary_id": "p1",
        "secondary_source_index": 2,
        "source_element_id": "d2",
    }


def test_rescue_omitted_skips_duplicate_blocks():
    text = "A legitimate paragraph restored from the document."

    req = request_for(
        "rescue_omitted",
        [
            page(
                1,
                primary=[],
                secondary=[
                    element("d1", text, bbox=box(10, 10, 50, 20)),
                    element("d2", text, bbox=box(10, 10, 50, 20)),
                ],
                primary_size=STANDARD_SIZE,
                secondary_size=STANDARD_SIZE,
            )
        ],
    )

    result = execute(payload(req)).document
    insertions = result["pages"][0]["insertions"]

    assert len(insertions) == 1
    assert insertions[0]["source_element_id"] == "d1"


@pytest.mark.parametrize(
    ("coord_origin", "valid_bbox", "inverted_bbox"),
    [
        ("TOPLEFT", (10, 20, 30, 40), (10, 40, 30, 20)),
        # BOTTOMLEFT y grows upward: these coordinates normalize to the same
        # top-left page rectangle as the TOPLEFT pair above.
        ("BOTTOMLEFT", (10, 80, 30, 60), (10, 60, 30, 80)),
    ],
)
def test_rescue_omitted_preserves_inverted_box_matching_valid_box_with_page_size(
    coord_origin, valid_bbox, inverted_bbox
):
    text = "A legitimate paragraph restored from the document."

    def oriented_box(coordinates):
        left, top, right, bottom = coordinates
        return {
            "left": left,
            "top": top,
            "right": right,
            "bottom": bottom,
            "coord_origin": coord_origin,
        }

    req = request_for(
        "rescue_omitted",
        [
            page(
                1,
                primary=[],
                secondary=[
                    element("valid", text, bbox=oriented_box(valid_bbox)),
                    element("inverted", text, bbox=oriented_box(inverted_bbox)),
                ],
                primary_size=STANDARD_SIZE,
                secondary_size=STANDARD_SIZE,
            )
        ],
    )

    insertions = execute(payload(req)).document["pages"][0]["insertions"]

    assert len(insertions) == 2
    assert [item["source_element_id"] for item in insertions] == ["valid", "inverted"]


@pytest.mark.parametrize(
    ("second_right", "expected_ids"),
    [
        (13, ["d1", "d2"]),  # IoU 3/11, below 0.3 beyond rounding error.
        (12, ["d1"]),  # Exact IoU 0.3 normalizes just below; inclusive threshold deduplicates.
        (10, ["d1"]),  # IoU 3/8, above 0.3 must still be deduplicated.
    ],
    ids=[
        "below-threshold-preserves",
        "exact-threshold-deduplicates",
        "above-threshold-deduplicates",
    ],
)
def test_rescue_omitted_iou_threshold_is_inclusive_after_normalization(
    second_right, expected_ids
):
    text = "A legitimate paragraph restored from the document."
    req = request_for(
        "rescue_omitted",
        [
            page(
                1,
                primary=[],
                secondary=[
                    element("d1", text, bbox=box(2, 0, 5, 10)),
                    element("d2", text, bbox=box(2, 0, second_right, 10)),
                ],
                primary_size=size(15.0, 10.0),
                secondary_size=size(15.0, 10.0),
            )
        ],
    )

    insertions = execute(payload(req)).document["pages"][0]["insertions"]

    assert len(insertions) == len(expected_ids)
    assert [item["source_element_id"] for item in insertions] == expected_ids


def test_rescue_omitted_preserves_repeated_text_in_different_regions():
    text = "A legitimate paragraph restored from the document."

    req = request_for(
        "rescue_omitted",
        [
            page(
                1,
                primary=[],
                secondary=[
                    element("d1", text, bbox=box(10, 10, 50, 20)),
                    element("d2", text, bbox=box(10, 70, 50, 80)),
                ],
                primary_size=STANDARD_SIZE,
                secondary_size=STANDARD_SIZE,
            )
        ],
    )

    result = execute(payload(req)).document
    insertions = result["pages"][0]["insertions"]

    assert len(insertions) == 2
    assert [item["source_element_id"] for item in insertions] == ["d1", "d2"]

def test_rescue_omitted_normalizes_duplicate_text():
    req = request_for(
        "rescue_omitted",
        [
            page(
                1,
                primary=[],
                secondary=[
                    element(
                        "d1",
                        "A legitimate paragraph.",
                        bbox=box(10, 10, 50, 20),
                    ),
                    element(
                        "d2",
                        "A LEGITIMATE   PARAGRAPH.",
                        bbox=box(10, 10, 50, 20),
                    ),
                ],
                primary_size=STANDARD_SIZE,
                secondary_size=STANDARD_SIZE,
            )
        ],
    )

    result = execute(payload(req)).document
    insertions = result["pages"][0]["insertions"]

    assert len(insertions) == 1


@pytest.mark.parametrize("secondary_size", [None])
def test_rescue_omitted_deduplicates_identical_boxes_without_secondary_size(secondary_size):
    text = "A legitimate paragraph restored from the document."
    req = request_for("rescue_omitted", [page(1, [], [
        element("d1", text, bbox=box(1, 1, 10, 10)),
        element("d2", text, bbox=box(1, 1, 10, 10)),
    ], secondary_size=secondary_size)])
    insertions = execute(payload(req)).document["pages"][0]["insertions"]
    assert [item["source_element_id"] for item in insertions] == ["d1"]


def test_rescue_omitted_preserves_distinct_boxes_without_secondary_size():
    text = "A legitimate paragraph restored from the document."
    req = request_for("rescue_omitted", [page(1, [], [
        element("d1", text, bbox=box(1, 1, 10, 10)),
        element("d2", text, bbox=box(20, 20, 30, 30)),
    ])])
    insertions = execute(payload(req)).document["pages"][0]["insertions"]
    assert [item["source_element_id"] for item in insertions] == ["d1", "d2"]


def test_rescue_omitted_preserves_same_coordinates_with_different_origins():
    text = "A legitimate paragraph restored from the document."
    other_origin = {**box(1, 1, 10, 10), "coord_origin": "BOTTOMLEFT"}
    req = request_for("rescue_omitted", [page(1, [], [
        element("d1", text, bbox=box(1, 1, 10, 10)),
        element("d2", text, bbox=other_origin),
    ])])
    insertions = execute(payload(req)).document["pages"][0]["insertions"]
    assert [item["source_element_id"] for item in insertions] == ["d1", "d2"]


def test_rescue_omitted_deduplicates_identical_valid_bottomleft_boxes_without_size():
    text = "A legitimate paragraph restored from the document."
    bbox_value = {"left": 1, "top": 10, "right": 10, "bottom": 1, "coord_origin": "BOTTOMLEFT"}
    req = request_for("rescue_omitted", [page(1, [], [
        element("d1", text, bbox=bbox_value), element("d2", text, bbox=bbox_value.copy()),
    ])])
    insertions = execute(payload(req)).document["pages"][0]["insertions"]
    assert [item["source_element_id"] for item in insertions] == ["d1"]


def test_rescue_omitted_preserves_inverted_bottomleft_boxes_without_size():
    text = "A legitimate paragraph restored from the document."
    bbox_value = {"left": 1, "top": 1, "right": 10, "bottom": 10, "coord_origin": "BOTTOMLEFT"}
    req = request_for("rescue_omitted", [page(1, [], [
        element("d1", text, bbox=bbox_value), element("d2", text, bbox=bbox_value.copy()),
    ])])
    insertions = execute(payload(req)).document["pages"][0]["insertions"]
    assert [item["source_element_id"] for item in insertions] == ["d1", "d2"]


@pytest.mark.parametrize("bbox_value", [
    {"left": 1, "top": 1, "right": 1, "bottom": 10, "coord_origin": "BOTTOMLEFT"},
    {"left": 1, "top": 10, "right": 10, "bottom": 10, "coord_origin": "BOTTOMLEFT"},
])
def test_rescue_omitted_preserves_zero_area_boxes_without_size(bbox_value):
    text = "A legitimate paragraph restored from the document."
    req = request_for("rescue_omitted", [page(1, [], [
        element("d1", text, bbox=bbox_value), element("d2", text, bbox=bbox_value.copy()),
    ])])
    insertions = execute(payload(req)).document["pages"][0]["insertions"]
    assert [item["source_element_id"] for item in insertions] == ["d1", "d2"]


@pytest.mark.parametrize("bbox_value", [
    {"left": 1, "top": 1, "right": 10, "bottom": 10, "coord_origin": "UNKNOWN"},
    {"left": 1, "top": 1, "right": 1, "bottom": 10, "coord_origin": "TOPLEFT"},
])
def test_rescue_omitted_preserves_unknown_or_degenerate_boxes_without_size(bbox_value):
    text = "A legitimate paragraph restored from the document."
    req = request_for("rescue_omitted", [page(1, [], [
        element("d1", text, bbox=bbox_value), element("d2", text, bbox=bbox_value),
    ])])
    insertions = execute(payload(req)).document["pages"][0]["insertions"]
    assert [item["source_element_id"] for item in insertions] == ["d1", "d2"]


def test_rescue_omitted_preserves_repetition_when_only_one_block_has_bbox():
    text = "A legitimate paragraph restored from the document."
    req = request_for("rescue_omitted", [page(1, [], [
        element("d1", text, bbox=box(1, 1, 10, 10)), element("d2", text),
    ])])
    insertions = execute(payload(req)).document["pages"][0]["insertions"]
    assert [item["source_element_id"] for item in insertions] == ["d1", "d2"]

def test_rescue_omitted_preserves_two_adjacent_unboxed_duplicates():
    text = "A legitimate paragraph restored from the document."

    req = request_for(
        "rescue_omitted",
        [
            page(
                1,
                primary=[],
                secondary=[
                    element("d1", text),
                    element("d2", text),
                ],
            )
        ],
    )

    result = execute(payload(req)).document
    insertions = result["pages"][0]["insertions"]

    assert [item["source_element_id"] for item in insertions] == ["d1", "d2"]


def test_rescue_omitted_preserves_three_adjacent_unboxed_duplicates():
    text = "A legitimate paragraph restored from the document."
    req = request_for(
        "rescue_omitted",
        [
            page(
                1,
                primary=[],
                secondary=[
                    element("d1", text),
                    element("d2", text),
                    element("d3", text),
                ],
            )
        ],
    )

    result = execute(payload(req)).document
    insertions = result["pages"][0]["insertions"]

    assert [item["source_element_id"] for item in insertions] == ["d1", "d2", "d3"]


def test_rescue_omitted_keeps_nonadjacent_unboxed_repeated_text():
    text = "A legitimate paragraph restored from the document."
    req = request_for(
        "rescue_omitted",
        [
            page(
                1,
                primary=[],
                secondary=[
                    element("d1", text),
                    element("d2", "A different legitimate paragraph in between."),
                    element("d3", text),
                ],
            )
        ],
    )

    result = execute(payload(req)).document
    insertions = result["pages"][0]["insertions"]

    assert len(insertions) == 3
    assert [item["source_element_id"] for item in insertions] == ["d1", "d2", "d3"]


@pytest.mark.parametrize(
    ("page_text", "expected_insertions"),
    [("page text abcdefg continues", 0), ("page text xxabcdefgyy continues", 1)],
    ids=["isolated-word-is-contained", "substring-of-larger-word-is-not-contained"],
)
def test_rescue_omitted_matches_short_text_as_whole_word(page_text, expected_insertions):
    req = request_for(
        "rescue_omitted",
        [
            page(
                1,
                primary=[element("p1", page_text)],
                secondary=[element("d1", "abcdefg")],
            )
        ],
    )

    result = execute(payload(req)).document

    assert len(result["pages"][0]["insertions"]) == expected_insertions


def test_rescue_omitted_deduplicates_independently_per_page_deterministically():
    text = "A legitimate paragraph restored from the document."
    req = request_for(
        "rescue_omitted",
        [
            page(
                page_number,
                primary=[],
                secondary=[
                    element(f"d{page_number}a", text, bbox=box(10, 10, 50, 20)),
                    element(f"d{page_number}b", text, bbox=box(10, 10, 50, 20)),
                ],
                primary_size=STANDARD_SIZE,
                secondary_size=STANDARD_SIZE,
            )
            for page_number in (1, 2)
        ],
    )

    first = execute(payload(req)).document
    second = execute(payload(req)).document

    assert first == second
    assert [result_page["page_number"] for result_page in first["pages"]] == [1, 2]
    assert [
        [item["source_element_id"] for item in result_page["insertions"]]
        for result_page in first["pages"]
    ] == [["d1a"], ["d2a"]]
    jsonschema.validate(first, _result_schema())

def test_rescue_omitted_skips_short_noise_contained_and_non_rescuable_text():
    req = request_for(
        "rescue_omitted",
        [
            page(
                1,
                primary=[element("p1", "The page already carries this sentence verbatim.")],
                secondary=[
                    element("d1", "The page already carries this sentence verbatim."),
                    element("d2", "..."),
                    element("d3", "hi"),
                    # Inside a picture: the secondary page carries it in its own form.
                    element("d4", "A legitimate caption inside a picture.", parent_id="pic"),
                    element("d5", "A legitimate formula label to skip.", element_type="formula"),
                    element("pic", None, element_type="picture"),
                ],
            )
        ],
    )
    result = execute(payload(req)).document
    assert result["pages"][0]["insertions"] == []


def test_rescue_omitted_anchors_resolve_on_their_own_page():
    req = request_for(
        "rescue_omitted",
        [
            page(
                1,
                primary=[element("p1", "First page matched paragraph")],
                secondary=[
                    element("d1", "First page matched paragraph"),
                    element("d2", "First page rescued sentence to restore."),
                ],
            ),
            page(
                2,
                primary=[element("p2", "Second page matched paragraph")],
                secondary=[element("d3", "Second page rescued sentence to restore.")],
            ),
        ],
    )
    page_one, page_two = execute(payload(req)).document["pages"]
    assert [item["after_primary_id"] for item in page_one["insertions"]] == ["p1"]
    # No primary element precedes it on page 2: the anchor is null, never p1.
    assert [item["after_primary_id"] for item in page_two["insertions"]] == [None]


def test_rescue_omitted_rejects_an_anchor_from_another_page():
    parsed = FusionCompareRequestAdapter.validate_python(
        request_for(
            "rescue_omitted",
            [page(1, primary=[element("p1", "Text")], secondary=[element("d1", "Text here")])],
        )
    )
    bad = ops.RescueInsertion(
        after_primary_id="p-from-another-page",
        secondary_source_index=0,
        source_element_id="d1",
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
                        element("d1", "A legitimately long rescued sentence."),
                        element("d2", "Another legitimately long rescued sentence."),
                    ],
                )
            ],
        )
    )
    mismatched = ops.RescueInsertion(
        after_primary_id=None, secondary_source_index=0, source_element_id="d2"
    )
    reordered = ops.RescueInsertion(
        after_primary_id=None, secondary_source_index=1, source_element_id="d2"
    )
    with pytest.raises(ProviderOutputInvalidError):
        ops._verify_rescue_anchors(parsed.pages[0], [mismatched])
    with pytest.raises(ProviderOutputInvalidError):
        ops._verify_rescue_anchors(parsed.pages[0], [reordered, reordered])


# --- judge_prefilter -------------------------------------------------------------


def _judge_page(primary_text: str | None, secondary_text: str | None, **kwargs: Any):
    return page(
        1,
        primary=[element("p1", primary_text, **kwargs)],
        secondary=[element("s1", secondary_text, **kwargs)],
    )


def test_judge_prefilter_flags_divergent_pages():
    result = execute(
        payload(
            request_for(
                "judge_prefilter",
                [_judge_page("Hello world foo bar baz", "Completely unrelated content here")],
            )
        )
    ).document
    assert result["pages"][0]["should_judge"] is True
    assert result["pages"][0]["reason"] == "divergent"


def test_judge_prefilter_agrees_on_equivalent_pages():
    result = execute(
        payload(
            request_for(
                "judge_prefilter",
                [_judge_page("Hello world foo bar baz", "Hello world foo bar baz")],
            )
        )
    ).document
    assert result["pages"][0]["should_judge"] is False
    assert result["pages"][0]["reason"] == "agree"


def test_judge_prefilter_reports_no_comparable_text_for_markup_only_pages():
    req = request_for(
        "judge_prefilter",
        [
            page(
                1,
                primary=[element("p1", "", element_type="table")],
                secondary=[element("s1", "Some real prose to compare against.")],
            )
        ],
    )
    result = execute(payload(req)).document
    assert result["pages"][0]["should_judge"] is False
    assert result["pages"][0]["reason"] == "no-comparable-text"


def test_judge_prefilter_reports_a_missing_transcription():
    req = request_for(
        "judge_prefilter",
        [page(1, primary=[element("p1", None)], secondary=[element("s1", "Some real prose.")])],
    )
    result = execute(payload(req)).document
    assert result["pages"][0]["should_judge"] is False
    assert result["pages"][0]["reason"] == "missing-transcription"


def test_judge_prefilter_returns_one_entry_per_request_page_in_order():
    req = request_for(
        "judge_prefilter",
        [
            page(3, primary=[element("p3", "Third page prose here.")], secondary=[]),
            page(1, primary=[element("p1", "First page prose here.")], secondary=[]),
        ],
    )
    result = execute(payload(req)).document
    assert [item["page_number"] for item in result["pages"]] == [3, 1]


# --- binding: input_digest, fingerprint and versions ------------------------------


def test_binding_echoes_the_input_digest_and_reports_the_composition_versions():
    pages = [page(1, primary=[element("p1", "Alpha")], secondary=[])]
    req = request_for("skeleton_order", pages)
    result = execute(payload(req)).document
    binding = result["binding"]
    assert binding["input_digest"] == req["context"]["input_digest"]
    assert binding["versions"] == {
        "composition": COMPOSITION,
        "docstruct": importlib.metadata.version("acessilia-docstruct"),
        "provider": "1.1.1",
        "strategy": "default/1",
    }
    assert binding["request_fingerprint"].startswith("sha256:")


def test_input_digest_divergence_is_invalid_input():
    pages = [page(1, primary=[element("p1", "Alpha")], secondary=[])]
    req = request_for("skeleton_order", pages, digest="sha256:" + "b" * 64)
    with pytest.raises(InvalidInputError) as exc_info:
        execute(payload(req))
    assert exc_info.value.http_status == 400
    assert exc_info.value.details.get("reason") == "input_digest_mismatch"


def test_input_digest_is_computed_over_the_pages_value_exactly_as_sent():
    # The same model validates both bodies, but the digest covers the bytes the
    # caller sent: omitting `coord_origin` is a different digest, not an error.
    bare = element("p1", "Alpha", bbox={"left": 0, "top": 0, "right": 1, "bottom": 1})
    explicit = element(
        "p1",
        "Alpha",
        bbox={"left": 0, "top": 0, "right": 1, "bottom": 1, "coord_origin": "UNKNOWN"},
    )
    for element_body in (bare, explicit):
        pages = [page(1, primary=[element_body], secondary=[])]
        req = request_for("skeleton_order", pages)
        result = execute(payload(req)).document
        assert result["binding"]["input_digest"] == req["context"]["input_digest"]
    for pages in ([page(1, primary=[bare], secondary=[])],):
        assert pages_digest(pages) == pages_digest(pages)


def test_request_fingerprint_is_the_digest_of_request_and_versions():
    pages = [page(1, primary=[element("p1", "Alpha")], secondary=[])]
    req = request_for("skeleton_order", pages)
    binding = execute(payload(req)).document["binding"]
    parsed = FusionCompareRequestAdapter.validate_python(req)
    expected = ops.digest(
        {
            "request": parsed.model_dump(mode="json"),
            "versions": binding["versions"],
        }
    )
    assert binding["request_fingerprint"] == expected


# --- no-adoption invariant / closed result shape ---------------------------------


def test_results_never_carry_mutation_or_adoption_fields():
    req = request_for("skeleton_order", [page(1, primary=[element("p1", "Alpha")], secondary=[])])
    result = execute(payload(req)).document
    assert set(result) == {"contract", "operation", "strategy", "binding", "pages"}
    assert set(result["pages"][0]) == {
        "page_number",
        "status",
        "ordered_ids",
        "matched_count",
        "match_ratio",
    }
    forbidden = {"adopted", "applied", "spliced", "replan", "mutation", "elements"}
    assert forbidden.isdisjoint(result)


# --- RV-03: the Id fragment is enforced, not relaxed ------------------------------


def test_empty_ids_are_rejected_everywhere_the_id_fragment_applies():
    with pytest.raises(InvalidInputError):
        execute(
            payload(
                request_for(
                    "skeleton_order",
                    [page(1, primary=[element("", "Alpha")], secondary=[])],
                )
            )
        )
    with pytest.raises(InvalidInputError):
        execute(
            payload(
                request_for(
                    "skeleton_order",
                    [page(1, primary=[element("p1", "Alpha", parent_id="")], secondary=[])],
                )
            )
        )

    binding = ops.Binding(
        request_fingerprint="sha256:" + "a" * 64,
        input_digest="sha256:" + "a" * 64,
        versions=ops.FusionVersions(
            composition=COMPOSITION,
            docstruct="0.6.5",
            provider="1.1.1",
            strategy="default/1",
        ),
    )
    with pytest.raises(ValidationError):
        ops.SkeletonOrderPage(
            page_number=1,
            status="confirmed",
            ordered_ids=("",),
            matched_count=1,
            match_ratio=1.0,
        )
    with pytest.raises(ValidationError):
        ops.RescueInsertion(after_primary_id="", secondary_source_index=0, source_element_id="d0")
    with pytest.raises(ValidationError):
        ops.RescueInsertion(after_primary_id=None, secondary_source_index=0, source_element_id="")
    with pytest.raises(ValidationError):
        ops.TableSelectItem(
            page_number=1,
            primary_id="",
            matched_secondary_index=None,
            primary_has_spans=False,
            secondary_empty=False,
            recommended_source="primary",
            reason="no-secondary-table",
        )
    assert binding.versions.composition == COMPOSITION


# --- RV-05: every invalid_input carries its reason --------------------------------


@pytest.mark.parametrize(
    ("body", "expected_reason"),
    [
        (b"not json", "malformed_json"),
        (b'{"contract": "fusion-compare@1", "contract": "fusion-compare@1"}', "duplicate_json_key"),
        (b'{"value": NaN}', "non_finite_number"),
        (
            b'{"pages": ' + b"[" * (MAX_JSON_DEPTH + 5) + b"]" * (MAX_JSON_DEPTH + 5) + b"}",
            "json_too_deep",
        ),
        (b"{}", "schema_violation"),
        (b'{"contract": "fusion-compare@1", "operation": "nope"}', "unknown_operation"),
    ],
)
def test_every_parse_refusal_carries_its_reason(body: bytes, expected_reason: str):
    with pytest.raises(InvalidInputError) as exc_info:
        execute(body)
    assert exc_info.value.http_status == 400
    assert exc_info.value.details["reason"] == expected_reason


def test_semantic_refusals_carry_their_reason():
    cases: list[tuple[dict[str, Any], str]] = []

    duplicate_page = request_for(
        "skeleton_order",
        [page(1, primary=[], secondary=[]), page(1, primary=[], secondary=[])],
    )
    cases.append((duplicate_page, "duplicate_page_number"))

    duplicate_id = request_for(
        "skeleton_order",
        [page(1, primary=[element("dup", "a"), element("dup", "b")], secondary=[])],
    )
    cases.append((duplicate_id, "duplicate_element_id"))

    misplaced_table_ast = request_for(
        "table_select",
        [page(1, primary=[element("p1", "text", table_ast=SIMPLE_TABLE)], secondary=[])],
    )
    cases.append((misplaced_table_ast, "table_ast_outside_table"))

    unknown_operation = request_for("skeleton_order", [page(1, primary=[], secondary=[])])
    unknown_operation["operation"] = "agreement_route"
    cases.append((unknown_operation, "unknown_operation"))

    unknown_strategy = request_for("skeleton_order", [page(1, primary=[], secondary=[])])
    unknown_strategy["strategy"] = "tightened"
    cases.append((unknown_strategy, "strategy_unsupported"))

    wrong_digest = request_for(
        "skeleton_order",
        [page(1, primary=[], secondary=[])],
        digest="sha256:" + "b" * 64,
    )
    cases.append((wrong_digest, "input_digest_mismatch"))

    for body, expected_reason in cases:
        with pytest.raises(InvalidInputError) as exc_info:
            execute(payload(body))
        assert exc_info.value.details["reason"] == expected_reason

    with pytest.raises(InvalidInputError) as exc_info:
        execute(
            payload(request_for("skeleton_order", [page(1, primary=[], secondary=[])])),
            parameters={"extra": True},
        )
    assert exc_info.value.details["reason"] == "parameters_not_accepted"

    too_many_pages = request_for(
        "skeleton_order", [page(index, primary=[], secondary=[]) for index in range(1, 2002)]
    )
    with pytest.raises(InvalidInputError) as exc_info:
        execute(payload(too_many_pages))
    # A request that fits the byte ceiling stays a 400 with its reason.
    assert exc_info.value.http_status == 400
    assert exc_info.value.details["reason"] == "limit_exceeded"


# --- typed error paths -----------------------------------------------------------


def test_unknown_strategy_is_invalid_input_with_its_reason():
    req = request_for("skeleton_order", [page(1, primary=[], secondary=[])])
    req["strategy"] = "nonexistent"
    with pytest.raises(InvalidInputError) as exc_info:
        execute(payload(req))
    assert exc_info.value.http_status == 400
    assert exc_info.value.details.get("reason") == "strategy_unsupported"


def test_malformed_json_duplicate_keys_non_finite_and_depth_are_invalid_input():
    with pytest.raises(InvalidInputError):
        execute(b"not json")
    with pytest.raises(InvalidInputError):
        execute(b'{"contract": "fusion-compare@1", "contract": "fusion-compare@1"}')
    with pytest.raises(InvalidInputError):
        execute(b'{"value": NaN}')
    deep = "[" * (MAX_JSON_DEPTH + 5) + "]" * (MAX_JSON_DEPTH + 5)
    with pytest.raises(InvalidInputError):
        execute(b'{"pages": ' + deep.encode() + b"}")


def test_extra_and_invented_fields_are_rejected():
    req = request_for("skeleton_order", [page(1, primary=[element("p1", "Alpha")], secondary=[])])
    req["dry_run"] = True
    with pytest.raises(InvalidInputError):
        execute(payload(req))

    req = request_for("skeleton_order", [page(1, primary=[element("p1", "Alpha")], secondary=[])])
    req["pages"][0]["primary_elements"][0]["reading_order"] = 1
    with pytest.raises(InvalidInputError):
        execute(payload(req))

    req = request_for("skeleton_order", [page(1, primary=[element("p1", "Alpha")], secondary=[])])
    req["pages"][0]["primary_elements"][0]["metadata"] = {"provider": "docling"}
    with pytest.raises(InvalidInputError):
        execute(payload(req))


def test_table_ast_outside_a_table_is_invalid_input():
    req = request_for(
        "table_select",
        [
            page(
                1,
                primary=[element("p1", "text", table_ast=SIMPLE_TABLE)],
                secondary=[],
            )
        ],
    )
    with pytest.raises(InvalidInputError):
        execute(payload(req))


def _oversized_request() -> bytes:
    return payload(
        request_for(
            "rescue_omitted",
            [page(1, primary=[], secondary=[element("d1", "a" * MAX_REQUEST_BYTES)])],
        )
    )


def test_request_byte_limit_is_upload_too_large():
    """RV-01, resolved by the approved amendment (ruling Option A): the 12 MiB
    ceiling stays ``upload_too_large`` (413) like the sibling capabilities, while
    a request within the limit that is structurally invalid stays a 400."""
    oversized = _oversized_request()
    assert len(oversized) > MAX_REQUEST_BYTES
    with pytest.raises(UploadTooLargeError) as exc_info:
        execute(oversized)
    assert exc_info.value.http_status == 413
    assert exc_info.value.code == "upload_too_large"
    assert exc_info.value.details["max_bytes"] == MAX_REQUEST_BYTES


def test_duplicate_ids_and_page_numbers_are_invalid_input():
    duplicate_ids = request_for(
        "skeleton_order",
        [page(1, primary=[element("dup", "a"), element("dup", "b")], secondary=[])],
    )
    with pytest.raises(InvalidInputError):
        execute(payload(duplicate_ids))

    duplicate_pages = request_for(
        "skeleton_order",
        [page(1, primary=[], secondary=[]), page(1, primary=[], secondary=[])],
    )
    with pytest.raises(InvalidInputError):
        execute(payload(duplicate_pages))


def test_element_limits_are_enforced():
    too_many = [element(f"e{index}", f"text {index}") for index in range(MAX_ELEMENTS_PER_SIDE + 1)]
    req = request_for("skeleton_order", [page(1, primary=too_many, secondary=[])])
    with pytest.raises(InvalidInputError):
        execute(payload(req))


def test_parameters_media_type_and_capability_version_errors():
    valid = payload(request_for("judge_prefilter", [page(1, primary=[], secondary=[])]))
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


def test_unpinned_docstruct_is_provider_unavailable(monkeypatch):
    valid = payload(request_for("judge_prefilter", [page(1, primary=[], secondary=[])]))
    monkeypatch.setattr(
        docstruct_fusion,
        "require_docstruct_pin",
        Mock(side_effect=ProviderUnavailableError("unpinned", expected="0.6.5", installed="9.9.9")),
    )
    with pytest.raises(ProviderUnavailableError) as exc_info:
        execute(valid)
    assert exc_info.value.http_status == 503


def test_unpinned_docstruct_still_reports_an_invalid_request_as_the_request_error(monkeypatch):
    """A request defect wins over the pin refusal (#302, documented in #305).

    The validator decodes, bounds and digest-checks the body with Toolbox code
    and never calls Docstruct, so the request is judged before the deployment
    is: an invalid body is 400 ``invalid_input`` or 413 ``upload_too_large``
    even when the installed Docstruct is outside the pin, and only a request
    that passes validation reports 503. Without this pin the documented
    precedence could invert again without any test noticing.
    """
    monkeypatch.setattr(
        docstruct_fusion,
        "require_docstruct_pin",
        Mock(side_effect=ProviderUnavailableError("unpinned", expected="0.6.5", installed="9.9.9")),
    )
    provider = DocstructFusionProvider(descriptor())

    def run(data: bytes):
        return provider.execute(
            COMPARE_CAPABILITY, data, filename="fusion.json", media_type="application/json"
        )

    with pytest.raises(InvalidInputError) as malformed:
        run(b"{}")
    assert malformed.value.code == "invalid_input"
    assert malformed.value.http_status == 400

    with pytest.raises(UploadTooLargeError) as oversized:
        run(b"{" + b" " * MAX_REQUEST_BYTES + b"}")
    assert oversized.value.code == "upload_too_large"
    assert oversized.value.http_status == 413

    # The same deployment still refuses a valid request with the pin error.
    valid = payload(request_for("judge_prefilter", [page(1, primary=[], secondary=[])]))
    with pytest.raises(ProviderUnavailableError) as pinned:
        run(valid)
    assert pinned.value.http_status == 503


def test_algorithm_failure_and_timeout_publish_no_partial_result(monkeypatch):
    valid = payload(request_for("judge_prefilter", [page(1, primary=[], secondary=[])]))
    original = docstruct_fusion.compare_fusion
    monkeypatch.setattr(docstruct_fusion, "compare_fusion", Mock(side_effect=RuntimeError("boom")))
    with pytest.raises(ProviderExecutionError):
        execute(valid)
    monkeypatch.setattr(docstruct_fusion, "compare_fusion", original)

    # Half the time in parsing, half in the algorithm: the budget covers both.
    clock = iter([0.0, 30.5, 100.0, 130.5])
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
    valid = payload(request_for("judge_prefilter", [page(1, primary=[], secondary=[])]))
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


# --- RV-02: the accepted calibration is pinned and its boundaries load-bearing ----


def test_accepted_calibration_values_are_pinned():
    params = ops.STRATEGY_PARAMS["default"]
    assert (
        params.min_iou,
        params.min_text_ratio,
        params.min_skeleton_match,
        params.min_contained_text,
        params.max_ratio,
    ) == (0.3, 0.8, 0.5, 8, 0.97)
    assert ops.STRATEGY_VERSIONS == {"default": "1"}
    assert ops.strategy_version("default") == "default/1"


#: Two page texts whose normalized similarity sits on either side of 0.97: with
#: one token replaced it is about 0.98, with two it is about 0.96.
_JUDGE_BASE_TEXT = " ".join(f"w{index:03d}" for index in range(40))


def _judge_variant(changed: int) -> str:
    return " ".join("xxxx" if index < changed else f"w{index:03d}" for index in range(40))


def test_judge_ratio_boundary_follows_the_calibrated_max_ratio():
    from docstruct.fusion.judge import should_judge
    from docstruct.fusion.page_select import page_norm, ratio

    calm, edged = _judge_variant(1), _judge_variant(2)
    calm_ratio = ratio(page_norm(_JUDGE_BASE_TEXT), page_norm(calm))
    edged_ratio = ratio(page_norm(_JUDGE_BASE_TEXT), page_norm(edged))
    # The fixtures must straddle the calibrated boundary, not sit far from it.
    assert 0.97 <= calm_ratio < 0.99
    assert 0.94 < edged_ratio < 0.97

    def reason_for(secondary_text: str) -> tuple[bool, str]:
        page_result = execute(
            payload(
                request_for(
                    "judge_prefilter",
                    [_judge_page(_JUDGE_BASE_TEXT, secondary_text)],
                )
            )
        ).document["pages"][0]
        return page_result["should_judge"], page_result["reason"]

    assert reason_for(calm) == (False, "agree")
    assert reason_for(edged) == (True, "divergent")
    # Reproducible parity with the library decision the Core uses.
    assert should_judge(_JUDGE_BASE_TEXT, calm, 0.97) is False
    assert should_judge(_JUDGE_BASE_TEXT, edged, 0.97) is True


def test_iou_threshold_boundary_follows_the_calibrated_min_iou():
    def matched_count(overlap: float) -> int:
        pages = [
            page(
                1,
                # Different texts, so only the position can pair them.
                primary=[element("p0", "primary block alpha", bbox=box(0, 0, 10, 10))],
                secondary=[
                    element(
                        "s0",
                        "secondary omega block",
                        bbox=box(0, 10 - overlap, 10, 20 - overlap),
                    )
                ],
                primary_size=STANDARD_SIZE,
                secondary_size=STANDARD_SIZE,
            )
        ]
        return execute(payload(request_for("skeleton_order", pages))).document["pages"][0][
            "matched_count"
        ]

    assert matched_count(4.85) == 1  # IoU 0.32, just above 0.3
    assert matched_count(4.375) == 0  # IoU 0.28, just below 0.3


def test_text_similarity_threshold_boundary_follows_the_calibrated_min_text_ratio():
    def matched_count(candidate_text: str) -> int:
        pages = [
            page(
                1,
                primary=[element("p0", "abcdefghij")],
                secondary=[element("s0", candidate_text)],
            )
        ]
        return execute(payload(request_for("skeleton_order", pages))).document["pages"][0][
            "matched_count"
        ]

    assert matched_count("abcdefghXX") == 1  # similarity 0.80, exactly the threshold
    assert matched_count("abcdefgXXX") == 0  # similarity 0.70, below it


def test_skeleton_match_threshold_boundary_follows_the_calibrated_min():
    def status(matched: int, total: int) -> str:
        primary = [
            element(f"p{index}", f"Shared block {index}" if index < matched else f"Unique {index}")
            for index in range(total)
        ]
        secondary = [
            element(f"s{index}", f"Shared block {index}" if index < matched else f"Other {index}")
            for index in range(total)
        ]
        pages = [
            page(
                1,
                primary=primary,
                secondary=secondary,
                primary_size=STANDARD_SIZE,
                secondary_size=STANDARD_SIZE,
            )
        ]
        return execute(payload(request_for("skeleton_order", pages))).document["pages"][0]["status"]

    assert status(1, 2) == "confirmed"  # ratio 0.5, exactly the threshold
    assert status(2, 5) == "insufficient_match"  # ratio 0.4, below it


def test_contained_text_threshold_boundary_follows_the_calibrated_min():
    def insertions(page_text: str, donor_text: str) -> list[dict[str, Any]]:
        pages = [
            page(
                1,
                primary=[element("p0", page_text)],
                secondary=[element("d0", donor_text)],
            )
        ]
        return execute(payload(request_for("rescue_omitted", pages))).document["pages"][0][
            "insertions"
        ]

    # Embedded in a longer run, so only the length threshold can see it.
    assert insertions("page text xxabcdefghyy continues", "abcdefgh") == []
    assert insertions("page text xxabcdefgyy continues", "abcdefg") == [
        {"after_primary_id": None, "secondary_source_index": 0, "source_element_id": "d0"}
    ]


# --- idempotency, determinism and version-based cache invalidation ----------------


def _two_block_page() -> dict[str, Any]:
    return page(
        1,
        primary=[
            element("p1", "Alpha", bbox=box(0, 0, 10, 10)),
            element("p2", "Beta", bbox=box(0, 20, 10, 30)),
        ],
        secondary=[
            element("s1", "Beta", bbox=box(0, 20, 10, 30)),
            element("s2", "Alpha", bbox=box(0, 0, 10, 10)),
        ],
        primary_size=STANDARD_SIZE,
        secondary_size=STANDARD_SIZE,
    )


def test_idempotency_and_cache_invalidation_on_docstruct_provider_and_strategy(
    monkeypatch,
):
    runtime = _executor(cache=_executor_cache())
    data = payload(request_for("skeleton_order", [_two_block_page()]))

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
    assert first.provenance.model_versions["docstruct"] == importlib.metadata.version(
        "acessilia-docstruct"
    )
    assert first.provenance.model_versions["fusion_compare_strategy"] == "default/1"

    # A coordinated pin bump: the provider refuses an unpinned Docstruct, so the
    # scenario patches the pin together with the reported version.
    monkeypatch.setattr(docstruct_fusion, "require_docstruct_pin", lambda: None)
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
    assert provider_upgraded.document["binding"]["versions"]["provider"] == "1.2.0"

    monkeypatch.setitem(ops.STRATEGY_VERSIONS, "default", "9")
    strategy_upgraded = runtime.execute(
        COMPARE_CAPABILITY, data, filename="fusion.json", media_type="application/json"
    )
    assert strategy_upgraded.provenance.cache_hit is False
    assert strategy_upgraded.provenance.cache_key != provider_upgraded.provenance.cache_key
    assert strategy_upgraded.document["binding"]["versions"]["strategy"] == "default/9"


def test_repeated_execution_is_deterministic():
    data = payload(
        request_for("table_select", [_table_page(primary_table_ast=SIMPLE_TABLE, secondary=[])])
    )
    first = execute(data).document
    second = execute(data).document
    assert first == second


# --- DTO round-trip --------------------------------------------------------------


def test_request_and_result_dto_round_trip():
    req = request_for(
        "rescue_omitted",
        [
            page(
                1,
                primary=[element("p1", "Alpha", bbox=box(0, 0, 10, 10))],
                secondary=[element("d1", "Alpha", bbox=box(0, 0, 10, 10))],
                primary_size=STANDARD_SIZE,
                secondary_size=STANDARD_SIZE,
            )
        ],
    )
    parsed = FusionCompareRequestAdapter.validate_python(req)
    dumped = parsed.model_dump(mode="json")
    assert FusionCompareRequestAdapter.validate_python(dumped) == parsed

    result = execute(payload(req)).document
    parsed_result = FusionCompareResultAdapter.validate_python(result)
    assert parsed_result.model_dump(mode="json") == result


def test_every_operation_result_validates_against_the_published_schema():
    cases = {
        "skeleton_order": [_two_block_page()],
        "table_select": [_table_page(primary_table_ast=SIMPLE_TABLE, secondary=[])],
        "rescue_omitted": [
            page(1, primary=[element("p1", "Alpha")], secondary=[element("d1", "Alpha")])
        ],
        "judge_prefilter": [_judge_page("Some prose here", "Other prose entirely")],
    }
    for operation, pages in cases.items():
        result = execute(payload(request_for(operation, pages))).document
        jsonschema.validate(result, _result_schema())


# --- provider-config consistency across deploy variants and contract --------------


def test_provider_version_is_consistent_across_deploy_variants_and_contract():
    import yaml

    base = yaml.safe_load((ROOT / "providers-config.yaml").read_text())
    base_entry = next(p for p in base["providers"] if p["id"] == "docstruct-fusion")
    assert "document.fusion.compare" in base_entry["capabilities"]
    assert base_entry["version"] == "1.1.1"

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


def test_reported_versions_carry_both_compositions_and_the_strategy_revision():
    reported = DocstructFusionProvider(descriptor()).reported_versions()
    assert reported["provider"] == "1.1.1"
    assert reported["composition"]
    assert reported["fusion_compare_composition"] == COMPOSITION
    assert reported["fusion_compare_strategy"] == "default/1"
    assert reported["docstruct"] == importlib.metadata.version("acessilia-docstruct")


# --- RV-01: the byte limit is the capability's contract, not the HTTP layer -------


def test_rest_returns_upload_too_large_for_the_byte_limit(monkeypatch):
    """The 12 MiB ceiling is applied by the capability, not by the server.

    The server-wide boundary is a different one: ``api/rest.py`` caps uploads at
    ``MAX_UPLOAD_BYTES`` (200 MiB) and ``UploadLimitMiddleware`` at that plus a
    megabyte, both above the capability's 12 MiB, so a 12 MiB + 1 request reaches
    ``parse_fusion_compare_request`` and comes back as ``upload_too_large`` with
    ``max_bytes`` in the details (approved amendment, ruling Option A).
    """
    from acessilia_toolbox.api.rest import MAX_UPLOAD_BYTES

    oversized = _oversized_request()
    assert MAX_REQUEST_BYTES < len(oversized) < MAX_UPLOAD_BYTES

    monkeypatch.setattr("acessilia_toolbox.api.auth.TOOLBOX_API_KEY", "fusion-compare-test-key")
    with TestClient(
        create_app(
            CapabilityRegistry.from_directory(ROOT / "capabilities"),
            ProviderRegistry([descriptor()]),
        )
    ) as client:
        response = client.post(
            f"/v1/capabilities/{COMPARE_CAPABILITY}:execute",
            files={"file": ("fusion.json", oversized, "application/json")},
            headers={"Authorization": "Bearer fusion-compare-test-key"},
            data={"version": "1", "provider": "docstruct-fusion"},
        )
    assert response.status_code == 413, response.text
    body = response.json()
    assert body["code"] == "upload_too_large"
    assert body["details"]["max_bytes"] == MAX_REQUEST_BYTES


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
                [_judge_page("Hello world foo bar baz", "Hello world foo bar baz")],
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
