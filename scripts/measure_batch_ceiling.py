"""Measure the batch-size ceiling of ``document.table.normalize`` assess_garble.

Reproducible harness for pre-implementation task D12 of the C-10 Core phase
(A11yDevs/acessilia#1135): section 4 of ``1135-ownership-sequencing-package.md``
points at section 5.3.1 of ``core-1135-c10-phase2-implementation-spec.md``. The
published D12 figures (issue comment 7629450327) were produced by this script
against version 1, so its rows and reported metrics are kept as they are: a
later run must stay comparable with them. Nothing here is a test and no
production code imports it; it changes no capability, schema, manifest,
provider config or exported contract.

``--version`` selects which published version of the capability is measured
(default ``1``). Version 2 adds the ``assess_garble`` batch ceiling over
materialized AST cells (``MAX_BATCH_MATERIALIZED_CELLS``), so a version-2 run
answers a narrower question than the version-1 one: does a request that the
ceiling admits still fit the 30 s budget? The rows are built exactly as before
(the largest request under the byte ceiling) and are *not* trimmed to the batch
ceiling, because a request the contract refuses is an outcome worth recording,
not an input to be silently avoided. The request carries the contract of the
selected version (``table-normalize@1`` or ``table-normalize@2``), the form
names it, and the JSON output records it next to the mode.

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
number of tables whose serialized request stays within the ceiling. The synthetic
rows repeat one table; the corpus row cycles the real ones. Each row is measured
twice:

``operation``
    Wall clock of the operation path the provider runs --- request parse, the
    operation itself and the result projection --- with the deadline check
    disabled so a batch slower than the 30 s budget still yields a number.
    ``--slots`` threads run the same request concurrently, one per execution
    slot, which is the contention a deployment with the default four slots pays;
    ``--rounds`` interleaved rounds give ``slots * rounds`` samples per row. A
    remote run keeps this shape and times an HTTP request instead of an
    in-process call; see "Modes" below.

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

Modes
-----
The rows and their metrics are the same in both modes; what differs is what a
sample times.

``in-process`` (default)
    The operation path runs here, in this process. This is the mode that
    produced the published D12 rows, and the only mode whose numbers are
    comparable with them.

``--remote``
    The same request is sent over HTTP to a deployed Toolbox, at
    ``TOOLBOX_BASE_URL`` or ``--base-url``, and a sample times the round trip:
    admission control, queueing behind the deployment's own execution slots,
    the operation, the result projection, the transport and the network. That is
    the number the Core observes when it calls the deployment, and it is *not*
    comparable with the published rows, which state the provider's own work
    without a transport, a second host or queueing in front of it. Use it to
    observe a real deployment, not to close the D12 acceptance rule on its own.
    ``--service`` keeps its meaning in both modes: one extra round of ``--slots``
    concurrent calls, recorded with the outcome of each request. The byte-limit
    probe of the ``boundary`` block is a check of the local checkout's contract,
    not of the deployment, so a remote run leaves it out and records
    ``boundary: null`` with ``boundary_scope: omitted in remote mode`` instead of
    presenting a local probe as the deployment's.

Corpus rows: ``--corpus``
-------------------------
``--corpus`` adds one row built from real extracted tables instead of a
synthetic shape. The harness executes ``document.structure.extract@1`` against
the PDF given, or against every PDF of the directory given, and feeds the
``table_ast`` --- and the text, when the extraction produced one --- of the
returned table elements into the same request builder, census and measurement
pipeline as every other row. This is the input the published D12 report records
as unmeasured: corpus item (1), the real tables of the fixture documents, and
derived item (a), their size distribution.

Ingestion adds the ``corpus`` shape name, which exists only when ``--corpus`` is
given, cycles its tables to fill the request at the ceiling exactly as the
synthetic shapes do, and leaves the five synthetic rows untouched.
``--corpus-tables`` bounds how many corpus tables one request of that row may
hold, from 1 to the 500 tables the capability accepts in one request, so a
corpus of many documents stays inside the authorized load; a larger value is
refused, because the request it would build is one the contract rejects.
Extraction stops once that many usable tables are in hand, and a row that
reaches the bound before the ceiling records the smaller request it sent. A
table the contract itself refuses --- over the 100,000 grid cells of one table,
or rejected by the request DTO --- is reported with its reason and left out
instead of aborting the run. Ingestion executes a real extraction, so it needs
the extraction backend the deployment is configured with, in both modes, and a
``--dry-run`` still extracts.

Credential
----------
A remote run authenticates with the key the deployment was started with, read
only from ``TOOLBOX_API_KEY``. It is never accepted as an argument, so it cannot
reach the shell history or the process list, and it is never printed, logged or
written to the JSON output; a remote run without it stops with a usage error
naming the variable. A key present in the environment is also sent in in-process
mode, to satisfy the local application's own check; with no key set the
published rows are produced exactly as before.

Because that key travels as a bearer header, a remote run fails closed on
transport: ``https`` is accepted for any host, and plain ``http`` only for a
loopback host (``localhost``, ``127.0.0.0/8``, ``::1``), which stays on this
machine. Plain ``http`` to any other host is refused unless
``--allow-insecure-http`` is given, and that flag prints a warning to stderr
naming what travels in clear text, in the same spirit as the application's own
``TOOLBOX_ALLOW_UNAUTHENTICATED`` opt-out.

``--dry-run``
--------------
Builds every row and reports the request each one would send --- tables, request
bytes, grid cells, text and AST bytes --- without taking a single sample. It is
how the options are checked here: it proves the argument handling, the payload
construction and, with ``--corpus``, that the extraction backend is reachable and
its tables are accepted, at no measurement cost.

How to run
----------
Heavy: this drives real executions at a byte ceiling for ``slots * rounds``
samples per row. A real measurement must go through the ``test-heavy`` wrapper,
which serializes heavy operations machine-wide, and must state its worker limit
explicitly, because the wrapper takes the lock and does not limit workers
itself. Run one invocation at a time, from the Toolbox repository root::

    test-heavy .venv/bin/python scripts/measure_batch_ceiling.py \
        --ceiling 8388608 --rounds 3 --slots 4 --service --json run-d12.json

The same run against a deployed Toolbox, with real corpus tables instead of one
of the synthetic shapes, and its credential only in the environment::

    export TOOLBOX_BASE_URL=https://toolbox.example.net
    export TOOLBOX_API_KEY=...            # never on the command line
    test-heavy .venv/bin/python scripts/measure_batch_ceiling.py --remote \
        --corpus fixtures/pdfs --corpus-tables 500 --ceiling 8388608 \
        --rounds 2 --slots 4 --json run-d12-remote.json

``--ceiling`` is the request byte ceiling to probe, ``--rounds`` and ``--slots``
the sample shape, ``--service`` adds the REST facade column, ``--shapes`` selects
the input forms, ``--corpus`` adds the real-corpus row, ``--remote`` measures a
deployment instead of this process, ``--dry-run`` reports without measuring and
``--json`` is the output path for the samples. ``--toolbox`` overrides the
checkout root, which otherwise defaults to this repository; it also supplies the
contract that validates the corpus tables, in both modes, so keep it on the
revision the measured deployment runs.

Times depend on the host and on what else it is running. Read the result as the
ratio between the 30 s budget and the measured time, not as an absolute value.
"""

from __future__ import annotations

import argparse
import asyncio
import ipaddress
import json
import mimetypes
import os
import statistics
import sys
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

MIB = 1024 * 1024
PUBLISHED_REQUEST_LIMIT = 8 * MIB
MAX_TABLES = 500
BUDGET_SECONDS = 30.0
PLACEHOLDER = "Tabela detectada"
CAPABILITY = "document.table.normalize"
PROVIDER = "docstruct-tables"
ENDPOINT = f"/v1/capabilities/{CAPABILITY}:execute"
EXTRACT_CAPABILITY = "document.structure.extract"
EXTRACT_PROVIDER = "docling"
EXTRACT_ENDPOINT = f"/v1/capabilities/{EXTRACT_CAPABILITY}:execute"
CORPUS_SHAPE = "corpus"
PDF_SUFFIX = ".pdf"
BASE_URL_ENV = "TOOLBOX_BASE_URL"
API_KEY_ENV = "TOOLBOX_API_KEY"
CLIENT_TIMEOUT_SECONDS = 900.0
#: The published versions of the capability this harness can measure, and the
#: request contract each one validates.
CONTRACTS: dict[int, str] = {1: "table-normalize@1", 2: "table-normalize@2"}
#: The form the Core SDK sends with the request body as the uploaded file.
SERVICE_FORM = {"provider": PROVIDER, "version": "1", "no_cache": "True"}


def service_form(version: int = 1) -> dict[str, str]:
    """The multipart form fields of one request to the selected version."""
    return {**SERVICE_FORM, "version": str(version)}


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


def request_bytes(tables: Sequence[dict[str, Any]], version: int = 1) -> bytes:
    """The request exactly as the Core SDK serializes it before upload."""
    return json.dumps(
        {
            "contract": CONTRACTS[version],
            "operation": "assess_garble",
            "placeholder_text": PLACEHOLDER,
            "tables": list(tables),
        },
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")


def materialized_cells(tables: Sequence[Mapping[str, Any]]) -> int:
    """Explicit AST cell records the request carries: the version-2 ceiling dimension.

    One cell object counts once, whatever its ``rowspan`` or ``colspan``; grid
    positions implied only by spans are not records, and a text-only table
    contributes none. This mirrors the definition of
    ``MAX_BATCH_MATERIALIZED_CELLS`` in the capability, and is kept local so the
    harness also runs against the version-1 revision that produced the
    published rows.
    """
    total = 0
    for table in tables:
        ast = table.get("table_ast")
        if ast is None:
            continue
        for section in ("header", "body", "footer"):
            for row in ast.get(section) or ():
                total += len(row.get("cells") or ())
    return total


def fitting(
    shape: Shape,
    ceiling: int,
    cap: int = MAX_TABLES,
    version: int = 1,
    max_materialized: int | None = None,
) -> list[dict[str, Any]]:
    """The largest number of identical tables whose request stays within ``ceiling``.

    ``max_materialized`` bounds the same request by explicit AST cell records,
    which is the dimension the version-2 batch ceiling is expressed in; it is
    ``None`` for a version-1 run, where only the byte ceiling applies.
    """
    tables: list[dict[str, Any]] = []
    while len(tables) < cap:
        candidate = [*tables, shape.make(len(tables))]
        if len(request_bytes(candidate, version)) > ceiling:
            break
        if max_materialized is not None and materialized_cells(candidate) > max_materialized:
            break
        tables = candidate
    return tables


def table_census(
    table: Mapping[str, Any], text_grid_cells: Callable[[str | None], int]
) -> tuple[int, int, int]:
    """Grid cells, text bytes and AST bytes of one table."""
    grid = 0
    text_bytes = 0
    text = table["text"]
    if text:
        text_bytes = len(text.encode("utf-8"))
        grid += text_grid_cells(text)
    ast = table["table_ast"]
    ast_bytes = 0
    if ast is not None:
        ast_bytes = len(json.dumps(ast, ensure_ascii=False).encode("utf-8"))
        for section in ("header", "body", "footer"):
            rows = [row for row in ast.get(section) or [] if row.get("cells")]
            width = max(
                (sum(cell.get("colspan", 1) for cell in row["cells"]) for row in rows),
                default=0,
            )
            grid += len(rows) * width
    return grid, text_bytes, ast_bytes


def census(
    tables: Sequence[dict[str, Any]], text_grid_cells: Callable[[str | None], int]
) -> dict[str, int]:
    """Tables, grid cells, text bytes and AST bytes of one request."""
    grid = 0
    text_bytes = 0
    ast_bytes = 0
    for table in tables:
        one_grid, one_text, one_ast = table_census(table, text_grid_cells)
        grid += one_grid
        text_bytes += one_text
        ast_bytes += one_ast
    return {
        "tables": len(tables),
        "grid_cells": grid,
        "text_bytes": text_bytes,
        "ast_bytes": ast_bytes,
    }


# -- Real corpus --------------------------------------------------------------


@dataclass
class Corpus:
    """Real tables extracted from one PDF or one directory of PDFs."""

    source: str
    documents: int = 0
    tables: list[dict[str, Any]] = field(default_factory=list)
    refused: list[tuple[str, str]] = field(default_factory=list)

    def summary(self) -> str:
        return (
            f"{len(self.tables)} table(s) from {self.documents} document(s) of {self.source},"
            f" {len(self.refused)} refused"
        )


def corpus_documents(path: Path) -> list[Path]:
    """The PDFs of ``--corpus``: the file itself, or every PDF under the directory."""
    if path.is_dir():
        return sorted(child for child in path.rglob(f"*{PDF_SUFFIX}") if child.is_file())
    return [path]


def document_tables(document: Mapping[str, Any]) -> list[dict[str, Any]]:
    """The ``assess_garble`` target of every table element of an extracted document.

    The extraction backend reports a table as an element of type ``table`` with
    its canonical AST under ``metadata.table_ast`` and, when the extractor
    linearized it, its text. That pair is exactly one table of this request.
    """
    tables: list[dict[str, Any]] = []
    for element in document.get("elements") or []:
        if element.get("type") != "table":
            continue
        text = element.get("text")
        ast = (element.get("metadata") or {}).get("table_ast")
        if ast is None and not text:
            continue
        tables.append(
            {"id": str(element.get("id") or f"table-{len(tables)}"), "text": text, "table_ast": ast}
        )
    return tables


def request_adapter(version: int = 1) -> Any:
    """The request DTO of one published version of the capability."""
    from acessilia_toolbox.operations.table_normalize import (
        TableNormalizeRequestAdapter,
        TableNormalizeV2RequestAdapter,
    )

    return TableNormalizeRequestAdapter if version == 1 else TableNormalizeV2RequestAdapter


def operation_runner(version: int = 1) -> Any:
    """The entrypoint of one published version: the operation path the provider runs."""
    from acessilia_toolbox.operations.table_normalize import (
        run_table_normalize,
        run_table_normalize_v2,
    )

    return run_table_normalize if version == 1 else run_table_normalize_v2


def table_refusal(table: Mapping[str, Any], version: int = 1) -> str | None:
    """Why the contract refuses a request holding this table alone, or ``None``.

    The same limits ``assess_garble`` enforces are applied here, before the
    run, so one oversized or malformed corpus table cannot turn every sample of
    the row into ``invalid_input``. The grid check is the version-1 one; the DTO
    is the selected version's, so a table the selected contract refuses is
    reported and left out.
    """
    from acessilia_toolbox.operations.docstruct_envelope import parse_envelope
    from acessilia_toolbox.operations.table_normalize import (
        MAX_GRID_CELLS,
        exceeds_grid_limits,
        text_grid_cells,
    )

    ast = table["table_ast"]
    if (ast is not None and exceeds_grid_limits(ast)) or (
        text_grid_cells(table["text"]) > MAX_GRID_CELLS
    ):
        return f"over the {MAX_GRID_CELLS} grid cells of one table"
    try:
        parse_envelope(
            request_bytes([dict(table)], version),
            request_adapter(version),
            "table-normalize",
        )
    except Exception as error:  # a refusal is a reported outcome, not an abort
        return f"{type(error).__name__}: {str(error)[:120]}"
    return None


def corpus_shape(corpus: Corpus) -> Shape:
    """A shape over the extracted tables, cycled to fill a request at the ceiling."""
    pool = corpus.tables
    label = f"{len(pool)} real table(s) of {corpus.source}, cycled"

    def make(index: int) -> dict[str, Any]:
        return {**pool[index % len(pool)], "id": f"t{index}"}

    return Shape(label, make)


async def extract_tables(
    client: Any, document: Path, provider: str
) -> dict[str, Any]:
    """The structured document ``document.structure.extract@1`` returns for one file."""
    media_type = mimetypes.guess_type(document.name)[0] or "application/octet-stream"
    response = await client.post(
        EXTRACT_ENDPOINT,
        data={"provider": provider, "version": "1", "no_cache": "True"},
        files={"file": (document.name, document.read_bytes(), media_type)},
    )
    if response.status_code != 200:
        raise SystemExit(
            f"{document}: extraction failed with HTTP {response.status_code}:"
            f" {describe_response(response)}"
        )
    return response.json().get("document") or {}


async def load_corpus(
    path: Path, provider: str, client: Any, limit: int, version: int = 1
) -> Corpus:
    """Extract the corpus at ``path`` into at most ``limit`` usable tables."""
    documents = corpus_documents(path)
    if not documents:
        raise SystemExit(f"{path}: no {PDF_SUFFIX} document to extract")
    corpus = Corpus(source=str(path))
    print(f"corpus {path}: {len(documents)} document(s), at most {limit} table(s)")
    for document in documents:
        corpus.documents += 1
        extracted = await extract_tables(client, document, provider)
        found = document_tables(extracted)
        kept = 0
        for table in found:
            if len(corpus.tables) >= limit:
                break
            refusal = table_refusal(table, version)
            if refusal is not None:
                corpus.refused.append((f"{document.name}:{table['id']}", refusal))
                continue
            corpus.tables.append(table)
            kept += 1
        print(f"  {document.name}: {len(found)} table(s), {kept} kept", flush=True)
        if len(corpus.tables) >= limit:
            print(f"  {limit} table(s) reached, remaining documents not extracted")
            break
    for source, refusal in corpus.refused:
        print(f"  refused {source}: {refusal}")
    if not corpus.tables:
        raise SystemExit(f"{path}: no table of the corpus is accepted by the contract")
    print(f"corpus {corpus.summary()}", flush=True)
    return corpus


# -- Measurement --------------------------------------------------------------


@dataclass(frozen=True)
class Remote:
    """A deployed Toolbox to send requests to; the credential is never printed."""

    base_url: str
    api_key: str = field(repr=False)


def bearer_headers(remote: Remote | None) -> dict[str, str]:
    """The bearer header of the deployment key, when one is in the environment.

    In a remote run the key comes from ``TOOLBOX_API_KEY``, already resolved into
    ``remote``. In-process it is sent too, when present, because an application
    created here enforces the same variable; with no key set no header is sent,
    which keeps an in-process run identical to the one that produced the
    published rows. The key is never printed, logged or serialized.
    """
    key = remote.api_key if remote is not None else os.environ.get(API_KEY_ENV, "")
    key = key.strip()
    return {"Authorization": f"Bearer {key}"} if key else {}


def loopback(host: str | None) -> bool:
    """Whether a base-URL host stays on this machine, where plain http leaks nothing."""
    if not host:
        return False
    if host == "localhost" or host.endswith(".localhost"):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def resolve_remote(args: argparse.Namespace, parser: argparse.ArgumentParser) -> Remote | None:
    """The deployment to measure, or ``None`` for the default in-process mode."""
    if not args.remote:
        if args.base_url:
            parser.error(
                "--base-url only applies with --remote; without it the operation path runs "
                "in this process, which is the mode comparable with the published rows"
            )
        if args.allow_insecure_http:
            parser.error("--allow-insecure-http only applies with --remote")
        return None
    base_url = (args.base_url or os.environ.get(BASE_URL_ENV, "")).strip()
    if not base_url:
        parser.error(f"--remote needs a base URL: --base-url or {BASE_URL_ENV}")
    parts = urlsplit(base_url)
    if parts.scheme not in {"http", "https"} or not parts.hostname:
        parser.error(f"--remote needs an http(s) base URL, got {base_url!r}")
    if parts.username or parts.password:
        parser.error(f"the base URL must not carry credentials; use {API_KEY_ENV}")
    if parts.scheme == "http" and not loopback(parts.hostname):
        if not args.allow_insecure_http:
            parser.error(
                f"a plain http base URL sends {API_KEY_ENV} in clear text to {parts.hostname};"
                " use https, or pass --allow-insecure-http if that network is trusted"
            )
        print(
            f"warning: {parts.hostname} is reached over plain http, so the bearer credential and"
            " every measured payload travel in clear text on that network",
            file=sys.stderr,
            flush=True,
        )
    key = os.environ.get(API_KEY_ENV, "").strip()
    if not key:
        parser.error(
            f"--remote needs a credential: set {API_KEY_ENV}. The key is read from the "
            "environment only, so it never reaches the shell history or the process list"
        )
    return Remote(base_url=base_url.rstrip("/"), api_key=key)


def positive(value: str) -> int:
    """An integer argument that must be at least one."""
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError(f"must be at least 1, got {number}")
    return number


def capability_version(value: str) -> int:
    """A published version of the capability this harness can measure."""
    number = int(value)
    if number not in CONTRACTS:
        raise argparse.ArgumentTypeError(
            f"must be one of {', '.join(str(one) for one in CONTRACTS)}, got {number}"
        )
    return number


def batch_tables(value: str) -> int:
    """A corpus table count one request can hold: at least one, at most the batch limit."""
    number = positive(value)
    if number > MAX_TABLES:
        raise argparse.ArgumentTypeError(
            f"must be at most {MAX_TABLES}, the tables one {CAPABILITY} request may hold,"
            f" got {number}"
        )
    return number


def describe_response(response: Any) -> str:
    """The error, status or first bytes a response reports."""
    body = (
        response.json()
        if response.headers.get("content-type", "").startswith("application/json")
        else {}
    )
    detail = body.get("error") or body.get("status") or response.text[:120]
    return str(detail)[:160]


def remote_sample(client: Any, version: int = 1) -> Callable[[bytes], float]:
    """One request through the deployed facade, timed as its client observes it."""

    def sample(payload: bytes) -> float:
        started = time.perf_counter()
        response = client.post(
            ENDPOINT,
            data=service_form(version),
            files={"file": ("request.json", payload, "application/json")},
        )
        elapsed = time.perf_counter() - started
        if response.status_code != 200:
            raise RuntimeError(f"HTTP {response.status_code}: {describe_response(response)}")
        return elapsed

    return sample


def measurement_client(remote: Remote | None) -> Any:
    """An async client for ``--service`` and for corpus ingestion, in either mode."""
    import httpx

    if remote is None:
        from acessilia_toolbox.api.app import create_app

        return httpx.AsyncClient(
            transport=httpx.ASGITransport(app=create_app()),
            base_url="http://toolbox",
            timeout=CLIENT_TIMEOUT_SECONDS,
            headers=bearer_headers(None),
        )
    return httpx.AsyncClient(
        base_url=remote.base_url,
        timeout=CLIENT_TIMEOUT_SECONDS,
        headers=bearer_headers(remote),
    )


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


def operation_path(payload: bytes, version: int = 1) -> float:
    """Wall clock of what the provider runs, without the deadline aborting it.

    The version-2 path is the version-2 entrypoint, so the batch ceiling of the
    contract is part of what is timed; a request it refuses raises here and is
    recorded as that row's outcome.
    """
    from acessilia_toolbox.operations.docstruct_envelope import parse_envelope

    started = time.perf_counter()
    raw, request = parse_envelope(payload, request_adapter(version), "table-normalize")
    result = operation_runner(version)(request, raw, lambda: None)
    result.model_dump(mode="json")
    return time.perf_counter() - started


def measure_operation(
    row: RowResult, payload: bytes, slots: int, rounds: int, sample: Callable[[bytes], float]
) -> None:
    """``rounds`` rounds of ``slots`` concurrent samples of the same request."""

    def worker() -> None:
        try:
            row.samples.append(sample(payload))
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


async def measure_service(
    row: RowResult, payload: bytes, slots: int, client: Any, version: int = 1
) -> None:
    """One round of ``slots`` concurrent calls through the REST facade."""

    async def one() -> None:
        started = time.perf_counter()
        try:
            response = await client.post(
                ENDPOINT,
                data=service_form(version),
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
        row.service.append(
            {
                "http": response.status_code,
                "detail": describe_response(response),
                "seconds": elapsed,
            }
        )

    await asyncio.gather(*(one() for _ in range(slots)))
    for one_result in row.service:
        print(
            f"  service: HTTP {one_result['http']} in {one_result['seconds']}s"
            f" ({one_result['detail']})",
            flush=True,
        )


def boundary_lines(version: int = 1) -> list[dict[str, Any]]:
    """Whether the request limit is enforced at 8 MiB exactly, on a valid request."""
    from acessilia_toolbox.core.errors import UploadTooLargeError
    from acessilia_toolbox.operations.docstruct_envelope import (
        MAX_REQUEST_BYTES,
        parse_envelope,
    )

    body = request_bytes(fitting(SHAPES["text-1mb"], MAX_REQUEST_BYTES, version=version), version)
    padded = body + b" " * (MAX_REQUEST_BYTES - len(body))
    results: list[dict[str, Any]] = []
    for label, payload in (
        ("largest valid request under the limit", body),
        ("same request padded to exactly the limit", padded),
        ("one byte over the limit", padded + b" "),
    ):
        try:
            parse_envelope(payload, request_adapter(version), "table-normalize")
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
        "--version",
        type=capability_version,
        default=1,
        help=(
            "published version of the capability to measure, 1 or 2 (default: 1). "
            "Version 2 adds the assess_garble batch ceiling over materialized AST "
            "cells; the rows are built the same way, so a request it refuses is a "
            "recorded outcome"
        ),
    )
    parser.add_argument(
        "--ceiling",
        type=positive,
        default=PUBLISHED_REQUEST_LIMIT,
        help="request byte ceiling to probe",
    )
    parser.add_argument("--rounds", type=positive, default=3, help="interleaved rounds per row")
    parser.add_argument(
        "--slots",
        type=positive,
        default=4,
        help="capability execution slots per round (not test parallelism)",
    )
    parser.add_argument(
        "--materialized",
        type=positive,
        help=(
            "also bound every row by this many materialized AST cells, the dimension "
            "the version-2 batch ceiling is expressed in. Without it a row is bounded "
            "by the byte ceiling alone, as the published version-1 rows were; with it, "
            "the same request can be measured against both versions"
        ),
    )
    parser.add_argument("--service", action="store_true", help="also call through the REST facade")
    parser.add_argument(
        "--shapes", help=f"comma separated shape names (default: {','.join(SHAPES)})"
    )
    parser.add_argument(
        "--corpus",
        type=Path,
        help=(
            "PDF, or directory of PDFs, whose tables are extracted and measured as the "
            f"{CORPUS_SHAPE} row"
        ),
    )
    parser.add_argument(
        "--corpus-tables",
        type=batch_tables,
        default=MAX_TABLES,
        help=(
            "most corpus tables one request of the corpus row may hold, 1 to "
            f"{MAX_TABLES}, the tables one {CAPABILITY} request accepts"
            f" (default: {MAX_TABLES})"
        ),
    )
    parser.add_argument(
        "--corpus-provider",
        default=EXTRACT_PROVIDER,
        help=f"extraction provider that turns the corpus into tables (default: {EXTRACT_PROVIDER})",
    )
    parser.add_argument(
        "--remote",
        action="store_true",
        help="measure a deployed Toolbox over HTTP instead of this process",
    )
    parser.add_argument(
        "--base-url",
        default=os.environ.get(BASE_URL_ENV),
        help=f"deployment base URL for --remote (default: ${BASE_URL_ENV})",
    )
    parser.add_argument(
        "--allow-insecure-http",
        action="store_true",
        help=(
            "accept a plain http base URL outside loopback, which sends the bearer credential "
            "in clear text (default: https only, or loopback http)"
        ),
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="build and report every row without taking a sample",
    )
    parser.add_argument(
        "--json", type=Path, help="write the samples to this file instead of stdout only"
    )
    args = parser.parse_args()
    remote = resolve_remote(args, parser)
    if args.corpus is not None and not args.corpus.exists():
        parser.error(f"--corpus {args.corpus} does not exist")

    os.environ.setdefault("TOOLBOX_ALLOW_UNAUTHENTICATED", "1")
    os.environ.setdefault("DOCLING_SERVE_URL", "http://127.0.0.1:5001")
    sys.path.insert(0, str(args.toolbox))
    sys.path.insert(0, str(args.toolbox / "src"))

    from acessilia_toolbox.operations.table_normalize import text_grid_cells

    client = measurement_client(remote) if (args.service or args.corpus) else None
    sync_client = None
    if remote is None:

        def sample(payload: bytes) -> float:
            return operation_path(payload, args.version)

    else:
        import httpx

        sync_client = httpx.Client(
            base_url=remote.base_url,
            timeout=CLIENT_TIMEOUT_SECONDS,
            headers=bearer_headers(remote),
        )
        sample = remote_sample(sync_client, args.version)

    rows: list[RowResult] = []
    try:
        shapes = dict(SHAPES)
        if args.corpus is not None:
            assert client is not None
            corpus = await load_corpus(
                args.corpus, args.corpus_provider, client, args.corpus_tables, args.version
            )
            shapes[CORPUS_SHAPE] = corpus_shape(corpus)
        names = [
            name.strip()
            for name in (args.shapes or ",".join(shapes)).split(",")
            if name.strip()
        ]
        unknown = [name for name in names if name not in shapes]
        if unknown:
            parser.error(
                f"unknown shape(s) {', '.join(unknown)}; choose from {', '.join(shapes)}"
                + ("" if args.corpus is not None else f" ({CORPUS_SHAPE} needs --corpus)")
            )

        load_start = os.getloadavg()
        mode = (
            "in-process, comparable with the published D12 rows"
            if remote is None
            else f"remote {remote.base_url}, not comparable with the published D12 rows"
        )
        print(
            f"mode {mode}\ncapability {CAPABILITY}@{args.version} ({CONTRACTS[args.version]})"
            f"\nceiling {args.ceiling} B ({args.ceiling / MIB:.2f} MiB),"
            f" {args.rounds} rounds x {args.slots} slots, load {load_start[0]:.2f}\n"
        )

        for name in names:
            shape = shapes[name]
            cap = args.corpus_tables if name == CORPUS_SHAPE else MAX_TABLES
            tables = fitting(shape, args.ceiling, cap, args.version, args.materialized)
            if not tables:
                print(f"{name}: no table fits under the ceiling, skipped")
                continue
            payload = request_bytes(tables, args.version)
            bound = "" if args.materialized is None else f" at {args.materialized:,} cells"
            row = RowResult(
                label=f"{name} [{shape.label}]{bound}",
                ceiling=args.ceiling,
                request_bytes=len(payload),
                **census(tables, text_grid_cells),
            )
            print(
                f"{row.label}\n  {row.tables} tables, {row.request_bytes} B,"
                f" {row.grid_cells} grid cells, text {row.text_bytes} B, ast {row.ast_bytes} B,"
                f" {materialized_cells(tables):,} materialized cells"
            )
            if args.dry_run:
                print("  dry run: request built, no sample taken", flush=True)
                rows.append(row)
                continue
            measure_operation(row, payload, args.slots, args.rounds, sample)
            if args.service:
                assert client is not None
                await measure_service(row, payload, args.slots, client, args.version)
            rows.append(row)
    finally:
        if client is not None:
            await client.aclose()
        if sync_client is not None:
            sync_client.close()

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
            outcome = "dry run: not measured" if args.dry_run else one["operation_outcome"]
            print(f"{head}{'-':>8}{'-':>8}{'-':>7}  {outcome}")
            continue
        print(
            f"{head}{one['median_s']:>8.3f}{one['max_s']:>8.3f}{one['ratio']:>7.2f}"
        )
    load_end = os.getloadavg()
    if args.dry_run:
        print("\ndry run: no sample was taken; the rows above only describe their request")
    else:
        print(f"\nslowest measured sample {slowest}s, largest max/median ratio {spread}")
        print(f"slowest x ratio = {verdict}s against the {BUDGET_SECONDS}s budget")
    print(f"load average {load_start[0]:.2f} -> {load_end[0]:.2f}")

    document = {
        "capability": CAPABILITY,
        "version": args.version,
        "contract": CONTRACTS[args.version],
        "ceiling": args.ceiling,
        "rounds": args.rounds,
        "slots": args.slots,
        "mode": "in-process" if remote is None else "remote",
        "base_url": None if remote is None else remote.base_url,
        "materialized_ceiling": args.materialized,
        "dry_run": args.dry_run,
        "budget_seconds": BUDGET_SECONDS,
        "load_average": [list(load_start), list(load_end)],
        "rows": [
            {**one, "raw_samples": [round(one_sample, 4) for one_sample in row.samples]}
            for one, row in zip(summaries, rows, strict=True)
        ],
        "slowest_s": slowest,
        "largest_ratio": spread,
        "slowest_times_ratio_s": verdict,
        "within_budget": None if verdict is None else verdict < BUDGET_SECONDS,
        # The probe parses the local checkout's contract in this process, so a
        # remote run does not report it: its rows would be the deployment's only
        # by adjacency.
        "boundary": None if remote is not None else boundary_lines(),
        "boundary_scope": "local" if remote is None else "omitted in remote mode",
    }
    if args.json:
        args.json.write_text(json.dumps(document, indent=1), encoding="utf-8")
        print(f"wrote {args.json}")


if __name__ == "__main__":
    asyncio.run(main())
