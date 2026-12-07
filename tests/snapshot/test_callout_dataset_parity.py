"""Optional dataset replays report absence explicitly, outside mandatory CI."""

from __future__ import annotations

import pytest

from tests.fixtures.callouts import OPTIONAL, ROOT, expected_hash, replay

DATASET_AVAILABLE = (ROOT / "tests/fixtures/dataset/intermediate/processing-manifest").is_dir()
pytestmark = [
    pytest.mark.snapshot,
    pytest.mark.skipif(not DATASET_AVAILABLE, reason="optional callout dataset is not initialized"),
]


@pytest.mark.parametrize("path,expected", OPTIONAL.items())
def test_dataset_callout_output(path: str, expected: str) -> None:
    # Once initialized, a renamed/missing dataset fixture must fail too.
    assert replay(ROOT / path) == expected_hash(path, expected)
