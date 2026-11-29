"""Replay stored elements without a running extraction sidecar.

The hashes were recorded with develop's builder, before migrating grouping.
Stored callout annotations are removed first so this exercises grouping again.
The source fixtures remain untouched, including their older provider output.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from acessilia_toolbox.core.normalization.builder import _normalize_callout_groups
from acessilia_toolbox.core.normalization.models import ManifestElement

ROOT = Path(__file__).parents[2]
HASHES = ROOT / "tests" / "fixtures" / "callout-fixture-hashes.json"
CASES = {
    path: expected for path, expected in json.loads(HASHES.read_text()).items()
    if (ROOT / path).is_file()
}


def replay(path: Path) -> str:
    document = json.loads(path.read_text())
    document = document.get("document", document)
    elements = [ManifestElement.model_validate(item) for item in document["elements"]]
    for element in elements:
        if element.metadata.pop("demoted_from_heading", False):
            element.type = element.metadata.pop("original_type", "heading")
        for key in list(element.metadata):
            if key.startswith("callout_") or key == "is_callout_title":
                del element.metadata[key]
    _normalize_callout_groups(elements)
    payload = json.dumps([e.model_dump(mode="json") for e in elements], sort_keys=True)
    return hashlib.sha256(payload.encode()).hexdigest()


@pytest.mark.parametrize("path,expected", CASES.items())
def test_existing_fixture_output_is_unchanged(path: str, expected: str) -> None:
    assert replay(ROOT / path) == expected
