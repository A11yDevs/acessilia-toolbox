"""Regression coverage for structural group names in Docling normalization."""

from __future__ import annotations

from acessilia_toolbox.core.normalization.builder import _build_elements
from acessilia_toolbox.providers.docling_document import DoclingServeDocument


def test_structural_group_name_is_not_emitted_as_document_text() -> None:
    document = DoclingServeDocument(
        {"groups": [{"self_ref": "#/groups/0", "label": "list", "name": "list"}]}
    )

    elements = _build_elements(document, enable_callouts=False)

    assert len(elements) == 1
    assert elements[0].type == "group"
    assert elements[0].text is None


def test_name_only_group_is_classified_as_structural() -> None:
    document = DoclingServeDocument({"groups": [{"name": "rich_cell_group_0_0_0"}]})

    elements = _build_elements(document, enable_callouts=False)

    assert len(elements) == 1
    assert elements[0].type == "group"
    assert elements[0].text is None


def test_name_fallback_remains_available_for_non_group_content() -> None:
    document = DoclingServeDocument(
        {"texts": [{"self_ref": "#/texts/0", "label": "paragraph", "name": "Visible text"}]}
    )

    elements = _build_elements(document, enable_callouts=False)

    assert len(elements) == 1
    assert elements[0].type == "paragraph"
    assert elements[0].text == "Visible text"
