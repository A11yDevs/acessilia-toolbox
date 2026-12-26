#!/usr/bin/env python3
"""Runtime smoke checks for every provider sidecar image (#92).

Runs a representative inference/processing request against a live sidecar
container using lightweight repository fixtures and verifies both HTTP status
and a minimal domain property of the response. Uses only the Python standard
library so the ``Sidecars`` GitHub Actions workflow needs no extra setup.
"""

from __future__ import annotations

import argparse
import base64
import io
import json
import math
import struct
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import wave
import zipfile
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
FIXTURES_DIR = REPO_ROOT / "tests" / "fixtures" / "sidecar-smoke"
PDF_UA_SMOKE_AST = REPO_ROOT / "docker" / "pdf-ua-render" / "smoke.json"
SAMPLE_PDF = FIXTURES_DIR / "sample.pdf"
FORMULA_PNG = FIXTURES_DIR / "formula.png"
PAGE_TEXT_PNG = FIXTURES_DIR / "page-text.png"
SCORE_PNG = FIXTURES_DIR / "score.png"

FIXTURE_PATHS: tuple[Path, ...] = (
    PDF_UA_SMOKE_AST,
    SAMPLE_PDF,
    FORMULA_PNG,
    PAGE_TEXT_PNG,
    SCORE_PNG,
)


class SmokeCheckError(RuntimeError):
    """Raised when a sidecar fails readiness or its runtime smoke assertion."""


@dataclass(frozen=True)
class HttpResponse:
    status: int
    headers: dict[str, str]
    body: bytes

    def header(self, name: str) -> str:
        return self.headers.get(name.lower(), "")

    def json(self) -> Any:
        try:
            return json.loads(self.body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            preview = self.body[:200].decode("utf-8", errors="replace")
            raise SmokeCheckError(f"response is not valid JSON ({exc}): {preview!r}") from exc


HttpRequester = Callable[..., HttpResponse]


def encode_multipart(
    *,
    fields: Mapping[str, str] | None = None,
    files: Mapping[str, tuple[str, bytes, str]] | None = None,
) -> tuple[bytes, str]:
    """Encode multipart/form-data fields and file uploads using stdlib only."""
    boundary = f"----AcessiliaSmoke{uuid.uuid4().hex}"
    chunks: list[bytes] = []
    for name, value in (fields or {}).items():
        chunks.append(f"--{boundary}\r\n".encode("ascii"))
        chunks.append(f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode())
        chunks.append(value.encode())
        chunks.append(b"\r\n")
    for name, (filename, data, content_type) in (files or {}).items():
        chunks.append(f"--{boundary}\r\n".encode("ascii"))
        chunks.append(
            f'Content-Disposition: form-data; name="{name}"; filename="{filename}"\r\n'.encode()
        )
        chunks.append(f"Content-Type: {content_type}\r\n\r\n".encode("ascii"))
        chunks.append(data)
        chunks.append(b"\r\n")
    chunks.append(f"--{boundary}--\r\n".encode("ascii"))
    return b"".join(chunks), f"multipart/form-data; boundary={boundary}"


def http_request(
    method: str,
    url: str,
    *,
    body: bytes | None = None,
    headers: Mapping[str, str] | None = None,
    timeout: float = 120.0,
) -> HttpResponse:
    """Send an HTTP request and always return status, lower-cased headers, and body."""
    req = urllib.request.Request(url, data=body, headers=dict(headers or {}), method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return HttpResponse(
                status=resp.status,
                headers={k.lower(): v for k, v in resp.headers.items()},
                body=resp.read(),
            )
    except urllib.error.HTTPError as exc:
        err_body = exc.read()
        return HttpResponse(
            status=exc.code,
            headers={k.lower(): v for k, v in exc.headers.items()},
            body=err_body,
        )


def _require_status(resp: HttpResponse, expected: int, label: str) -> None:
    if resp.status != expected:
        preview = resp.body[:300].decode("utf-8", errors="replace")
        raise SmokeCheckError(f"{label}: expected HTTP {expected}, got {resp.status}: {preview}")


def _require_non_empty_str(data: Mapping[str, Any], key: str, label: str) -> str:
    value = data.get(key)
    if not isinstance(value, str) or not value.strip():
        raise SmokeCheckError(f"{label}: expected non-empty string field {key!r}, got {value!r}")
    return value.strip()


def _get_json(
    request: HttpRequester, base_url: str, path: str, *, timeout: float, label: str
) -> dict[str, Any]:
    resp = request("GET", f"{base_url}{path}", timeout=timeout)
    _require_status(resp, 200, label)
    data = resp.json()
    if not isinstance(data, dict):
        raise SmokeCheckError(f"{label}: expected JSON object, got {type(data).__name__}")
    return data


def wait_for_health(
    base_url: str,
    health_path: str,
    *,
    timeout_seconds: float,
    poll_interval_seconds: float = 2.0,
    request: HttpRequester = http_request,
) -> None:
    """Poll the sidecar health endpoint until it answers HTTP 200 or times out."""
    deadline = time.monotonic() + timeout_seconds
    url = f"{base_url.rstrip('/')}{health_path}"
    last_error = "no response yet"
    while True:
        try:
            resp = request("GET", url, timeout=min(10.0, max(1.0, timeout_seconds)))
            if resp.status == 200:
                return
            preview = resp.body[:200].decode("utf-8", errors="replace")
            last_error = f"HTTP {resp.status}: {preview}"
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            last_error = f"{type(exc).__name__}: {exc}"
        if time.monotonic() >= deadline:
            raise SmokeCheckError(
                f"sidecar did not become healthy at {url} within {timeout_seconds:.0f}s "
                f"(last error: {last_error})"
            )
        time.sleep(min(poll_interval_seconds, max(0.0, deadline - time.monotonic())))


def _validate_docx(data: bytes) -> int:
    """Verify a DOCX payload is a valid, uncorrupted OOXML ZIP archive."""
    try:
        with zipfile.ZipFile(io.BytesIO(data), "r") as zf:
            corrupt = zf.testzip()
            if corrupt is not None:
                raise SmokeCheckError(f"POST /render/docx: corrupt ZIP member {corrupt!r}")
            names = set(zf.namelist())
            required = {"[Content_Types].xml", "word/document.xml"}
            missing = sorted(required - names)
            if missing:
                raise SmokeCheckError(f"POST /render/docx: missing OOXML members {missing}")
            if not zf.read("word/document.xml").strip():
                raise SmokeCheckError("POST /render/docx: word/document.xml is empty")
            return len(names)
    except (zipfile.BadZipFile, OSError) as exc:
        raise SmokeCheckError(f"POST /render/docx: invalid DOCX archive ({exc})") from exc


def _validate_image(data: bytes, label: str) -> str:
    """Verify bytes carry a valid raster image header and positive dimensions."""
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        if len(data) < 24 or data[12:16] != b"IHDR":
            raise SmokeCheckError(f"{label}: truncated or malformed PNG header")
        width, height = struct.unpack(">II", data[16:24])
        if width <= 0 or height <= 0:
            raise SmokeCheckError(f"{label}: invalid PNG dimensions {width}x{height}")
        return f"png {width}x{height}"
    if data.startswith(b"\xff\xd8"):
        pos = 2
        while pos + 4 <= len(data):
            if data[pos] != 0xFF:
                break
            while pos < len(data) and data[pos] == 0xFF:
                pos += 1
            if pos >= len(data):
                break
            marker = data[pos]
            pos += 1
            if marker in (0xD8, 0xD9, 0x01) or 0xD0 <= marker <= 0xD7:
                continue
            if pos + 2 > len(data):
                break
            seg_len = struct.unpack(">H", data[pos : pos + 2])[0]
            if seg_len < 2 or pos + seg_len > len(data):
                break
            if marker in (
                0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7,
                0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF,
            ) and seg_len >= 7:
                height, width = struct.unpack(">HH", data[pos + 3 : pos + 7])
                if width > 0 and height > 0:
                    return f"jpeg {width}x{height}"
            pos += seg_len
        raise SmokeCheckError(f"{label}: malformed JPEG without valid SOF dimensions")
    if len(data) >= 16 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return f"webp {len(data)}B"
    if len(data) >= 16 and data[:4] in (b"II*\x00", b"MM\x00*"):
        return f"tiff {len(data)}B"
    raise SmokeCheckError(f"{label}: decoded bytes are not a recognized image ({data[:12]!r})")


def check_pdf_ua_render(base_url: str, timeout: float, request: HttpRequester) -> str:
    version = _get_json(request, base_url, "/version", timeout=min(30.0, timeout), label="/version")
    _require_non_empty_str(version, "version", "/version")
    pandoc_ver = _require_non_empty_str(version, "pandoc", "/version")

    ast_bytes = PDF_UA_SMOKE_AST.read_bytes()
    body, content_type = encode_multipart(
        fields={"lang": "pt-BR"},
        files={"file": ("smoke.json", ast_bytes, "application/json")},
    )
    pdf_resp = request(
        "POST",
        f"{base_url}/render",
        body=body,
        headers={"Content-Type": content_type},
        timeout=timeout,
    )
    _require_status(pdf_resp, 200, "POST /render")
    if not pdf_resp.header("content-type").startswith("application/pdf"):
        raise SmokeCheckError(
            f"POST /render: unexpected content-type {pdf_resp.header('content-type')!r}"
        )
    if not pdf_resp.body.startswith(b"%PDF-") or len(pdf_resp.body) < 500:
        raise SmokeCheckError(f"POST /render: invalid PDF payload ({len(pdf_resp.body)} bytes)")
    if pdf_resp.header("x-pdf-standard") != "ua-1":
        raise SmokeCheckError(
            f"POST /render: expected X-Pdf-Standard=ua-1, got {pdf_resp.header('x-pdf-standard')!r}"
        )

    docx_body, docx_ct = encode_multipart(
        fields={"lang": "pt-BR"},
        files={"file": ("smoke.json", ast_bytes, "application/json")},
    )
    docx_resp = request(
        "POST",
        f"{base_url}/render/docx",
        body=docx_body,
        headers={"Content-Type": docx_ct},
        timeout=timeout,
    )
    _require_status(docx_resp, 200, "POST /render/docx")
    members = _validate_docx(docx_resp.body)
    return (
        f"pandoc={pandoc_ver}, pdf={len(pdf_resp.body)}B (ua-1), "
        f"docx={len(docx_resp.body)}B ({members} files)"
    )


def check_verapdf_validate(base_url: str, timeout: float, request: HttpRequester) -> str:
    version = _get_json(request, base_url, "/version", timeout=min(30.0, timeout), label="/version")
    verapdf_ver = _require_non_empty_str(version, "verapdf", "/version")

    body, content_type = encode_multipart(
        fields={"profile": "ua1"},
        files={"file": ("sample.pdf", SAMPLE_PDF.read_bytes(), "application/pdf")},
    )
    resp = request(
        "POST",
        f"{base_url}/validate",
        body=body,
        headers={"Content-Type": content_type},
        timeout=timeout,
    )
    _require_status(resp, 200, "POST /validate")
    report = resp.json()
    if not isinstance(report, dict):
        raise SmokeCheckError("POST /validate: expected JSON object")
    if report.get("profile") != "ua1":
        raise SmokeCheckError(f"POST /validate: unexpected profile {report.get('profile')!r}")
    if report.get("compliant") is not False:
        raise SmokeCheckError(
            "POST /validate: untagged fixture must be non-compliant, "
            f"got {report.get('compliant')!r}"
        )
    summary = report.get("summary")
    failures = report.get("failures")
    if not isinstance(summary, dict) or not isinstance(failures, list) or not failures:
        raise SmokeCheckError(f"POST /validate: expected non-empty failures list, got {report!r}")
    failed_rules = summary.get("failed_rules")
    if type(failed_rules) is not int or failed_rules <= 0:
        raise SmokeCheckError(
            f"POST /validate: expected positive integer summary.failed_rules, got {failed_rules!r}"
        )
    return (
        f"verapdf={verapdf_ver}, failed_rules={failed_rules}, "
        f"failures={len(failures)}"
    )


def check_math_speech(base_url: str, timeout: float, request: HttpRequester) -> str:
    version = _get_json(request, base_url, "/version", timeout=min(30.0, timeout), label="/version")
    mathjax_ver = _require_non_empty_str(version, "mathjax", "/version")
    mathcat_ver = _require_non_empty_str(version, "mathcat", "/version")

    convert_resp = request(
        "POST",
        f"{base_url}/convert",
        body=json.dumps({"latex": r"\frac{a}{b}"}).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        timeout=timeout,
    )
    _require_status(convert_resp, 200, "POST /convert")
    converted = convert_resp.json()
    mathml = _require_non_empty_str(converted, "mathml", "POST /convert")
    if "<mfrac>" not in mathml or "data-mjx" in mathml:
        raise SmokeCheckError(f"POST /convert: unexpected MathML {mathml!r}")

    speak_resp = request(
        "POST",
        f"{base_url}/speak",
        body=json.dumps(
            {"latex": r"\frac{a}{b}", "language": "pt-BR", "braille": "CMU"}
        ).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        timeout=timeout,
    )
    _require_status(speak_resp, 200, "POST /speak")
    spoken = speak_resp.json()
    if not isinstance(spoken, dict):
        raise SmokeCheckError("POST /speak: expected JSON object")
    if spoken.get("language") != "pt-BR":
        raise SmokeCheckError(
            f"POST /speak: expected language='pt-BR', got {spoken.get('language')!r}"
        )
    if spoken.get("braille_code") != "CMU":
        raise SmokeCheckError(
            f"POST /speak: expected braille_code='CMU', got {spoken.get('braille_code')!r}"
        )
    speech = _require_non_empty_str(spoken, "speech", "POST /speak")
    if "sobre" not in speech.lower():
        raise SmokeCheckError(
            f"POST /speak: expected pt-BR fraction speech containing 'sobre', got {speech!r}"
        )
    braille = _require_non_empty_str(spoken, "braille", "POST /speak")
    if not any("\u2800" <= ch <= "\u28ff" for ch in braille):
        raise SmokeCheckError(f"POST /speak: expected Unicode Braille cells, got {braille!r}")
    return f"mathjax={mathjax_ver}, mathcat={mathcat_ver}, speech={speech!r}, braille={braille!r}"


def check_rapidocr_orient(base_url: str, timeout: float, request: HttpRequester) -> str:
    version = _get_json(request, base_url, "/version", timeout=min(30.0, timeout), label="/version")
    engine_ver = _require_non_empty_str(version, "engine_version", "/version")

    body, content_type = encode_multipart(
        fields={"return_image": "true"},
        files={"file": ("page-text.png", PAGE_TEXT_PNG.read_bytes(), "image/png")},
    )
    resp = request(
        "POST",
        f"{base_url}/orient",
        body=body,
        headers={"Content-Type": content_type},
        timeout=timeout,
    )
    _require_status(resp, 200, "POST /orient")
    data = resp.json()
    if not isinstance(data, dict):
        raise SmokeCheckError("POST /orient: expected JSON object")
    angle = data.get("angle")
    if type(angle) is not int or angle not in {0, 90, 180, 270}:
        raise SmokeCheckError(f"POST /orient: invalid angle {angle!r}")
    stage = _require_non_empty_str(data, "stage", "POST /orient")
    encoded = _require_non_empty_str(data, "image_base64", "POST /orient")
    try:
        decoded = base64.b64decode(encoded, validate=True)
    except Exception as exc:
        raise SmokeCheckError(f"POST /orient: invalid image_base64: {exc}") from exc
    image_info = _validate_image(decoded, "POST /orient")
    return (
        f"engine={engine_ver}, angle={angle}, stage={stage}, "
        f"image={image_info} ({len(decoded)}B)"
    )


def _check_formula_predict(
    base_url: str,
    timeout: float,
    request: HttpRequester,
    *,
    required_version_keys: tuple[str, ...],
) -> str:
    version = _get_json(request, base_url, "/version", timeout=min(30.0, timeout), label="/version")
    for key in required_version_keys:
        _require_non_empty_str(version, key, "/version")

    body, content_type = encode_multipart(
        files={"file": ("formula.png", FORMULA_PNG.read_bytes(), "image/png")},
    )
    resp = request(
        "POST",
        f"{base_url}/predict",
        body=body,
        headers={"Content-Type": content_type},
        timeout=timeout,
    )
    _require_status(resp, 200, "POST /predict")
    data = resp.json()
    if not isinstance(data, dict):
        raise SmokeCheckError("POST /predict: expected JSON object")
    latex = _require_non_empty_str(data, "latex", "POST /predict")
    bbox = data.get("bbox")
    if (
        not isinstance(bbox, list)
        or len(bbox) != 4
        or not all(
            isinstance(coord, (int, float))
            and not isinstance(coord, bool)
            and math.isfinite(coord)
            for coord in bbox
        )
        or bbox[2] <= bbox[0]
        or bbox[3] <= bbox[1]
    ):
        raise SmokeCheckError(
            f"POST /predict: expected 4 finite numeric bbox coords [x0,y0,x1,y1], got {bbox!r}"
        )
    return f"latex={latex!r}, bbox={bbox}"


def check_rapid_latex_ocr(base_url: str, timeout: float, request: HttpRequester) -> str:
    return _check_formula_predict(
        base_url, timeout, request, required_version_keys=("rapid_latex_ocr", "tokenizers")
    )


def check_pp_formulanet(base_url: str, timeout: float, request: HttpRequester) -> str:
    return _check_formula_predict(
        base_url,
        timeout,
        request,
        required_version_keys=("paddleocr", "paddlepaddle", "ftfy", "tokenizers"),
    )


def check_audiveris_serve(base_url: str, timeout: float, request: HttpRequester) -> str:
    version = _get_json(request, base_url, "/version", timeout=min(30.0, timeout), label="/version")
    audiveris_ver = _require_non_empty_str(version, "audiveris", "/version")

    body, content_type = encode_multipart(
        fields={"output_format": "musicxml"},
        files={"files": ("score.png", SCORE_PNG.read_bytes(), "image/png")},
    )
    resp = request(
        "POST",
        f"{base_url}/convert",
        body=body,
        headers={"Content-Type": content_type},
        timeout=timeout,
    )
    _require_status(resp, 200, "POST /convert")
    data = resp.json()
    if not isinstance(data, dict):
        raise SmokeCheckError("POST /convert: expected JSON object")
    if data.get("format") != "musicxml":
        raise SmokeCheckError(
            f"POST /convert: expected format='musicxml', got {data.get('format')!r}"
        )
    notation = _require_non_empty_str(data, "notation", "POST /convert")
    if "<score-partwise" not in notation and "<score-timewise" not in notation:
        raise SmokeCheckError(f"POST /convert: notation is not MusicXML ({notation[:120]!r})")
    return f"audiveris={audiveris_ver}, musicxml={len(notation)} chars"


def check_nougat(base_url: str, timeout: float, request: HttpRequester) -> str:
    version = _get_json(request, base_url, "/version", timeout=min(30.0, timeout), label="/version")
    nougat_ver = _require_non_empty_str(version, "version", "/version")
    _require_non_empty_str(version, "torch_version", "/version")

    body, content_type = encode_multipart(
        files={"file": ("sample.pdf", SAMPLE_PDF.read_bytes(), "application/pdf")},
    )
    resp = request(
        "POST",
        f"{base_url}/predict",
        body=body,
        headers={"Content-Type": content_type},
        timeout=timeout,
    )
    _require_status(resp, 200, "POST /predict")
    data = resp.json()
    if not isinstance(data, dict):
        raise SmokeCheckError("POST /predict: expected JSON object")
    num_pages = data.get("num_pages")
    pages = data.get("pages")
    if not isinstance(num_pages, int) or num_pages < 1 or not isinstance(pages, list) or not pages:
        raise SmokeCheckError(f"POST /predict: expected >= 1 page, got {data!r}")
    text = _require_non_empty_str(data, "text", "POST /predict")
    return f"nougat={nougat_ver}, num_pages={num_pages}, text={len(text)} chars"


def check_mineru(base_url: str, timeout: float, request: HttpRequester) -> str:
    query = urllib.parse.urlencode(
        {
            "tier": "basic",
            "ocr_mode": "auto",
            "output_formats": "middle_json",
            "response_format": "json",
            "wait_timeout": str(min(3600, max(1, int(timeout)))),
        }
    )
    body, content_type = encode_multipart(
        files={"files": ("sample.pdf", SAMPLE_PDF.read_bytes(), "application/pdf")},
    )
    deadline = time.monotonic() + timeout
    resp = request(
        "POST",
        f"{base_url}/v1/file_parse?{query}",
        body=body,
        headers={"Content-Type": content_type},
        timeout=timeout,
    )
    while resp.status == 202:
        pending = resp.json()
        task_id = pending.get("task_id") if isinstance(pending, dict) else None
        if not isinstance(task_id, str) or not task_id:
            raise SmokeCheckError(f"POST /v1/file_parse: 202 without task_id: {pending!r}")
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise SmokeCheckError(
                f"POST /v1/file_parse: task {task_id} timed out after {timeout:.0f}s"
            )
        time.sleep(min(2.0, remaining))
        task_path = f"/v1/tasks/{urllib.parse.quote(task_id, safe='')}/result?response_format=json"
        resp = request("GET", f"{base_url}{task_path}", timeout=min(60.0, max(1.0, remaining)))

    _require_status(resp, 200, "POST /v1/file_parse")
    result = resp.json()
    files = result.get("files") if isinstance(result, dict) else None
    if (
        not isinstance(result, dict)
        or result.get("status") != "completed"
        or not isinstance(files, list)
        or len(files) != 1
        or not isinstance(files[0], dict)
        or files[0].get("status") != "completed"
    ):
        raise SmokeCheckError(f"POST /v1/file_parse: incomplete result: {result!r}")

    file_result = files[0]
    artifacts = file_result.get("content") or {}
    middle_json = artifacts.get("middle_json") if isinstance(artifacts, dict) else None
    if middle_json is None:
        output_files = file_result.get("output_files") or {}
        artifact = output_files.get("middle_json") if isinstance(output_files, dict) else None
        file_id = artifact.get("file_id") if isinstance(artifact, dict) else None
        if not isinstance(file_id, str) or not file_id:
            raise SmokeCheckError(
                f"POST /v1/file_parse: missing middle_json artifact: {file_result!r}"
            )
        dl_path = f"/v1/files/{urllib.parse.quote(file_id, safe='')}/content"
        dl = request("GET", f"{base_url}{dl_path}", timeout=min(60.0, timeout))
        _require_status(dl, 200, f"GET {dl_path}")
        middle_json = dl.json()

    if isinstance(middle_json, str):
        try:
            middle_json = json.loads(middle_json)
        except json.JSONDecodeError as exc:
            raise SmokeCheckError(
                f"POST /v1/file_parse: invalid middle_json string: {exc}"
            ) from exc

    if not isinstance(middle_json, dict):
        raise SmokeCheckError(
            f"POST /v1/file_parse: expected middle_json dict, got {type(middle_json).__name__}"
        )
    pages = middle_json.get("pdf_info") or middle_json.get("pages")
    if not isinstance(pages, list) or not pages:
        raise SmokeCheckError(
            f"POST /v1/file_parse: middle_json has no pages/pdf_info keys={sorted(middle_json)}"
        )
    return f"pages={len(pages)}, keys={sorted(middle_json)}"


#: MPEG-2 Layer III, the format of speech at 16 to 24 kHz: kbit/s and Hz by header index.
_MP3_BIT_RATES = (0, 8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160)
_MP3_SAMPLE_RATES = (22050, 24000, 16000)
_MP3_FRAME_SAMPLES = 576


def _mp3_seconds(body: bytes) -> float:
    """Duration of an MP3 whose frames follow one another up to its last byte.

    A truncated stream, or one with other bytes between frames, is refused.
    """
    position, seconds = 0, 0.0
    while position < len(body):
        header = body[position : position + 4]
        # Sync word, MPEG-2, Layer III; the last bit of the byte only tells of a checksum.
        if len(header) < 4 or header[0] != 0xFF or header[1] & 0xFE != 0xF2:
            raise SmokeCheckError(f"invalid MP3 payload: no MPEG frame at byte {position}")
        bit_rate, sample_rate = header[2] >> 4, header[2] >> 2 & 3
        if not 0 < bit_rate < len(_MP3_BIT_RATES) or sample_rate == len(_MP3_SAMPLE_RATES):
            raise SmokeCheckError(f"invalid MP3 payload: bad frame header at byte {position}")
        rate = _MP3_SAMPLE_RATES[sample_rate]
        padding = header[2] >> 1 & 1
        position += _MP3_FRAME_SAMPLES // 8 * _MP3_BIT_RATES[bit_rate] * 1000 // rate + padding
        seconds += _MP3_FRAME_SAMPLES / rate
    if position != len(body) or not seconds:
        raise SmokeCheckError("invalid MP3 payload: the stream is empty or its last frame is cut")
    return seconds


def _check_piper_pause(base_url: str, timeout: float, request: HttpRequester) -> None:
    """Two sentences with 4 s between them last about 4 s longer than without."""
    lengths = []
    for silence in (0.0, 4.0):
        label = f"POST /synthesize sentence_silence={silence}"
        form = {"text": "Uma frase. Outra frase.", "format": "mp3", "sentence_silence": silence}
        resp = request(
            "POST",
            f"{base_url}/synthesize",
            body=urllib.parse.urlencode(form).encode("utf-8"),
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            timeout=timeout,
        )
        _require_status(resp, 200, label)
        reported = resp.header("x-sentence-silence-seconds")
        if reported != str(silence):
            raise SmokeCheckError(f"{label}: the sidecar reported {reported!r}")
        lengths.append(_mp3_seconds(resp.body))
    # The voice never speaks a text twice in exactly the same time.
    if not 3 < lengths[1] - lengths[0] < 5:
        raise SmokeCheckError(
            f"POST /synthesize: 4s of silence changed {lengths[0]:.2f}s into {lengths[1]:.2f}s"
        )


def check_piper_tts(base_url: str, timeout: float, request: HttpRequester) -> str:
    version = _get_json(request, base_url, "/version", timeout=min(30.0, timeout), label="/version")
    piper_ver = _require_non_empty_str(version, "piper", "/version")
    _require_non_empty_str(version, "engine", "/version")

    form = urllib.parse.urlencode(
        {"text": "Ola Acessilia", "voice": "pt_BR-faber-medium"}
    ).encode("utf-8")
    resp = request(
        "POST",
        f"{base_url}/synthesize",
        body=form,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        timeout=timeout,
    )
    _require_status(resp, 200, "POST /synthesize")
    if not resp.header("content-type").startswith("audio/wav"):
        raise SmokeCheckError(
            f"POST /synthesize: unexpected content-type {resp.header('content-type')!r}"
        )
    header_ver = resp.header("x-piper-version").strip()
    if not header_ver:
        raise SmokeCheckError("POST /synthesize: missing X-Piper-Version header")
    try:
        with wave.open(io.BytesIO(resp.body), "rb") as wf:
            frames = wf.getnframes()
            rate = wf.getframerate()
    except (wave.Error, EOFError, struct.error) as exc:
        raise SmokeCheckError(f"POST /synthesize: invalid WAV payload: {exc}") from exc
    if frames <= 0 or rate <= 0:
        raise SmokeCheckError(f"POST /synthesize: empty WAV audio (frames={frames}, rate={rate})")
    mp3 = request(
        "POST",
        f"{base_url}/synthesize",
        body=form + b"&format=mp3",
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        timeout=timeout,
    )
    _require_status(mp3, 200, "POST /synthesize format=mp3")
    if not mp3.header("content-type").startswith("audio/mpeg"):
        raise SmokeCheckError(
            f"POST /synthesize format=mp3: unexpected content-type {mp3.header('content-type')!r}"
        )
    seconds = _mp3_seconds(mp3.body)
    try:
        spoken = float(mp3.header("x-audio-duration-seconds"))
    except ValueError as exc:
        raise SmokeCheckError("POST /synthesize format=mp3: no duration header") from exc
    # The encoder pads the start and the end, by less than a tenth of a second.
    if not 0 <= seconds - spoken < 0.2:
        raise SmokeCheckError(
            f"POST /synthesize format=mp3: {seconds:.3f}s of frames for {spoken:.3f}s of speech"
        )
    _check_piper_pause(base_url, timeout, request)
    return (
        f"piper={piper_ver} (header={header_ver}), wav={len(resp.body)}B "
        f"({frames} frames @ {rate}Hz), mp3={len(mp3.body)}B ({seconds:.2f}s)"
    )


@dataclass(frozen=True)
class SidecarSpec:
    name: str
    port: int
    health_path: str
    ready_timeout_seconds: int
    request_timeout_seconds: int
    check: Callable[[str, float, HttpRequester], str]


# Container ports mirror each sidecar Dockerfile's EXPOSE/ENTRYPOINT port.
# Note: rapid-latex-ocr and nougat both expose container port 5004; each matrix
# job runs in its own runner, and local multi-container tests should map
# distinct host ports.
SIDECAR_SPECS: dict[str, SidecarSpec] = {
    "pdf-ua-render": SidecarSpec(
        name="pdf-ua-render",
        port=5007,
        health_path="/health",
        ready_timeout_seconds=120,
        request_timeout_seconds=180,
        check=check_pdf_ua_render,
    ),
    "verapdf-validate": SidecarSpec(
        name="verapdf-validate",
        port=5008,
        health_path="/health",
        ready_timeout_seconds=120,
        request_timeout_seconds=180,
        check=check_verapdf_validate,
    ),
    "math-speech": SidecarSpec(
        name="math-speech",
        port=5009,
        health_path="/health",
        ready_timeout_seconds=60,
        request_timeout_seconds=60,
        check=check_math_speech,
    ),
    "rapidocr-orient": SidecarSpec(
        name="rapidocr-orient",
        port=5006,
        health_path="/health",
        ready_timeout_seconds=180,
        request_timeout_seconds=120,
        check=check_rapidocr_orient,
    ),
    "rapid-latex-ocr": SidecarSpec(
        name="rapid-latex-ocr",
        port=5004,
        health_path="/health",
        ready_timeout_seconds=180,
        request_timeout_seconds=120,
        check=check_rapid_latex_ocr,
    ),
    "pp-formulanet": SidecarSpec(
        name="pp-formulanet",
        port=5010,
        health_path="/health",
        ready_timeout_seconds=300,
        request_timeout_seconds=180,
        check=check_pp_formulanet,
    ),
    "audiveris-serve": SidecarSpec(
        name="audiveris-serve",
        port=5003,
        health_path="/health",
        ready_timeout_seconds=180,
        request_timeout_seconds=300,
        check=check_audiveris_serve,
    ),
    "nougat": SidecarSpec(
        name="nougat",
        port=5004,
        health_path="/health",
        ready_timeout_seconds=600,
        request_timeout_seconds=420,
        check=check_nougat,
    ),
    "mineru": SidecarSpec(
        name="mineru",
        port=8000,
        health_path="/v1/health",
        ready_timeout_seconds=600,
        request_timeout_seconds=420,
        check=check_mineru,
    ),
    "piper-tts": SidecarSpec(
        name="piper-tts",
        port=5012,
        health_path="/health",
        ready_timeout_seconds=120,
        request_timeout_seconds=120,
        check=check_piper_tts,
    ),
}


def run_smoke(
    sidecar: str,
    base_url: str,
    *,
    wait_health: bool = True,
    ready_timeout: float | None = None,
    request_timeout: float | None = None,
    request: HttpRequester = http_request,
) -> str:
    spec = SIDECAR_SPECS.get(sidecar)
    if spec is None:
        raise SmokeCheckError(
            f"unknown sidecar {sidecar!r}; expected one of {sorted(SIDECAR_SPECS)}"
        )
    normalized_url = base_url.rstrip("/")
    if wait_health:
        wait_for_health(
            normalized_url,
            spec.health_path,
            timeout_seconds=(
                ready_timeout if ready_timeout is not None else float(spec.ready_timeout_seconds)
            ),
            request=request,
        )
    try:
        return spec.check(
            normalized_url,
            request_timeout if request_timeout is not None else float(spec.request_timeout_seconds),
            request,
        )
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise SmokeCheckError(
            f"transport error during smoke check: {type(exc).__name__}: {exc}"
        ) from exc


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run a runtime smoke request against a sidecar.")
    parser.add_argument("--sidecar", required=True, choices=sorted(SIDECAR_SPECS))
    parser.add_argument(
        "--print-port",
        action="store_true",
        help="Print the container port for this sidecar and exit.",
    )
    parser.add_argument("--base-url", help="Base URL of the running sidecar container.")
    parser.add_argument("--no-wait-health", action="store_true")
    parser.add_argument("--ready-timeout", type=float, default=None)
    parser.add_argument("--request-timeout", type=float, default=None)
    args = parser.parse_args(argv)

    spec = SIDECAR_SPECS[args.sidecar]
    if args.print_port:
        print(spec.port)
        return 0
    if not args.base_url:
        parser.error("--base-url is required unless --print-port is given")

    try:
        summary = run_smoke(
            args.sidecar,
            args.base_url,
            wait_health=not args.no_wait_health,
            ready_timeout=args.ready_timeout,
            request_timeout=args.request_timeout,
        )
    except SmokeCheckError as exc:
        print(f"FAIL {args.sidecar}: {exc}", file=sys.stderr)
        return 1
    print(f"OK   {args.sidecar}: {summary}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
