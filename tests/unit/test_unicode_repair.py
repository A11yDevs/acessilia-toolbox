"""Bounded Unicode repair through its published contract and real executor.

A11yDevs/acessilia#1118 (C-03 of the accepted F2/F3 design for #804).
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
    ProviderTimeoutError,
    UnsupportedMediaTypeError,
    UploadTooLargeError,
)
from acessilia_toolbox.core.executor import CapabilityExecutor
from acessilia_toolbox.core.provider import ProviderDescriptor, ProviderRegistry
from acessilia_toolbox.core.result_builder import CapabilityResult
from acessilia_toolbox.operations.unicode_repair import (
    MAX_ELEMENTS,
    MAX_REQUEST_BYTES,
    MAX_TABLE_AST_DEPTH,
    UnicodeRepairRequest,
    UnicodeRepairResult,
    repair_unicode,
)
from acessilia_toolbox.providers import create_adapter, docstruct_text
from acessilia_toolbox.providers.docstruct_text import (
    UNICODE_REPAIR_CAPABILITY as CAPABILITY,
)
from acessilia_toolbox.providers.docstruct_text import DocstructTextProvider

ROOT = Path(__file__).resolve().parents[2]

DEFAULT_POLICY = {
    "standalone_spacing_min": 5,
    "allow_standalone_override": None,
    "overlay_host_tolerance": 1.5,
}


def descriptor() -> ProviderDescriptor:
    return ProviderRegistry.from_file(ROOT / "providers-config.yaml").resolve(
        CAPABILITY, "docstruct-text"
    )


def box(left: float, top: float, right: float, bottom: float) -> dict:
    return {"left": left, "top": top, "right": right, "bottom": bottom, "coord_origin": "TOPLEFT"}


def request_body(elements: list[dict], *, mode: str = "repair", policy: dict | None = None) -> dict:
    return {
        "contract": "unicode-repair@1",
        "mode": mode,
        "language": "pt-BR",
        "policy": policy or DEFAULT_POLICY,
        "elements": elements,
    }


def payload(elements: list[dict], **kwargs) -> bytes:
    return json.dumps(request_body(elements, **kwargs), ensure_ascii=False).encode()


def execute(data: bytes, **kwargs):
    return DocstructTextProvider(descriptor()).execute(
        CAPABILITY, data, filename="batch.json", media_type="application/json", **kwargs
    )


def prose(element_id: str, text: str | None, **extra) -> dict:
    return {"id": element_id, "block_type": "prose", "page_number": 1, "text": text, **extra}


# --- detect mode: no delta, document-level evidence only ------------------


def test_detect_mode_reports_evidence_without_editing_anything():
    result = execute(payload([prose("e1", "café é bom")], mode="detect")).document
    assert result["overlays"] == []
    [item] = result["results"]
    assert item["edited"] is False
    assert item["text"] == "café é bom"
    assert item["rules"] == []
    assert item["edits"] == 0
    assert item["needs_review"] is False
    assert result["document_evidence"]["combining_runs"] == 2
    assert result["document_evidence"]["elements_with_signal"] == 1


def test_detect_mode_does_not_compose_a_detached_overlay():
    # Same host and slash that mode="repair" composes into "h \u2260 0".
    elements = [
        prose("host", "h = 0", bbox=box(0, 0, 100, 20)),
        {
            "id": "slash",
            "block_type": "other",
            "page_number": 1,
            "bbox": box(48, 2, 52, 18),
            "text": "\u0338",
        },
    ]
    result = execute(payload(elements, mode="detect")).document
    assert result["overlays"] == []
    host = next(item for item in result["results"] if item["id"] == "host")
    assert host["text"] == "h = 0"
    assert host["edited"] is False
    assert host["negation_overlays_composed"] == 0


# --- repair mode: direct text repair ---------------------------------------


@pytest.mark.parametrize(
    ("source", "expected", "rules"),
    [
        ("café", "café", ["nfc"]),
        ("ı̀stambul", "ìstambul", ["dotless-base"]),  # noqa: RUF001
        ("", "", []),
        (None, None, []),
        ("$ á b $", "$ á b $", []),  # protected span: untouched
    ],
)
def test_prose_repair_matches_the_library_decision(source, expected, rules):
    result = execute(payload([prose("e1", source)])).document
    [item] = result["results"]
    assert item["text"] == expected
    assert item["rules"] == rules
    assert item["edited"] == (expected != source)


def test_formula_and_other_block_types_are_never_direct_repair_targets():
    elements = [
        {"id": "f1", "block_type": "formula", "page_number": 1, "text": "café"},
        {"id": "o1", "block_type": "other", "page_number": 1, "text": "café"},
    ]
    result = execute(payload(elements)).document
    for item in result["results"]:
        assert item["edited"] is False
        assert item["text"] == "café"
    # Still excluded from document_evidence, like the core's own collection.
    assert result["document_evidence"]["elements_with_signal"] == 0


# --- table repair: caption + cells, never mutating the request ------------


def test_table_repair_rewrites_cells_and_caption_without_mutating_the_input():
    table_ast = {
        "caption": "C\u00b4alculo",
        "header": [],
        "body": [{"cells": [{"text": "café", "rowspan": 1, "colspan": 1}]}],
        "footer": [],
    }
    element = {"id": "t1", "block_type": "table", "page_number": 1, "table_ast": table_ast}
    before = json.loads(json.dumps(table_ast))

    result = execute(payload([element])).document
    [item] = result["results"]
    assert item["table_ast"]["body"][0]["cells"][0]["text"] == "café"
    assert item["table_ast"]["caption"] == "C\u00e1lculo"
    assert item["edited"] is True
    assert table_ast == before, "the request's table_ast must not be mutated"


def test_a_table_without_a_table_ast_is_a_no_op():
    element = {"id": "t1", "block_type": "table", "page_number": 1}
    result = execute(payload([element])).document
    [item] = result["results"]
    assert item == {
        "id": "t1",
        "input_fingerprint": item["input_fingerprint"],
        "edited": False,
        "text": None,
        "table_ast": None,
        "rules": [],
        "edits": 0,
        "needs_review": False,
        "confidence": None,
        "negation_overlays_composed": 0,
    }


# --- negation-overlay resolution --------------------------------------------


def test_a_detached_slash_is_composed_into_its_unique_host():
    elements = [
        prose("host", "h = 0", bbox=box(0, 0, 100, 20)),
        {
            "id": "slash",
            "block_type": "other",
            "page_number": 1,
            "bbox": box(48, 2, 52, 18),
            "text": "̸",
        },
    ]
    result = execute(payload(elements)).document
    assert result["overlays"] == [{"overlay_id": "slash", "outcome": "composed", "host_id": "host"}]
    by_id = {item["id"]: item for item in result["results"]}
    assert by_id["host"]["text"] == "h ≠ 0"
    assert by_id["host"]["negation_overlays_composed"] == 1
    assert by_id["slash"]["edited"] is False


def test_overlay_without_a_bbox_is_no_host():
    elements = [
        prose("host", "h = 0", bbox=box(0, 0, 100, 20)),
        {"id": "slash", "block_type": "other", "page_number": 1, "text": "̸"},
    ]
    result = execute(payload(elements)).document
    assert result["overlays"] == [{"overlay_id": "slash", "outcome": "no-host", "host_id": None}]


def test_two_equidistant_candidates_are_ambiguous():
    elements = [
        prose("left", "h = 0", bbox=box(0, 0, 40, 20)),
        prose("right", "k = 0", bbox=box(60, 0, 100, 20)),
        {
            "id": "slash",
            "block_type": "other",
            "page_number": 1,
            "bbox": box(48, 2, 52, 18),
            "text": "̸",
        },
    ]
    result = execute(
        payload(elements, policy={**DEFAULT_POLICY, "overlay_host_tolerance": 20.0})
    ).document
    assert result["overlays"] == [
        {"overlay_id": "slash", "outcome": "ambiguous-host", "host_id": None}
    ]


def test_formula_host_with_latex_markup_is_left_untouched():
    elements = [
        {
            "id": "host",
            "block_type": "formula",
            "page_number": 1,
            "bbox": box(0, 0, 100, 20),
            "text": "$x = 1$",
        },
        {
            "id": "slash",
            "block_type": "other",
            "page_number": 1,
            "bbox": box(48, 2, 52, 18),
            "text": "̸",
        },
    ]
    result = execute(payload(elements)).document
    assert result["overlays"] == [
        {"overlay_id": "slash", "outcome": "host-is-latex", "host_id": "host"}
    ]
    by_id = {item["id"]: item for item in result["results"]}
    assert by_id["host"]["text"] == "$x = 1$"
    assert by_id["host"]["edited"] is False


def test_negation_composes_into_a_table_cell():
    table_ast = {
        "caption": None,
        "header": [],
        "body": [{"cells": [{"text": "h = 0", "rowspan": 1, "colspan": 1}]}],
        "footer": [],
    }
    elements = [
        {
            "id": "host",
            "block_type": "table",
            "page_number": 1,
            "bbox": box(0, 0, 100, 20),
            "table_ast": table_ast,
        },
        {
            "id": "slash",
            "block_type": "other",
            "page_number": 1,
            "bbox": box(48, 2, 52, 18),
            "text": "̸",
        },
    ]
    result = execute(payload(elements)).document
    by_id = {item["id"]: item for item in result["results"]}
    assert by_id["host"]["table_ast"]["body"][0]["cells"][0]["text"] == "h ≠ 0"
    assert table_ast["body"][0]["cells"][0]["text"] == "h = 0", "input must not be mutated"


def test_overlay_already_resolved_is_idempotent_on_retry():
    elements = [
        prose("host", "h ≠ 0", bbox=box(0, 0, 100, 20)),
        {
            "id": "slash",
            "block_type": "other",
            "page_number": 1,
            "bbox": box(48, 2, 52, 18),
            "text": "̸",
            "overlay_already_resolved": True,
        },
    ]
    result = execute(payload(elements)).document
    assert result["overlays"] == []
    by_id = {item["id"]: item for item in result["results"]}
    assert by_id["host"]["negation_overlays_composed"] == 0
    assert by_id["host"]["text"] == "h ≠ 0"


# --- standalone-spacing policy ----------------------------------------------


def test_allow_standalone_override_bypasses_the_threshold():
    elements = [prose("e1", "café")]
    forced_true = execute(
        payload(elements, policy={**DEFAULT_POLICY, "allow_standalone_override": True})
    ).document
    forced_false = execute(
        payload(elements, policy={**DEFAULT_POLICY, "allow_standalone_override": False})
    ).document
    assert forced_true["document_evidence"]["allow_standalone_applied"] is True
    assert forced_false["document_evidence"]["allow_standalone_applied"] is False


def test_the_standalone_threshold_is_evaluated_document_wide():
    # Five word-internal spacing diacritics meet a standalone_spacing_min of 5.
    elements = [prose(f"e{i}", "C´alculo bom") for i in range(5)]  # noqa: RUF001
    result = execute(payload(elements)).document
    assert result["document_evidence"]["spacing_word_internal"] == 5
    assert result["document_evidence"]["allow_standalone_applied"] is True


@pytest.mark.parametrize(
    ("override", "internal_cases", "repaired"),
    [
        (True, 0, True),
        (None, 5, True),  # threshold met by other elements of the batch
        (None, 4, False),  # one case below standalone_spacing_min
        (False, 5, False),  # override wins over a met threshold
    ],
)
def test_standalone_diacritic_is_rewritten_only_when_allowed(override, internal_cases, repaired):
    source = "o sinal \u00b4 e"
    elements = [prose("standalone", source)]
    elements += [prose(f"w{i}", "C\u00b4alculo") for i in range(internal_cases)]
    result = execute(
        payload(elements, policy={**DEFAULT_POLICY, "allow_standalone_override": override})
    ).document
    item = result["results"][0]
    assert item["text"] == ("o sinal \u00e9" if repaired else source)
    assert item["rules"] == (["spacing-diacritic"] if repaired else [])
    assert item["edited"] is repaired


# --- legacy-TeX crase and split-ligature gating ------------------------------


@pytest.mark.parametrize("allowed", [True, False])
@pytest.mark.parametrize(
    ("source", "expected", "rule"),
    [
        ("` a medida", "\u00e0 medida", "grave-crase"),
        ("fi ca", "fica", "split-ligature"),
    ],
)
def test_legacy_tex_artifacts_follow_the_document_evidence(source, expected, rule, allowed):
    result = execute(
        payload(
            [prose("e1", source)],
            policy={**DEFAULT_POLICY, "allow_standalone_override": allowed},
        )
    ).document
    [item] = result["results"]
    assert item["text"] == (expected if allowed else source)
    assert item["rules"] == ([rule] if allowed else [])
    assert item["edited"] is allowed


# --- DTO invariants and validated collections -------------------------------


def test_results_are_ordered_like_the_input_and_input_is_never_mutated():
    request = UnicodeRepairRequest.model_validate(
        request_body([prose("b", "café"), prose("a", "café")])
    )
    before = request.model_dump()
    result = repair_unicode(request)
    assert request.model_dump() == before
    assert [item.id for item in result.results] == ["b", "a"]
    assert UnicodeRepairResult.model_validate_json(result.model_dump_json()) == result


def test_duplicate_element_ids_are_rejected():
    with pytest.raises(ValidationError):
        UnicodeRepairRequest.model_validate(
            request_body([prose("a", "x"), prose("a", "y")])
        )


# --- invalid input, limits and errors --------------------------------------


@pytest.mark.parametrize(
    "data",
    [
        b"{}",
        b"[]",
        b'{"elements":null}',
        b'{"elements":',
        b"\xff",
        b'{"contract":"unicode-repair@1","mode":"repair","language":"pt-BR",'
        b'"policy":{"standalone_spacing_min":5,"allow_standalone_override":null,'
        b'"overlay_host_tolerance":1.5},"elements":[{"id":"a","id":"b",'
        b'"block_type":"prose","page_number":1,"text":"x"}]}',
        b'{"contract":"unicode-repair@1","mode":"detect","language":"pt-BR",'
        b'"policy":{"standalone_spacing_min":5,"allow_standalone_override":null,'
        b'"overlay_host_tolerance":1.5},"elements":[{"id":"a","block_type":"prose",'
        b'"page_number":1,"text":NaN}]}',
        b'{"contract":"unicode-repair@2","mode":"detect","language":"pt-BR",'
        b'"policy":{"standalone_spacing_min":5,"allow_standalone_override":null,'
        b'"overlay_host_tolerance":1.5},"elements":[]}',
        b'{"contract":"unicode-repair@1","mode":"off","language":"pt-BR",'
        b'"policy":{"standalone_spacing_min":5,"allow_standalone_override":null,'
        b'"overlay_host_tolerance":1.5},"elements":[]}',
    ],
)
def test_invalid_requests_fail_before_the_algorithm(monkeypatch, data):
    algorithm = Mock()
    monkeypatch.setattr(docstruct_text, "repair_unicode", algorithm)
    with pytest.raises(InvalidInputError):
        execute(data)
    algorithm.assert_not_called()


def test_item_and_byte_limits_are_enforced():
    elements = [prose(str(i), "x") for i in range(MAX_ELEMENTS)]
    assert len(execute(payload(elements)).document["results"]) == MAX_ELEMENTS
    elements.append(prose("overflow", "x"))
    with pytest.raises(InvalidInputError):
        execute(payload(elements))
    with pytest.raises(UploadTooLargeError):
        execute(payload([prose("e1", "é" * MAX_REQUEST_BYTES)]))


def test_parameters_and_unsupported_capability_versions_are_explicit_errors():
    with pytest.raises(InvalidInputError):
        execute(payload([prose("e1", "x")]), parameters={"again": True})
    with pytest.raises(ProviderExecutionError):
        execute(payload([prose("e1", "x")]), capability_version=2)
    provider = DocstructTextProvider(descriptor())
    with pytest.raises(ProviderExecutionError):
        provider.execute(
            "text.postprocess", payload([prose("e1", "x")]),
            filename="x.json", media_type="application/json",
        )
    with pytest.raises(UnsupportedMediaTypeError):
        provider.execute(
            CAPABILITY, payload([prose("e1", "x")]), filename="x.txt", media_type="text/plain"
        )


def test_algorithm_failure_and_expired_budget_publish_no_partial_result(monkeypatch):
    original = docstruct_text.repair_unicode
    monkeypatch.setattr(docstruct_text, "repair_unicode", Mock(side_effect=RuntimeError("boom")))
    with pytest.raises(ProviderExecutionError):
        execute(payload([prose("e1", "x")]))
    monkeypatch.setattr(docstruct_text, "repair_unicode", original)
    # Half the time in parsing, half in the algorithm: the budget covers both.
    clock = iter([0.0, 3.0, 10.0, 13.0])
    monkeypatch.setattr(docstruct_text, "perf_counter", lambda: next(clock))
    with pytest.raises(ProviderTimeoutError):
        execute(payload([prose("e1", "x")]))


# --- schema export, versions, provenance and cache identity -----------------


def test_schemas_are_generated_from_the_operational_dtos():
    script = ROOT / "scripts/export_unicode_repair_schemas.py"
    spec = importlib.util.spec_from_file_location("export_unicode_repair", script)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    for path, content in module.outputs().items():
        assert path.read_text(encoding="utf-8") == content


def test_result_validates_against_its_published_schema():
    schema = json.loads((ROOT / "schemas/unicode-repair-result@1.json").read_text())
    result = execute(
        payload(
            [
                prose("host", "h = 0", bbox=box(0, 0, 100, 20)),
                {
                    "id": "slash",
                    "block_type": "other",
                    "page_number": 1,
                    "bbox": box(48, 2, 52, 18),
                    "text": "̸",
                },
            ]
        )
    ).document
    jsonschema.validate(result, schema)


def executor(*, provider=None, **kwargs):
    from acessilia_toolbox.core.executor import CapabilityExecutor

    return CapabilityExecutor(
        CapabilityRegistry.from_directory(ROOT / "capabilities"),
        ProviderRegistry([provider or descriptor()]),
        create_adapter,
        **kwargs,
    )


def test_cache_key_is_invalidated_by_a_docstruct_version_change(monkeypatch):
    from tests.unit.test_executor import DictCache

    runtime = executor(cache=DictCache())
    data = payload([prose("e1", "café")])
    first = runtime.execute(CAPABILITY, data, filename="batch.json", media_type="application/json")
    repeated = runtime.execute(
        CAPABILITY, data, filename="batch.json", media_type="application/json"
    )
    assert repeated.provenance.cache_hit
    assert repeated.provenance.cache_key == first.provenance.cache_key
    assert first.provenance.model_versions["docstruct"] == importlib.metadata.version(
        "acessilia-docstruct"
    )
    assert first.provenance.provider_version == docstruct_text.VERSION

    from acessilia_toolbox.operations import unicode_repair as unicode_repair_module

    monkeypatch.setattr(docstruct_text, "DOCSTRUCT_VERSION", "9.9.9")
    monkeypatch.setattr(unicode_repair_module, "DOCSTRUCT_VERSION", "9.9.9")
    upgraded = runtime.execute(
        CAPABILITY, data, filename="batch.json", media_type="application/json"
    )
    assert upgraded.provenance.cache_hit is False
    assert upgraded.provenance.cache_key != first.provenance.cache_key
    assert upgraded.provenance.model_versions["docstruct"] == "9.9.9"
    assert upgraded.document["binding"]["versions"]["docstruct"] == "9.9.9"


def test_authenticated_rest_uses_real_dispatch_and_returns_typed_validation_errors(monkeypatch):
    monkeypatch.setattr("acessilia_toolbox.api.auth.TOOLBOX_API_KEY", "unicode-repair-test-key")
    with TestClient(
        create_app(
            CapabilityRegistry.from_directory(ROOT / "capabilities"),
            ProviderRegistry([descriptor()]),
        )
    ) as client:
        endpoint = f"/v1/capabilities/{CAPABILITY}:execute"
        data = payload([prose("e1", "café")])
        files = {"file": ("batch.json", data, "application/json")}
        assert client.post(endpoint, files=files).status_code == 401
        headers = {"Authorization": "Bearer unicode-repair-test-key"}
        response = client.post(
            endpoint,
            files=files,
            headers=headers,
            data={"version": "1", "provider": "docstruct-text"},
        )
        assert response.status_code == 200, response.text
        assert response.json()["document"]["results"][0]["text"] == "café"
        assert response.json()["capability"] == f"{CAPABILITY}@1"
        response = client.post(
            endpoint, headers=headers, files={"file": ("bad.json", b"{}", "application/json")}
        )
        assert response.status_code == 400
        assert response.json()["code"] == "invalid_input"


# --- lone UTF-16 surrogates are client errors (#288) ------------------------

LONE_SURROGATE = "\ud800"


def table(table_ast: dict) -> dict:
    return {"id": "t1", "block_type": "table", "page_number": 1, "table_ast": table_ast}


def escaped_payload(elements: list[dict], *, language: str = "pt-BR") -> bytes:
    """ASCII-escaped JSON, the only wire form that can carry a lone surrogate."""
    return json.dumps({**request_body(elements), "language": language}).encode("ascii")


SURROGATE_REQUESTS = {
    "language": ([prose("e1", "x")], f"pt{LONE_SURROGATE}"),
    "cell": (
        [table({"body": [{"cells": [{"text": f"a{LONE_SURROGATE}"}]}]})],
        "pt-BR",
    ),
    "caption": ([table({"caption": "\udfff"})], "pt-BR"),
    "nested-key": ([table({"body": [{"cells": [{LONE_SURROGATE: 1}]}]})], "pt-BR"),
    "top-level-key": ([table({LONE_SURROGATE: "x"})], "pt-BR"),
}


@pytest.mark.parametrize(
    ("elements", "language"), SURROGATE_REQUESTS.values(), ids=SURROGATE_REQUESTS
)
def test_lone_surrogates_are_rejected_before_the_algorithm(monkeypatch, elements, language):
    algorithm = Mock()
    monkeypatch.setattr(docstruct_text, "repair_unicode", algorithm)
    data = escaped_payload(elements, language=language)
    with pytest.raises(ValidationError):
        UnicodeRepairRequest.model_validate(json.loads(data))
    with pytest.raises(InvalidInputError):
        docstruct_text.parse_unicode_repair_request(data)
    with pytest.raises(InvalidInputError):
        execute(data)
    algorithm.assert_not_called()


def test_paired_surrogate_escapes_in_table_ast_are_still_valid_text():
    table_ast = {"caption": "😀", "😀": [{"text": "𝄞"}]}
    data = escaped_payload([table(table_ast)])
    assert b"\\ud83d\\ude00" in data
    [item] = execute(data).document["results"]
    assert item["table_ast"] == table_ast


def test_table_ast_validation_survives_pathological_in_process_structures():
    cyclic: dict = {}
    cyclic["self"] = cyclic
    UnicodeRepairRequest.model_validate(request_body([table(cyclic)]))

    deep: list = [LONE_SURROGATE]
    for _ in range(100_000):
        deep = [deep]
    with pytest.raises(ValidationError):
        UnicodeRepairRequest.model_validate(request_body([table({"deep": deep})]))


@pytest.mark.parametrize(
    ("elements", "language"),
    [SURROGATE_REQUESTS["language"], SURROGATE_REQUESTS["cell"]],
    ids=["language", "table_ast"],
)
def test_authenticated_rest_reports_lone_surrogates_as_invalid_input(
    monkeypatch, elements, language
):
    algorithm = Mock()
    monkeypatch.setattr(docstruct_text, "repair_unicode", algorithm)
    monkeypatch.setattr("acessilia_toolbox.api.auth.TOOLBOX_API_KEY", "unicode-repair-test-key")
    data = escaped_payload(elements, language=language)
    with TestClient(
        create_app(
            CapabilityRegistry.from_directory(ROOT / "capabilities"),
            ProviderRegistry([descriptor()]),
        )
    ) as client:
        response = client.post(
            f"/v1/capabilities/{CAPABILITY}:execute",
            headers={"Authorization": "Bearer unicode-repair-test-key"},
            files={"file": ("batch.json", data, "application/json")},
        )
    assert response.status_code == 400, response.text
    assert response.json()["code"] == "invalid_input"
    algorithm.assert_not_called()


# --- table_ast nesting is bounded (#294) ------------------------------------

SHAPES = ("objects", "arrays", "mixed")


def nested_json(levels: int, shape: str, leaf: str = "") -> str:
    """JSON text of ``levels`` chained containers around ``leaf`` (may be empty).

    Text, not a structure: ``json.dumps`` recurses on the deepest cases.
    """
    opening, closing = [], []
    for level in range(levels):
        is_object = shape == "objects" or (shape == "mixed" and level % 2 == 0)
        # An object needs a key only when it holds something.
        holds = level < levels - 1 or bool(leaf)
        opening.append(("{" + ('"k":' if holds else "")) if is_object else "[")
        closing.append("}" if is_object else "]")
    return "".join(opening) + leaf + "".join(reversed(closing))


def nested_table_payload(depth: int, shape: str, *, leaf: str = "", mode: str = "repair") -> bytes:
    """A table batch whose ``table_ast`` object is level 1 of ``depth`` levels."""
    table_ast = {
        "body": [{"cells": [{"text": "cafe\u0301"}]}],
        "metadata": "@deep@",
    }
    data = payload([table(table_ast)], mode=mode).decode()
    return data.replace('"@deep@"', nested_json(depth - 1, shape, leaf)).encode()


def container_depth(value: object) -> int:
    if isinstance(value, dict):
        return 1 + max(map(container_depth, value.values()), default=0)
    if isinstance(value, list):
        return 1 + max(map(container_depth, value), default=0)
    return 0


@pytest.mark.parametrize("leaf", ["", '"x"'], ids=["empty", "leaf"])
@pytest.mark.parametrize("shape", SHAPES)
@pytest.mark.parametrize("mode", ["detect", "repair"])
def test_table_ast_at_the_depth_limit_succeeds_end_to_end(mode, shape, leaf):
    data = nested_table_payload(MAX_TABLE_AST_DEPTH, shape, leaf=leaf, mode=mode)
    sent = json.loads(data)["elements"][0]["table_ast"]
    assert MAX_TABLE_AST_DEPTH == container_depth(sent) == 64
    [item] = execute(data).document["results"]
    assert item["edited"] is (mode == "repair")
    expected = "caf\u00e9" if mode == "repair" else "cafe\u0301"
    assert item["table_ast"]["body"][0]["cells"][0]["text"] == expected
    assert item["table_ast"]["metadata"] == sent["metadata"]


@pytest.mark.parametrize("leaf", ["", '"x"'], ids=["empty", "leaf"])
@pytest.mark.parametrize("shape", SHAPES)
@pytest.mark.parametrize("mode", ["detect", "repair"])
def test_table_ast_one_level_over_the_limit_fails_validation(mode, shape, leaf):
    data = nested_table_payload(MAX_TABLE_AST_DEPTH + 1, shape, leaf=leaf, mode=mode)
    with pytest.raises(ValidationError, match="exceeds 64 container levels"):
        UnicodeRepairRequest.model_validate(json.loads(data))


@pytest.mark.parametrize("deep_first", [True, False])
def test_the_depth_limit_applies_to_every_path_to_a_shared_container(deep_first):
    shared: list = [[]]
    deep: object = shared
    for _ in range(MAX_TABLE_AST_DEPTH - 2):
        deep = [deep]
    entries = [("deep", deep), ("shallow", shared)]
    table_ast = dict(entries if deep_first else reversed(entries))
    with pytest.raises(ValidationError):
        UnicodeRepairRequest.model_validate(request_body([table(table_ast)]))


@pytest.mark.parametrize("shape", SHAPES)
@pytest.mark.parametrize("depth", [MAX_TABLE_AST_DEPTH + 1, 256, 5_000])
def test_over_deep_table_ast_is_invalid_input_before_the_algorithm(monkeypatch, depth, shape):
    algorithm = Mock()
    monkeypatch.setattr(docstruct_text, "repair_unicode", algorithm)
    monkeypatch.setattr("acessilia_toolbox.api.auth.TOOLBOX_API_KEY", "unicode-repair-test-key")
    data = nested_table_payload(depth, shape)
    reason = "table_ast exceeds 64 container levels"
    with pytest.raises(InvalidInputError, match=reason):
        execute(data)
    with TestClient(
        create_app(
            CapabilityRegistry.from_directory(ROOT / "capabilities"),
            ProviderRegistry([descriptor()]),
        )
    ) as client:
        response = client.post(
            f"/v1/capabilities/{CAPABILITY}:execute",
            headers={"Authorization": "Bearer unicode-repair-test-key"},
            files={"file": ("batch.json", data, "application/json")},
        )
    assert response.status_code == 400, response.text
    assert response.json()["code"] == "invalid_input"
    assert response.json()["message"] == f"invalid unicode-repair request: {reason}"
    assert response.json()["details"] == {"reason": "depth"}
    algorithm.assert_not_called()


class MemoryExecutionCache:
    """Dict-backed ``ExecutionCache`` that records the keys it was asked for."""

    def __init__(self) -> None:
        self.entries: dict[str, dict[str, Any]] = {}
        self.reads: list[str] = []

    def get(self, key: str) -> dict[str, Any] | None:
        self.reads.append(key)
        return self.entries.get(key)

    def put(self, key: str, value: dict[str, Any]) -> None:
        self.entries[key] = value


def execute_capability(data: bytes, cache: MemoryExecutionCache) -> CapabilityResult:
    """Run the capability through the real executor, as the REST route does."""
    return CapabilityExecutor(
        CapabilityRegistry.from_directory(ROOT / "capabilities"),
        ProviderRegistry.from_file(ROOT / "providers-config.yaml"),
        create_adapter,
        cache=cache,
    ).execute(
        CAPABILITY, data, filename="batch.json", media_type="application/json"
    )


@pytest.mark.parametrize("depth", [MAX_TABLE_AST_DEPTH + 1, 200])
def test_a_warm_cache_entry_never_serves_an_over_deep_payload(monkeypatch, depth):
    """Regression for #302: the contract is checked before the cache is read.

    The entry is seeded as a build without the limit would have: same provider
    identity, so the same cache key. Before #302 the second call returned it
    with ``cache_hit=True``.
    """
    data = nested_table_payload(depth, "objects")
    cache = MemoryExecutionCache()

    with monkeypatch.context() as build_without_the_limit:
        build_without_the_limit.setattr(
            "acessilia_toolbox.operations.unicode_repair.MAX_TABLE_AST_DEPTH", 10**6
        )
        seeded = execute_capability(data, cache)
    assert seeded.provenance.cache_hit is False
    assert list(cache.entries) == cache.reads  # written under the read key
    reads, entries = list(cache.reads), dict(cache.entries)

    with pytest.raises(InvalidInputError) as rejected:
        execute_capability(data, cache)
    assert rejected.value.http_status == 400
    assert rejected.value.code == "invalid_input"
    assert rejected.value.details == {"reason": "depth"}
    assert cache.reads == reads  # the entry was never looked up
    assert cache.entries == entries  # and nothing was written

    # The entry is still there and its key still matches: the rejection is the
    # validation, not a miss.
    with monkeypatch.context() as build_without_the_limit:
        build_without_the_limit.setattr(
            "acessilia_toolbox.operations.unicode_repair.MAX_TABLE_AST_DEPTH", 10**6
        )
        again = execute_capability(data, cache)
    assert again.provenance.cache_hit is True
    assert again.document == seeded.document


@pytest.mark.parametrize("depth", [MAX_TABLE_AST_DEPTH + 1, 200])
def test_a_warm_cache_entry_never_serves_an_over_deep_upload_over_rest(monkeypatch, depth):
    """The REST route hands the executor a stream, not bytes (#302)."""
    monkeypatch.setattr("acessilia_toolbox.api.auth.TOOLBOX_API_KEY", "unicode-repair-test-key")
    data = nested_table_payload(depth, "objects")
    cache = MemoryExecutionCache()
    app = create_app(
        CapabilityRegistry.from_directory(ROOT / "capabilities"),
        ProviderRegistry([descriptor()]),
        cache=cache,
    )

    def post(client):
        return client.post(
            f"/v1/capabilities/{CAPABILITY}:execute",
            headers={"Authorization": "Bearer unicode-repair-test-key"},
            files={"file": ("batch.json", data, "application/json")},
        )

    with TestClient(app) as client:
        with monkeypatch.context() as build_without_the_limit:
            build_without_the_limit.setattr(
                "acessilia_toolbox.operations.unicode_repair.MAX_TABLE_AST_DEPTH", 10**6
            )
            seeded = post(client)
        assert seeded.status_code == 200, seeded.text
        reads, entries = list(cache.reads), dict(cache.entries)
        assert len(entries) == 1
        response = post(client)

    assert response.status_code == 400, response.text
    assert response.json()["details"] == {"reason": "depth"}
    assert cache.reads == reads
    assert cache.entries == entries


@pytest.mark.parametrize("depth", [MAX_TABLE_AST_DEPTH + 1, 200])
def test_a_cold_cache_rejects_the_same_payload_the_same_way(monkeypatch, depth):
    algorithm = Mock()
    monkeypatch.setattr(docstruct_text, "repair_unicode", algorithm)
    cache = MemoryExecutionCache()

    with pytest.raises(InvalidInputError) as rejected:
        execute_capability(nested_table_payload(depth, "objects"), cache)

    assert (rejected.value.http_status, rejected.value.details) == (400, {"reason": "depth"})
    assert cache.reads == []
    assert cache.entries == {}
    algorithm.assert_not_called()
