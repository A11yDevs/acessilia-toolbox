"""``document.table.normalize@2`` through the REST pipeline (A11yDevs/acessilia#1135).

The shipped capability registry, ``providers-config.yaml`` and the in-process
``docstruct-tables`` adapter run behind ``TestClient``: the request crosses the
REST envelope, version dispatch, pre-cache validation, the executor and
docstruct exactly as a client's does. Version 2 keeps the four operations and
the result shape of version 1 and adds the ``assess_garble`` batch ceiling and
the complete span extent of the logical grid; version 1 stays published and
unchanged.

The batch ceiling is exercised at its real value with real data (a ~1.4 MB
request), never with a shrunken limit.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import jsonschema
import pytest
from fastapi.testclient import TestClient
from tests.fixtures.docstruct_envelope import ast, structured_request, table_request

from acessilia_toolbox.api.app import create_app
from acessilia_toolbox.core.capability import CapabilityRegistry
from acessilia_toolbox.core.provider import ProviderRegistry

pytestmark = pytest.mark.integration

ROOT = Path(__file__).resolve().parents[2]
CAPABILITY = "document.table.normalize"
ENDPOINT = f"/v1/capabilities/{CAPABILITY}:execute"
CONTRACT_V1 = "table-normalize@1"
CONTRACT_V2 = "table-normalize@2"
LIMIT = 100_000
CELLS_PER_TABLE = 1_000

#: One cell that occupies a 100,000-cell grid through its spans.
SPAN_AT_THE_GRID_LIMIT = {"body": [{"cells": [{"text": "x", "colspan": 1_000, "rowspan": 100}]}]}
#: The same cell one row further: 101,000 grid cells.
SPAN_OVER_THE_GRID_LIMIT = {"body": [{"cells": [{"text": "x", "colspan": 1_000, "rowspan": 101}]}]}


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    monkeypatch.setenv("TOOLBOX_ALLOW_UNAUTHENTICATED", "1")
    app = create_app(
        CapabilityRegistry.from_directory(ROOT / "capabilities"),
        ProviderRegistry.from_file(ROOT / "providers-config.yaml"),
    )
    with TestClient(app) as client:
        yield client


def execute(
    client: TestClient, body: dict[str, Any], *, version: int | None = None
) -> httpx.Response:
    """POST one request; omitting ``version`` asks for the latest contract."""
    return client.post(
        ENDPOINT,
        files={"file": ("request.json", json.dumps(body).encode("utf-8"), "application/json")},
        data={} if version is None else {"version": str(version)},
    )


def document(response: httpx.Response) -> dict[str, Any]:
    assert response.status_code == 200, response.text
    return response.json()["document"]


def refusal(response: httpx.Response) -> dict[str, Any]:
    """One complete ``invalid_input`` body, with nothing partial beside it."""
    assert response.status_code == 400, response.text
    body = response.json()
    # ``details`` is present only when the error carries any.
    assert set(body) <= {"code", "message", "details"}
    assert body["code"] == "invalid_input"
    return body


def v2(body: dict[str, Any]) -> dict[str, Any]:
    return {**body, "contract": CONTRACT_V2}


def v1(body: dict[str, Any]) -> dict[str, Any]:
    return {**body, "contract": CONTRACT_V1}


def assess(*tables: dict[str, Any], contract: str = CONTRACT_V2) -> dict[str, Any]:
    return {
        **table_request("assess_garble", placeholder_text="Tabela detectada", tables=list(tables)),
        "contract": contract,
    }


def target(table_id: str, tree: dict[str, Any] | None) -> dict[str, Any]:
    return {"id": table_id, "text": None, "table_ast": tree}


def dense(cells: int) -> dict[str, Any]:
    """One row of ``cells`` explicit cells: one materialized record each."""
    return {"body": [{"cells": [{"text": "x"} for _ in range(cells)]}]}


def batch(cells: int) -> dict[str, Any]:
    """An ``assess_garble`` batch carrying exactly ``cells`` explicit records."""
    tables: list[dict[str, Any]] = []
    remaining = cells
    while remaining:
        size = min(remaining, CELLS_PER_TABLE)
        tables.append(target(f"t{len(tables)}", dense(size)))
        remaining -= size
    return assess(*tables)


# -- dispatch -----------------------------------------------------------------


def test_both_versions_are_advertised_and_version_2_is_latest(client: TestClient) -> None:
    summaries = client.get("/v1/capabilities").json()
    versions = {summary["version"]: summary for summary in summaries if summary["id"] == CAPABILITY}

    assert set(versions) == {1, 2}
    assert versions[2]["latest"] is True
    assert versions[1]["latest"] is False
    assert versions[2]["input_schema"] == "artifact/table-normalize-request@2"
    assert versions[1]["input_schema"] == "artifact/table-normalize-request@1"


def test_version_2_runs_through_the_rest_pipeline(client: TestClient) -> None:
    body = v2(
        table_request(
            "assess_garble",
            placeholder_text="Tabela detectada",
            tables=[
                {
                    "id": "t1",
                    "text": "a|b\nc|d",
                    "table_ast": ast(["a", "b"], ["c", "d"]),
                }
            ],
        )
    )

    response = execute(client, body, version=2)

    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["capability"] == f"{CAPABILITY}@2"
    assert payload["provider"] == "docstruct-tables"
    result = payload["document"]
    schema = json.loads((ROOT / "schemas" / "table-normalize-result@2.json").read_text())
    jsonschema.validate(result, schema)
    assert result["contract"] == CONTRACT_V2
    assert result["operation"] == "assess_garble"
    assert result["binding"]["versions"]["composition"] == "table-normalize/1.0.0"
    [assessment] = result["tables"]
    assert assessment["id"] == "t1"
    assert assessment["column_count"] == 2


def test_unnamed_version_serves_version_2_and_a_pinned_client_keeps_version_1(
    client: TestClient,
) -> None:
    body = table_request("backfill_from_text", id="t", text="a|b\nc|d")

    latest = execute(client, v2(body))
    stale = execute(client, body)
    mismatched = execute(client, body, version=2)
    pinned = execute(client, body, version=1)

    assert latest.status_code == 200, latest.text
    assert latest.json()["capability"] == f"{CAPABILITY}@2"
    assert latest.json()["document"]["contract"] == CONTRACT_V2
    # A client that names no version now receives @2, so a @1 contract is stale.
    refusal(stale)
    # The contract and the selected version must agree; the request is judged
    # before the cache is read.
    refusal(mismatched)
    assert pinned.status_code == 200, pinned.text
    assert pinned.json()["capability"] == f"{CAPABILITY}@1"
    assert pinned.json()["document"]["contract"] == CONTRACT_V1


# -- the batch ceiling, with real data ----------------------------------------


def test_the_batch_ceiling_accepts_the_limit_and_refuses_one_more(client: TestClient) -> None:
    accepted = document(execute(client, batch(LIMIT), version=2))
    assert len(accepted["tables"]) == LIMIT // CELLS_PER_TABLE

    over = refusal(execute(client, batch(LIMIT + 1), version=2))

    assert over["details"] == {
        "reason": "batch_materialized_cells_exceeded",
        "max_materialized_cells": LIMIT,
        "materialized_cells": LIMIT + 1,
    }


def test_span_positions_are_not_materialized_cells(client: TestClient) -> None:
    """Two 100,000-cell grids are two records: the ceiling counts cells, not positions."""
    tables = [target(f"t{index}", SPAN_AT_THE_GRID_LIMIT) for index in range(2)]

    result = document(execute(client, assess(*tables), version=2))

    assert [table["column_count"] for table in result["tables"]] == [1_000, 1_000]


# -- the complete span extent ---------------------------------------------------


def test_the_version_2_extent_counts_the_rows_a_trailing_rowspan_implies(
    client: TestClient,
) -> None:
    at_limit = assess(target("t", SPAN_AT_THE_GRID_LIMIT))
    accepted = document(execute(client, v2(at_limit), version=2))
    assert accepted["tables"][0]["column_count"] == 1_000

    over = assess(target("t", SPAN_OVER_THE_GRID_LIMIT))
    # Version 1 stops counting at the last supplied row and accepts it.
    legacy = document(execute(client, v1(over), version=1))
    assert legacy["tables"][0]["column_count"] == 1_000
    refusal_body = refusal(execute(client, v2(over), version=2))
    assert refusal_body["details"] == {
        "reason": "limit_exceeded",
        "max_cells": LIMIT,
        "max_row_colspan": 1_000,
    }


def test_normalize_structured_reports_the_over_extent_as_a_result(client: TestClient) -> None:
    """The only operation that answers the grid refusal inside its own result."""
    over = v2(structured_request(table_ast=SPAN_OVER_THE_GRID_LIMIT))

    result = document(execute(client, over, version=2))

    assert result["valid"] is False
    assert result["error_reason"] == "table_limits_exceeded"
    assert result["table_ast"] is None
    assert (result["row_count"], result["column_count"]) == (0, 0)


def test_compare_reread_refuses_the_over_extent_like_assess_garble(client: TestClient) -> None:
    compare = v2(
        table_request(
            "compare_reread",
            id="t",
            misread_ast=SPAN_OVER_THE_GRID_LIMIT,
            candidate_rows=[["x"]],
        )
    )

    assert refusal(execute(client, compare, version=2))["details"]["reason"] == "limit_exceeded"
