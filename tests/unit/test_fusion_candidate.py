"""Offline mono/dual fusion-candidate corpus; runtime activation is deliberately absent."""

from __future__ import annotations

import copy
import inspect
import json
from pathlib import Path

import pytest

from acessilia_toolbox.core.fingerprint import fingerprint_bytes
from acessilia_toolbox.operations import fusion_candidate as fcand

FIXTURES = Path(__file__).parents[1] / "fixtures" / "fusion_candidate"
CASES = json.loads((FIXTURES / "positive.json").read_text())["cases"]
NEGATIVE = json.loads((FIXTURES / "negative.json").read_text())["cases"]

DUAL_CASE = next(c for c in CASES if c["name"] == "dual-two-page-auto-pick")


def _bound(case):
    return {
        "primary": case["primary"],
        "secondary": case["secondary"],
    }


def request(case, **changes):
    value = {
        "contract": fcand.CONTRACT,
        "context": {
            "document_id": "fixture-document",
            "revision": "r1",
            "mode": case["mode"],
            "strategy": case["strategy"],
            "input_digest": fcand.digest(_bound(case)),
        },
        "primary": copy.deepcopy(case["primary"]),
        "secondary": copy.deepcopy(case["secondary"]),
    }
    value.update(changes)
    return value


@pytest.mark.parametrize("case", CASES, ids=lambda c: c["name"])
def test_positive_oracles_and_candidate_semantics(case):
    value = request(case)
    before = copy.deepcopy(value)
    payload = fcand.encode(value)
    result = fcand.compose_fusion_candidate(payload)
    assert value == before
    verified = fcand.verify_fusion_candidate(
        result,
        request_payload=payload,
        trusted_result_digest=fingerprint_bytes(result),
    )
    assert verified["mode"] == case["mode"]
    assert verified["candidate"] == case["expected_candidate"]
    assert verified["sources"]["primary"] == {
        "provider": case["primary"]["provider"],
        "digest": fcand.digest(case["primary"]["structure"]),
    }
    if case["secondary"] is None:
        assert verified["sources"]["secondary"] is None
    else:
        assert verified["sources"]["secondary"] == {
            "provider": case["secondary"]["provider"],
            "digest": fcand.digest(case["secondary"]["structure"]),
        }
    # Determinism: recomposing from the same bytes reproduces the same result.
    assert fcand.compose_fusion_candidate(payload) == result


def test_mono_candidate_never_fuses_or_reports_evidence():
    case = next(c for c in CASES if c["name"] == "mono-single-source")
    payload = fcand.encode(request(case))
    candidate = json.loads(fcand.compose_fusion_candidate(payload))["candidate"]
    assert candidate["status"] == "single-source"
    assert candidate["fusion_stats"] == {}
    assert candidate["fusion_evidence"] == {"pages": []}
    assert candidate["document"]["elements"][0]["id"] == "p1"


def test_module_exposes_no_adoption_or_routing_api():
    """Non-adoption (MG-02) is a structural property of this module, not a
    runtime behavior compose_fusion_candidate's signature could ever violate
    (it only ever receives encoded bytes, so it cannot alias or mutate a
    caller's primary mapping). The real guard is that nothing importable or
    defined here can route pages or adopt a candidate in the first place."""
    forbidden = {"route_pages", "apply_page_routes", "adopt_elements"}
    exported = set(vars(fcand))
    assert not (forbidden & exported)
    assert not any("adopt" in name.lower() for name in exported)
    source = inspect.getsource(fcand)
    for name in forbidden:
        assert name not in source


@pytest.mark.parametrize("case", NEGATIVE, ids=lambda c: c["name"])
def test_negative_result_substitutions(case):
    value = request(DUAL_CASE)
    payload = fcand.encode(value)
    result = fcand.compose_fusion_candidate(payload)
    changed = json.loads(result)
    target = changed
    for part in case["path"][:-1]:
        target = target[part]
    target[case["path"][-1]] = case["value"]
    altered = fcand.encode(changed)
    with pytest.raises(fcand.FusionBindingError):
        fcand.verify_fusion_candidate(
            altered,
            request_payload=payload,
            trusted_result_digest=fingerprint_bytes(result),
        )
    # A trusted digest must never be derived from the same untrusted bytes.
    # This only proves the inner digests catch an *inconsistent* tamper (the
    # content below changed but its matching inner digest field was not
    # recomputed); a forger who recomputes every digest consistently is not
    # caught by anything here -- only by an outer digest retained
    # independently of the response, which this case deliberately forgoes.
    changed2 = json.loads(result)
    target2 = changed2
    for part in case["path"][:-1]:
        target2 = target2[part]
    target2[case["path"][-1]] = case["value"]
    altered2 = fcand.encode(changed2)
    with pytest.raises(fcand.FusionBindingError):
        fcand.verify_fusion_candidate(
            altered2,
            request_payload=payload,
            trusted_result_digest=fingerprint_bytes(altered2),
        )


@pytest.mark.parametrize(
    "field,new_value",
    [
        ("revision", "r2"),
        ("document_id", "other"),
        ("mode", "mono"),
        ("strategy", "drbench_v15"),
    ],
)
def test_changed_context_cannot_reuse_cache(field, new_value):
    value = request(DUAL_CASE)
    payload = fcand.encode(value)
    result = fcand.compose_fusion_candidate(payload)
    value["context"][field] = new_value
    if field == "mode":
        # A changed mode also changes the bound secondary/source shape, which
        # the request-level binding check rejects before reaching verify.
        value["secondary"] = None
        value["context"]["input_digest"] = fcand.digest(
            {"primary": value["primary"], "secondary": None}
        )
        with pytest.raises(fcand.FusionError):
            fcand.verify_fusion_candidate(
                result,
                request_payload=fcand.encode(value),
                trusted_result_digest=fingerprint_bytes(result),
            )
        return
    with pytest.raises(fcand.FusionBindingError):
        fcand.verify_fusion_candidate(
            result,
            request_payload=fcand.encode(value),
            trusted_result_digest=fingerprint_bytes(result),
        )


def test_warm_cache_verify_never_recomputes_fusion(monkeypatch):
    value = request(DUAL_CASE)
    payload = fcand.encode(value)
    result = fcand.compose_fusion_candidate(payload)
    retained_digest = fingerprint_bytes(result)

    def forbidden(*args, **kwargs):
        pytest.fail("warm verification reached the fusion algorithm")

    monkeypatch.setattr(fcand, "fuse_extraction_payloads", forbidden)
    verified = fcand.verify_fusion_candidate(
        result, request_payload=payload, trusted_result_digest=retained_digest
    )
    assert verified == json.loads(result)


def test_mono_request_must_not_carry_a_secondary_source():
    case = next(c for c in CASES if c["name"] == "mono-single-source")
    value = request(case)
    value["secondary"] = copy.deepcopy(DUAL_CASE["secondary"])
    value["context"]["input_digest"] = fcand.digest(
        {"primary": value["primary"], "secondary": value["secondary"]}
    )
    with pytest.raises(fcand.FusionError):
        fcand.compose_fusion_candidate(fcand.encode(value))


def test_dual_request_requires_a_secondary_source():
    value = request(DUAL_CASE)
    value["secondary"] = None
    value["context"]["input_digest"] = fcand.digest(
        {"primary": value["primary"], "secondary": None}
    )
    with pytest.raises(fcand.FusionSourceMissingError):
        fcand.compose_fusion_candidate(fcand.encode(value))


def test_same_provider_on_both_sides_is_incompatible():
    value = request(DUAL_CASE)
    value["secondary"]["provider"] = value["primary"]["provider"]
    value["context"]["input_digest"] = fcand.digest(
        {"primary": value["primary"], "secondary": value["secondary"]}
    )
    with pytest.raises(fcand.FusionSourceIncompatibleError):
        fcand.compose_fusion_candidate(fcand.encode(value))


def test_disjoint_pages_are_incompatible():
    value = request(DUAL_CASE)
    for page in value["secondary"]["structure"]["pages"]:
        page["page_number"] += 100
    for element in value["secondary"]["structure"]["elements"]:
        element["page_number"] += 100
    value["context"]["input_digest"] = fcand.digest(
        {"primary": value["primary"], "secondary": value["secondary"]}
    )
    with pytest.raises(fcand.FusionSourceIncompatibleError):
        fcand.compose_fusion_candidate(fcand.encode(value))


def test_unsupported_strategy_is_refused_before_fusion(monkeypatch):
    value = request(DUAL_CASE)
    value["context"]["strategy"] = "drbench_v15"
    monkeypatch.setattr(
        fcand, "fuse_extraction_payloads", lambda *a, **k: pytest.fail("ran fusion")
    )
    with pytest.raises(fcand.FusionStrategyUnsupportedError):
        fcand.compose_fusion_candidate(fcand.encode(value))


@pytest.mark.parametrize(
    "mutation",
    [
        "duplicate-id",
        "bad-parent",
        "unknown-page",
        "wrong-membership",
        "non-object",
        "unknown-field",
        "non-list",
    ],
)
def test_corrupt_source_structures_refused(mutation):
    value = request(DUAL_CASE)
    structure = value["primary"]["structure"]
    elements = structure["elements"]
    if mutation == "duplicate-id":
        elements[1]["id"] = elements[0]["id"]
    elif mutation == "bad-parent":
        elements[1]["parent_id"] = "missing"
    elif mutation == "unknown-page":
        elements[1]["page_number"] = 999
    elif mutation == "wrong-membership":
        structure["pages"][0]["element_ids"] = []
    elif mutation == "non-object":
        elements.append(None)
    elif mutation == "unknown-field":
        elements[0]["workflow_goal"] = "forbidden"
    elif mutation == "non-list":
        structure["elements"] = {}
    value["context"]["input_digest"] = fcand.digest(
        {"primary": value["primary"], "secondary": value["secondary"]}
    )
    with pytest.raises(fcand.FusionSourceCorruptError):
        fcand.compose_fusion_candidate(fcand.encode(value))


def test_corrupt_secondary_structure_refused_in_dual_mode():
    value = request(DUAL_CASE)
    value["secondary"]["structure"]["elements"].append({"id": "incomplete"})
    value["context"]["input_digest"] = fcand.digest(
        {"primary": value["primary"], "secondary": value["secondary"]}
    )
    with pytest.raises(fcand.FusionSourceCorruptError):
        fcand.compose_fusion_candidate(fcand.encode(value))


@pytest.mark.parametrize(
    "payload",
    [b'{"contract": 1, "contract": 2}', b'{"x": NaN}', b'{"x": "\\ud800"}', b"\xff", b"[]"],
)
def test_strict_json_errors_have_bounded_diagnostics(payload):
    with pytest.raises(fcand.FusionError) as raised:
        fcand.compose_fusion_candidate(payload)
    assert len(str(raised.value)) < 100
    assert raised.value.to_payload()["code"] == "fusion_candidate_invalid"


def test_stale_input_digest_is_a_binding_error():
    value = request(DUAL_CASE)
    value["context"]["input_digest"] = "sha256:" + "0" * 64
    with pytest.raises(fcand.FusionBindingError):
        fcand.compose_fusion_candidate(fcand.encode(value))


def test_limits_bytes_depth_and_element_count(monkeypatch):
    with pytest.raises(fcand.FusionError, match="byte limit"):
        fcand.compose_fusion_candidate(b" " * (fcand.MAX_BYTES + 1))
    deep = []
    for _ in range(fcand.MAX_DEPTH + 1):
        deep = [deep]
    with pytest.raises(fcand.FusionError, match="strict"):
        fcand.compose_fusion_candidate(fcand.encode(deep))
    monkeypatch.setattr(fcand, "MAX_ELEMENTS", 1)
    with pytest.raises(fcand.FusionSourceCorruptError, match="count"):
        fcand.compose_fusion_candidate(fcand.encode(request(DUAL_CASE)))


def test_stale_runtime_version_is_refused(monkeypatch):
    """An unsupported runtime is the base FusionError (422), distinct from
    FusionBindingError (409): the contract assigns them different HTTP
    statuses, so the exact class and code must be checked, not only that
    some FusionError subclass was raised (FusionBindingError is one)."""
    value = request(DUAL_CASE)
    monkeypatch.setattr(fcand, "version", lambda _: "0.6.1")
    with pytest.raises(fcand.FusionError, match="runtime") as raised:
        fcand.compose_fusion_candidate(fcand.encode(value))
    assert type(raised.value) is fcand.FusionError
    assert not isinstance(raised.value, fcand.FusionBindingError)
    assert raised.value.to_payload()["code"] == "fusion_candidate_invalid"
    assert raised.value.http_status == 422


def test_cancellation_is_checked_before_each_phase_and_never_caught():
    value = request(DUAL_CASE)
    payload = fcand.encode(value)

    class CancelledError(Exception):
        pass

    checks = 0

    def cancel_on_third_check():
        nonlocal checks
        checks += 1
        if checks == 3:
            raise CancelledError

    with pytest.raises(CancelledError):
        fcand.compose_fusion_candidate(payload, check_cancelled=cancel_on_third_check)
    assert checks == 3


def test_corrupt_retained_bytes_are_rejected_during_verify():
    """verify_fusion_candidate has no check_cancelled parameter (like F1a's
    verify_bootstrap_facts, it never re-runs the algorithm, so there is
    nothing expensive to cancel out of); this instead checks that malformed
    retained bytes fail as a typed FusionError, with no silent recovery or
    fallback to the request's fresh data."""
    assert "check_cancelled" not in inspect.signature(fcand.verify_fusion_candidate).parameters
    value = request(DUAL_CASE)
    payload = fcand.encode(value)
    corrupt = b'{"broken":'
    with pytest.raises(fcand.FusionError) as raised:
        fcand.verify_fusion_candidate(
            corrupt, request_payload=payload, trusted_result_digest="untrusted"
        )
    assert raised.value.to_payload()["code"] == "fusion_candidate_invalid"
