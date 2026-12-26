"""Unit tests for the sidecar runtime smoke test runner and CI workflow (#92)."""

from __future__ import annotations

import base64
import io
import json
import urllib.error
import urllib.parse
import wave
import zipfile
from email.message import Message
from pathlib import Path
from typing import Any

import pytest
import yaml
from scripts import smoke_sidecar as smoke

REPO_ROOT = Path(__file__).resolve().parents[2]
WORKFLOW_PATH = REPO_ROOT / ".github" / "workflows" / "sidecars.yml"


def _valid_mp3_response(
    *, cut: int = 0, extra: bytes = b"", seconds: str = "0.250"
) -> smoke.HttpResponse:
    """Ten 64 kbit/s MPEG-2 Layer III frames at 22,050 Hz: 208 bytes and 26 ms each."""
    body = (b"\xff\xf3\x80\xc4" + bytes(204)) * 10 + extra
    return smoke.HttpResponse(
        200,
        {"content-type": "audio/mpeg", "x-audio-duration-seconds": seconds},
        body[: len(body) - cut],
    )


def _paused_mp3(silence: str, frames: int) -> smoke.HttpResponse:
    body = (b"\xff\xf3\x80\xc4" + bytes(204)) * frames
    headers = {"content-type": "audio/mpeg", "x-sentence-silence-seconds": silence}
    return smoke.HttpResponse(200, headers, body)


def _valid_wav_bytes() -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(22050)
        wf.writeframes(b"\x00\x00" * 160)
    return buf.getvalue()


def _valid_docx_bytes(*, include_document: bool = True) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", "<Types/>")
        if include_document:
            zf.writestr("word/document.xml", "<w:document><w:body/></w:document>")
    return buf.getvalue()


def _json_resp(
    payload: Any, status: int = 200, headers: dict[str, str] | None = None
) -> smoke.HttpResponse:
    return smoke.HttpResponse(
        status=status,
        headers={"content-type": "application/json", **(headers or {})},
        body=json.dumps(payload).encode("utf-8"),
    )


def test_workflow_matrix_paths_and_verified_image_publish_order() -> None:
    workflow = yaml.safe_load(WORKFLOW_PATH.read_text(encoding="utf-8"))
    # PyYAML 1.1 parses bare `on:` as boolean True.
    triggers = workflow.get("on") or workflow[True]
    pr_paths = set(triggers["pull_request"]["paths"])
    assert {
        "docker/**",
        "scripts/smoke_sidecar.py",
        "tests/fixtures/sidecar-smoke/**",
        ".github/workflows/sidecars.yml",
    }.issubset(pr_paths)

    job = workflow["jobs"]["publish"]
    matrix_names = {entry["name"] for entry in job["strategy"]["matrix"]["sidecar"]}
    assert matrix_names == set(smoke.SIDECAR_SPECS)

    steps = job["steps"]
    by_name = {step["name"]: idx for idx, step in enumerate(steps)}
    build_idx = by_name["Build image for smoke test"]
    smoke_idx = by_name["Run runtime smoke test"]
    publish_idx = by_name["Publish verified image"]
    cleanup_idx = by_name["Clean up local smoke image"]
    cache_idx = by_name["Export build cache"]
    summary_idx = by_name["Show immutable image reference"]
    assert build_idx < smoke_idx < publish_idx < cleanup_idx < cache_idx < summary_idx

    build_step = steps[build_idx]
    smoke_step = steps[smoke_idx]
    publish_step = steps[publish_idx]
    cleanup_step = steps[cleanup_idx]
    cache_step = steps[cache_idx]

    # Build loads locally without pushing.
    assert build_step["with"]["load"] is True
    assert build_step["with"]["push"] is False

    # Smoke runs against the inspected IMAGE_ID with --pull=never and keeps it for publish.
    assert smoke_step["id"] == "smoke"
    assert "--pull=never" in smoke_step["run"]
    assert "image_id=" in smoke_step["run"]
    assert "docker rmi" not in smoke_step["run"]

    # Publish pushes the exact smoke-tested IMAGE_ID (never a second build-push-action).
    assert publish_step["if"] == "env.PUSH == 'true'"
    assert "uses" not in publish_step
    assert publish_step["env"]["IMAGE_ID"] == "${{ steps.smoke.outputs.image_id }}"
    assert "docker tag" in publish_step["run"]
    assert "docker push" in publish_step["run"]
    assert "digest=" in publish_step["run"]

    # Cleanup runs always after publish; buildcache export never pushes image tags.
    assert cleanup_step["if"] == "always()"
    assert "docker rmi" in cleanup_step["run"]
    assert cache_step["if"] == "env.PUSH == 'true'"
    assert cache_step["with"]["push"] is False
    assert cache_step["with"]["outputs"] == "type=cacheonly"


def test_smoke_fixtures_exist_and_have_valid_headers() -> None:
    for path in smoke.FIXTURE_PATHS:
        assert path.is_file(), f"missing smoke fixture: {path}"
        assert path.stat().st_size > 0, f"empty smoke fixture: {path}"

    assert smoke.SAMPLE_PDF.read_bytes().startswith(b"%PDF-")
    for png in (smoke.FORMULA_PNG, smoke.PAGE_TEXT_PNG, smoke.SCORE_PNG):
        assert smoke._validate_image(png.read_bytes(), png.name).startswith("png ")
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


def test_real_http_request_handles_success_http_error_and_transport_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[tuple[str, str, bytes | None, dict[str, str], float]] = []

    class FakeUrlopenResponse:
        def __init__(self, status: int, headers: dict[str, str], body: bytes) -> None:
            self.status = status
            self.headers = headers
            self._body = body

        def read(self) -> bytes:
            return self._body

        def __enter__(self) -> FakeUrlopenResponse:
            return self

        def __exit__(self, *args: object) -> None:
            return None

    def fake_urlopen(req: Any, timeout: float = 0.0) -> FakeUrlopenResponse:
        seen.append((req.get_method(), req.full_url, req.data, dict(req.header_items()), timeout))
        if req.full_url.endswith("/ok"):
            return FakeUrlopenResponse(
                200,
                {"Content-Type": "application/json", "X-Custom-Header": "present"},
                json.dumps({"status": "ok"}).encode("utf-8"),
            )
        hdrs = Message()
        hdrs["Content-Type"] = "application/json"
        hdrs["X-Error-Code"] = "boom"
        raise urllib.error.HTTPError(
            req.full_url,
            500,
            "Internal Server Error",
            hdrs,
            io.BytesIO(json.dumps({"detail": "boom"}).encode("utf-8")),
        )

    monkeypatch.setattr(smoke.urllib.request, "urlopen", fake_urlopen)

    ok = smoke.http_request(
        "POST",
        "http://127.0.0.1:5009/ok",
        body=b"{}",
        headers={"Content-Type": "application/json"},
        timeout=5.0,
    )
    assert ok.status == 200
    assert ok.header("x-custom-header") == "present"
    assert ok.json() == {"status": "ok"}
    assert seen[0][0] == "POST"
    assert seen[0][2] == b"{}"
    assert seen[0][4] == 5.0

    err = smoke.http_request("GET", "http://127.0.0.1:5009/fail", timeout=3.0)
    assert err.status == 500
    assert err.header("x-error-code") == "boom"
    assert err.json() == {"detail": "boom"}

    # Transport errors during check execution surface as SmokeCheckError, not raw URLError.
    def drop_after_health(method: str, url: str, **kwargs: Any) -> smoke.HttpResponse:
        if url.endswith("/health"):
            return _json_resp({"status": "ok"})
        raise urllib.error.URLError("connection reset by peer")

    with pytest.raises(smoke.SmokeCheckError, match="transport error"):
        smoke.run_smoke("math-speech", "http://127.0.0.1:9999", request=drop_after_health)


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


def _fake_router(
    responses: dict[tuple[str, str], smoke.HttpResponse | list[smoke.HttpResponse]],
    seen_urls: list[tuple[str, str]] | None = None,
):
    queues = {k: (list(v) if isinstance(v, list) else [v]) for k, v in responses.items()}

    def request(method: str, url: str, **kwargs: Any) -> smoke.HttpResponse:
        if seen_urls is not None:
            seen_urls.append((method, url))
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
                    _valid_docx_bytes(),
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
                    {
                        "mathml": "<math/>",
                        "language": "pt-BR",
                        "braille_code": "CMU",
                        "speech": "a sobre b",
                        "braille": "⠁⠲⠃",
                    }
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
                        "image_base64": base64.b64encode(smoke.PAGE_TEXT_PNG.read_bytes()).decode(
                            "ascii"
                        ),
                    }
                ),
            },
            "png 640x320",
        ),
        (
            "rapid-latex-ocr",
            {
                ("GET", "/health"): _json_resp({"status": "ok"}),
                ("GET", "/version"): _json_resp(
                    {"version": "0.1.0", "rapid_latex_ocr": "0.1.1", "tokenizers": "0.23.3"}
                ),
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
                ("GET", "/v1/tasks/job-1/result"): [
                    _json_resp({"task_id": "job-1"}, status=202),
                    _json_resp(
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
                ],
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
                ("POST", "/synthesize"): [
                    smoke.HttpResponse(
                        200,
                        {"content-type": "audio/wav", "x-piper-version": "1.3.0"},
                        _valid_wav_bytes(),
                    ),
                    _valid_mp3_response(),
                    _paused_mp3("0.0", 40),
                    _paused_mp3("4.0", 195),
                ],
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
    seen: list[tuple[str, str]] = []
    summary = smoke.run_smoke(
        sidecar,
        "http://127.0.0.1:9999",
        ready_timeout=1.0,
        request_timeout=5.0,
        request=_fake_router(responses, seen_urls=seen),
    )
    assert expected_fragment in summary
    if sidecar == "mineru":
        parse_url = next(url for method, url in seen if method == "POST")
        qs = urllib.parse.parse_qs(urllib.parse.urlparse(parse_url).query)
        assert qs["tier"] == ["basic"]
        assert qs["ocr_mode"] == ["auto"]
        assert qs["output_formats"] == ["middle_json"]
        assert qs["response_format"] == ["json"]


def test_mineru_inline_middle_json_and_polling_error_paths() -> None:
    # Inline JSON string in content.middle_json succeeds without downloading /v1/files.
    inline_router = _fake_router(
        {
            ("GET", "/v1/health"): _json_resp({"status": "ok"}),
            ("POST", "/v1/file_parse"): _json_resp(
                {
                    "status": "completed",
                    "files": [
                        {
                            "status": "completed",
                            "content": {"middle_json": json.dumps({"pages": [{"page": 1}]})},
                        }
                    ],
                }
            ),
        }
    )
    assert "pages=1" in smoke.run_smoke("mineru", "http://127.0.0.1:9999", request=inline_router)

    # 202 without task_id fails cleanly.
    no_task = _fake_router(
        {
            ("GET", "/v1/health"): _json_resp({"status": "ok"}),
            ("POST", "/v1/file_parse"): _json_resp({}, status=202),
        }
    )
    with pytest.raises(smoke.SmokeCheckError, match="202 without task_id"):
        smoke.run_smoke("mineru", "http://127.0.0.1:9999", request=no_task)

    # 202 polling timeout fails cleanly.
    always_pending = _fake_router(
        {
            ("GET", "/v1/health"): _json_resp({"status": "ok"}),
            ("POST", "/v1/file_parse"): _json_resp({"task_id": "slow"}, status=202),
            ("GET", "/v1/tasks/slow/result"): _json_resp({"task_id": "slow"}, status=202),
        }
    )
    with pytest.raises(smoke.SmokeCheckError, match="timed out"):
        smoke.run_smoke(
            "mineru",
            "http://127.0.0.1:9999",
            request_timeout=0.05,
            request=always_pending,
        )


@pytest.mark.parametrize(
    ("sidecar", "responses", "error_pattern"),
    [
        # pdf-ua-render: corrupt ZIP starting with PK fails instead of passing prefix check.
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
                    200, {"content-type": "application/octet-stream"}, b"PK\x03\x04" + b"\x00" * 600
                ),
            },
            "invalid DOCX archive",
        ),
        # pdf-ua-render: valid ZIP missing word/document.xml fails.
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
                    {"content-type": "application/octet-stream"},
                    _valid_docx_bytes(include_document=False),
                ),
            },
            "missing OOXML members",
        ),
        # verapdf-validate: summary.failed_rules is None.
        (
            "verapdf-validate",
            {
                ("GET", "/health"): _json_resp({"status": "ok"}),
                ("GET", "/version"): _json_resp({"version": "1.0.0", "verapdf": "1.28.2"}),
                ("POST", "/validate"): _json_resp(
                    {
                        "profile": "ua1",
                        "compliant": False,
                        "summary": {"failed_rules": None},
                        "failures": [{"clause": "7.1"}],
                    }
                ),
            },
            "summary.failed_rules",
        ),
        # math-speech: wrong language or non-Portuguese speech.
        (
            "math-speech",
            {
                ("GET", "/health"): _json_resp({"status": "ok"}),
                ("GET", "/version"): _json_resp({"mathjax": "3.2.2", "mathcat": "0.6.4 (wasm)"}),
                ("POST", "/convert"): _json_resp(
                    {"mathml": "<math><mfrac><mi>a</mi><mi>b</mi></mfrac></math>"}
                ),
                ("POST", "/speak"): _json_resp(
                    {
                        "mathml": "<math/>",
                        "language": "pt-BR",
                        "braille_code": "CMU",
                        "speech": "a over b",
                        "braille": "⠁⠲⠃",
                    }
                ),
            },
            "pt-BR fraction speech",
        ),
        # math-speech: non-Braille string in braille field.
        (
            "math-speech",
            {
                ("GET", "/health"): _json_resp({"status": "ok"}),
                ("GET", "/version"): _json_resp({"mathjax": "3.2.2", "mathcat": "0.6.4 (wasm)"}),
                ("POST", "/convert"): _json_resp(
                    {"mathml": "<math><mfrac><mi>a</mi><mi>b</mi></mfrac></math>"}
                ),
                ("POST", "/speak"): _json_resp(
                    {
                        "mathml": "<math/>",
                        "language": "pt-BR",
                        "braille_code": "CMU",
                        "speech": "a sobre b",
                        "braille": "plain-ascii",
                    }
                ),
            },
            "Unicode Braille",
        ),
        # rapidocr-orient: truncated 4-byte PNG signature fails image validation.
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
            "not a recognized image",
        ),
        # pp-formulanet: /health ok, /predict 500 (missing ftfy scenario from #86).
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
                ("POST", "/predict"): _json_resp({"detail": "No module named 'ftfy'"}, status=500),
            },
            "expected HTTP 200, got 500",
        ),
        # rapid-latex-ocr: non-numeric bbox fails.
        (
            "rapid-latex-ocr",
            {
                ("GET", "/health"): _json_resp({"status": "ok"}),
                ("GET", "/version"): _json_resp(
                    {"rapid_latex_ocr": "0.1.1", "tokenizers": "0.23.3"}
                ),
                ("POST", "/predict"): _json_resp(
                    {"latex": "x+1", "bbox": ["0", "0", "10", "10"]}
                ),
            },
            "finite numeric bbox",
        ),
        # audiveris-serve: non-MusicXML notation fails.
        (
            "audiveris-serve",
            {
                ("GET", "/health"): _json_resp({"status": "ok"}),
                ("GET", "/version"): _json_resp({"audiveris": "5.11.0"}),
                ("POST", "/convert"): _json_resp(
                    {"format": "musicxml", "notation": "<html>not musicxml</html>"}
                ),
            },
            "not MusicXML",
        ),
        # nougat: empty text fails.
        (
            "nougat",
            {
                ("GET", "/health"): _json_resp({"status": "ok", "healthy": True}),
                ("GET", "/version"): _json_resp({"version": "0.1.17", "torch_version": "2.4.0"}),
                ("POST", "/predict"): _json_resp(
                    {"num_pages": 1, "pages": [{"page_number": 1, "text": ""}], "text": "   "}
                ),
            },
            "non-empty string field 'text'",
        ),
        # piper-tts: truncated RIFF/WAVE header (EOFError) fails cleanly as SmokeCheckError.
        (
            "piper-tts",
            {
                ("GET", "/health"): _json_resp({"status": "ok"}),
                ("GET", "/version"): _json_resp({"piper": "1.3.0", "engine": "piper-onnx"}),
                ("POST", "/synthesize"): smoke.HttpResponse(
                    200,
                    {"content-type": "audio/wav", "x-piper-version": "1.3.0"},
                    b"RIFF\x24\x00\x00\x00WAVEfmt ",
                ),
            },
            "invalid WAV",
        ),
        # piper-tts: missing X-Piper-Version header fails.
        (
            "piper-tts",
            {
                ("GET", "/health"): _json_resp({"status": "ok"}),
                ("GET", "/version"): _json_resp({"piper": "1.3.0", "engine": "piper-onnx"}),
                ("POST", "/synthesize"): smoke.HttpResponse(
                    200,
                    {"content-type": "audio/wav"},
                    _valid_wav_bytes(),
                ),
            },
            "missing X-Piper-Version",
        ),
        # piper-tts: a sidecar that ignores format=mp3 and answers WAV fails.
        (
            "piper-tts",
            {
                ("GET", "/health"): _json_resp({"status": "ok"}),
                ("GET", "/version"): _json_resp({"piper": "1.3.0", "engine": "piper-onnx"}),
                ("POST", "/synthesize"): smoke.HttpResponse(
                    200,
                    {"content-type": "audio/wav", "x-piper-version": "1.3.0"},
                    _valid_wav_bytes(),
                ),
            },
            "format=mp3: unexpected content-type",
        ),
        *[
            (
                "piper-tts",
                {
                    ("GET", "/health"): _json_resp({"status": "ok"}),
                    ("GET", "/version"): _json_resp({"piper": "1.3.0", "engine": "piper-onnx"}),
                    ("POST", "/synthesize"): [
                        smoke.HttpResponse(
                            200,
                            {"content-type": "audio/wav", "x-piper-version": "1.3.0"},
                            _valid_wav_bytes(),
                        ),
                        *mp3,
                    ],
                },
                error,
            )
            for mp3, error in (
                ([_valid_mp3_response(cut=1)], "its last frame is cut"),
                ([_valid_mp3_response(extra=b"junk")], "no MPEG frame at byte"),
                ([_valid_mp3_response(seconds="9.000")], "of frames for 9.000s of speech"),
                ([_valid_mp3_response(), _paused_mp3("", 40)], "the sidecar reported ''"),
                (
                    [_valid_mp3_response(), _paused_mp3("0.0", 40), _paused_mp3("4.0", 40)],
                    "4s of silence changed 1.04s into 1.04s",
                ),
            )
        ],
    ],
)
def test_smoke_checks_reject_invalid_or_broken_responses(
    sidecar: str,
    responses: dict[tuple[str, str], smoke.HttpResponse | list[smoke.HttpResponse]],
    error_pattern: str,
) -> None:
    with pytest.raises(smoke.SmokeCheckError, match=error_pattern):
        smoke.run_smoke(
            sidecar,
            "http://127.0.0.1:9999",
            ready_timeout=1.0,
            request_timeout=5.0,
            request=_fake_router(responses),
        )
