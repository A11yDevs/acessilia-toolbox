"""Replay recorded provider elements without changing the source fixtures."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

from acessilia_toolbox.core.normalization.builder import _normalize_callout_groups
from acessilia_toolbox.core.normalization.models import ManifestElement

ROOT = Path(__file__).parents[2]
HISTORICAL_HASHES: dict[str, str] = json.loads(
    (ROOT / "tests/fixtures/callout-fixture-hashes.json").read_text()
)
DATASET_PREFIX = "tests/fixtures/dataset/"
REQUIRED = {p: h for p, h in HISTORICAL_HASHES.items() if not p.startswith(DATASET_PREFIX)}
OPTIONAL = {p: h for p, h in HISTORICAL_HASHES.items() if p.startswith(DATASET_PREFIX)}
CORRECTIONS = json.loads((ROOT / "tests/fixtures/callout-coordinate-corrections.json").read_text())


def expected_hash(path: str, historical: str) -> str:
    correction = CORRECTIONS.get(path)
    if correction is None:
        return historical
    assert correction["historical_sha256"] == historical
    return str(correction["corrected_sha256"])


def replay_elements(path: Path) -> list[ManifestElement]:
    document = json.loads(path.read_text())
    document = document.get("document", document)
    elements = [ManifestElement.model_validate(item) for item in document["elements"]]
    for element in elements:
        if element.metadata.pop("demoted_from_heading", False):
            element.type = element.metadata.pop("original_type", "heading")
        for key in list(element.metadata):
            if key.startswith("callout_") or key == "is_callout_title":
                del element.metadata[key]
    _normalize_callout_groups(
        elements,
        page_heights={page["page_number"]: page.get("height") for page in document["pages"]},
    )
    return elements


def replay(path: Path) -> str:
    payload = json.dumps([e.model_dump(mode="json") for e in replay_elements(path)], sort_keys=True)
    return hashlib.sha256(payload.encode()).hexdigest()
