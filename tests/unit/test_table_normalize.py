"""The four operations of ``document.table.normalize@1`` (A11yDevs/acessilia#1135)."""

from __future__ import annotations

import hashlib
import random
from typing import Any

import pytest
from docstruct.tables.ast import effective_section_row_widths
from tests.fixtures.docstruct_envelope import (
    TABLES,
    ast,
    cell,
    execute_bytes,
    payload,
    run,
    structured_request,
    table_request,
)

from acessilia_toolbox.core.errors import InvalidInputError
from acessilia_toolbox.operations import table_normalize
from acessilia_toolbox.operations.table_normalize import exceeds_grid_limits


def rejected(body: dict[str, Any]) -> None:
    with pytest.raises(InvalidInputError):
        execute_bytes(TABLES, payload(body))


# -- assess_garble ------------------------------------------------------------


def assess(*tables: tuple[str, str | None, dict[str, Any] | None]) -> list[dict[str, Any]]:
    return run(
        table_request(
            "assess_garble",
            placeholder_text="Tabela detectada",
            tables=[{"id": i, "text": text, "table_ast": tree} for i, text, tree in tables],
        )
    )["tables"]


def test_assess_garble_reports_each_shape_in_request_order():
    collapsed = ast(["a b c d", "e f g h"])
    duplicated = ast(["34.97 34.97", "75.77 75.77"])
    sound = ast(["Elemento", "Massa"], ["Cloro", "35"])
    results = assess(
        ("collapsed", None, collapsed),
        ("duplicated", None, duplicated),
        ("sound", None, sound),
        ("empty", None, ast(["", ""], ["", ""])),
        ("placeholder", None, ast(["  tabela DETECTADA "])),
        ("parseable", "a | b\nc | d", None),
        ("nothing", "just prose", {}),
    )

    summary = [
        (r["id"], r["has_structured_content"], r["column_count"], r["garble_reason"],
         r["can_backfill_from_text"])
        for r in results
    ]
    assert summary == [
        ("collapsed", True, 2, "collapsed_rows", False),
        ("duplicated", True, 2, "duplicated_cells", False),
        ("sound", True, 2, None, False),
        ("empty", False, 0, None, False),
        ("placeholder", False, 0, None, False),
        ("parseable", False, 0, None, True),
        ("nothing", False, 0, None, False),
    ]


def test_assess_garble_column_count_follows_spans_and_backfill_ignores_the_ast():
    spanned = {
        "header": [{"cells": [{"text": "T", "colspan": 3}]}],
        "body": [{"cells": [{"text": "a"}, {"text": "b"}]}],
    }

    [result] = assess(("t", "a|b\nc|d", spanned))

    assert result["column_count"] == 3
    assert result["can_backfill_from_text"] is True


def test_the_placeholder_text_comes_from_the_request():
    body = table_request(
        "assess_garble",
        placeholder_text="Table detected",
        tables=[{"id": "t", "text": None, "table_ast": ast(["Tabela detectada"])}],
    )

    assert run(body)["tables"][0]["has_structured_content"] is True


@pytest.mark.parametrize(
    "mutate",
    [
        lambda r: r["tables"].clear(),
        lambda r: r["tables"].append(r["tables"][0]),
        lambda r: r.update(placeholder_text=""),
        lambda r: r.update(placeholder_text="x" * 257),
        lambda r: r["tables"].extend(
            {"id": str(i), "text": None, "table_ast": None} for i in range(500)
        ),
        lambda r: r["tables"][0].update(table_ast={"body": None}),
        lambda r: r["tables"][0]["table_ast"]["body"][0]["cells"][0].update(rowspan=0),
        lambda r: r["tables"][0]["table_ast"]["body"][0]["cells"][0].update(colspan=1001),
        lambda r: r["tables"][0]["table_ast"]["body"][0]["cells"][0].update(header=None),
        lambda r: r["tables"][0]["table_ast"].update(caption=None),
        lambda r: r["tables"][0]["table_ast"].update(metadata={}),
        lambda r: r["tables"][0]["table_ast"]["body"][0]["cells"][0].update(
            metadata={"column_index": 1000}
        ),
    ],
    ids=["no-table", "duplicate-id", "empty-placeholder", "long-placeholder", "501-tables",
         "null-section", "rowspan-zero", "colspan-over", "null-header", "null-caption",
         "metadata-without-warnings", "column-index-over"],
)
def test_assess_garble_rejects_invalid_requests(mutate: Any) -> None:
    body = table_request(
        "assess_garble",
        placeholder_text="p",
        tables=[{"id": "t", "text": None, "table_ast": ast(["a"])}],
    )
    mutate(body)

    rejected(body)


# -- grid limits --------------------------------------------------------------


def hostile_rowspans() -> dict[str, Any]:
    """Few cells whose carried spans would build a grid of tens of millions."""
    row = {"cells": [{"text": "x", "colspan": 1000, "rowspan": 10000}]}
    return {"body": [row] * 200}


@pytest.mark.parametrize(
    ("tree", "over"),
    [
        (ast(["a"] * 1000), False),
        ({"body": [{"cells": [{"text": "a", "colspan": 1000}, {"text": "b"}]}]}, True),
        ({"body": [{"cells": [{"text": "a", "colspan": 1000}]}] * 100}, False),
        ({"body": [{"cells": [{"text": "a", "colspan": 1000}]}] * 101}, True),
        (
            {
                "header": [{"cells": [{"text": "a", "colspan": 1000}]}] * 50,
                "body": [{"cells": [{"text": "a", "colspan": 1000}]}] * 51,
            },
            True,
        ),
        (hostile_rowspans(), True),
    ],
    ids=["row-at-limit", "row-over", "grid-at-limit", "grid-over", "sections-sum", "rowspans"],
)
def test_grid_limits(tree: dict[str, Any], over: bool) -> None:
    assert exceeds_grid_limits(tree) is over


def test_grid_walker_places_spans_as_docstruct_does(monkeypatch: pytest.MonkeyPatch) -> None:
    """The bounded walker agrees with docstruct's projection on random small grids."""
    rng = random.Random(1135)
    for _ in range(400):
        rows = [
            {
                "cells": [
                    {"text": "", "rowspan": rng.randint(1, 4), "colspan": rng.randint(1, 4)}
                    for _ in range(rng.randint(0, 4))
                ]
            }
            for _ in range(rng.randint(1, 6))
        ]
        total = sum(effective_section_row_widths(rows))
        monkeypatch.setattr(table_normalize, "MAX_GRID_CELLS", total)
        assert exceeds_grid_limits({"body": rows}) is False, rows
        if total:
            monkeypatch.setattr(table_normalize, "MAX_GRID_CELLS", total - 1)
            assert exceeds_grid_limits({"body": rows}) is True, rows


def test_assess_garble_and_normalize_treat_an_oversized_grid():
    rejected(
        table_request(
            "assess_garble",
            placeholder_text="p",
            tables=[{"id": "t", "text": None, "table_ast": hostile_rowspans()}],
        )
    )
    for verify, linearizable in ((True, False), (False, None)):
        result = run(
            structured_request(table_ast=hostile_rowspans(), verify_linearizable=verify)
        )
        assert result["error_reason"] == "table_limits_exceeded"
        assert result["linearizable"] is linearizable
        assert (result["valid"], result["table_ast"]) == (False, None)
        assert (result["row_count"], result["column_count"]) == (0, 0)


def test_structured_rows_over_the_grid_limit_are_reported_not_projected():
    result = run(structured_request([[cell("a", colspan=1000), cell("b")]]))

    assert result["error_reason"] == "table_limits_exceeded"
    assert result["table_ast"] is None


@pytest.mark.parametrize("operation", ["compare_reread", "backfill_from_text"])
def test_cell_count_limit_rejects_the_request(operation: str) -> None:
    if operation == "compare_reread":
        body = table_request(
            operation, id="t", misread_ast=ast(["a"]), candidate_rows=[["a"] * 1000] * 101
        )
    else:
        body = table_request(operation, id="t", text="a|b\n" * 50_001)

    rejected(body)


# -- backfill_from_text -------------------------------------------------------


def backfill(text: str) -> dict[str, Any]:
    return run(table_request("backfill_from_text", id="t9", text=text))


@pytest.mark.parametrize(
    ("text", "rows"),
    [
        ("| a | b |\n| --- | --- |\n| c | d |", [["a", "b"], ["c", "d"]]),
        ("a\tb\nc\td", [["a", "b"], ["c", "d"]]),
        ("a;b, x\nc;d, y", [["a", "b, x"], ["c", "d, y"]]),
        ("a,b,c\nd,e,f", [["a", "b", "c"], ["d", "e", "f"]]),
    ],
    ids=["pipe", "tab", "semicolon-wins-tie", "comma"],
)
def test_backfill_parses_delimited_text(text: str, rows: list[list[str]]) -> None:
    result = backfill(text)

    assert result["id"] == "t9"
    assert result["backfilled"] is True
    assert result["table_ast"] == ast(*rows)
    assert result["row_count"] == len(rows)
    assert result["column_count"] == len(rows[0])
    assert result["has_header"] is True
    assert result["input_fingerprint"] == "sha256:" + hashlib.sha256(text.encode()).hexdigest()


def test_backfill_of_prose_returns_an_empty_envelope_and_fingerprints_the_sent_text():
    text = "  Only a sentence about a table.  "

    result = backfill(text)

    assert (result["backfilled"], result["table_ast"]) == (False, None)
    assert (result["row_count"], result["column_count"], result["has_header"]) == (0, 0, False)
    assert result["input_fingerprint"] == "sha256:" + hashlib.sha256(text.encode()).hexdigest()


# -- normalize_structured -----------------------------------------------------


def test_structured_rows_build_header_notes_warnings_and_spans():
    result = run(
        structured_request(
            [
                [cell("Nome", header=True), cell("Notas", scope="col")],
                [cell("Ana", scope="row"), cell("9 ", rowspan=2)],
                [cell("Bia", colspan=1)],
            ],
            caption="Turma",
            notes=["Fonte: secretaria", ""],
            warnings=["cell blurred"],
        )
    )

    assert result["table_ast"] == {
        "header": [
            {
                "cells": [
                    {"text": "Nome", "header": True},
                    {"text": "Notas", "header": True, "scope": "col"},
                ]
            }
        ],
        "body": [
            {"cells": [{"text": "Ana", "header": True, "scope": "row"},
                       {"text": "9 ", "rowspan": 2}]},
            {"cells": [{"text": "Bia"}]},
        ],
        "caption": "Turma",
        "footer": [{"cells": [{"text": "Fonte: secretaria", "colspan": 2}]}],
        "metadata": {"warnings": ["cell blurred"]},
    }
    assert (result["valid"], result["linearizable"], result["error_reason"]) == (True, True, None)
    assert (result["row_count"], result["column_count"]) == (3, 2)


def test_all_header_rows_keep_the_last_one_in_the_body_and_empty_cells_stay_valid():
    result = run(structured_request([[cell("", header=True)], [cell("", header=True)]]))

    assert result["table_ast"] == {
        "header": [{"cells": [{"text": "", "header": True}]}],
        "body": [{"cells": [{"text": "", "header": True}]}],
    }
    assert (result["valid"], result["error_reason"], result["row_count"]) == (True, None, 2)


def test_a_received_ast_is_normalized():
    tree = {
        "caption": "  Cap  ",
        "header": [{"cells": [{"text": " H1 "}, {"text": "H2"}]}],
        "body": [{"cells": [{"text": " v ", "metadata": {"column_index": 1}}]}, {"cells": []}],
        "metadata": {"warnings": []},
    }

    result = run(structured_request(table_ast=tree))

    assert result["table_ast"] == {
        "caption": "Cap",
        "header": [{"cells": [{"text": "H1"}, {"text": "H2"}]}],
        "body": [{"cells": [{"text": "v", "metadata": {"column_index": 1}}]}],
        "metadata": {"warnings": []},
    }
    assert (result["row_count"], result["column_count"]) == (2, 2)


@pytest.mark.parametrize(
    ("tree", "reason", "linearizable"),
    [
        ({"header": [{"cells": [{"text": "only"}]}]}, "empty_table", True),
        ({}, "empty_table", True),
        (ast(["", " "]), "no_text", True),
    ],
    ids=["header-only", "nothing", "blank-cells"],
)
def test_invalid_received_asts(
    tree: dict[str, Any], reason: str, linearizable: bool
) -> None:
    result = run(structured_request(table_ast=tree))

    assert result["error_reason"] == reason
    assert result["linearizable"] is linearizable
    assert (result["valid"], result["table_ast"]) == (False, None)
    assert (result["row_count"], result["column_count"]) == (0, 0)


def test_a_table_that_cannot_be_linearized_stays_valid():
    tree = {"body": [{"cells": [{"text": "a", "colspan": 2, "metadata": {"column_index": 999}}]}]}

    result = run(structured_request(table_ast=tree))
    unchecked = run(structured_request(table_ast=tree, verify_linearizable=False))

    assert (result["valid"], result["linearizable"]) == (True, False)
    assert result["error_reason"] == "not_linearizable"
    assert result["table_ast"] == tree
    assert (unchecked["linearizable"], unchecked["error_reason"]) == (None, None)


@pytest.mark.parametrize(
    "body",
    [
        structured_request(),
        structured_request([[cell("a")]], table_ast=ast(["a"])),
        structured_request([[cell("a")]], table_ast=None) | {"table_ast": None},
        structured_request(table_ast=ast(["a"])) | {"structured_rows": None},
        structured_request(table_ast=ast(["a"]), caption="x"),
        structured_request(table_ast=ast(["a"]), notes=["x"]),
        structured_request(table_ast=ast(["a"]), warnings=["x"]),
        structured_request([]),
        structured_request([[]]),
        structured_request([[{"text": "a"}]]),
        structured_request([[cell("a", rowspan=10001)]]),
        structured_request([[cell("a")]], notes=["n"] * 1001),
    ],
    ids=["no-source", "both-sources", "null-ast", "null-rows", "ast-with-caption",
         "ast-with-notes", "ast-with-warnings", "empty-rows", "empty-row", "partial-cell",
         "rowspan-over", "notes-over"],
)
def test_normalize_rejects_invalid_requests(body: dict[str, Any]) -> None:
    rejected(body)


def test_normalizing_a_normalized_ast_is_a_fixed_point():
    first = run(structured_request([[cell("A", header=True)], [cell("1")]], notes=["n"]))
    again = run(structured_request(table_ast=first["table_ast"]))

    assert again["table_ast"] == first["table_ast"]


# -- compare_reread -----------------------------------------------------------


def compare(misread: dict[str, Any], rows: list[list[str]]) -> dict[str, Any]:
    result = run(table_request("compare_reread", id="t", misread_ast=misread,
                               candidate_rows=rows))
    return {k: v for k, v in result.items() if k not in ("contract", "operation", "binding", "id")}


def disqualification(metrics: dict[str, Any]) -> str | None:
    """The caller's precedence over the metrics: garble, columns, text, shared, kept."""
    if metrics["candidate_garble_reason"]:
        return "garbled"
    if metrics["candidate_columns"] < metrics["misread_columns"]:
        return "columns"
    if not metrics["candidate_has_text"]:
        return "no_text"
    if metrics["shared_word_ratio"] < 0.5:
        return "shared"
    if metrics["kept_word_ratio"] < 0.5:
        return "kept"
    return None


@pytest.mark.parametrize(
    ("misread", "rows", "reason"),
    [
        (ast(["alpha", "beta"]), [["a b c d", "e f g h"]], "garbled"),
        (ast(["alpha", "beta"]), [["alpha beta"]], "columns"),
        (ast(["alpha"]), [["-", "."]], "no_text"),
        (ast(["alpha"]), [["alpha", "other", "words"]], "shared"),
        (ast(["alpha beta gamma"]), [["ALPHA"]], "kept"),
        (ast(["Alpha", "Beta"]), [["alpha", "beta"]], None),
    ],
)
def test_each_disqualification_is_recoverable_from_the_metrics(
    misread: dict[str, Any], rows: list[list[str]], reason: str | None
) -> None:
    assert disqualification(compare(misread, rows)) == reason


def test_ratios_are_truncated_to_six_places():
    half = compare(ast(["one two"]), [["one"]])
    assert (half["shared_word_ratio"], half["kept_word_ratio"]) == (1.0, 0.5)

    thirds = compare(ast(["one two three"]), [["one two four"]])
    assert thirds["shared_word_ratio"] == 0.666666
    assert thirds["kept_word_ratio"] == 0.666666


def test_empty_word_sets_and_column_widths():
    empty = compare({}, [])

    assert empty == {
        "candidate_garble_reason": None,
        "misread_columns": 0,
        "candidate_columns": 0,
        "shared_word_ratio": 0.0,
        "kept_word_ratio": 1.0,
        "candidate_has_text": False,
    }
    # Columns count cells, not logical width; one-letter tokens are not words.
    spans = {"body": [{"cells": [{"text": "a", "colspan": 5}]}]}
    assert compare(spans, [["b", "c"]])["misread_columns"] == 1
    assert compare(spans, [["b", "c"]])["candidate_columns"] == 2


@pytest.mark.parametrize(
    "rows",
    [[["a"] * 1001], [[]] * 10_001, [["a" * 100_001]], [[1]], [None]],
    ids=["long-row", "too-many-rows", "long-cell", "number", "null-row"],
)
def test_compare_rejects_invalid_candidate_rows(rows: list[Any]) -> None:
    rejected(table_request("compare_reread", id="t", misread_ast=ast(["a"]),
                           candidate_rows=rows))
