"""Offline positive/negative F1a corpus; runtime activation is deliberately absent."""

from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

from acessilia_toolbox.core.fingerprint import fingerprint_bytes
from acessilia_toolbox.operations import bootstrap_facts as bf

FIXTURES = Path(__file__).parents[1] / "fixtures" / "bootstrap_facts"
CASES = json.loads((FIXTURES / "positive.json").read_text())["cases"]
NEGATIVE = json.loads((FIXTURES / "negative.json").read_text())["cases"]


def request(case=CASES[0], **changes):
    value = {
        "contract": bf.CONTRACT,
        "context": {
            "document_id": "fixture-document",
            "revision": "r1",
            "input_digest": bf.digest(case["structure"]),
            "stage": "final-elements",
            "page_routing": case["routing"],
            "presentation": case["presentation"],
        },
        "refine_reading_order": case["refine"],
        "structure": copy.deepcopy(case["structure"]),
    }
    value.update(changes)
    return value


@pytest.mark.parametrize("case", CASES, ids=lambda c: c["name"])
def test_positive_oracles_and_content_preservation(case):
    value = request(case)
    before = copy.deepcopy(value)
    payload = bf.encode(value)
    result = bf.compose_bootstrap_facts(payload)
    verified = bf.verify_bootstrap_facts(
        result,
        request_payload=payload,
        trusted_result_digest=fingerprint_bytes(result),
    )
    assert value == before
    document, facts = verified["document"], verified["bootstrap_facts"]
    assert [e["id"] for e in document["elements"]] == case["expected_ids"]
    assert [e["reading_order"] for e in document["elements"]] == case["expected_ranks"]
    assert [p["element_ids"] for p in document["pages"]] == case["expected_pages"]
    assert facts["heading_gaps"] == case["expected_gaps"]
    assert facts["structural_identity"] == {
        "ids_normalized": True,
        "algorithm_version": "docstruct-0.6.0",
    }
    if case["refine"] and case["expected_ids"]:
        assert facts["reading_order"]["element_ids"] == case["expected_ids"]
    else:
        assert "reading_order" not in facts

    def strip(e):
        return {k: v for k, v in e.items() if k not in {"id", "reading_order"}}

    assert sorted(map(strip, document["elements"]), key=bf.encode) == sorted(
        map(strip, case["structure"]["elements"]),
        key=bf.encode,
    )
    assert bf.compose_bootstrap_facts(payload) == result


@pytest.mark.parametrize("case", NEGATIVE, ids=lambda c: c["name"])
def test_negative_result_substitutions(case):
    value = request()
    value["refine_reading_order"] = True
    value["structure"]["elements"].append(
        {
            "id": "body",
            "type": "paragraph",
            "raw_label": "text",
            "hierarchy_level": 0,
            "reading_order": 3,
            "page_number": 1,
        }
    )
    value["context"]["input_digest"] = bf.digest(value["structure"])
    payload = bf.encode(value)
    result = bf.compose_bootstrap_facts(payload)
    changed = json.loads(result)
    target = changed
    for part in case["path"][:-1]:
        target = target[part]
    target[case["path"][-1]] = case["value"]
    altered = bf.encode(changed)
    with pytest.raises(bf.BootstrapBindingError):
        bf.verify_bootstrap_facts(
            altered,
            request_payload=payload,
            trusted_result_digest=fingerprint_bytes(result),
        )
    # Also check the target/version/order guards independently of the trusted hash.
    # A production caller must never derive its trusted hash from the received bytes.
    changed["binding"]["structure_digest"] = bf.digest(changed["document"])
    altered = bf.encode(changed)
    with pytest.raises(bf.BootstrapFactsError):
        bf.verify_bootstrap_facts(
            altered,
            request_payload=payload,
            trusted_result_digest=fingerprint_bytes(altered),
        )


@pytest.mark.parametrize(
    "field,new_value",
    [
        ("revision", "r2"),
        ("document_id", "other"),
        ("page_routing", "complete"),
        ("presentation", "complete"),
    ],
)
def test_changed_context_cannot_reuse_cache_or_checkpoint(field, new_value):
    value = request()
    payload = bf.encode(value)
    result = bf.compose_bootstrap_facts(payload)
    value["context"][field] = new_value
    with pytest.raises(bf.BootstrapBindingError):
        bf.verify_bootstrap_facts(
            result,
            request_payload=bf.encode(value),
            trusted_result_digest=fingerprint_bytes(result),
        )


@pytest.mark.parametrize("case", [CASES[2], CASES[3]], ids=lambda c: c["name"])
def test_pre_split_or_pre_route_results_cannot_describe_final_snapshot(case):
    final = request(case)
    old = copy.deepcopy(final)
    old["structure"]["elements"][1]["id"] = "old-primary-or-unsplit-id"
    old["structure"]["pages"][1]["element_ids"][0] = "old-primary-or-unsplit-id"
    old["context"]["input_digest"] = bf.digest(old["structure"])
    retained = bf.compose_bootstrap_facts(bf.encode(old))
    with pytest.raises(bf.BootstrapBindingError):
        bf.verify_bootstrap_facts(
            retained,
            request_payload=bf.encode(final),
            trusted_result_digest=fingerprint_bytes(retained),
        )
    fresh = json.loads(bf.compose_bootstrap_facts(bf.encode(final)))
    assert fresh["bootstrap_facts"]["heading_gaps"] == case["expected_gaps"]


def test_cache_and_resume_never_recompute_retired_algorithms(monkeypatch, tmp_path):
    payload = bf.encode(request(CASES[1]))
    result = bf.compose_bootstrap_facts(payload)
    retained_digest = fingerprint_bytes(result)
    (tmp_path / "checkpoint.json").write_bytes(result)

    def forbidden(*args, **kwargs):
        pytest.fail("retained result reached a retired document algorithm")

    for name in (
        "normalize_element_ids",
        "order_reading_items",
        "reading_role",
        "find_heading_gaps",
    ):
        monkeypatch.setattr(bf, name, forbidden)
    for retained in (result, (tmp_path / "checkpoint.json").read_bytes()):
        restored = bf.verify_bootstrap_facts(
            retained,
            request_payload=payload,
            trusted_result_digest=retained_digest,
        )
        assert restored == json.loads(result)


@pytest.mark.parametrize(
    "field,value",
    [
        ("stage", "extracted"),
        ("presentation", "pending"),
        ("page_routing", "pending"),
    ],
)
def test_unfinished_layout_refused_before_computation(monkeypatch, field, value):
    data = request()
    data["context"][field] = value
    monkeypatch.setattr(bf, "normalize_element_ids", lambda _: pytest.fail("ran normalization"))
    with pytest.raises(bf.BootstrapFactsError):
        bf.compose_bootstrap_facts(bf.encode(data))


@pytest.mark.parametrize(
    "mutation",
    [
        "duplicate-id",
        "bad-parent",
        "unknown-page",
        "wrong-membership",
        "non-object",
        "unknown-field",
        "bad-order",
        "full-manifest",
        "non-list",
    ],
)
def test_invalid_structures_refused(mutation):
    value = request(CASES[3])
    structure = value["structure"]
    elements = structure["elements"]
    if mutation == "duplicate-id":
        elements[1]["id"] = elements[0]["id"]
    elif mutation == "bad-parent":
        elements[1]["parent_id"] = "missing"
    elif mutation == "unknown-page":
        elements[1]["page_number"] = 99
    elif mutation == "wrong-membership":
        structure["pages"][0]["element_ids"] = []
    elif mutation == "non-object":
        elements.append(None)
    elif mutation == "unknown-field":
        elements[0]["workflow_goal"] = "forbidden"
    elif mutation == "bad-order":
        elements[0]["reading_order"] = True
    elif mutation == "full-manifest":
        structure["obligations"] = []
    elif mutation == "non-list":
        structure["elements"] = {}
    value["context"]["input_digest"] = bf.digest(structure)
    with pytest.raises(bf.BootstrapFactsError):
        bf.compose_bootstrap_facts(bf.encode(value))


@pytest.mark.parametrize(
    "payload",
    [b'{"contract": 1, "contract": 2}', b'{"x": NaN}', b'{"x": "\\ud800"}', b"\xff", b"[]"],
)
def test_strict_json_errors_have_bounded_diagnostics(payload):
    with pytest.raises(bf.BootstrapFactsError) as raised:
        bf.compose_bootstrap_facts(payload)
    assert len(str(raised.value)) < 100
    assert raised.value.to_payload()["code"] == "bootstrap_facts_invalid"


def test_options_content_and_runtime_bind_the_result(monkeypatch):
    value = request()
    result = bf.compose_bootstrap_facts(bf.encode(value))
    value["refine_reading_order"] = True
    with pytest.raises(bf.BootstrapBindingError):
        bf.verify_bootstrap_facts(
            result,
            request_payload=bf.encode(value),
            trusted_result_digest=fingerprint_bytes(result),
        )
    value = request()  # Isolate content correlation from the option mismatch above.
    value["structure"]["elements"][0]["text"] = "Changed with identical ids"
    value["context"]["input_digest"] = bf.digest(value["structure"])
    with pytest.raises(bf.BootstrapBindingError):
        bf.verify_bootstrap_facts(
            result,
            request_payload=bf.encode(value),
            trusted_result_digest=fingerprint_bytes(result),
        )
    monkeypatch.setattr(bf, "version", lambda _: "0.6.1")
    with pytest.raises(bf.BootstrapFactsError, match="runtime"):
        bf.compose_bootstrap_facts(bf.encode(value))


def test_limits_stale_digest_and_cancellation(monkeypatch):
    data = request()
    data["context"]["input_digest"] = "sha256:" + "0" * 64
    with pytest.raises(bf.BootstrapBindingError):
        bf.compose_bootstrap_facts(bf.encode(data))
    with pytest.raises(bf.BootstrapFactsError, match="byte limit"):
        bf.compose_bootstrap_facts(b" " * (bf.MAX_BYTES + 1))
    deep = []
    for _ in range(bf.MAX_DEPTH + 1):
        deep = [deep]
    with pytest.raises(bf.BootstrapFactsError, match="strict"):
        bf.compose_bootstrap_facts(bf.encode(deep))
    monkeypatch.setattr(bf, "MAX_ELEMENTS", 1)
    with pytest.raises(bf.BootstrapFactsError, match="count"):
        bf.compose_bootstrap_facts(bf.encode(request()))

    class CancelledError(Exception):
        pass

    def cancel():
        raise CancelledError

    monkeypatch.setattr(bf, "normalize_element_ids", lambda _: pytest.fail("ran normalization"))
    with pytest.raises(CancelledError):
        bf.compose_bootstrap_facts(bf.encode(request()), check_cancelled=cancel)


def test_missing_numeric_ids_parent_remapping_collision_and_unpaged_group():
    value = request(CASES[3])
    structure = value["structure"]
    structure["elements"][0]["id"] = 7
    structure["elements"][1]["parent_id"] = 7
    structure["elements"].append(
        {
            "id": "element-p1-1",
            "type": "group",
            "raw_label": "group",
            "hierarchy_level": 0,
            "reading_order": 3,
        }
    )
    value["context"]["input_digest"] = bf.digest(structure)
    payload = bf.compose_bootstrap_facts(bf.encode(value))
    result = json.loads(payload)
    assert [e["id"] for e in result["document"]["elements"]] == [
        "element-p1-1",
        "element-p1-1-2",
        "secondary-page2-heading",
    ]
    assert result["document"]["elements"][2]["parent_id"] == "element-p1-1-2"
    assert result["document"]["pages"][0]["element_ids"] == ["element-p1-1-2"]
    assert result["bootstrap_facts"]["heading_gaps"][0]["element_id"] == "secondary-page2-heading"


def test_malformed_normalizer_fields_have_typed_errors():
    value = request()
    value["structure"]["elements"][0]["page_number"] = {"unhashable": "input"}
    value["context"]["input_digest"] = bf.digest(value["structure"])
    with pytest.raises(bf.BootstrapFactsError):
        bf.compose_bootstrap_facts(bf.encode(value))


def test_arbitrary_nonstring_ids_follow_docstruct_normalization():
    value = request()
    value["structure"]["elements"][0]["id"] = {"unusable": "input"}
    value["context"]["input_digest"] = bf.digest(value["structure"])
    result = json.loads(bf.compose_bootstrap_facts(bf.encode(value)))
    assert [e["id"] for e in result["document"]["elements"]] == [
        "element-p1-1",
        "element-p1-2",
    ]
    assert result["document"]["pages"][0]["element_ids"] == ["element-p1-1", "element-p1-2"]


def test_corrupt_checkpoint_and_final_cancellation(monkeypatch):
    payload = bf.encode(request())
    with pytest.raises(bf.BootstrapFactsError):
        bf.verify_bootstrap_facts(
            b'{"broken":',
            request_payload=payload,
            trusted_result_digest="untrusted",
        )

    class CancelledError(Exception):
        pass

    checks = 0

    def cancel_before_return():
        nonlocal checks
        checks += 1
        if checks == 3:
            raise CancelledError

    with pytest.raises(CancelledError):
        bf.compose_bootstrap_facts(payload, check_cancelled=cancel_before_return)
    assert checks == 3
