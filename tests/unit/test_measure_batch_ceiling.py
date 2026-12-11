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


class _Response:
    def __init__(self, status_code: int = 200, payload: dict[str, Any] | None = None):
        self.status_code = status_code
        self._payload = payload or {}
        self.headers = {"content-type": "application/json"}
        self.text = json.dumps(self._payload)[:400]

    def json(self) -> dict[str, Any]:
        return self._payload


class _RecordingClient:
    """Stands in for the async client: records one call and replays one response."""

    def __init__(self, response: _Response):
        self.response = response
        self.calls: list[dict[str, Any]] = []

    async def post(self, url: str, data: Any = None, files: Any = None) -> _Response:
        self.calls.append({"url": url, "data": data, "files": files})
        return self.response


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

    def test_a_table_over_the_published_cell_limit_is_refused(self, harness):
        refusal = harness.table_refusal(_oversized_table())

        assert refusal is not None
        assert "grid cells" in refusal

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


class TestRemoteMode:
    def _parser(self) -> argparse.ArgumentParser:
        return argparse.ArgumentParser(prog="measure_batch_ceiling.py")

    def _namespace(self, **overrides: Any) -> argparse.Namespace:
        base = {"remote": False, "base_url": None}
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
        monkeypatch.setattr(harness, "remote_sample", lambda client: sample)

        asyncio.run(harness.main())

        # One round of two slots, sampled against the deployment, not in process.
        assert len(sampled) == 2
        assert sampled[0] == sampled[1]
        document = json.loads(output.read_text(encoding="utf-8"))
        assert document["mode"] == "remote"
        assert document["base_url"] == "https://toolbox.example.net"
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
