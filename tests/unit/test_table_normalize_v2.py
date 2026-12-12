"""``document.table.normalize@2``: the ``assess_garble`` materialized-cell ceiling.

Version 2 preserves version 1 and adds one aggregate bound over the explicit AST
cell records of a batch. The value is provisional (A11yDevs/acessilia#1135).
"""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import Mock

import jsonschema
import pytest
from fastapi.testclient import TestClient
from tests.fixtures.docstruct_envelope import (
    ROOT,
    TABLES,
    ast,
    descriptor,
    payload,
    table_request,
)

from acessilia_toolbox.api.app import create_app
from acessilia_toolbox.core.capability import CapabilityRegistry
from acessilia_toolbox.core.errors import InvalidInputError
from acessilia_toolbox.core.provider import ProviderRegistry
from acessilia_toolbox.operations import table_normalize
from acessilia_toolbox.operations.table_normalize import (
    MAX_BATCH_MATERIALIZED_CELLS,
    batch_materialized_cells,
    exceeds_grid_limits,
)
from acessilia_toolbox.providers import create_adapter

LIMIT = 100_000


def schema_v2(kind: str) -> dict[str, Any]:
    path = ROOT / f"schemas/table-normalize-{kind}@2.json"
    return json.loads(path.read_text(encoding="utf-8"))


def v2(body: dict[str, Any]) -> dict[str, Any]:
    return {**body, "contract": "table-normalize@2"}


def execute(body: dict[str, Any], *, version: int = 2) -> dict[str, Any]:
    """Execute one request, holding the body to its published schema first."""
    if body["contract"] == "table-normalize@2":
        jsonschema.validate(body, schema_v2("request"))
    return create_adapter(descriptor(TABLES)).execute(
        TABLES,
        payload(body),
        filename="request.json",
        media_type="application/json",
        capability_version=version,
    ).document


def dense(cells: int) -> dict[str, Any]:
    """One row of ``cells`` explicit AST cells: 1 materialized cell each."""
    return {"body": [{"cells": [{"text": "x"} for _ in range(cells)]}]}


def batch(*sizes: int, contract: str = "table-normalize@2") -> dict[str, Any]:
    body = table_request(
        "assess_garble",
        placeholder_text="p",
        tables=[
            {"id": f"t{index}", "text": None, "table_ast": dense(size)}
            for index, size in enumerate(sizes)
        ],
    )
    return {**body, "contract": contract}


def batch_of(materialized: int) -> dict[str, Any]:
    """A batch of exactly ``materialized`` explicit AST cells, in 1,000-cell tables."""
    tables, left = divmod(materialized, 1_000)
    return batch(*[1_000] * tables, *([left] if left else []))


OVER = batch_of(LIMIT + 1)  # 100,001 materialized cells, every table tiny


# -- the value and its declaration ---------------------------------------------


def test_the_ceiling_is_the_ratified_provisional_value() -> None:
    assert MAX_BATCH_MATERIALIZED_CELLS == LIMIT


def test_version_2_is_published_next_to_an_untouched_version_1() -> None:
    registry = CapabilityRegistry.from_directory(ROOT / "capabilities")
    first, second = registry.get(TABLES, 1), registry.get(TABLES, 2)

    assert (first.input.schema_ref, first.output.schema_ref) == (
        "artifact/table-normalize-request@1",
        "artifact/table-normalize-result@1",
    )
    assert (second.input.schema_ref, second.output.schema_ref) == (
        "artifact/table-normalize-request@2",
        "artifact/table-normalize-result@2",
    )
    assert second.execution.pre_cache_validation is True
    assert second.providers == first.providers


def test_the_provisional_value_and_its_uncertainty_are_declared() -> None:
    manifest = (ROOT / "capabilities/document.table.normalize.v2.yaml").read_text(encoding="utf-8")
    docs = (ROOT / "docs/table-normalize.md").read_text(encoding="utf-8")

    for published in (manifest, docs):
        assert "100000" in published.replace("_", "").replace("100,000", "100000")
        assert "provisional" in published


# -- the ceiling at its boundary ------------------------------------------------


@pytest.mark.parametrize("materialized", [LIMIT - 1, LIMIT], ids=["one-under", "at-limit"])
def test_a_batch_within_the_ceiling_is_accepted(materialized: int) -> None:
    body = batch_of(materialized)

    result = execute(body)

    assert result["contract"] == "table-normalize@2"
    assert len(result["tables"]) == len(body["tables"])


@pytest.mark.parametrize("materialized", [LIMIT + 1, 150_000], ids=["one-over", "half-again"])
def test_a_batch_over_the_ceiling_is_a_400_invalid_input(materialized: int) -> None:
    with pytest.raises(InvalidInputError) as raised:
        execute(batch_of(materialized))

    error = raised.value
    assert (error.code, error.http_status) == ("invalid_input", 400)
    assert error.details == {
        "reason": "batch_materialized_cells_exceeded",
        "max_materialized_cells": LIMIT,
        "materialized_cells": materialized,
    }


def test_the_ceiling_is_decided_before_any_table_is_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    read = Mock(side_effect=AssertionError("docstruct read a table"))
    monkeypatch.setattr(table_normalize, "raw_rows_from_table_ast", read)

    with pytest.raises(InvalidInputError):
        execute(OVER)

    read.assert_not_called()


def test_the_batch_ceiling_wins_over_the_per_table_grid_limit() -> None:
    over_grid = {"body": [{"cells": [{"text": "a", "colspan": 1_000}]}] * 101}
    body = batch(*[1_000] * 100)
    body["tables"].append({"id": "over-grid", "text": None, "table_ast": over_grid})

    with pytest.raises(InvalidInputError) as raised:
        execute(body)

    assert raised.value.details["reason"] == "batch_materialized_cells_exceeded"


# -- what a materialized cell is --------------------------------------------------


def test_spans_are_one_materialized_cell_each() -> None:
    spanned = {"body": [{"cells": [{"text": "x", "colspan": 1_000, "rowspan": 100}]}]}
    tables = [{"id": str(index), "text": None, "table_ast": spanned} for index in range(101)]

    assert batch_materialized_cells(tables) == 101
    # 101 tables of a 100,000-cell logical grid: the grid limit is per table and
    # the batch ceiling counts records, so neither refuses this batch.
    result = execute(v2(table_request("assess_garble", placeholder_text="p", tables=tables)))
    assert len(result["tables"]) == 101


def test_every_section_contributes_materialized_cells() -> None:
    tree = {
        "header": [{"cells": [{"text": "h"}, {"text": "h2"}]}],
        "body": [{"cells": [{"text": "b"}]}],
        "footer": [{"cells": [{"text": "f"}]}],
    }

    assert batch_materialized_cells([{"id": "t", "text": None, "table_ast": tree}]) == 4


def test_text_only_tables_materialize_no_ast_cells(monkeypatch: pytest.MonkeyPatch) -> None:
    tables = [{"id": str(index), "text": "a|b\nc|d", "table_ast": None} for index in range(500)]
    monkeypatch.setattr(table_normalize, "MAX_BATCH_MATERIALIZED_CELLS", 1)

    assert batch_materialized_cells(tables) == 0
    result = execute(v2(table_request("assess_garble", placeholder_text="p", tables=tables)))
    assert len(result["tables"]) == 500


# -- the scope of the ceiling -----------------------------------------------------


def test_the_ceiling_is_scoped_to_assess_garble(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(table_normalize, "MAX_BATCH_MATERIALIZED_CELLS", 1)
    compare = v2(
        table_request(
            "compare_reread", id="t", misread_ast=ast(["alpha", "beta"]),
            candidate_rows=[["alpha", "beta"]],
        )
    )

    assert execute(compare)["operation"] == "compare_reread"
    with pytest.raises(InvalidInputError):
        execute(batch(2))


# -- the complete logical grid extent -------------------------------------------------


#: One cell that occupies a 100,000-cell grid through its spans.
SPAN_AT_THE_GRID_LIMIT = {"body": [{"cells": [{"text": "x", "colspan": 1_000, "rowspan": 100}]}]}
#: The same cell one row further: 101,000 grid cells.
SPAN_OVER_THE_GRID_LIMIT = {
    "body": [{"cells": [{"text": "x", "colspan": 1_000, "rowspan": 101}]}]
}
#: A row span over empty rows: the empty rows it covers are rows of the extent.
EMPTY_ROWS_AT_THE_GRID_LIMIT = {
    "body": [{"cells": [{"text": "x", "colspan": 1_000, "rowspan": 100}]}, *[{"cells": []}] * 99]
}
#: The same span one row further: the trailing row is virtual in version 2.
EMPTY_ROWS_OVER_THE_GRID_LIMIT = {
    "body": [{"cells": [{"text": "x", "colspan": 1_000, "rowspan": 101}]}, *[{"cells": []}] * 99]
}


@pytest.mark.parametrize(
    ("tree", "version_1", "version_2"),
    [
        (SPAN_AT_THE_GRID_LIMIT, False, False),
        (SPAN_OVER_THE_GRID_LIMIT, False, True),
        (EMPTY_ROWS_AT_THE_GRID_LIMIT, False, False),
        (EMPTY_ROWS_OVER_THE_GRID_LIMIT, False, True),
        ({"body": [{"cells": [{"text": "a", "colspan": 1_000}]}] * 101}, True, True),
        ({"body": [{"cells": [{"text": "a", "colspan": 1_000}, {"text": "b"}]}]}, True, True),
        (
            {"body": [{"cells": [{"text": "x", "rowspan": 2}]}, {"cells": [{"text": "y"}]}]},
            False,
            False,
        ),
        (ast(*[[]] * 5_000, ["a"] * 1_000), False, False),
    ],
    ids=[
        "trailing-span-at-limit",
        "trailing-span-over",
        "covered-empty-row-at-limit",
        "covered-empty-row-over",
        "wide-span-over",
        "row-colspan-over",
        "span-collision",
        "cell-less-rows",
    ],
)
def test_the_version_2_extent(
    tree: dict[str, Any], version_1: bool, version_2: bool
) -> None:
    assert exceeds_grid_limits(tree) is version_1
    assert exceeds_grid_limits(tree, virtual_rows=True) is version_2


def test_a_sparse_table_over_the_version_2_extent_is_rejected_by_every_operation() -> None:
    garble = table_request(
        "assess_garble",
        placeholder_text="p",
        tables=[{"id": "t", "text": None, "table_ast": SPAN_OVER_THE_GRID_LIMIT}],
    )
    normalize = table_request(
        "normalize_structured",
        id="t",
        table_ast=SPAN_OVER_THE_GRID_LIMIT,
        caption=None,
        notes=[],
        warnings=[],
        verify_linearizable=True,
    )
    compare = table_request(
        "compare_reread",
        id="t",
        misread_ast=SPAN_OVER_THE_GRID_LIMIT,
        candidate_rows=[["x"]],
    )

    # Version 1 accepts all three: it counts one explicit row of 1,000 columns.
    for body in (garble, normalize, compare):
        assert execute(body, version=1)["operation"] == body["operation"]

    with pytest.raises(InvalidInputError) as garble_error:
        execute(v2(garble))
    assert garble_error.value.details["reason"] == "limit_exceeded"
    with pytest.raises(InvalidInputError) as compare_error:
        execute(v2(compare))
    assert compare_error.value.details["reason"] == "limit_exceeded"
    normalized = execute(v2(normalize))
    assert (normalized["error_reason"], normalized["table_ast"]) == (
        "table_limits_exceeded",
        None,
    )


def test_the_virtual_extent_is_never_a_materialized_cell() -> None:
    tables = [
        {"id": str(index), "text": None, "table_ast": SPAN_AT_THE_GRID_LIMIT}
        for index in range(100)
    ]

    assert batch_materialized_cells(tables) == 100
    result = execute(v2(table_request("assess_garble", placeholder_text="p", tables=tables)))
    assert len(result["tables"]) == 100


# -- version 1 is unchanged --------------------------------------------------------


def test_version_1_still_accepts_the_batch_version_2_refuses() -> None:
    body = {**OVER, "contract": "table-normalize@1"}

    result = execute(body, version=1)

    assert result["contract"] == "table-normalize@1"
    assert len(result["tables"]) == 101


# -- the result contract ------------------------------------------------------------


@pytest.mark.parametrize(
    "body",
    [
        table_request("assess_garble", placeholder_text="p", tables=[
            {"id": "t", "text": "a|b\nc|d", "table_ast": ast(["a", "b"])}
        ]),
        table_request("backfill_from_text", id="t", text="a|b\nc|d"),
        table_request(
            "normalize_structured",
            id="t",
            structured_rows=[
                {"cells": [
                    {"text": "a", "header": True, "scope": "none", "rowspan": 1, "colspan": 1}
                ]}
            ],
            caption=None,
            notes=[],
            warnings=[],
            verify_linearizable=True,
        ),
        table_request(
            "compare_reread", id="t", misread_ast=ast(["alpha"]), candidate_rows=[["alpha"]]
        ),
    ],
    ids=["assess_garble", "backfill_from_text", "normalize_structured", "compare_reread"],
)
def test_every_operation_publishes_the_version_2_contract(body: dict[str, Any]) -> None:
    result = execute(v2(body))

    assert result["contract"] == "table-normalize@2"
    assert result["binding"]["versions"]["composition"] == "table-normalize/1.0.0"
    jsonschema.validate(result, schema_v2("result"))


# -- dispatch ------------------------------------------------------------------------


def test_unversioned_rest_dispatch_serves_version_2(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Naming no version means the latest one: version 2, which refuses a version-1 body."""
    monkeypatch.setattr("acessilia_toolbox.api.auth.TOOLBOX_API_KEY", "v2-test-key")
    app = create_app(
        CapabilityRegistry.from_directory(ROOT / "capabilities"),
        ProviderRegistry([descriptor(TABLES)]),
    )
    headers = {"Authorization": "Bearer v2-test-key"}
    endpoint = f"/v1/capabilities/{TABLES}:execute"
    first = table_request("backfill_from_text", id="t", text="a|b\nc|d")
    second = v2(first)
    with TestClient(app) as client:
        def post(body: dict[str, Any], data: dict[str, str] | None = None) -> Any:
            files = {"file": ("request.json", payload(body), "application/json")}
            return client.post(endpoint, files=files, headers=headers, data=data)

        latest = post(second)
        stale = post(first)
        pinned = post(first, {"version": "1"})

    assert (latest.status_code, latest.json()["capability"]) == (200, f"{TABLES}@2")
    assert (stale.status_code, stale.json()["code"]) == (400, "invalid_input")
    assert (pinned.status_code, pinned.json()["capability"]) == (200, f"{TABLES}@1")


def test_the_batch_ceiling_is_a_400_invalid_input_over_rest(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("acessilia_toolbox.api.auth.TOOLBOX_API_KEY", "v2-test-key")
    app = create_app(
        CapabilityRegistry.from_directory(ROOT / "capabilities"),
        ProviderRegistry([descriptor(TABLES)]),
    )
    with TestClient(app) as client:
        response = client.post(
            f"/v1/capabilities/{TABLES}:execute",
            files={"file": ("request.json", payload(OVER), "application/json")},
            headers={"Authorization": "Bearer v2-test-key"},
        )

    assert response.status_code == 400
    error = response.json()
    assert error["code"] == "invalid_input"
    assert error["details"] == {
        "reason": "batch_materialized_cells_exceeded",
        "max_materialized_cells": LIMIT,
        "materialized_cells": LIMIT + 1,
    }
