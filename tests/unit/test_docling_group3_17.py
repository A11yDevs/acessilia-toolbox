"""Regression coverage for picture child traversal in the docling adapter."""

from __future__ import annotations

from acessilia_toolbox.core.normalization.builder import _build_elements
from acessilia_toolbox.providers.docling_document import DoclingServeDocument


def picture_document(*, text_is_independent_body_item: bool = False) -> DoclingServeDocument:
    body_children = [{"$ref": "#/pictures/0"}]
    if text_is_independent_body_item:
        body_children.append({"$ref": "#/texts/0"})
    return DoclingServeDocument(
        {
            "body": {"children": body_children},
            "pictures": [
                {
                    "self_ref": "#/pictures/0",
                    "label": "picture",
                    "children": [{"$ref": "#/texts/0"}],
                }
            ],
            "texts": [
                {
                    "self_ref": "#/texts/0",
                    "label": "text",
                    "text": "OCR inside the figure",
                }
            ],
        }
    )


def test_picture_child_text_is_omitted_when_picture_traversal_is_disabled() -> None:
    items = list(picture_document().iterate_items(traverse_pictures=False))

    assert [item.label.value for item, _ in items] == ["picture"]


def test_picture_child_text_is_preserved_when_picture_traversal_is_enabled() -> None:
    items = list(picture_document().iterate_items(traverse_pictures=True))

    assert [(item.label.value, item.text) for item, _ in items] == [
        ("picture", None),
        ("text", "OCR inside the figure"),
    ]


def test_independent_body_text_is_kept_when_picture_traversal_is_disabled() -> None:
    items = list(
        picture_document(text_is_independent_body_item=True).iterate_items(
            traverse_pictures=False
        )
    )

    assert [(item.label.value, item.text) for item, _ in items] == [
        ("picture", None),
        ("text", "OCR inside the figure"),
    ]


def test_builder_does_not_emit_figure_ocr_as_body_text() -> None:
    elements = _build_elements(picture_document(), enable_callouts=False)

    assert [(element.type, element.text) for element in elements] == [("picture", None)]
