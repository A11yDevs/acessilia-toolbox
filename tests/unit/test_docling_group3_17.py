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
        picture_document(text_is_independent_body_item=True).iterate_items(traverse_pictures=False)
    )

    assert [(item.label.value, item.text) for item, _ in items] == [
        ("picture", None),
        ("text", "OCR inside the figure"),
    ]


def test_builder_does_not_emit_figure_ocr_as_body_text() -> None:
    elements = _build_elements(picture_document(), enable_callouts=False)

    assert [(element.type, element.text) for element in elements] == [("picture", None)]


def test_caption_is_preserved_while_figure_ocr_is_omitted() -> None:
    document = DoclingServeDocument(
        {
            "body": {"children": [{"$ref": "#/pictures/0"}]},
            "pictures": [
                {
                    "self_ref": "#/pictures/0",
                    "label": "picture",
                    "children": [
                        {"$ref": "#/texts/0"},
                        {"$ref": "#/texts/1"},
                    ],
                }
            ],
            "texts": [
                {
                    "self_ref": "#/texts/0",
                    "label": "text",
                    "text": "OCR inside the figure",
                    "parent": {"$ref": "#/pictures/0"},
                },
                {
                    "self_ref": "#/texts/1",
                    "label": "caption",
                    "text": "Figure caption",
                    "parent": {"$ref": "#/pictures/0"},
                },
            ],
        }
    )

    elements = _build_elements(document, enable_callouts=False)

    assert [(element.type, element.text) for element in elements] == [
        ("picture", None),
        ("caption", "Figure caption"),
    ]
    assert elements[1].parent_id == elements[0].id


def test_picture_caption_reference_sets_parent_when_caption_is_not_a_child() -> None:
    document = DoclingServeDocument(
        {
            "body": {"children": [{"$ref": "#/pictures/0"}, {"$ref": "#/texts/2"}]},
            "pictures": [
                {
                    "self_ref": "#/pictures/0",
                    "label": "picture",
                    "captions": [{"$ref": "#/texts/0"}],
                    "children": [{"$ref": "#/texts/1"}],
                }
            ],
            "texts": [
                {
                    "self_ref": "#/texts/0",
                    "label": "caption",
                    "text": "Referenced figure caption",
                    "parent": {"$ref": "#/body"},
                },
                {
                    "self_ref": "#/texts/1",
                    "label": "text",
                    "text": "OCR inside the figure",
                },
                {
                    "self_ref": "#/texts/2",
                    "label": "paragraph",
                    "text": "Paragraph after figure",
                },
            ],
        }
    )

    elements = _build_elements(document, enable_callouts=False)

    assert [(element.type, element.text) for element in elements] == [
        ("picture", None),
        ("caption", "Referenced figure caption"),
        ("paragraph", "Paragraph after figure"),
    ]
    assert elements[1].parent_id == elements[0].id


def test_fallback_keeps_caption_after_picture_and_resolves_generated_refs() -> None:
    document = DoclingServeDocument(
        {
            "pictures": [
                {
                    "label": "picture",
                    "captions": [{"$ref": "#/texts/0"}],
                }
            ],
            "texts": [
                {
                    "label": "caption",
                    "text": "Caption with generated refs",
                }
            ],
        }
    )

    elements = _build_elements(document, enable_callouts=False)

    assert [(element.type, element.text) for element in elements] == [
        ("picture", None),
        ("caption", "Caption with generated refs"),
    ]
    assert elements[1].parent_id == elements[0].id
    assert elements[0].source_ref == "#/pictures/0"
    assert elements[1].source_ref == "#/texts/0"


def test_caption_in_body_keeps_body_order_and_figure_parent() -> None:
    document = DoclingServeDocument(
        {
            "body": {
                "children": [
                    {"$ref": "#/pictures/0"},
                    {"$ref": "#/texts/1"},
                    {"$ref": "#/texts/0"},
                ]
            },
            "pictures": [
                {
                    "self_ref": "#/pictures/0",
                    "label": "picture",
                    "captions": [{"$ref": "#/texts/0"}],
                }
            ],
            "texts": [
                {
                    "self_ref": "#/texts/0",
                    "label": "text",
                    "text": "Body-ordered figure caption",
                    "parent": {"$ref": "#/body"},
                },
                {
                    "self_ref": "#/texts/1",
                    "label": "paragraph",
                    "text": "Paragraph before caption",
                },
            ],
        }
    )

    elements = _build_elements(document, enable_callouts=False)

    assert [(element.type, element.text) for element in elements] == [
        ("picture", None),
        ("paragraph", "Paragraph before caption"),
        ("caption", "Body-ordered figure caption"),
    ]
    assert elements[2].parent_id == elements[0].id


def test_nested_picture_caption_is_preserved_without_emitting_other_ocr() -> None:
    document = DoclingServeDocument(
        {
            "body": {"children": [{"$ref": "#/pictures/0"}]},
            "pictures": [
                {
                    "self_ref": "#/pictures/0",
                    "label": "picture",
                    "children": [{"$ref": "#/groups/0"}],
                }
            ],
            "groups": [
                {
                    "self_ref": "#/groups/0",
                    "label": "list",
                    "name": "figure contents",
                    "children": [{"$ref": "#/texts/0"}, {"$ref": "#/texts/1"}],
                }
            ],
            "texts": [
                {
                    "self_ref": "#/texts/0",
                    "label": "caption",
                    "text": "Nested figure caption",
                    "parent": {"$ref": "#/groups/0"},
                },
                {
                    "self_ref": "#/texts/1",
                    "label": "text",
                    "text": "OCR inside the figure",
                    "parent": {"$ref": "#/groups/0"},
                },
            ],
        }
    )

    elements = _build_elements(document, enable_callouts=False)

    assert [(element.type, element.text) for element in elements] == [
        ("picture", None),
        ("caption", "Nested figure caption"),
    ]
    assert elements[1].parent_id == elements[0].id


def test_structured_picture_children_are_preserved_without_emitting_ocr() -> None:
    document = DoclingServeDocument(
        {
            "body": {"children": [{"$ref": "#/pictures/0"}]},
            "pictures": [
                {
                    "self_ref": "#/pictures/0",
                    "label": "picture",
                    "children": [
                        {"$ref": "#/texts/0"},
                        {"$ref": "#/tables/0"},
                        {"$ref": "#/groups/0"},
                    ],
                }
            ],
            "tables": [
                {
                    "self_ref": "#/tables/0",
                    "label": "table",
                    "parent": {"$ref": "#/pictures/0"},
                    "data": {
                        "num_rows": 1,
                        "num_cols": 1,
                        "table_cells": [
                            {
                                "text": "Chart data",
                                "start_row_offset_idx": 0,
                                "end_row_offset_idx": 1,
                                "start_col_offset_idx": 0,
                                "end_col_offset_idx": 1,
                            }
                        ],
                    },
                }
            ],
            "groups": [
                {
                    "self_ref": "#/groups/0",
                    "label": "list",
                    "children": [{"$ref": "#/texts/1"}, {"$ref": "#/texts/2"}],
                }
            ],
            "texts": [
                {
                    "self_ref": "#/texts/0",
                    "label": "text",
                    "text": "OCR inside the figure",
                    "parent": {"$ref": "#/pictures/0"},
                },
                {
                    "self_ref": "#/texts/1",
                    "label": "code",
                    "text": "chart.render()",
                    "parent": {"$ref": "#/groups/0"},
                },
                {
                    "self_ref": "#/texts/2",
                    "label": "text",
                    "text": "More OCR inside the figure",
                    "parent": {"$ref": "#/groups/0"},
                },
            ],
        }
    )

    elements = _build_elements(document, enable_callouts=False)

    assert [(element.type, element.text) for element in elements] == [
        ("picture", None),
        ("table", None),
        ("code", "chart.render()"),
    ]
    assert elements[1].parent_id == elements[0].id
    assert elements[2].parent_id == elements[0].id


def test_picture_caption_reference_overrides_text_label_when_also_a_child() -> None:
    document = DoclingServeDocument(
        {
            "body": {"children": [{"$ref": "#/pictures/0"}]},
            "pictures": [
                {
                    "self_ref": "#/pictures/0",
                    "label": "picture",
                    "captions": [{"$ref": "#/texts/0"}],
                    "children": [{"$ref": "#/texts/0"}],
                }
            ],
            "texts": [
                {
                    "self_ref": "#/texts/0",
                    "label": "text",
                    "text": "Explicitly linked figure caption",
                    "parent": {"$ref": "#/body"},
                }
            ],
        }
    )

    elements = _build_elements(document, enable_callouts=False)

    assert [(element.type, element.text) for element in elements] == [
        ("picture", None),
        ("caption", "Explicitly linked figure caption"),
    ]
    assert elements[1].parent_id == elements[0].id
