"""Unit tests for the sidecar runtime smoke test runner and CI workflow (#92)."""

from __future__ import annotations

import base64
import io
import json
import urllib.error
import wave
from pathlib import Path
from typing import Any

import pytest
import yaml
from scripts import smoke_sidecar as smoke

REPO_ROOT = Path(__file__).resolve().parents[2]
WORKFLOW_PATH = REPO_ROOT / ".github" / "workflows" / "sidecars.yml"


def _valid_wav_bytes() -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(22050)
        wf.writeframes(b"\x00\x00" * 160)
    return buf.getvalue()


def _json_resp(
    payload: Any, status: int = 200, headers: dict[str, str] | None = None
) -> smoke.HttpResponse:
    return smoke.HttpResponse(
        status=status,
        headers={"content-type": "application/json", **(headers or {})},
        body=json.dumps(payload).encode("utf-8"),
    )


def test_every_workflow_sidecar_has_a_smoke_spec_and_smoke_runs_before_publish() -> None:
    workflow = yaml.safe_load(WORKFLOW_PATH.read_text(encoding="utf-8"))
    job = workflow["jobs"]["publish"]
    matrix_names = {entry["name"] for entry in job["strategy"]["matrix"]["sidecar"]}
    assert matrix_names == set(smoke.SIDECAR_SPECS)

    step_names = [step["name"] for step in job["steps"]]
    build_idx = step_names.index("Build image for smoke test")
    smoke_idx = step_names.index("Run runtime smoke test")
    publish_idx = step_names.index("Publish verified image")
    assert build_idx < smoke_idx < publish_idx
    assert job["steps"][build_idx]["with"]["load"] is True
    assert job["steps"][build_idx]["with"]["push"] is False
    assert job["steps"][publish_idx]["if"] == "env.PUSH == 'true'"
    assert job["steps"][publish_idx]["with"]["push"] is True


def test_smoke_fixtures_exist_and_have_valid_headers() -> None:
    for path in smoke.FIXTURE_PATHS:
        assert path.is_file(), f"missing smoke fixture: {path}"
        assert path.stat().st_size > 0, f"empty smoke fixture: {path}"

    assert smoke.SAMPLE_PDF.read_bytes().startswith(b"%PDF-")
    for png in (smoke.FORMULA_PNG, smoke.PAGE_TEXT_PNG, smoke.SCORE_PNG):
        assert png.read_bytes().startswith(b"\x89PNG\r\n\x1a\n")
    ast = json.loads(smoke.PDF_UA_SMOKE_AST.read_text(encoding="utf-8"))
    assert "pandoc-api-version" in ast and "blocks" in ast


def test_encode_multipart_includes_fields_and_files() -> None:
    body, content_type = smoke.encode_multipart(
        fields={"profile": "ua1"},
        files={"file": ("sample.pdf", b"%PDF-1.7", "application/pdf")},
    )
    assert content_type.startswith("multipart/form-data; boundary=")
    assert b'name="profile"' in body
    assert b"ua1" in body
    assert b'name="file"; filename="sample.pdf"' in body
    assert b"Content-Type: application/pdf" in body
    assert b"%PDF-1.7" in body


def test_wait_for_health_retries_transient_errors_then_succeeds() -> None:
    attempts = 0

    def fake_request(method: str, url: str, **kwargs: Any) -> smoke.HttpResponse:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise urllib.error.URLError("connection refused")
        if attempts == 2:
            return _json_resp({"detail": "loading"}, status=503)
        return _json_resp({"status": "ok"}, status=200)

    smoke.wait_for_health(
        "http://127.0.0.1:5000",
        "/health",
        timeout_seconds=5.0,
        poll_interval_seconds=0.01,
        request=fake_request,
    )
    assert attempts == 3


def test_wait_for_health_raises_on_timeout() -> None:
    def always_unready(method: str, url: str, **kwargs: Any) -> smoke.HttpResponse:
        return _json_resp({"detail": "still loading"}, status=503)

    with pytest.raises(smoke.SmokeCheckError, match="did not become healthy"):
        smoke.wait_for_health(
            "http://127.0.0.1:5000",
            "/health",
            timeout_seconds=0.05,
            poll_interval_seconds=0.01,
            request=always_unready,
        )


def test_cli_print_port_returns_configured_port(capsys: pytest.CaptureFixture[str]) -> None:
    for name, spec in smoke.SIDECAR_SPECS.items():
        rc = smoke.main(["--sidecar", name, "--print-port"])
        assert rc == 0
        assert capsys.readouterr().out.strip() == str(spec.port)


def _fake_router(responses: dict[tuple[str, str], smoke.HttpResponse | list[smoke.HttpResponse]]):
    queues = {
        k: (list(v) if isinstance(v, list) else [v]) for k, v in responses.items()
    }

    def request(method: str, url: str, **kwargs: Any) -> smoke.HttpResponse:
        path = url.split("127.0.0.1:9999", 1)[1]
        key = (method, path.split("?", 1)[0])
        queue = queues.get(key)
        assert queue, f"unexpected request: {method} {url}"
        return queue.pop(0) if len(queue) > 1 else queue[0]

    return request


@pytest.mark.parametrize(
    ("sidecar", "responses", "expected_fragment"),
    [
        (
            "pdf-ua-render",
            {
                ("GET", "/health"): _json_resp({"status": "ok"}),
                ("GET", "/version"): _json_resp({"version": "1.1.0", "pandoc": "3.6.4"}),
                ("POST", "/render"): smoke.HttpResponse(
                    200,
                    {"content-type": "application/pdf", "x-pdf-standard": "ua-1"},
                    b"%PDF-1.7\n" + b"0" * 600,
                ),
                ("POST", "/render/docx"): smoke.HttpResponse(
                    200,
                    {
                        "content-type": (
                            "application/vnd.openxmlformats-officedocument"
                            ".wordprocessingml.document"
                        )
                    },
                    b"PK\x03\x04" + b"0" * 600,
                ),
            },
            "pandoc=3.6.4",
        ),
        (
            "verapdf-validate",
            {
                ("GET", "/health"): _json_resp({"status": "ok"}),
                ("GET", "/version"): _json_resp({"version": "1.0.0", "verapdf": "1.28.2"}),
                ("POST", "/validate"): _json_resp(
                    {
                        "profile": "ua1",
                        "compliant": False,
                        "summary": {"failed_rules": 5},
                        "failures": [{"clause": "7.1"}],
                    }
                ),
            },
            "verapdf=1.28.2",
        ),
        (
            "math-speech",
            {
                ("GET", "/health"): _json_resp({"status": "ok"}),
                ("GET", "/version"): _json_resp({"mathjax": "3.2.2", "mathcat": "0.6.4 (wasm)"}),
                ("POST", "/convert"): _json_resp(
                    {"mathml": "<math><mfrac><mi>a</mi><mi>b</mi></mfrac></math>"}
                ),
                ("POST", "/speak"): _json_resp(
                    {"mathml": "<math/>", "speech": "a sobre b", "braille": "⠁⠲⠃"}
                ),
            },
            "a sobre b",
        ),
        (
            "rapidocr-orient",
            {
                ("GET", "/health"): _json_resp({"status": "ok"}),
                ("GET", "/version"): _json_resp({"version": "1.0.0", "engine_version": "1.3.0"}),
                ("POST", "/orient"): _json_resp(
                    {
                        "angle": 0,
                        "confidence": 0.95,
                        "stage": "stage1_upright",
                        "image_base64": base64.b64encode(b"\x89PNG").decode("ascii"),
                    }
                ),
            },
            "angle=0",
        ),
        (
            "rapid-latex-ocr",
            {
                ("GET", "/health"): _json_resp({"status": "ok"}),
                ("GET", "/version"): _json_resp({"version": "0.1.0", "rapid_latex_ocr": "0.1.1"}),
                ("POST", "/predict"): _json_resp({"latex": "x + 1 = y", "bbox": [0, 0, 320, 96]}),
            },
            "x + 1 = y",
        ),
        (
            "pp-formulanet",
            {
                ("GET", "/health"): _json_resp({"status": "ok"}),
                ("GET", "/version"): _json_resp(
                    {
                        "version": "0.1.0",
                        "paddleocr": "3.0.0",
                        "paddlepaddle": "3.0.0",
                        "ftfy": "6.3.1",
                        "tokenizers": "0.21.0",
                    }
                ),
                ("POST", "/predict"): _json_resp({"latex": "x + 1 = y", "bbox": [0, 0, 320, 96]}),
            },
            "x + 1 = y",
        ),
        (
            "audiveris-serve",
            {
                ("GET", "/health"): _json_resp({"status": "ok"}),
                ("GET", "/version"): _json_resp({"version": "5.11.0", "audiveris": "5.11.0"}),
                ("POST", "/convert"): _json_resp(
                    {
                        "format": "musicxml",
                        "notation": (
                            "<score-partwise version='4.0'><part id='P1'/></score-partwise>"
                        ),
                    }
                ),
            },
            "audiveris=5.11.0",
        ),
        (
            "nougat",
            {
                ("GET", "/health"): _json_resp({"status": "ok", "healthy": True}),
                ("GET", "/version"): _json_resp({"version": "0.1.17", "torch_version": "2.4.0"}),
                ("POST", "/predict"): _json_resp(
                    {
                        "num_pages": 1,
                        "pages": [{"page_number": 1, "text": "x + 1 = y"}],
                        "text": "x + 1 = y",
                    }
                ),
            },
            "nougat=0.1.17",
        ),
        (
            "mineru",
            {
                ("GET", "/v1/health"): _json_resp({"status": "ok"}),
                ("POST", "/v1/file_parse"): _json_resp({"task_id": "job-1"}, status=202),
                ("GET", "/v1/tasks/job-1/result"): _json_resp(
                    {
                        "status": "completed",
                        "files": [
                            {
                                "status": "completed",
                                "output_files": {"middle_json": {"file_id": "mid-1"}},
                            }
                        ],
                    }
                ),
                ("GET", "/v1/files/mid-1/content"): _json_resp({"pdf_info": [{"page_idx": 0}]}),
            },
            "pages=1",
        ),
        (
            "piper-tts",
            {
                ("GET", "/health"): _json_resp({"status": "ok"}),
                ("GET", "/version"): _json_resp(
                    {"version": "1.2.0", "piper": "1.3.0", "engine": "piper-onnx"}
                ),
                ("POST", "/synthesize"): smoke.HttpResponse(
                    200,
                    {"content-type": "audio/wav", "x-piper-version": "1.3.0"},
                    _valid_wav_bytes(),
                ),
            },
            "piper=1.3.0",
        ),
    ],
)
def test_every_sidecar_smoke_check_passes_on_valid_response(
    sidecar: str,
    responses: dict[tuple[str, str], smoke.HttpResponse | list[smoke.HttpResponse]],
    expected_fragment: str,
) -> None:
    summary = smoke.run_smoke(
        sidecar,
        "http://127.0.0.1:9999",
        ready_timeout=1.0,
        request_timeout=5.0,
        request=_fake_router(responses),
    )
    assert expected_fragment in summary


def test_smoke_check_fails_when_sidecar_returns_error_or_empty_output() -> None:
    # Simulates the #86 pp-formulanet bug: /health and /version succeed, /predict returns 500.
    broken_pp = _fake_router(
        {
            ("GET", "/health"): _json_resp({"status": "ok"}),
            ("GET", "/version"): _json_resp(
                {
                    "version": "0.1.0",
                    "paddleocr": "3.0.0",
                    "paddlepaddle": "3.0.0",
                    "ftfy": "6.3.1",
                    "tokenizers": "0.21.0",
                }
            ),
            ("POST", "/predict"): _json_resp({"detail": "No module named 'ftfy'"}, status=500),
        }
    )
    with pytest.raises(smoke.SmokeCheckError, match="expected HTTP 200, got 500"):
        smoke.run_smoke("pp-formulanet", "http://127.0.0.1:9999", request=broken_pp)

    # Empty LaTeX from rapid-latex-ocr fails smoke.
    empty_latex = _fake_router(
        {
            ("GET", "/health"): _json_resp({"status": "ok"}),
            ("GET", "/version"): _json_resp({"rapid_latex_ocr": "0.1.1"}),
            ("POST", "/predict"): _json_resp({"latex": "   ", "bbox": [0, 0, 10, 10]}),
        }
    )
    with pytest.raises(smoke.SmokeCheckError, match="non-empty string field 'latex'"):
        smoke.run_smoke("rapid-latex-ocr", "http://127.0.0.1:9999", request=empty_latex)

    # Invalid WAV from piper-tts fails smoke.
    broken_wav = _fake_router(
        {
            ("GET", "/health"): _json_resp({"status": "ok"}),
            ("GET", "/version"): _json_resp({"piper": "1.3.0", "engine": "piper-onnx"}),
            ("POST", "/synthesize"): smoke.HttpResponse(
                200,
                {"content-type": "audio/wav", "x-piper-version": "1.3.0"},
                b"not-a-wav",
            ),
        }
    )
    with pytest.raises(smoke.SmokeCheckError, match="invalid WAV"):
        smoke.run_smoke("piper-tts", "http://127.0.0.1:9999", request=broken_wav)
