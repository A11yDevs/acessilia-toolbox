"""Tests for ``scripts/measure_batch_ceiling.py``: corpus ingestion and remote mode.

AR-01 of the architectural review of PR #313 (6304592472) asks the D12 harness to
build its rows from real extraction-backend tables and to be able to measure a
deployed Toolbox, without altering the five synthetic rows. No measurement runs
here: these cases cover the argument handling, the payload construction and the
dry-run path, which is what the new options can prove on their own, and they pin
the published row shape so a later change cannot quietly break comparability.
"""

from __future__ import annotations

import argparse
import asyncio
import importlib.util
import json
import sys
from copy import deepcopy
from pathlib import Path
from typing import Any

import pytest

ROOT_DIR = Path(__file__).resolve().parents[2]
SCRIPT_PATH = ROOT_DIR / "scripts" / "measure_batch_ceiling.py"

#: The metric row the published D12 report is compared against. Every row of a
#: run, synthetic or corpus, carries exactly these keys.
PUBLISHED_ROW_KEYS = {
    "label",
    "ceiling",
    "tables",
    "grid_cells",
    "text_bytes",
    "ast_bytes",
    "request_bytes",
    "samples",
    "median_s",
    "max_s",
    "ratio",
    "operation_outcome",
    "service",
}

#: The five shapes the published figures were produced with, label for label.
PUBLISHED_SHAPES = {
    "dense-100k-cells": "dense 100x1000 (100,000 cells, one AST cell each)",
    "rows-100k-cells": "dense 10000x10 (100,000 cells in 10,000 rows)",
    "span-grid": "span 100x1000 (100,000-cell grid, two cells of JSON)",
    "text-1mb": "text 1,000,000 chars, 100,000 grid cells",
    "single-wide-cells": "one table, 79 cells of 100,000 chars",
}

#: A canonical table AST, shaped as the extraction builder reports it.
TABLE_AST: dict[str, Any] = {
    "header": [{"cells": [{"text": "coluna", "header": True, "scope": "col"}]}],
    "body": [{"cells": [{"text": "a"}, {"text": "b"}]}, {"cells": [{"text": "c"}, {"text": "d"}]}],
}


def _load_script():
    spec = importlib.util.spec_from_file_location("measure_batch_ceiling", SCRIPT_PATH)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def harness():
    return _load_script()


@pytest.fixture
def harness_environment(monkeypatch):
    """Hold the harness's own environment defaults, so they cannot leak out.

    ``main`` sets both variables with ``setdefault``, which writes the real
    process environment; a later case that expects them unset must not see them.
    """
    monkeypatch.setenv("TOOLBOX_ALLOW_UNAUTHENTICATED", "1")
    monkeypatch.setenv("DOCLING_SERVE_URL", "http://127.0.0.1:5001")
    monkeypatch.delenv("TOOLBOX_BASE_URL", raising=False)
    monkeypatch.delenv("TOOLBOX_API_KEY", raising=False)


def _document() -> dict[str, Any]:
    """A structured document as ``document.structure.extract@1`` returns it."""
    return {
        "elements": [
            {"id": "element-000001", "type": "heading", "text": "Title"},
            {
                "id": "element-000002",
                "type": "table",
                "text": None,
                "metadata": {"table_ast": deepcopy(TABLE_AST)},
            },
            {
                "id": "element-000003",
                "type": "table",
                "text": "a|b\n1|2",
                "metadata": {"table_ast": deepcopy(TABLE_AST)},
            },
            {"id": "element-000004", "type": "table", "text": None, "metadata": {}},
        ]
    }


def _oversized_table() -> dict[str, Any]:
    """101 rows of one 1,000-column spanning cell: over the 100,000 grid cells."""
    return {
        "id": "element-000009",
        "text": None,
        "table_ast": {"body": [{"cells": [{"text": "x", "colspan": 1000}]}] * 101},
    }


def _dto_refused_table() -> dict[str, Any]:
    """A span below the DTO minimum: under the grid limit, refused by the contract."""
    return {
        "id": "element-000008",
        "text": None,
        "table_ast": {"body": [{"cells": [{"text": "x", "colspan": 0}]}]},
    }


class _Response:
    def __init__(self, status_code: int = 200, payload: dict[str, Any] | None = None):
        self.status_code = status_code
        self._payload = payload or {}
        self.headers = {"content-type": "application/json"}
        self.text = json.dumps(self._payload)[:400]

    def json(self) -> dict[str, Any]:
        return self._payload


class _RecordingClient:
    """Stands in for the async client: records each call and replays one response each."""

    def __init__(self, *responses: _Response):
        self.responses = list(responses)
        self.calls: list[dict[str, Any]] = []

    async def post(self, url: str, data: Any = None, files: Any = None) -> _Response:
        self.calls.append({"url": url, "data": data, "files": files})
        index = min(len(self.calls), len(self.responses)) - 1
        return self.responses[index]


class TestSyntheticRowsAreUntouched:
    def test_the_five_published_shapes_are_unchanged(self, harness):
        assert {name: shape.label for name, shape in harness.SHAPES.items()} == PUBLISHED_SHAPES

    def test_the_corpus_shape_exists_only_when_it_is_ingested(self, harness):
        assert harness.CORPUS_SHAPE not in harness.SHAPES

    def test_a_synthetic_request_still_parses_with_its_published_census(self, harness):
        from acessilia_toolbox.operations.table_normalize import text_grid_cells

        tables = harness.fitting(harness.SHAPES["span-grid"], 40_000)
        assert tables
        assert [table["id"] for table in tables] == [f"t{index}" for index in range(len(tables))]
        census = harness.census(tables, text_grid_cells)
        assert census["tables"] == len(tables)
        # One row holding one 1,000-column spanning cell per table.
        assert census["grid_cells"] == 1_000 * len(tables)
        assert len(harness.request_bytes(tables)) <= 40_000


class TestVersionTwo:
    """``--version`` selects the published version, and the same rows are built.

    Version 2 adds the ``assess_garble`` batch ceiling over materialized AST
    cells. What these cases pin is that the harness keeps the version-1 row
    construction (a byte ceiling, nothing trimmed), carries the selected
    contract in the request and times the selected entrypoint, so a version-2
    run is comparable with the published version-1 figures.
    """

    def test_the_default_is_version_one(self, harness):
        assert harness.CONTRACTS[1] == "table-normalize@1"
        assert harness.service_form(1)["version"] == "1"

    def test_the_request_carries_the_selected_contract(self, harness):
        tables = harness.fitting(harness.SHAPES["span-grid"], 40_000)

        one = json.loads(harness.request_bytes(tables))
        two = json.loads(harness.request_bytes(tables, 2))

        assert one["contract"] == "table-normalize@1"
        assert two["contract"] == "table-normalize@2"
        # Same tables, same operation: only the contract differs.
        assert one["tables"] == two["tables"]
        assert one["operation"] == two["operation"] == "assess_garble"

    def test_the_version_two_request_parses_with_the_version_two_adapter(self, harness):
        from acessilia_toolbox.operations.docstruct_envelope import parse_envelope

        tables = harness.fitting(harness.SHAPES["span-grid"], 40_000)

        parse_envelope(
            harness.request_bytes(tables, 2),
            harness.request_adapter(2),
            "table-normalize",
        )

    def test_a_capability_version_outside_the_published_ones_is_refused(
        self, harness, monkeypatch, capsys
    ):
        monkeypatch.setattr(
            sys, "argv", ["measure_batch_ceiling.py", "--version", "3", "--dry-run"]
        )

        with pytest.raises(SystemExit) as failure:
            asyncio.run(harness.main())

        assert failure.value.code == 2
        assert "1, 2" in capsys.readouterr().err

    def test_a_dry_run_of_version_two_records_the_version(
        self, harness, harness_environment, monkeypatch, tmp_path
    ):
        output = tmp_path / "run.json"
        monkeypatch.setattr(
            sys,
            "argv",
            [
                "measure_batch_ceiling.py",
                "--version",
                "2",
                "--shapes",
                "span-grid",
                "--ceiling",
                "30000",
                "--dry-run",
                "--json",
                str(output),
            ],
        )
        monkeypatch.setattr(harness, "boundary_lines", lambda version=1: [])
        monkeypatch.setattr(harness, "measure_operation", _not_measured)

        asyncio.run(harness.main())

        document = json.loads(output.read_text(encoding="utf-8"))
        assert document["capability"] == "document.table.normalize"
        assert document["version"] == 2
        assert document["contract"] == "table-normalize@2"
        assert document["materialized_ceiling"] is None
        row = document["rows"][0]
        assert row["request_bytes"] <= 30_000
        assert row["samples"] == 0

    def test_the_materialized_bound_builds_the_largest_request_the_ceiling_admits(self, harness):
        shape = harness.SHAPES["dense-100k-cells"]

        unbounded = harness.fitting(shape, 8 * 1024 * 1024)
        bounded = harness.fitting(shape, 8 * 1024 * 1024, version=2, max_materialized=200_000)

        # Every dense table is 100,000 materialized cells, so the bound admits two.
        assert len(bounded) == 2
        assert harness.materialized_cells(bounded) == 200_000
        assert len(unbounded) > len(bounded)

    def test_materialized_cells_counts_ast_cell_records_only(self, harness):
        # A spanning cell is one record for a 100,000-cell logical grid.
        span = {"id": "t0", "text": None, "table_ast": harness.span_ast(100, 1000)}
        # A text-only table carries no AST record.
        text = {"id": "t1", "text": "a|b", "table_ast": None}
        dense = {"id": "t2", "text": None, "table_ast": harness.dense_ast(2, 3)}

        assert harness.materialized_cells([span]) == 1
        assert harness.materialized_cells([text]) == 0
        assert harness.materialized_cells([span, text, dense]) == 7

    def test_the_operation_path_times_the_selected_entrypoint(self, harness, monkeypatch):
        from acessilia_toolbox.operations.table_normalize import run_table_normalize_v2

        tables = harness.fitting(harness.SHAPES["span-grid"], 40_000)
        payload = harness.request_bytes(tables, 2)
        called: list[str] = []

        def v2(request, raw, check_deadline):
            called.append("v2")
            return run_table_normalize_v2(request, raw, check_deadline)

        monkeypatch.setattr(harness, "operation_runner", lambda version=1: v2)

        harness.operation_path(payload, 2)

        assert called == ["v2"]


class TestCorpusIngestion:
    def test_only_table_elements_become_targets(self, harness):
        tables = harness.document_tables(_document())

        assert [table["id"] for table in tables] == ["element-000002", "element-000003"]
        assert tables[0]["table_ast"] == TABLE_AST
        assert tables[0]["text"] is None
        assert tables[1]["text"] == "a|b\n1|2"

    def test_a_table_element_without_ast_or_text_is_not_a_target(self, harness):
        document = {"elements": [{"id": "e", "type": "table", "text": "", "metadata": {}}]}

        assert harness.document_tables(document) == []

    def test_the_corpus_shape_cycles_real_tables_with_unique_ids(self, harness):
        from acessilia_toolbox.operations.docstruct_envelope import parse_envelope
        from acessilia_toolbox.operations.table_normalize import TableNormalizeRequestAdapter

        corpus = harness.Corpus(source="fixtures/pdfs")
        corpus.tables = harness.document_tables(_document())
        shape = harness.corpus_shape(corpus)

        tables = harness.fitting(shape, 40_000)
        assert len(tables) >= 3
        assert [table["id"] for table in tables] == [f"t{index}" for index in range(len(tables))]
        assert tables[0]["table_ast"] == tables[2]["table_ast"] == TABLE_AST
        assert tables[1]["text"] == "a|b\n1|2"
        # The real tables, cycled, are accepted by the contract as one request.
        parse_envelope(
            harness.request_bytes(tables), TableNormalizeRequestAdapter, "table-normalize"
        )

    def test_a_corpus_row_keeps_the_published_row_shape(self, harness):
        from acessilia_toolbox.operations.table_normalize import text_grid_cells

        corpus = harness.Corpus(source="fixtures/pdfs")
        corpus.tables = harness.document_tables(_document())
        shape = harness.corpus_shape(corpus)
        tables = harness.fitting(shape, 40_000, 1)
        row = harness.RowResult(
            label=f"{harness.CORPUS_SHAPE} [{shape.label}]",
            ceiling=40_000,
            request_bytes=len(harness.request_bytes(tables)),
            **harness.census(tables, text_grid_cells),
        )
        summary = row.summary()

        assert set(summary) == PUBLISHED_ROW_KEYS
        assert summary["tables"] == 1
        # The extracted AST of the first table: one header row of one cell and two
        # body rows of two, which is what the published census arithmetic counts.
        assert summary["grid_cells"] == 5
        assert summary["text_bytes"] == 0
        ast_bytes = len(json.dumps(TABLE_AST, ensure_ascii=False).encode("utf-8"))
        assert summary["ast_bytes"] == ast_bytes
        assert summary["request_bytes"] == len(harness.request_bytes(tables))

    def test_the_corpus_bound_caps_the_request(self, harness):
        corpus = harness.Corpus(source="fixtures/pdfs")
        corpus.tables = harness.document_tables(_document())
        shape = harness.corpus_shape(corpus)

        assert len(harness.fitting(shape, 40_000, 2)) == 2

    def test_the_corpus_bound_cannot_exceed_the_batch_the_contract_accepts(self, harness):
        from acessilia_toolbox.operations.table_normalize import MAX_TABLES as DTO_MAX_TABLES

        # The flag's ceiling is the capability's own per-request table limit, so a
        # corpus row can never build a request its contract rejects.
        assert harness.MAX_TABLES == DTO_MAX_TABLES
        assert harness.batch_tables(str(DTO_MAX_TABLES)) == DTO_MAX_TABLES
        with pytest.raises(argparse.ArgumentTypeError) as refusal:
            harness.batch_tables(str(DTO_MAX_TABLES + 1))
        assert str(DTO_MAX_TABLES) in str(refusal.value)
        with pytest.raises(argparse.ArgumentTypeError):
            harness.batch_tables("0")

    def test_the_corpus_bound_above_the_batch_limit_is_refused_before_any_extraction(
        self, harness, monkeypatch, capsys
    ):
        monkeypatch.setattr(
            sys,
            "argv",
            ["measure_batch_ceiling.py", "--corpus-tables", "501", "--dry-run"],
        )

        with pytest.raises(SystemExit) as failure:
            asyncio.run(harness.main())

        assert failure.value.code == 2
        refusal = capsys.readouterr().err
        assert "at most 500" in refusal

    def test_a_table_over_the_published_cell_limit_is_refused(self, harness):
        refusal = harness.table_refusal(_oversized_table())

        assert refusal is not None
        assert "grid cells" in refusal

    def test_a_table_the_contract_refuses_is_reported_by_the_dto(self, harness):
        refusal = harness.table_refusal(_dto_refused_table())

        # Under the grid limit, so this comes from the request DTO itself.
        assert refusal is not None
        assert "grid cells" not in refusal
        assert refusal.startswith("InvalidInputError")

    def test_a_real_table_is_accepted(self, harness):
        table = harness.document_tables(_document())[0]

        assert harness.table_refusal(table) is None

    def test_the_corpus_directory_yields_only_its_pdfs(self, harness, tmp_path):
        (tmp_path / "b.pdf").write_bytes(b"%PDF-1.4")
        (tmp_path / "a.pdf").write_bytes(b"%PDF-1.4")
        (tmp_path / "notes.txt").write_text("not a document")

        assert [path.name for path in harness.corpus_documents(tmp_path)] == ["a.pdf", "b.pdf"]
        assert harness.corpus_documents(tmp_path / "a.pdf") == [tmp_path / "a.pdf"]

    def test_extraction_asks_the_capability_for_the_document_tables(self, harness, tmp_path):
        document = tmp_path / "sample.pdf"
        document.write_bytes(b"%PDF-1.4")
        client = _RecordingClient(_Response(payload={"document": _document()}))

        extracted = asyncio.run(harness.extract_tables(client, document, "mineru"))

        assert extracted == _document()
        call = client.calls[0]
        assert call["url"] == "/v1/capabilities/document.structure.extract:execute"
        assert call["data"] == {"provider": "mineru", "version": "1", "no_cache": "True"}
        name, payload, media_type = call["files"]["file"]
        assert (name, payload, media_type) == ("sample.pdf", b"%PDF-1.4", "application/pdf")

    def test_ingestion_reports_a_refused_extraction_instead_of_measuring_nothing(
        self, harness, tmp_path
    ):
        document = tmp_path / "sample.pdf"
        document.write_bytes(b"%PDF-1.4")
        client = _RecordingClient(_Response(status_code=503, payload={"error": "no extractor"}))

        with pytest.raises(SystemExit) as failure:
            asyncio.run(harness.extract_tables(client, document, "docling"))

        assert "HTTP 503" in str(failure.value)
        assert "no extractor" in str(failure.value)

    def _document_with(self, *elements: dict[str, Any]) -> dict[str, Any]:
        return {"document": {"elements": list(elements)}}

    @staticmethod
    def _table_element(element_id: str, ast: dict[str, Any]) -> dict[str, Any]:
        return {"id": element_id, "type": "table", "text": None, "metadata": {"table_ast": ast}}

    def test_ingestion_stops_at_the_bound_and_never_posts_the_rest(self, harness, tmp_path):
        (tmp_path / "a.pdf").write_bytes(b"%PDF-a")
        (tmp_path / "b.pdf").write_bytes(b"%PDF-b")
        payload = self._document_with(self._table_element("element-1", deepcopy(TABLE_AST)))
        client = _RecordingClient(
            _Response(payload=payload), _Response(payload=payload), _Response(payload=payload)
        )

        corpus = asyncio.run(harness.load_corpus(tmp_path, "docling", client, 1))

        # The bound is reached on the first document, so the second is never posted.
        assert len(client.calls) == 1
        assert client.calls[0]["files"]["file"][0] == "a.pdf"
        assert corpus.documents == 1
        assert [table["id"] for table in corpus.tables] == ["element-1"]
        assert corpus.refused == []

    def test_a_table_the_contract_refuses_is_recorded_and_the_rest_kept(self, harness, tmp_path):
        (tmp_path / "a.pdf").write_bytes(b"%PDF-a")
        accepted = self._table_element("element-1", deepcopy(TABLE_AST))
        refused = self._table_element(
            "element-2", {"body": [{"cells": [{"text": "x", "colspan": 0}]}]}
        )
        client = _RecordingClient(_Response(payload=self._document_with(accepted, refused)))

        corpus = asyncio.run(harness.load_corpus(tmp_path, "docling", client, 10))

        # Nothing is silently dropped: one table measured, one reported with its reason.
        assert [table["id"] for table in corpus.tables] == ["element-1"]
        assert len(corpus.refused) == 1
        source, reason = corpus.refused[0]
        assert source == "a.pdf:element-2"
        assert "InvalidInputError" in reason
        assert len(corpus.tables) + len(corpus.refused) == 2

    def test_a_corpus_with_no_usable_table_stops_the_run(self, harness, tmp_path):
        (tmp_path / "a.pdf").write_bytes(b"%PDF-a")
        refused = self._table_element(
            "element-2", {"body": [{"cells": [{"text": "x", "colspan": 0}]}]}
        )
        client = _RecordingClient(_Response(payload=self._document_with(refused)))

        with pytest.raises(SystemExit) as failure:
            asyncio.run(harness.load_corpus(tmp_path, "docling", client, 10))

        assert "no table of the corpus is accepted" in str(failure.value)

    def test_a_directory_without_a_pdf_is_refused(self, harness, tmp_path):
        (tmp_path / "notes.txt").write_text("not a document")

        with pytest.raises(SystemExit):
            asyncio.run(harness.load_corpus(tmp_path, "docling", _RecordingClient(), 10))


class TestRemoteMode:
    def _parser(self) -> argparse.ArgumentParser:
        return argparse.ArgumentParser(prog="measure_batch_ceiling.py")

    def _namespace(self, **overrides: Any) -> argparse.Namespace:
        base = {"remote": False, "base_url": None, "allow_insecure_http": False}
        return argparse.Namespace(**{**base, **overrides})

    def test_in_process_stays_the_default(self, harness, monkeypatch):
        monkeypatch.delenv(harness.BASE_URL_ENV, raising=False)

        assert harness.resolve_remote(self._namespace(), self._parser()) is None

    def test_the_environment_names_the_deployment_and_its_credential(self, harness, monkeypatch):
        monkeypatch.setenv(harness.BASE_URL_ENV, "https://toolbox.example.net/")
        monkeypatch.setenv(harness.API_KEY_ENV, "s3cret")

        remote = harness.resolve_remote(self._namespace(remote=True), self._parser())

        assert remote is not None
        assert remote.base_url == "https://toolbox.example.net"
        assert remote.api_key == "s3cret"
        # The credential must not leak into a log line, a traceback or the JSON.
        assert "s3cret" not in repr(remote)
        assert harness.bearer_headers(remote) == {"Authorization": "Bearer s3cret"}

    def test_an_absent_credential_stops_the_run(self, harness, monkeypatch, capsys):
        monkeypatch.setenv(harness.BASE_URL_ENV, "https://toolbox.example.net")
        monkeypatch.delenv(harness.API_KEY_ENV, raising=False)

        with pytest.raises(SystemExit) as failure:
            harness.resolve_remote(self._namespace(remote=True), self._parser())

        assert failure.value.code == 2
        assert harness.API_KEY_ENV in capsys.readouterr().err

    def test_a_missing_base_url_is_refused(self, harness, monkeypatch, capsys):
        monkeypatch.delenv(harness.BASE_URL_ENV, raising=False)

        with pytest.raises(SystemExit):
            harness.resolve_remote(self._namespace(remote=True), self._parser())

        assert harness.BASE_URL_ENV in capsys.readouterr().err

    def test_a_base_url_without_the_mode_flag_is_refused(self, harness, capsys):
        with pytest.raises(SystemExit):
            harness.resolve_remote(
                self._namespace(base_url="https://toolbox.example.net"), self._parser()
            )

        assert "--remote" in capsys.readouterr().err

    def test_a_base_url_carrying_credentials_is_refused(self, harness, monkeypatch, capsys):
        monkeypatch.setenv(harness.API_KEY_ENV, "s3cret")

        with pytest.raises(SystemExit):
            harness.resolve_remote(
                self._namespace(remote=True, base_url="https://user:s3cret@toolbox.example.net"),
                self._parser(),
            )

        refusal = capsys.readouterr().err
        assert harness.API_KEY_ENV in refusal
        # Neither the URL's user info nor the key itself may be echoed.
        assert "s3cret" not in refusal

    def test_plain_http_outside_loopback_would_send_the_key_in_clear_text(
        self, harness, monkeypatch, capsys
    ):
        monkeypatch.setenv(harness.API_KEY_ENV, "s3cret")

        with pytest.raises(SystemExit) as failure:
            harness.resolve_remote(
                self._namespace(remote=True, base_url="http://toolbox.example.net"),
                self._parser(),
            )

        assert failure.value.code == 2
        refusal = capsys.readouterr().err
        assert "https" in refusal
        assert "s3cret" not in refusal

    @pytest.mark.parametrize(
        "base_url", ["http://localhost:8002", "http://127.0.0.1:8002", "http://[::1]:8002"]
    )
    def test_plain_http_on_loopback_still_runs(self, harness, monkeypatch, capsys, base_url):
        monkeypatch.setenv(harness.API_KEY_ENV, "s3cret")

        remote = harness.resolve_remote(
            self._namespace(remote=True, base_url=base_url), self._parser()
        )

        assert remote is not None
        assert remote.base_url == base_url
        # Nothing stays on this machine, so there is nothing to warn about.
        assert capsys.readouterr().err == ""

    def test_the_explicit_opt_in_runs_and_warns(self, harness, monkeypatch, capsys):
        monkeypatch.setenv(harness.API_KEY_ENV, "s3cret")

        remote = harness.resolve_remote(
            self._namespace(
                remote=True, base_url="http://toolbox.internal", allow_insecure_http=True
            ),
            self._parser(),
        )

        assert remote is not None
        warning = capsys.readouterr().err
        assert "clear text" in warning
        assert "toolbox.internal" in warning
        assert "s3cret" not in warning

    def test_the_insecure_flag_without_the_mode_flag_is_refused(self, harness, capsys):
        with pytest.raises(SystemExit):
            harness.resolve_remote(self._namespace(allow_insecure_http=True), self._parser())

        assert "--remote" in capsys.readouterr().err

    def test_in_process_sends_no_header_without_a_key(self, harness, monkeypatch):
        monkeypatch.delenv(harness.API_KEY_ENV, raising=False)

        assert harness.bearer_headers(None) == {}

    def test_a_remote_run_times_the_deployment_and_not_this_process(
        self, harness, harness_environment, monkeypatch, tmp_path, capsys
    ):
        monkeypatch.setenv(harness.BASE_URL_ENV, "https://toolbox.example.net")
        monkeypatch.setenv(harness.API_KEY_ENV, "s3cret")
        output = tmp_path / "run.json"
        monkeypatch.setattr(
            sys,
            "argv",
            [
                "measure_batch_ceiling.py",
                "--remote",
                "--shapes",
                "span-grid",
                "--ceiling",
                "20000",
                "--rounds",
                "1",
                "--slots",
                "2",
                "--json",
                str(output),
            ],
        )
        sampled: list[bytes] = []

        def sample(payload: bytes) -> float:
            sampled.append(payload)
            return 0.001

        monkeypatch.setattr(harness, "boundary_lines", lambda: [])
        monkeypatch.setattr(harness, "operation_path", _not_measured)
        monkeypatch.setattr(harness, "remote_sample", lambda client, version=1: sample)
        # The byte-limit probe is a local contract check: a remote run must not
        # present it as the deployment's, and must not even run it.
        monkeypatch.setattr(harness, "boundary_lines", _not_measured)

        asyncio.run(harness.main())

        # One round of two slots, sampled against the deployment, not in process.
        assert len(sampled) == 2
        assert sampled[0] == sampled[1]
        document = json.loads(output.read_text(encoding="utf-8"))
        assert document["mode"] == "remote"
        assert document["base_url"] == "https://toolbox.example.net"
        assert document["boundary"] is None
        assert document["boundary_scope"] == "omitted in remote mode"
        row = document["rows"][0]
        assert row["samples"] == 2
        assert row["median_s"] == 0.001
        assert row["operation_outcome"] == "succeeded"
        # The credential never reaches the JSON or the log.
        assert "s3cret" not in output.read_text(encoding="utf-8")
        assert "s3cret" not in capsys.readouterr().out


class TestDryRun:
    def test_a_dry_run_builds_every_row_and_takes_no_sample(
        self, harness, harness_environment, monkeypatch, tmp_path, capsys
    ):
        output = tmp_path / "run.json"
        monkeypatch.setattr(
            sys,
            "argv",
            [
                "measure_batch_ceiling.py",
                "--shapes",
                "span-grid",
                "--ceiling",
                "30000",
                "--dry-run",
                "--json",
                str(output),
            ],
        )
        # The byte-limit probe is unrelated to this path and would build an 8 MiB
        # request; the dry run itself must not measure anything.
        monkeypatch.setattr(harness, "boundary_lines", lambda: [])
        monkeypatch.setattr(harness, "measure_operation", _not_measured)
        monkeypatch.setattr(harness, "measure_service", _not_measured_async)

        asyncio.run(harness.main())

        document = json.loads(output.read_text(encoding="utf-8"))
        assert document["dry_run"] is True
        assert document["mode"] == "in-process"
        assert document["base_url"] is None
        assert document["within_budget"] is None
        assert document["boundary"] == []
        assert document["boundary_scope"] == "local"
        assert len(document["rows"]) == 1
        row = document["rows"][0]
        assert set(row) == PUBLISHED_ROW_KEYS | {"raw_samples"}
        assert row["tables"] > 0
        assert row["request_bytes"] <= 30_000
        assert row["samples"] == 0
        assert row["median_s"] is None
        assert row["max_s"] is None
        assert row["raw_samples"] == []
        printed = capsys.readouterr().out
        assert "dry run: not measured" in printed
        assert "dry run: no sample was taken" in printed

    def test_a_non_positive_sample_shape_is_refused_by_the_parser(self, harness, monkeypatch):
        monkeypatch.setattr(
            sys,
            "argv",
            ["measure_batch_ceiling.py", "--slots", "0", "--dry-run"],
        )

        with pytest.raises(SystemExit) as failure:
            asyncio.run(harness.main())

        assert failure.value.code == 2

    def test_an_unknown_shape_is_refused_by_name(
        self, harness, harness_environment, monkeypatch, capsys
    ):
        monkeypatch.setattr(
            sys,
            "argv",
            ["measure_batch_ceiling.py", "--shapes", "dense-100k-cells,cylinders", "--dry-run"],
        )

        with pytest.raises(SystemExit) as failure:
            asyncio.run(harness.main())

        assert failure.value.code == 2
        assert "cylinders" in capsys.readouterr().err


def _not_measured(*args: Any, **kwargs: Any) -> None:
    raise AssertionError("a dry run must not measure anything")


async def _not_measured_async(*args: Any, **kwargs: Any) -> None:
    raise AssertionError("a dry run must not measure anything")
