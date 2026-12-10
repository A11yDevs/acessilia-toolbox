"""The ``repetition_collapsed`` oracle of the approved C-10 contract (#1135).

Every expected value in the fixture is a literal transcribed from the contract's
case table; nothing here calls docstruct to compute one.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any

import pytest
from tests.fixtures.docstruct_envelope import (
    ROOT,
    VISUAL,
    execute_bytes,
    payload,
    run,
    schema,
)

from acessilia_toolbox.core.errors import InvalidInputError
from acessilia_toolbox.operations import visual_context

FIXTURE = json.loads(
    (ROOT / "tests/fixtures/visual_context/deduplicate_description_oracle.json").read_text(
        encoding="utf-8"
    )
)
CASES = {case["id"]: case for case in FIXTURE["cases"]}
ORACLE_IDS = [f"O{number:02d}" for number in range(1, 16)]
EXPECTED_KEYS = {
    "text",
    "deduplicated",
    "is_confirmed_logo",
    "scene_text_residue",
    "repetition_collapsed",
}


def observed(case_id: str) -> dict[str, Any]:
    result = run(CASES[case_id]["request"])
    return {key: result[key] for key in EXPECTED_KEYS}


def test_fixture_holds_the_fifteen_oracle_cases_and_the_envelope_cases():
    assert len(CASES) == len(FIXTURE["cases"])
    assert list(CASES) == [*ORACLE_IDS, "E325a", "E325b", "E325c", "E398u"]
    assert all(set(case["expected"]) == EXPECTED_KEYS for case in FIXTURE["cases"])


def test_the_embedded_398_strings_are_the_ones_the_core_fixture_holds():
    request = CASES["O15"]["request"]
    source = "\n".join([*request["scene_text"], request["description"]])

    assert len(request["scene_text"]) == 42
    assert hashlib.sha256(source.encode("utf-8")).hexdigest() == FIXTURE["source_sha256"]
    assert CASES["E398u"]["request"]["scene_text"] == request["scene_text"]
    assert len(CASES["E398u"]["expected"]["scene_text_residue"]) == 39


@pytest.mark.parametrize("case_id", list(CASES))
def test_oracle(case_id: str) -> None:
    assert observed(case_id) == CASES[case_id]["expected"]


def test_only_the_flag_differs_between_o01_and_o03():
    on, off = CASES["O01"]["request"], CASES["O03"]["request"]
    assert {key for key in on if on[key] != off[key]} == {"collapse_repetition"}
    assert observed("O01")["repetition_collapsed"] is True
    assert observed("O03")["repetition_collapsed"] is False


def test_only_the_input_differs_between_o01_and_o02():
    cut, kept = CASES["O01"]["request"], CASES["O02"]["request"]
    assert {key for key in cut if cut[key] != kept[key]} == {"description"}
    assert observed("O01")["repetition_collapsed"] is True
    assert observed("O02")["repetition_collapsed"] is False


@pytest.mark.parametrize("echoed", [True, False])
def test_repetition_collapsed_is_not_a_request_field(echoed: bool) -> None:
    body = {**CASES["O01"]["request"], "repetition_collapsed": echoed}

    with pytest.raises(InvalidInputError):
        execute_bytes(VISUAL, payload(body))
    assert "repetition_collapsed" not in json.dumps(schema(VISUAL, "request"))


@pytest.mark.parametrize(
    ("name", "value", "broken_cases"),
    [
        ("COLLAPSE_REPS", 4, {"O02"}),
        ("COLLAPSE_REPS", 6, {"O01", "O05", "O06", "O08", "O14"}),
        ("COLLAPSE_MAX_N", 11, {"O06"}),
        ("COLLAPSE_MAX_N", 13, {"O07"}),
    ],
)
def test_oracle_detects_a_changed_collapse_threshold(
    name: str, value: int, broken_cases: set[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The public thresholds are observable: a wrong one fails exactly these cases."""
    monkeypatch.setattr(visual_context, name, value)

    broken = {
        case_id
        for case_id in ORACLE_IDS
        if observed(case_id) != CASES[case_id]["expected"]
    }

    assert broken == broken_cases


def test_oracle_detects_collapse_without_source_references(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    original = visual_context.collapse
    monkeypatch.setattr(
        visual_context,
        "collapse",
        lambda block, refs, reps, max_n: original(block, [], reps, max_n),
    )

    assert observed("O11")["repetition_collapsed"] is True
    assert observed("O12") != CASES["O12"]["expected"]


def test_calling_twice_is_deterministic_and_collapse_is_not_resubmitted():
    request = CASES["O14"]["request"]
    first = execute_bytes(VISUAL, payload(request)).document
    second = execute_bytes(VISUAL, payload(request)).document

    assert json.dumps(first, sort_keys=True) == json.dumps(second, sort_keys=True)
    # The caller applies the output once; a clean output is a fixed point.
    again = run({**request, "description": first["text"]})
    assert again["text"] == first["text"]
    assert again["repetition_collapsed"] is False
    assert again["deduplicated"] is False
