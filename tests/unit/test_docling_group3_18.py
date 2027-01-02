"""Regression coverage for rich table cells linked to document items."""

from __future__ import annotations

import pytest

from acessilia_toolbox.core.normalization.builder import _build_elements
from acessilia_toolbox.providers.docling_document import DoclingServeDocument


@pytest.mark.parametrize("stored_cell_text", ["", "Cell content"])
def test_rich_table_cell_reference_is_not_emitted_as_body_text(stored_cell_text: str) -> None:
    document = DoclingServeDocument(
        {
            "body": {"children": [{"$ref": "#/tables/0"}, {"$ref": "#/texts/1"}]},
            "tables": [
                {
                    "self_ref": "#/tables/0",
                    "label": "table",
                    "children": [{"$ref": "#/groups/0"}],
                    "data": {
                        "num_rows": 1,
                        "num_cols": 1,
                        "table_cells": [
                            {
                                "text": stored_cell_text,
                                "ref": {"$ref": "#/groups/0"},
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
                    "label": "unspecified",
                    "name": "rich_cell_group_0_0_0",
                    "children": [{"$ref": "#/texts/0"}],
                }
            ],
            "texts": [
                {
                    "self_ref": "#/texts/0",
                    "label": "paragraph",
                    "text": "Cell content",
                },
                {
                    "self_ref": "#/texts/1",
                    "label": "paragraph",
                    "text": "Outside table",
                },
            ],
        }
    )

    elements = _build_elements(document, enable_callouts=False)

    assert [(element.type, element.text) for element in elements] == [
        ("table", None),
        ("paragraph", "Outside table"),
    ]
    table_ast = elements[0].metadata["table_ast"]
    assert table_ast["body"][0]["cells"][0]["text"] == "Cell content"


def test_non_text_rich_cell_child_remains_a_document_item() -> None:
    document = DoclingServeDocument(
        {
            "body": {"children": [{"$ref": "#/tables/0"}]},
            "tables": [
                {
                    "self_ref": "#/tables/0",
                    "label": "table",
                    "children": [{"$ref": "#/groups/0"}],
                    "data": {
                        "num_rows": 1,
                        "num_cols": 1,
                        "table_cells": [
                            {
                                "text": "Cell label",
                                "ref": {"cref": "#/groups/0"},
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
                    "label": "unspecified",
                    "name": "rich_cell_group_0_0_0",
                    "children": [{"$ref": "#/pictures/0"}],
                }
            ],
            "pictures": [{"self_ref": "#/pictures/0", "label": "picture", "text": "Cell image"}],
        }
    )

    elements = _build_elements(document, enable_callouts=False)

    assert [(element.type, element.text) for element in elements] == [
        ("table", None),
        ("picture", "Cell image"),
    ]
