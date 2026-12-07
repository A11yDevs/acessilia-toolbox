"""Command-line interface behavior."""

from __future__ import annotations

import json
from pathlib import Path

import fitz
import pytest
from tests.fixtures.cli import run
from tests.fixtures.cli import workspace as workspace

from acessilia_toolbox import cli


def test_lists_capabilities(workspace: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert run(workspace, "capabilities") == cli.EXIT_OK

    output = capsys.readouterr().out
    assert "document.structure.extract@1" in output
    assert "providers: docling" in output


def test_lists_capabilities_as_json(
    workspace: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert run(workspace, "capabilities", "--json") == cli.EXIT_OK

    [manifest] = json.loads(capsys.readouterr().out)
    assert manifest["id"] == "document.structure.extract"


def test_lists_providers_without_leaking_credentials(
    workspace: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert run(workspace, "providers", "--json") == cli.EXIT_OK

    output = capsys.readouterr().out
    assert "SUPERSECRET" not in output
    assert json.loads(output)[0]["config"]["secret_key"] == "***"


def test_probes_provider_health(workspace: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert run(workspace, "providers", "--health") == cli.EXIT_OK

    assert "status: healthy" in capsys.readouterr().out


def test_executes_and_writes_the_document(
    workspace: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    output = workspace / "result.json"
    code = run(
        workspace,
        "execute",
        "document.structure.extract",
        str(workspace / "sample.pdf"),
        "-o",
        str(output),
    )

    assert code == cli.EXIT_OK
    document = json.loads(output.read_text(encoding="utf-8"))
    assert document["$schema"] == "urn:a11y-devs:schema:processing-manifest:1.1.0"
    assert "via docling" in capsys.readouterr().out


def test_default_output_path_sits_next_to_the_document(workspace: Path) -> None:
    run(workspace, "execute", "document.structure.extract", str(workspace / "sample.pdf"))

    assert (workspace / "sample.structured-document.json").is_file()


def test_provenance_goes_to_stderr(
    workspace: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    run(
        workspace,
        "execute",
        "document.structure.extract",
        str(workspace / "sample.pdf"),
        "--provenance",
    )

    provenance = json.loads(capsys.readouterr().err)
    assert provenance["provider"] == "docling"
    assert provenance["capability"] == "document.structure.extract"


def test_missing_document_is_reported(
    workspace: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code = run(workspace, "execute", "document.structure.extract", str(workspace / "no.pdf"))

    assert code == cli.EXIT_USAGE
    assert "file not found" in capsys.readouterr().err


def test_unknown_capability_is_reported(
    workspace: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code = run(workspace, "execute", "speech.synthesize", str(workspace / "sample.pdf"))

    assert code == cli.EXIT_ERROR
    assert "capability_not_found" in capsys.readouterr().err


def test_malformed_parameters_are_reported(
    workspace: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code = run(
        workspace,
        "execute",
        "document.structure.extract",
        str(workspace / "sample.pdf"),
        "--parameters",
        "not-json",
    )

    assert code == cli.EXIT_ERROR
    assert "invalid_input" in capsys.readouterr().err


def test_media_type_is_derived_from_the_extension(workspace: Path) -> None:
    assert cli._media_type(Path("a.pdf")) == "application/pdf"
    assert cli._media_type(Path("a.png")) == "image/png"
    assert cli._media_type(Path("a.unknown")) == "application/octet-stream"


PROJECT_ROOT = Path(__file__).resolve().parents[2]


def test_by_reference_outputs_are_saved_next_to_the_document(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """pdf.render@2 is the default and stores its PNG by reference: the CLI
    needs no artifact storage and writes the PNG beside the JSON document."""
    doc = fitz.open()
    doc.new_page(width=200, height=100)
    (tmp_path / "sample.pdf").write_bytes(doc.tobytes())
    doc.close()

    code = cli.main(
        [
            "--capabilities-dir",
            str(PROJECT_ROOT / "capabilities"),
            "--providers-config",
            str(PROJECT_ROOT / "providers-config.yaml"),
            "execute",
            "pdf.render",
            str(tmp_path / "sample.pdf"),
            "--parameters",
            '{"dpi": 72}',
        ]
    )

    assert code == cli.EXIT_OK
    document = json.loads((tmp_path / "sample.structured-document.json").read_text("utf-8"))
    png = tmp_path / "sample.page-1.png"
    assert png.read_bytes().startswith(b"\x89PNG")
    assert (document["width_px"], document["height_px"]) == (200, 100)
    assert str(png) in capsys.readouterr().out
