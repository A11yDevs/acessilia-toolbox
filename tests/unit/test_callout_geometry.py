"""Coordinate corrections are deliberate behavior changes after neutral migration."""

from __future__ import annotations

import copy
from pathlib import Path

import pytest
from tests.fixtures.callouts import ROOT, replay_elements
from tests.unit.test_callout_normalization import LONG, _callout_ids, _element

from acessilia_toolbox.core.normalization.builder import _normalize_callout_groups
from acessilia_toolbox.core.normalization.models import ManifestElement


def bottom_left(element: ManifestElement, height: float = 800) -> None:
    box = element.provenance[0].bbox
    assert box is not None
    box.top, box.bottom = height - box.top, height - box.bottom
    box.coord_origin = "BOTTOMLEFT"


@pytest.mark.parametrize("origins", [(False, False), (True, True), (False, True), (True, False)])
@pytest.mark.parametrize("gap", [28.0, 28.01, 528.0])
def test_same_layout_has_same_groups_and_gap_boundary(origins: tuple, gap: float) -> None:
    elements = [_element(1, "Note", 10, 100), _element(2, "Body.", 10, 112 + gap)]
    for element, convert in zip(elements, origins, strict=True):
        if convert:
            bottom_left(element)
    original_provenance = copy.deepcopy([e.provenance for e in elements])
    _normalize_callout_groups(elements, page_heights={1: 800})
    expected = ["callout-known-000001"] * 2 if gap == 28 else [None, None]
    assert _callout_ids(elements) == expected
    assert [e.provenance for e in elements] == original_provenance


@pytest.mark.parametrize("convert", [False, True])
def test_automatic_groups_also_use_normalized_geometry(convert: bool) -> None:
    elements = [
        _element(1, LONG, 0, 0), _element(2, LONG, 0, 20),
        _element(3, "A TITLE", 30, 100, right=500),
        _element(4, "Body.", 30, 120, right=500),
        _element(5, "More.", 30, 140, right=500),
    ]
    if convert:
        for element in elements:
            bottom_left(element)
    _normalize_callout_groups(elements, page_heights={1: 800})
    assert _callout_ids(elements) == [None, None] + ["callout-auto-000003"] * 3


@pytest.mark.parametrize("height", [None, 0, -1, float("nan"), float("inf")])
def test_bottom_left_without_usable_height_is_not_inferred(height: float | None) -> None:
    elements = [_element(1, "Note", 10, 100), _element(2, "Body.", 10, 120)]
    for element in elements:
        bottom_left(element)
    original = copy.deepcopy(elements)
    _normalize_callout_groups(elements, page_heights={1: height})
    assert elements == original


def test_top_left_needs_no_height_but_unknown_origin_is_not_guessed() -> None:
    elements = [_element(1, "Note", 10, 100), _element(2, "Body.", 10, 120)]
    unknown = copy.deepcopy(elements)
    unknown[1].provenance[0].bbox.coord_origin = "UNKNOWN"
    _normalize_callout_groups(unknown)
    assert _callout_ids(unknown) == [None, None]
    _normalize_callout_groups(elements)
    assert _callout_ids(elements) == ["callout-known-000001"] * 2


def test_matching_page_provenance_is_selected_without_mutation() -> None:
    elements = [_element(1, "Note", 10, 100), _element(2, "Body.", 10, 120)]
    for element in elements:
        bottom_left(element)
        other_page = element.provenance[0].model_copy(deep=True)
        other_page.page_number = 2
        other_page.bbox.top, other_page.bbox.bottom = 2000, 1988
        element.provenance.insert(0, other_page)
    before = copy.deepcopy([e.provenance for e in elements])
    _normalize_callout_groups(elements, page_heights={1: 800, 2: 2400})
    assert _callout_ids(elements) == ["callout-known-000001"] * 2
    assert [e.provenance for e in elements] == before


@pytest.mark.parametrize("condition", ["no_page", "no_box", "wrong_page", "reversed", "nan"])
def test_unusable_geometry_preserves_content_without_grouping(condition: str) -> None:
    elements = [_element(1, "Note", 10, 100), _element(2, "Body.", 10, 120)]
    if condition == "no_page":
        elements[1].page_number = None
    elif condition == "no_box":
        elements[1].provenance[0].bbox = None
    elif condition == "wrong_page":
        elements[1].provenance[0].page_number = 2
    elif condition == "reversed":
        box = elements[1].provenance[0].bbox
        box.top, box.bottom = box.bottom, box.top
    else:
        elements[1].provenance[0].bbox.top = float("nan")
    before = copy.deepcopy(elements)
    _normalize_callout_groups(elements, page_heights={1: 800})
    assert elements == before


def test_page_35_no_longer_groups_distant_exercises_with_the_advertisement() -> None:
    elements = replay_elements(ROOT / "tests/fixtures/callout-bottomleft-page35.json")
    groups: dict[str, list[str]] = {}
    for element in elements:
        if group_id := element.metadata.get("callout_id"):
            groups.setdefault(group_id, []).append(element.id)
    assert groups == {"callout-auto-000476": [f"element-{i:06d}" for i in range(476, 480)]}
    assert elements[0].id == "element-000474"
    assert elements[0].type == "heading"
    assert not elements[0].metadata.get("demoted_from_heading")


def test_public_builder_converts_provider_boxes(tmp_path: Path) -> None:
    from tests.fixtures.documents import (
        FakeDocument,
        bbox,
        extraction_of,
        item,
        provenance,
        sample_pdf,
    )

    from acessilia_toolbox.core.normalization.builder import build_processing_manifest

    boxes = [bbox(10, 700, 200, 688), bbox(10, 160, 200, 148)]
    for box in boxes:
        box.coord_origin.value = "BOTTOMLEFT"
    document = FakeDocument([
        item("text", "#/texts/0", text="Note", prov=[provenance(box=boxes[0])]),
        item("text", "#/texts/1", text="Far away.", prov=[provenance(box=boxes[1])]),
    ], height=800)
    result = build_processing_manifest(sample_pdf(tmp_path), extraction_of(document))
    assert _callout_ids(result.elements) == [None, None]
    assert result.elements[0].provenance[0].bbox.top == 700
    assert result.elements[0].provenance[0].bbox.coord_origin == "BOTTOMLEFT"
