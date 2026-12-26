"""Tables whose reading looks wrong under the header the exports use (Docstruct 0.6.8)."""

from __future__ import annotations

from typing import Any

WIDTH_FINDING = "table_ast.{section_name} with inconsistent width in {block_id} (row {row_index})"


def _row(*cells: str | dict[str, Any]) -> dict[str, Any]:
    return {"cells": [{"text": cell} if isinstance(cell, str) else cell for cell in cells]}


#: No header is marked, so the exports use the first row, which leaves columns unnamed.
INFERRED_HEADER = {
    "id": "inferred",
    "type": "table",
    "table_ast": {
        "body": [
            _row("Step", "Owner", "", "", "Due"),
            _row("Review", "Ana", "", "Bia", "Urgent"),
        ]
    },
}
#: "Site" spans down into the body, so the first row there reads one column off.
SPAN_INTO_BODY = {
    "id": "spanning",
    "type": "table",
    "table_ast": {
        "header": [_row({"text": "Site", "rowspan": 2}, "Rain", "Wind")],
        "body": [_row("12", "3"), _row("North", "20", "4")],
    },
}

#: Each table, the section and row its warning names, and the words a file must keep.
DOUBTFUL_TABLES = [
    (INFERRED_HEADER, ("body", 0), ["Step", "Owner", "Due", "Review", "Ana", "Bia", "Urgent"]),
    (SPAN_INTO_BODY, ("body", 1), ["Site", "Rain", "Wind", "12", "3", "North", "20", "4"]),
]


def width_warnings(receipt: dict[str, Any]) -> list[tuple[str, str, int]]:
    """The block, section and row of each width warning in a receipt."""
    return [
        (found["block_id"], found["section_name"], found["row_index"])
        for item in receipt["warnings"]
        if item["message_id"] == WIDTH_FINDING
        for found in [item["parameters"]]
    ]
