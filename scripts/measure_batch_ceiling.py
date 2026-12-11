"""Measure the batch-size ceiling of ``document.table.normalize@1`` assess_garble.

Reproducible harness for pre-implementation task D12 of the C-10 Core phase
(A11yDevs/acessilia#1135): section 4 of ``1135-ownership-sequencing-package.md``
points at section 5.3.1 of ``core-1135-c10-phase2-implementation-spec.md``. The
published D12 figures (issue comment 7629450327) were produced by this script,
so its rows and reported metrics are kept as they are: a later run must stay
comparable with them. Nothing here is a test and no production code imports it;
it changes no capability, schema, manifest, provider config or exported contract.

What is measured
----------------
``assess_garble`` accepts up to 500 tables per request, each table limited to
100,000 logical grid cells, and it rejects a request above the published 8 MiB.
The question measured here is whether those per-table and per-request limits
contain the **total work of one batch** inside the 30 s execution budget, or
whether the capability needs a batch ceiling of its own.

Method
------
Every row is one ``assess_garble`` request built *at* a byte ceiling: the largest
number of identical tables whose serialized request stays within the ceiling.
Each row is measured twice:

``operation``
    Wall clock of the operation path the provider runs --- request parse, the
    operation itself and the result projection --- with the deadline check
    disabled so a batch slower than the 30 s budget still yields a number.
    ``--slots`` threads run the same request concurrently, one per execution
    slot, which is the contention a deployment with the default four slots pays;
    ``--rounds`` interleaved rounds give ``slots * rounds`` samples per row.

``service``
    One round of ``--slots`` concurrent calls through the REST facade
    (``POST /v1/capabilities/document.table.normalize:execute``, the multipart
    form the Core SDK sends), so the outcome the Core observes --- succeeded, or
    ``ProviderTimeoutError`` once the provider budget is spent --- is recorded
    next to the end-to-end wall clock.

``--slots`` is not test parallelism
-----------------------------------
``--slots`` is the number of capability execution slots of one API process ---
the concurrency a deployment really pays --- not a pytest worker count, not the
width of a test run and not a CI matrix. It is passed explicitly per run and is
part of the recorded result, because a slot count other than the default four
measures a different condition and is not comparable with the published rows.

Acceptance rule (maintainer-approved 2026-12-10, section 5.3.1): the slowest
measured sample, multiplied by the largest maximum/median ratio observed under
full slot load, must stay below the 30 s budget.

How to run
----------
Heavy: this drives real executions at a byte ceiling for ``slots * rounds``
samples per row. A real measurement must go through the ``test-heavy`` wrapper,
which serializes heavy operations machine-wide, and must state its worker limit
explicitly, because the wrapper takes the lock and does not limit workers
itself. Run one invocation at a time, from the Toolbox repository root::

    test-heavy .venv/bin/python scripts/measure_batch_ceiling.py \
        --ceiling 8388608 --rounds 3 --slots 4 --service --json run-d12.json

``--ceiling`` is the request byte ceiling to probe, ``--rounds`` and ``--slots``
the sample shape, ``--service`` adds the REST facade column, ``--shapes`` selects
the input forms and ``--json`` is the output path for the samples. ``--toolbox``
overrides the checkout root, which otherwise defaults to this repository.

Times depend on the host and on what else it is running. Read the result as the
ratio between the 30 s budget and the measured time, not as an absolute value.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import statistics
import sys
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

MIB = 1024 * 1024
PUBLISHED_REQUEST_LIMIT = 8 * MIB
MAX_TABLES = 500
BUDGET_SECONDS = 30.0
PLACEHOLDER = "Tabela detectada"
CAPABILITY = "document.table.normalize"
PROVIDER = "docstruct-tables"
ENDPOINT = f"/v1/capabilities/{CAPABILITY}:execute"


# -- Input shapes -------------------------------------------------------------


def dense_ast(rows: int, columns: int, text: str = "x") -> dict[str, Any]:
    """A fully materialized grid: one AST cell per grid cell."""
    return {"body": [{"cells": [{"text": text} for _ in range(columns)]} for _ in range(rows)]}


def span_ast(rows: int, columns: int, text: str = "x") -> dict[str, Any]:
    """A grid of ``rows`` x ``columns`` built from a single spanning cell."""
    return {"body": [{"cells": [{"text": text, "colspan": columns, "rowspan": rows}]}]}


def long_text(rows: int = 1000, columns: int = 100) -> str:
    """Delimited text of ``rows`` x ``columns``: 100,000 grid cells per table."""
    return "\n".join(["|".join(["123456789"] * columns)] * rows)


def wide_cell_ast(cells: int, characters: int) -> dict[str, Any]:
    """One row of few, very long cells: few grid cells and a large payload."""
    return {"body": [{"cells": [{"text": "a" * characters} for _ in range(cells)]}]}


@dataclass(frozen=True)
class Shape:
    """One way to fill a request: an AST, a text, or both, per table."""

    label: str
    make: Callable[[int], dict[str, Any]]


def target(index: int, ast: dict[str, Any] | None, text: str | None) -> dict[str, Any]:
    return {"id": f"t{index}", "text": text, "table_ast": ast}


SHAPES: dict[str, Shape] = {
    # (b) dense tables near 100,000 grid cells: the most work per request byte.
    "dense-100k-cells": Shape(
        "dense 100x1000 (100,000 cells, one AST cell each)",
        lambda index: target(index, dense_ast(100, 1000), None),
    ),
    # (f) rows variant: the same 100,000 cells split into 10,000 rows.
    "rows-100k-cells": Shape(
        "dense 10000x10 (100,000 cells in 10,000 rows)",
        lambda index: target(index, dense_ast(10_000, 10), None),
    ),
    # (c) a large logical grid from few bytes, via rowspan/colspan.
    "span-grid": Shape(
        "span 100x1000 (100,000-cell grid, two cells of JSON)",
        lambda index: target(index, span_ast(100, 1000), None),
    ),
    # (d) the longest delimited text a table accepts, within the grid limit.
    "text-1mb": Shape(
        "text 1,000,000 chars, 100,000 grid cells",
        lambda index: target(index, None, long_text()),
    ),
    # (e) one table alone with a large payload and few grid cells.
    "single-wide-cells": Shape(
        "one table, 79 cells of 100,000 chars",
        lambda index: target(index, wide_cell_ast(79, 100_000), None),
    ),
}


def request_bytes(tables: Sequence[dict[str, Any]]) -> bytes:
    """The request exactly as the Core SDK serializes it before upload."""
    return json.dumps(
        {
            "contract": "table-normalize@1",
            "operation": "assess_garble",
            "placeholder_text": PLACEHOLDER,
            "tables": list(tables),
        },
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")


def fitting(shape: Shape, ceiling: int, cap: int = MAX_TABLES) -> list[dict[str, Any]]:
    """The largest number of identical tables whose request stays within ``ceiling``."""
    tables: list[dict[str, Any]] = []
    while len(tables) < cap:
        candidate = [*tables, shape.make(len(tables))]
        if len(request_bytes(candidate)) > ceiling:
            break
        tables = candidate
    return tables


def census(
    tables: Sequence[dict[str, Any]], text_grid_cells: Callable[[str | None], int]
) -> dict[str, int]:
    """Tables, grid cells, text bytes and AST bytes of one request."""
    grid = 0
    text_bytes = 0
    ast_bytes = 0
    for table in tables:
        text = table["text"]
        if text:
            text_bytes += len(text.encode("utf-8"))
            grid += text_grid_cells(text)
        ast = table["table_ast"]
        if ast is None:
            continue
        ast_bytes += len(json.dumps(ast, ensure_ascii=False).encode("utf-8"))
        for section in ("header", "body", "footer"):
            rows = [row for row in ast.get(section) or [] if row.get("cells")]
            width = max(
                (sum(cell.get("colspan", 1) for cell in row["cells"]) for row in rows),
                default=0,
            )
            grid += len(rows) * width
    return {
        "tables": len(tables),
        "grid_cells": grid,
        "text_bytes": text_bytes,
        "ast_bytes": ast_bytes,
    }


# -- Measurement --------------------------------------------------------------


@dataclass
class RowResult:
    label: str
    ceiling: int
    tables: int
    grid_cells: int
    text_bytes: int
    ast_bytes: int
    request_bytes: int
    samples: list[float] = field(default_factory=list)
    failures: list[str] = field(default_factory=list)
    service: list[dict[str, Any]] = field(default_factory=list)

    def summary(self) -> dict[str, Any]:
        ordered = sorted(self.samples)
        median = statistics.median(ordered) if ordered else None
        return {
            "label": self.label,
            "ceiling": self.ceiling,
            "tables": self.tables,
            "grid_cells": self.grid_cells,
            "text_bytes": self.text_bytes,
            "ast_bytes": self.ast_bytes,
            "request_bytes": self.request_bytes,
            "samples": len(ordered),
            "median_s": None if median is None else round(median, 3),
            "max_s": None if not ordered else round(ordered[-1], 3),
            "ratio": None if not ordered or not median else round(ordered[-1] / median, 3),
            "operation_outcome": "succeeded" if not self.failures else self.failures[0],
            "service": self.service,
        }


def operation_path(payload: bytes) -> float:
    """Wall clock of what the provider runs, without the deadline aborting it."""
    from acessilia_toolbox.operations.docstruct_envelope import parse_envelope
    from acessilia_toolbox.operations.table_normalize import (
        TableNormalizeRequestAdapter,
        run_table_normalize,
    )

    started = time.perf_counter()
    raw, request = parse_envelope(payload, TableNormalizeRequestAdapter, "table-normalize")
    result = run_table_normalize(request, raw, lambda: None)
    result.model_dump(mode="json")
    return time.perf_counter() - started


def measure_operation(row: RowResult, payload: bytes, slots: int, rounds: int) -> None:
    """``rounds`` rounds of ``slots`` concurrent operation calls on the same request."""

    def worker() -> None:
        try:
            row.samples.append(operation_path(payload))
        except Exception as error:  # a failure is a result, not an abort
            row.failures.append(f"{type(error).__name__}: {str(error)[:160]}")

    for round_number in range(1, rounds + 1):
        threads = [threading.Thread(target=worker) for _ in range(slots)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        detail = (
            f"samples {len(row.samples)} max {max(row.samples):.2f}s"
            if row.samples
            else f"no sample: {row.failures[0] if row.failures else 'unknown'}"
        )
        print(f"  operation round {round_number}/{rounds}: {detail}", flush=True)


async def measure_service(row: RowResult, payload: bytes, slots: int) -> None:
    """One round of ``slots`` concurrent calls through the REST facade."""
    import httpx

    from acessilia_toolbox.api.app import create_app

    app = create_app()
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport, base_url="http://toolbox", timeout=900.0
    ) as client:

        async def one() -> None:
            started = time.perf_counter()
            try:
                response = await client.post(
                    ENDPOINT,
                    data={"provider": PROVIDER, "version": "1", "no_cache": "True"},
                    files={"file": ("request.json", payload, "application/json")},
                )
            except Exception as error:  # the outcome is the measurement
                row.service.append(
                    {
                        "http": None,
                        "detail": f"{type(error).__name__}: {str(error)[:120]}",
                        "seconds": round(time.perf_counter() - started, 3),
                    }
                )
                return
            elapsed = round(time.perf_counter() - started, 3)
            body = response.json() if response.headers.get("content-type", "").startswith(
                "application/json"
            ) else {}
            detail = body.get("error") or body.get("status") or response.text[:120]
            row.service.append(
                {"http": response.status_code, "detail": str(detail)[:160], "seconds": elapsed}
            )

        await asyncio.gather(*(one() for _ in range(slots)))
    for one_result in row.service:
        print(
            f"  service: HTTP {one_result['http']} in {one_result['seconds']}s"
            f" ({one_result['detail']})",
            flush=True,
        )


def boundary_lines() -> list[dict[str, Any]]:
    """Whether the request limit is enforced at 8 MiB exactly, on a valid request."""
    from acessilia_toolbox.core.errors import UploadTooLargeError
    from acessilia_toolbox.operations.docstruct_envelope import (
        MAX_REQUEST_BYTES,
        parse_envelope,
    )
    from acessilia_toolbox.operations.table_normalize import TableNormalizeRequestAdapter

    body = request_bytes(fitting(SHAPES["text-1mb"], MAX_REQUEST_BYTES))
    padded = body + b" " * (MAX_REQUEST_BYTES - len(body))
    results: list[dict[str, Any]] = []
    for label, payload in (
        ("largest valid request under the limit", body),
        ("same request padded to exactly the limit", padded),
        ("one byte over the limit", padded + b" "),
    ):
        try:
            parse_envelope(payload, TableNormalizeRequestAdapter, "table-normalize")
            outcome = "accepted"
        except UploadTooLargeError:
            outcome = "rejected: UploadTooLargeError"
        except Exception as error:  # any refusal is a recorded outcome
            outcome = f"rejected: {type(error).__name__}"
        results.append({"label": label, "bytes": len(payload), "outcome": outcome})
    return results


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--toolbox",
        type=Path,
        default=Path(__file__).resolve().parents[1],
        help="Toolbox checkout to measure (default: the repository containing this script)",
    )
    parser.add_argument(
        "--ceiling", type=int, default=PUBLISHED_REQUEST_LIMIT, help="request byte ceiling to probe"
    )
    parser.add_argument("--rounds", type=int, default=3, help="interleaved rounds per row")
    parser.add_argument(
        "--slots",
        type=int,
        default=4,
        help="capability execution slots per round (not test parallelism)",
    )
    parser.add_argument("--service", action="store_true", help="also call through the REST facade")
    parser.add_argument("--shapes", default=",".join(SHAPES), help="comma separated shape names")
    parser.add_argument(
        "--json", type=Path, help="write the samples to this file instead of stdout only"
    )
    args = parser.parse_args()

    os.environ.setdefault("TOOLBOX_ALLOW_UNAUTHENTICATED", "1")
    os.environ.setdefault("DOCLING_SERVE_URL", "http://127.0.0.1:5001")
    sys.path.insert(0, str(args.toolbox))
    sys.path.insert(0, str(args.toolbox / "src"))

    from acessilia_toolbox.operations.table_normalize import text_grid_cells

    names = [name.strip() for name in args.shapes.split(",") if name.strip()]
    load_start = os.getloadavg()
    print(
        f"ceiling {args.ceiling} B ({args.ceiling / MIB:.2f} MiB),"
        f" {args.rounds} rounds x {args.slots} slots, load {load_start[0]:.2f}\n"
    )

    rows: list[RowResult] = []
    for name in names:
        shape = SHAPES[name]
        tables = fitting(shape, args.ceiling)
        if not tables:
            print(f"{name}: no table fits under the ceiling, skipped")
            continue
        payload = request_bytes(tables)
        row = RowResult(
            label=f"{name} [{shape.label}]",
            ceiling=args.ceiling,
            request_bytes=len(payload),
            **census(tables, text_grid_cells),
        )
        print(
            f"{row.label}\n  {row.tables} tables, {row.request_bytes} B,"
            f" {row.grid_cells} grid cells, text {row.text_bytes} B, ast {row.ast_bytes} B"
        )
        measure_operation(row, payload, args.slots, args.rounds)
        if args.service:
            await measure_service(row, payload, args.slots)
        rows.append(row)

    summaries = [row.summary() for row in rows]
    measured = [one for one in summaries if one["median_s"] is not None]
    slowest = max((one["max_s"] for one in measured), default=None)
    spread = max((one["ratio"] for one in measured), default=None)
    verdict = None if slowest is None or spread is None else round(slowest * spread, 3)

    print(f"\n{'row':<56}{'tbl':>5}{'req B':>10}{'grid':>9}{'med s':>8}{'max s':>8}{'ratio':>7}")
    for one in summaries:
        head = (
            f"{one['label'][:55]:<56}{one['tables']:>5}{one['request_bytes']:>10}"
            f"{one['grid_cells']:>9}"
        )
        if one["median_s"] is None:
            print(f"{head}{'-':>8}{'-':>8}{'-':>7}  {one['operation_outcome']}")
            continue
        print(
            f"{head}{one['median_s']:>8.3f}{one['max_s']:>8.3f}{one['ratio']:>7.2f}"
        )
    load_end = os.getloadavg()
    print(f"\nslowest measured sample {slowest}s, largest max/median ratio {spread}")
    print(f"slowest x ratio = {verdict}s against the {BUDGET_SECONDS}s budget")
    print(f"load average {load_start[0]:.2f} -> {load_end[0]:.2f}")

    document = {
        "ceiling": args.ceiling,
        "rounds": args.rounds,
        "slots": args.slots,
        "budget_seconds": BUDGET_SECONDS,
        "load_average": [list(load_start), list(load_end)],
        "rows": [
            {**one, "raw_samples": [round(sample, 4) for sample in row.samples]}
            for one, row in zip(summaries, rows, strict=True)
        ],
        "slowest_s": slowest,
        "largest_ratio": spread,
        "slowest_times_ratio_s": verdict,
        "within_budget": None if verdict is None else verdict < BUDGET_SECONDS,
        "boundary": boundary_lines(),
    }
    if args.json:
        args.json.write_text(json.dumps(document, indent=1), encoding="utf-8")
        print(f"wrote {args.json}")


if __name__ == "__main__":
    asyncio.run(main())
