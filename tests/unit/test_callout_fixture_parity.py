"""Mandatory stored-document replays; missing fixtures must fail CI."""

from __future__ import annotations

import pytest
from tests.fixtures.callouts import OPTIONAL, REQUIRED, ROOT, replay, replay_elements


def test_fixture_inventory_and_grouping_coverage() -> None:
    assert len(REQUIRED) == 5
    assert len(OPTIONAL) == 6
    assert all((ROOT / path).is_file() for path in REQUIRED)
    elements = replay_elements(ROOT / "tests/snapshot/snapshots/001.json")
    groups = {e.metadata["callout_id"] for e in elements if e.metadata.get("callout_id")}
    assert groups == {"callout-auto-000018"}


@pytest.mark.parametrize("path,expected", REQUIRED.items())
def test_existing_fixture_output_is_unchanged(path: str, expected: str) -> None:
    assert replay(ROOT / path) == expected
