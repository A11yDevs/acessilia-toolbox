"""The sidecar's optional draft diagnosis is bounded and fails closed."""

from __future__ import annotations

import importlib.util
import io
import json
import re
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

SERVER = Path(__file__).resolve().parents[2] / "docker" / "pdf-ua-render" / "server.py"


@pytest.fixture(scope="module")
def server() -> Any:
    spec = importlib.util.spec_from_file_location("pdf_ua_diagnostics_server", SERVER)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def math(value: str) -> dict[str, Any]:
    return {"t": "Math", "c": [{"t": "InlineMath"}, value]}


AST = {
    "pandoc-api-version": [1, 23, 1],
    "meta": {},
    "blocks": [
        {"t": "Para", "c": [math("x"), {"t": "Span", "c": [["", [], []], [math("y")]]}]},
        {"t": "BlockQuote", "c": [{"t": "Para", "c": [math("z")]}]},
    ],
}


def test_marking_follows_document_order_without_mutating_the_ast(server: Any) -> None:
    marked, count = server._marked_math(AST, "nonce")
    assert count == 3
    assert marked["blocks"][0]["c"][0] == {
        "t": "RawInline", "c": ["latex", r"\typeout{ACESSILIA-MATH-nonce-S-0}"]
    }
    assert marked["blocks"][1]["c"][0]["c"][0]["c"][1].endswith("-S-2}")
    assert AST["blocks"][0]["c"][0] == math("x")


def test_only_complete_unambiguous_undefined_command_errors_are_reported(server: Any) -> None:
    log = """ACESSILIA-MATH-nonce-S-0
ACESSILIA-MATH-nonce-E-0
ACESSILIA-MATH-nonce-S-1
! Undefined control sequence.
l.3 \\bad
ACESSILIA-MATH-nonce-E-1
ACESSILIA-MATH-nonce-S-2
! Undefined control sequence.
ACESSILIA-MATH-nonce-E-2
"""
    assert server._refused_math(log, "nonce", 3) == [1, 2]
    for broken in (
        log.replace("-E-2", "-E-1"),
        log.replace("! Undefined control sequence.", "! Missing $ inserted.", 1),
        "! Undefined control sequence.\n" + log,
        log.replace("-S-2", "-S-9"),
        log.replace("ACESSILIA-MATH-nonce-E-0", ""),
    ):
        assert server._refused_math(broken, "nonce", 3) == []


def test_diagnostic_compilation_is_draft_only_and_bounded(
    server: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = []

    def run(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        calls.append((command, kwargs))
        if command[0] == "pandoc":
            marked = json.loads(kwargs["input"])
            nonce = re.search(r"ACESSILIA-MATH-([a-f0-9]+)-S-0", json.dumps(marked))[1]
            (tmp_path / "math-diagnostics.tex").write_text("tex")
            monkeypatch.setattr(server, "_test_nonce", nonce, raising=False)
            return subprocess.CompletedProcess(command, 0)
        nonce = server._test_nonce
        lines = []
        for index in range(3):
            lines.append(f"ACESSILIA-MATH-{nonce}-S-{index}")
            if index in (0, 2):
                lines.append("! Undefined control sequence.")
            lines.append(f"ACESSILIA-MATH-{nonce}-E-{index}")
        (tmp_path / "math-diagnostics.log").write_text("\n".join(lines))
        return subprocess.CompletedProcess(command, 1)

    monkeypatch.setattr(server.subprocess, "run", run)
    assert server._diagnose_math(AST, "pt-BR", tmp_path, server.monotonic() + 100) == [0, 2]
    assert len(calls) == 2
    assert "-draftmode" in calls[1][0] and "-no-shell-escape" in calls[1][0]
    assert "-halt-on-error" not in calls[1][0]
    assert all(0 < call[1]["timeout"] <= 30 for call in calls)
    assert all(call[1]["env"]["shell_escape"] == "f" for call in calls)


def test_one_formula_skips_the_diagnostic_compilation(
    server: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        server.subprocess,
        "run",
        lambda *args, **kwargs: pytest.fail("one formula cannot benefit from diagnosis"),
    )
    single_formula = {
        "pandoc-api-version": [1, 23, 1],
        "meta": {},
        "blocks": [{"t": "Para", "c": [math("x")]}],
    }

    assert server._diagnose_math(
        single_formula, "pt-BR", tmp_path, server.monotonic() + 30
    ) == []


def test_diagnostics_are_optional_and_timeout_keeps_original_error(
    server: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = []

    def run(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        calls.append(command)
        if len(calls) > 1:
            raise subprocess.TimeoutExpired(command, kwargs["timeout"])
        return subprocess.CompletedProcess(command, 1, b"", b"! Undefined control sequence.")

    monkeypatch.setattr(server, "_missing_components", lambda: [])
    monkeypatch.setattr(server.subprocess, "run", run)

    def upload() -> SimpleNamespace:
        return SimpleNamespace(file=io.BytesIO(json.dumps(AST).encode()))

    with pytest.raises(server.HTTPException) as failure:
        server.render(upload(), "pt-BR", False)
    assert failure.value.status_code == 422 and len(calls) == 1
    calls.clear()
    with pytest.raises(server.HTTPException) as failure:
        server.render(upload(), "pt-BR", True, 600, 180, 2)
    assert failure.value.status_code == 422 and len(calls) == 2


def test_render_returns_indices_only_when_requested_and_available(
    server: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(server, "_missing_components", lambda: [])
    monkeypatch.setattr(
        server.subprocess,
        "run",
        lambda *args, **kwargs: subprocess.CompletedProcess(
            args, 1, b"", b"! Undefined control sequence."
        ),
    )
    monkeypatch.setattr(server, "_diagnose_math", lambda *args: [0, 2])
    upload = SimpleNamespace(file=io.BytesIO(json.dumps(AST).encode()))
    response = server.render(upload, "pt-BR", True, 600, 180, 2)
    assert response.status_code == 422
    body = json.loads(response.body)
    assert body["refused_math_indices"] == [0, 2]
    assert body["refused_math_indices_complete"] is True
    assert body["rejection"] == "undefined_command"


def test_macro_definitions_make_the_diagnostic_incomplete(
    server: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    macro_ast = {
        "pandoc-api-version": [1, 23, 1],
        "meta": {},
        "blocks": [{
            "t": "Para",
            "c": [math("x"), math(r'\global\mathchardef\local="0131 \bad')],
        }],
    }
    monkeypatch.setattr(server, "_missing_components", lambda: [])
    monkeypatch.setattr(
        server.subprocess,
        "run",
        lambda *args, **kwargs: subprocess.CompletedProcess(
            args, 1, b"", b"! Undefined control sequence."
        ),
    )
    monkeypatch.setattr(server, "_diagnose_math", lambda *args: [1])
    upload = SimpleNamespace(file=io.BytesIO(json.dumps(macro_ast).encode()))

    response = server.render(upload, "pt-BR", True, 600, 180, 2)

    body = json.loads(response.body)
    assert body["refused_math_indices"] == [1]
    assert body["refused_math_indices_complete"] is False


def test_unrelated_formula_definition_does_not_make_diagnosis_incomplete(
    server: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    macro_ast = {
        "pandoc-api-version": [1, 23, 1],
        "meta": {},
        "blocks": [{
            "t": "Para",
            "c": [math(r'\global\mathchardef\local="0131'), math(r"\bad")],
        }],
    }
    monkeypatch.setattr(server, "_missing_components", lambda: [])
    monkeypatch.setattr(
        server.subprocess,
        "run",
        lambda *args, **kwargs: subprocess.CompletedProcess(
            args, 1, b"", b"! Undefined control sequence."
        ),
    )
    monkeypatch.setattr(server, "_diagnose_math", lambda *args: [1])
    upload = SimpleNamespace(file=io.BytesIO(json.dumps(macro_ast).encode()))

    response = server.render(upload, "pt-BR", True, 600, 180, 2)

    assert json.loads(response.body)["refused_math_indices_complete"] is True


def test_diagnostics_spend_only_time_outside_recovery_slots(
    server: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(server, "monotonic", lambda: 112.0)
    # 570 - 12 = 558 seconds, leaving 3 renders of 180 and 18 seconds of slack.
    assert server._diagnostic_deadline(100, 200, 570, 180, 3) == 128
    assert server._diagnostic_deadline(100, 200, 570, 180, 2) == 200
    assert server._diagnostic_deadline(100, 120, 570, 180, 3) == 120
    assert server._diagnostic_deadline(100, 200, 552, 180, 3) is None
    assert server._diagnostic_deadline(100, 200, 552, 180, 2) == 200
    assert server._diagnostic_deadline(100, 200, 100, 180, 2) is None
    # A single remaining render cannot consume the diagnosis in MathRecovery.
    assert server._diagnostic_deadline(100, 200, 300, 180, 2) is None
    assert server._diagnostic_deadline(100, 110, 570, 180, 3) is None

    # At 59 seconds elapsed, two authorized 180-second renders still fit in
    # the 541 seconds left, even though a third time slot does not.
    monkeypatch.setattr(server, "monotonic", lambda: 159.0)
    assert server._diagnostic_deadline(100, 500, 600, 180, 2) == 278
    assert server._diagnostic_deadline(100, 500, 600, 180, 3) is None
    for seconds, timeout, attempts in (
        (None, 180, 2),
        (570, None, 2),
        (0, 180, 2),
        (570, 0, 2),
        (float("inf"), 180, 2),
        (570, 180, None),
        (570, 180, 1),
    ):
        assert server._diagnostic_deadline(100, 200, seconds, timeout, attempts) is None


def test_diagnostic_deadline_respects_the_current_http_request_timeout(
    server: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(server, "monotonic", lambda: 9.0)

    # The original render used 9 of the caller's 10 seconds; diagnosis gets no
    # time beyond the 2-second response margin.
    assert server._diagnostic_deadline(0, 150, 600, 10, 2) is None
    assert server._diagnostic_deadline(0, 150, 600, 20, 2) == 18


def test_missing_budget_never_starts_a_draft(server: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(server, "_missing_components", lambda: [])
    monkeypatch.setattr(
        server.subprocess,
        "run",
        lambda *args, **kwargs: subprocess.CompletedProcess(
            args, 1, b"", b"! Undefined control sequence."
        ),
    )
    monkeypatch.setattr(server, "_diagnose_math", lambda *args: pytest.fail("unexpected draft"))
    upload = SimpleNamespace(file=io.BytesIO(json.dumps(AST).encode()))
    with pytest.raises(server.HTTPException) as failure:
        server.render(upload, "pt-BR", True)
    assert failure.value.status_code == 422
