"""The closed request of ``document.canonical.prepare@1`` (A11yDevs/acessilia#804, 12B)."""

from __future__ import annotations

import copy
from typing import Any

import pytest
from pydantic import ValidationError

from acessilia_toolbox.operations.canonical_prepare import CanonicalPrepareRequestAdapter


def _request() -> dict[str, Any]:
    return {
        "contract": "canonical-prepare@1",
        "source": {"document_id": "d", "revision": "r", "digest": "sha256:" + "0" * 64},
        "structure": {
            "representation": "elements",
            "pages": [{"page_number": 1, "width": 1.0, "height": 1.0, "element_ids": ["f"]}],
            "elements": [
                {
                    "id": "f",
                    "type": "formula",
                    "raw_label": "formula",
                    "reading_order": 1,
                    "hierarchy_level": 0,
                    "text": "x",
                    "source_ref": None,
                    "parent_id": None,
                    "page_number": 1,
                    "confidence": None,
                    "provenance": [],
                    "metadata": {},
                }
            ],
        },
        "document": {
            "default_title": "Report",
            "language": "pt-BR",
            "verbosity": "detailed",
            "audience": ["reader"],
            "source_name": "report.pdf",
        },
        "texts": {
            "letterhead": "Logo. {lines}.",
            "scene_text": "Text visible in the image: {fragments}.",
            "undescribed_picture_with_text": "Image without a text description.",
            "undescribed_picture": "Image without a text description.",
            "image_in_page_text": "Image",
            "table_detected": "Table detected",
            "formula_detected": "Formula detected.",
            "no_text_in_document": "This document has no text.",
        },
        "conversions": [{"display": True, "latex": "x", "mathml": "<math/>"}],
        "recorded_conversions": [{"element_id": "f", "kind": "speech", "variables": ["x"]}],
    }


def _set(path: str, value: Any) -> dict[str, Any]:
    request = copy.deepcopy(_request())
    target: Any = request
    *parents, last = [int(part) if part.isdigit() else part for part in path.split("/")]
    for part in parents:
        target = target[part]
    target[last] = value
    return request


def test_a_request_of_elements_is_accepted() -> None:
    CanonicalPrepareRequestAdapter.validate_python(_request())


METADATA = "structure/elements/0/metadata"


@pytest.mark.parametrize(
    ("path", "value"),
    [
        pytest.param(f"{METADATA}/region_crop", "/srv/a.png", id="unknown-metadata"),
        pytest.param(f"{METADATA}/src", "data:image/png;base64,AA==", id="image-bytes"),
        pytest.param(f"{METADATA}/src", "/srv/a.png", id="image-path"),
        pytest.param("document/source_name", "/srv/report.pdf", id="source-path"),
        pytest.param("document/source_name", "C:\\report.pdf", id="windows-path"),
        pytest.param("texts/letterhead", "Logo.", id="template-without-its-field"),
        pytest.param("texts/letterhead", "{lines.__class__}", id="template-attribute"),
        pytest.param("conversions", [{"display": True, "latex": "x"}], id="empty-conversion"),
        pytest.param("conversions", 2 * _request()["conversions"], id="repeated-conversion"),
        pytest.param("recorded_conversions/0/element_id", "g", id="conversion-of-no-formula"),
        pytest.param("structure/elements", 2 * _request()["structure"]["elements"], id="same-id"),
        pytest.param("structure/representation", "html", id="unknown-representation"),
    ],
)
def test_what_the_request_refuses(path: str, value: Any) -> None:
    with pytest.raises(ValidationError):
        CanonicalPrepareRequestAdapter.validate_python(_set(path, value))
