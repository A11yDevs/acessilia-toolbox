"""Pandoc + TeX Live sidecar that renders a Pandoc JSON AST into tagged PDF/UA or DOCX.

The toolchain lives in this image only, pinned by docker/pdf-ua-render.Dockerfile,
so every consumer gets the same LaTeX kernel, tagging packages and template.
``/version`` reports those versions together with the template digest; the
adapter feeds them into the execution cache key, so upgrading any of them
invalidates cached PDFs instead of serving stale ones.

The AST is untrusted input. Raw TeX nodes are rejected anywhere in it, the
metadata included (the template prints title, author and date), so every
string reaches LaTeX escaped by Pandoc; on top of that, shell escape is off and TeX
may only write below its working directory.

``/render/docx`` uses the same Pandoc without TeX. Only raw OpenXML nodes are
rejected there: the docx writer pastes them into the document, while it drops
every other raw format (TeX, HTML, ...) without a trace. Pandoc runs with
``--sandbox``, so an image or include in the AST cannot make it read local
files or URLs; a dropped image leaves its alt text behind.

``/health`` checks the whole toolchain, TeX included, although ``/render/docx``
needs only Pandoc, its template and one filter: one health state for one image, at
the cost of reporting the DOCX route down when only TeX is broken.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import re
import secrets
import shutil
import subprocess
import tempfile
from collections.abc import Iterator
from functools import lru_cache
from pathlib import Path
from time import monotonic
from typing import Annotated, Any

from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.responses import JSONResponse, Response

SERVER_VERSION = "1.3.0"
TEMPLATE_PATH = Path(
    os.environ.get("PDF_UA_TEMPLATE", Path(__file__).parent / "templates" / "pdf_ua.tex")
)
FORMULA_ALT_FILTER_PATH = Path(
    os.environ.get(
        "PDF_UA_FORMULA_ALT_FILTER", Path(__file__).parent / "filters" / "formula_alt.lua"
    )
)
REPEATED_TITLE_FILTER_PATH = Path(
    os.environ.get(
        "PDF_UA_REPEATED_TITLE_FILTER", Path(__file__).parent / "filters" / "repeated_title.lua"
    )
)
DOCX_TEMPLATE_PATH = Path(
    os.environ.get("DOCX_TEMPLATE", Path(__file__).parent / "templates" / "docx.openxml")
)
ENGINE = os.environ.get("PDF_UA_ENGINE", "lualatex")
RENDER_TIMEOUT_SECONDS = int(os.environ.get("PDF_UA_TIMEOUT_SECONDS", "150"))
MAX_AST_BYTES = int(os.environ.get("PDF_UA_MAX_AST_BYTES", str(20 * 1024 * 1024)))
# Keep the tail of a LaTeX log: the first error is what callers need, and a
# full log would bloat the error response.
STDERR_TAIL_CHARS = 2000
MAX_MATH_DIAGNOSTIC_SECONDS = 30.0
DIAGNOSTIC_TIME_MARGIN_SECONDS = 2.0
MAX_DIAGNOSTIC_FORMULAS = 512
MAX_DIAGNOSTIC_LOG_BYTES = 16 * 1024 * 1024
MATH_DEFINITION = re.compile(
    r"\\(?:newcommand|renewcommand|providecommand|DeclareRobustCommand|"
    r"newenvironment|renewenvironment|global|globaldefs|def|gdef|edef|xdef|let|"
    r"futurelet|chardef|mathchardef|countdef|dimendef|skipdef|muskipdef|toksdef)\b|"
    r"\\DeclareMathOperator\*?(?![A-Za-z])"
)
RAW_TEX_FORMATS = {"latex", "tex", "context"}
# The docx writer pastes raw OpenXML into the document unchecked and drops every
# other raw format, so OpenXML is the only one worth rejecting.
RAW_DOCX_FORMATS = {"openxml"}
DOCX_MEDIA_TYPE = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
# Real documents nest a few dozen levels at most; the bound keeps a hostile AST
# from turning the scan into an unbounded walk.
MAX_AST_DEPTH = int(os.environ.get("PDF_UA_MAX_AST_DEPTH", "500"))

LOG = logging.getLogger("pdf_ua_render")
logging.basicConfig(level=logging.INFO)

app = FastAPI(title="pdf-ua-render")


def _run_version(command: list[str]) -> str:
    try:
        result = subprocess.run(command, capture_output=True, text=True, timeout=30, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return ""
    lines = result.stdout.strip().splitlines()
    return lines[0].strip() if lines else ""


def _latex_kernel() -> str:
    """Kernel release date and patch level, read from the installed latex.ltx."""
    path = _run_version(["kpsewhich", "latex.ltx"])
    if not path:
        return ""
    try:
        source = Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    release = re.search(r"\\edef\\fmtversion\s*\{([^}]+)\}", source)
    patch = re.search(r"\\def\\patch@level\s*\{([^}]+)\}", source)
    if not release:
        return ""
    return f"{release.group(1)} pl{patch.group(1)}" if patch else release.group(1)


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else ""


@lru_cache(maxsize=1)
def toolchain() -> dict[str, str]:
    """Versions of everything that shapes the PDF; computed once per process."""
    pandoc = _run_version(["pandoc", "--version"]).removeprefix("pandoc").strip()
    engine = _run_version([ENGINE, "--version"])
    return {
        "pandoc": pandoc,
        "engine": ENGINE,
        "engine_version": engine,
        "latex_kernel": _latex_kernel(),
        "template_sha256": _sha256(TEMPLATE_PATH),
        # The filters shape the files too: the formulas' alternate text, the title.
        "formula_alt_filter_sha256": _sha256(FORMULA_ALT_FILTER_PATH),
        "repeated_title_filter_sha256": _sha256(REPEATED_TITLE_FILTER_PATH),
        "docx_template_sha256": _sha256(DOCX_TEMPLATE_PATH),
    }


def _missing_components() -> list[str]:
    """What ``/render`` needs and is not there."""
    missing = [name for name in ("pandoc", ENGINE) if shutil.which(name) is None]
    if not TEMPLATE_PATH.is_file():
        missing.append(f"template {TEMPLATE_PATH}")
    for path in (FORMULA_ALT_FILTER_PATH, REPEATED_TITLE_FILTER_PATH):
        if not path.is_file():
            missing.append(f"filter {path}")
    return missing


def _missing_docx_components() -> list[str]:
    """What ``/render/docx`` needs and is not there."""
    missing = [] if shutil.which("pandoc") else ["pandoc"]
    if not DOCX_TEMPLATE_PATH.is_file():
        missing.append(f"template {DOCX_TEMPLATE_PATH}")
    if not REPEATED_TITLE_FILTER_PATH.is_file():
        missing.append(f"filter {REPEATED_TITLE_FILTER_PATH}")
    return missing


@app.get("/health")
def health() -> dict[str, Any]:
    # Both routes, each missing component once.
    missing = list(dict.fromkeys(_missing_components() + _missing_docx_components()))
    if missing:
        raise HTTPException(status_code=503, detail=f"missing: {', '.join(missing)}")
    return {"status": "ok", "version": SERVER_VERSION}


@app.get("/version")
def version() -> dict[str, Any]:
    # `capability` keeps the single-string field every sidecar reports;
    # `capabilities` lists all the routes this one serves.
    return {
        "version": SERVER_VERSION,
        **toolchain(),
        "capability": "document.export.pdf_ua",
        "capabilities": ["document.export.pdf_ua", "document.export.docx"],
    }


class AstTooDeepError(ValueError):
    pass


def _raw_tex_nodes(node: Any) -> int:
    """Count RawBlock/RawInline nodes carrying TeX anywhere in the AST."""
    return _raw_nodes(node, RAW_TEX_FORMATS)


def _raw_nodes(node: Any, formats: set[str]) -> int:
    """Count RawBlock/RawInline nodes in one of ``formats`` anywhere in the AST.

    The walk is iterative so nesting depth is bounded by MAX_AST_DEPTH, not by
    the interpreter's recursion limit.
    """
    count = 0
    stack: list[tuple[Any, int]] = [(node, 0)]
    while stack:
        current, depth = stack.pop()
        if depth > MAX_AST_DEPTH:
            raise AstTooDeepError(f"AST nests deeper than {MAX_AST_DEPTH} levels")
        if isinstance(current, list):
            stack.extend((item, depth + 1) for item in current)
        elif isinstance(current, dict):
            if current.get("t") in {"RawBlock", "RawInline"}:
                content = current.get("c")
                if isinstance(content, list) and content and str(content[0]).lower() in formats:
                    count += 1
                    continue
            stack.extend((value, depth + 1) for value in current.values())
    return count


def _parse_ast(
    content: bytes, formats: set[str] = RAW_TEX_FORMATS, label: str = "TeX"
) -> dict[str, Any]:
    if not content:
        raise HTTPException(status_code=400, detail="empty AST payload")
    if len(content) > MAX_AST_BYTES:
        raise HTTPException(status_code=413, detail=f"AST exceeds {MAX_AST_BYTES} bytes")
    try:
        ast = json.loads(content)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise HTTPException(status_code=400, detail=f"AST is not valid JSON: {exc}") from exc
    except RecursionError as exc:
        raise HTTPException(status_code=400, detail="AST nests too deeply") from exc
    if not isinstance(ast, dict) or "blocks" not in ast or "pandoc-api-version" not in ast:
        raise HTTPException(
            status_code=400, detail="payload is not a Pandoc JSON AST (blocks, pandoc-api-version)"
        )
    # The whole document, not only `blocks`: the template renders metadata
    # (title, author, date) too, so raw TeX there would reach the engine.
    try:
        raw_nodes = _raw_nodes(ast, formats)
    except AstTooDeepError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if raw_nodes:
        raise HTTPException(status_code=422, detail=f"raw {label} blocks are not accepted")
    return ast


def _check_lang(lang: str) -> None:
    if not re.fullmatch(r"[A-Za-z]{2,3}(-[A-Za-z0-9]{2,8})*", lang):
        raise HTTPException(status_code=400, detail=f"invalid language tag: {lang!r}")


def _sandboxed_env(workdir: Path) -> dict[str, str]:
    env = dict(os.environ)
    # Writes are confined to the working directory ("paranoid"). Reads are not:
    # in LuaTeX openin_any also gates Lua's io.open, and luaotfload must read
    # Unicode data files by absolute path. Rejecting raw TeX covers reads.
    env.update(openout_any="p", shell_escape="f", TMPDIR=str(workdir))
    return env


def _pdf_command(output: Path, lang: str) -> list[str]:
    return [
        "pandoc",
        "--from",
        "json",
        "--to",
        "latex-smart",
        "--standalone",
        "--syntax-highlighting=none",
        f"--pdf-engine={ENGINE}",
        f"--template={TEMPLATE_PATH}",
        f"--lua-filter={FORMULA_ALT_FILTER_PATH}",
        f"--lua-filter={REPEATED_TITLE_FILTER_PATH}",
        "-V",
        f"lang={lang}",
        "-o",
        str(output),
    ]


def _marked_math(ast: dict[str, Any], nonce: str) -> tuple[dict[str, Any], int]:
    """Add trusted diagnostic markers in the same order as Docstruct's Math walk."""
    count = 0

    def marker(kind: str, index: int) -> dict[str, Any]:
        return {
            "t": "RawInline",
            "c": ["latex", f"\\typeout{{ACESSILIA-MATH-{nonce}-{kind}-{index}}}"],
        }

    def walk(node: Any) -> Any:
        nonlocal count
        if isinstance(node, list):
            result: list[Any] = []
            for item in node:
                if isinstance(item, dict) and item.get("t") == "Math":
                    if count >= MAX_DIAGNOSTIC_FORMULAS:
                        raise ValueError("too many formulas for diagnostics")
                    result.extend((marker("S", count), item, marker("E", count)))
                    count += 1
                else:
                    result.append(walk(item))
            return result
        if isinstance(node, dict) and "c" in node:
            return {**node, "c": walk(node["c"])}
        return node

    return {**ast, "blocks": walk(ast["blocks"])}, count


def _math_texts(node: Any) -> Iterator[str]:
    """Yield formula source in the same order as Pandoc's Math nodes."""
    if isinstance(node, list):
        for item in node:
            yield from _math_texts(item)
    if isinstance(node, dict):
        if node.get("t") == "Math":
            content = node.get("c")
            if isinstance(content, list) and len(content) == 2 and isinstance(content[1], str):
                yield content[1]
            return
        if "c" in node:
            yield from _math_texts(node["c"])


def _has_math_definitions(ast: dict[str, Any], indices: list[int]) -> bool:
    """Check diagnosed formulas for common TeX definitions that can affect peers."""
    diagnosed = set(indices)
    return any(
        index in diagnosed and MATH_DEFINITION.search(source) is not None
        for index, source in enumerate(_math_texts(ast["blocks"]))
    )


def _refused_math(log: str, nonce: str, count: int) -> list[int]:
    """Accept only complete marker pairs and undefined commands inside a formula."""
    marker = re.compile(rf"ACESSILIA-MATH-{re.escape(nonce)}-([SE])-(\d+)")
    active: int | None = None
    completed: set[int] = set()
    refused: set[int] = set()
    for line in log.splitlines():
        line = line.strip()
        if match := marker.fullmatch(line):
            kind, value = match.groups()
            index = int(value)
            if index >= count:
                return []
            if kind == "S":
                if active is not None:
                    return []
                active = index
            else:
                if active != index:
                    return []
                completed.add(index)
                active = None
        elif line.startswith("!"):
            if line != "! Undefined control sequence." or active is None:
                return []
            refused.add(active)
    if active is not None or completed != set(range(count)):
        return []
    return sorted(refused)


def _diagnose_math(ast: dict[str, Any], lang: str, workdir: Path, deadline: float) -> list[int]:
    """Use one bounded draft compilation after a failed render. Failure gives no hint."""
    deadline = min(deadline, monotonic() + MAX_MATH_DIAGNOSTIC_SECONDS)
    nonce = secrets.token_hex(6)
    try:
        marked, count = _marked_math(ast, nonce)
        # With one formula the diagnosis can only return no suspect or that
        # sole formula, which the recovery path handles directly.
        if count < 2:
            return []
        tex = workdir / "math-diagnostics.tex"
        env = _sandboxed_env(workdir)
        remaining = deadline - monotonic()
        if remaining <= 0:
            return []
        converted = subprocess.run(
            _pdf_command(tex, lang),
            input=json.dumps(marked, ensure_ascii=False).encode("utf-8"),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            cwd=workdir,
            env=env,
            timeout=remaining,
            check=False,
        )
        remaining = deadline - monotonic()
        if converted.returncode or not tex.is_file() or remaining <= 0:
            return []
        compiled = subprocess.run(
            [ENGINE, "-interaction=nonstopmode", "-draftmode", "-no-shell-escape", tex.name],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            cwd=workdir,
            env=env,
            timeout=remaining,
            check=False,
        )
        log = workdir / "math-diagnostics.log"
        if (
            compiled.returncode == 0
            or not log.is_file()
            or log.stat().st_size > MAX_DIAGNOSTIC_LOG_BYTES
        ):
            return []
        return _refused_math(log.read_text(encoding="utf-8", errors="replace"), nonce, count)
    except (OSError, ValueError, RecursionError, subprocess.TimeoutExpired):
        return []


def _diagnostic_deadline(
    started: float,
    deadline: float,
    seconds_left: float | None,
    render_timeout: float | None,
    recovery_attempts: int | None,
) -> float | None:
    """Use only time beyond the renders the caller is authorized to attempt."""
    if (
        seconds_left is None
        or render_timeout is None
        or recovery_attempts is None
        or not math.isfinite(seconds_left)
        or not math.isfinite(render_timeout)
        or seconds_left <= 0
        or render_timeout <= 0
        or recovery_attempts < 2
    ):
        return None
    now = monotonic()
    remaining = seconds_left - (now - started)
    if remaining <= 0 or not math.isfinite(remaining / render_timeout):
        return None
    time_slots = int(remaining // render_timeout)
    if (slots := min(time_slots, recovery_attempts)) < 2:
        return None
    slack = remaining - slots * render_timeout - DIAGNOSTIC_TIME_MARGIN_SECONDS
    # The sidecar response must also fit inside the caller's timeout for this
    # render request. The initial compile already consumed part of that window.
    request_deadline = started + render_timeout - DIAGNOSTIC_TIME_MARGIN_SECONDS
    limit = min(deadline, now + slack, request_deadline)
    return limit if limit > now else None


@app.post("/render")
def render(
    file: Annotated[UploadFile, File(description="Pandoc JSON AST")],
    lang: Annotated[str, Form(description="BCP 47 document language")] = "pt-BR",
    math_diagnostics: Annotated[bool, Form(description="Request formula failure indices")] = False,
    recovery_seconds_left: Annotated[float | None, Form(gt=0, allow_inf_nan=False)] = None,
    render_timeout_seconds: Annotated[float | None, Form(gt=0, allow_inf_nan=False)] = None,
    recovery_attempts: Annotated[int | None, Form(ge=2, le=8)] = None,
) -> Response:
    content = file.file.read()
    ast = _parse_ast(content)
    _check_lang(lang)
    missing = _missing_components()
    if missing:
        raise HTTPException(status_code=503, detail=f"missing: {', '.join(missing)}")

    with tempfile.TemporaryDirectory(prefix="pdf-ua-") as tmp:
        workdir = Path(tmp)
        output = workdir / "document.pdf"
        command = _pdf_command(output, lang)
        started = monotonic()
        deadline = started + RENDER_TIMEOUT_SECONDS
        try:
            result = subprocess.run(
                command,
                input=content,
                capture_output=True,
                cwd=workdir,
                env=_sandboxed_env(workdir),
                timeout=RENDER_TIMEOUT_SECONDS,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise HTTPException(
                status_code=504, detail=f"rendering exceeded {RENDER_TIMEOUT_SECONDS}s"
            ) from exc
        if result.returncode != 0 or not output.is_file():
            stderr = result.stderr.decode("utf-8", errors="replace").strip()
            LOG.warning("pandoc failed (%s): %s", result.returncode, stderr[-STDERR_TAIL_CHARS:])
            if (
                math_diagnostics
                and "undefined control sequence" in stderr.lower()
                and (limit := _diagnostic_deadline(
                    started,
                    deadline,
                    recovery_seconds_left,
                    render_timeout_seconds,
                    recovery_attempts,
                )) is not None
                and (indices := _diagnose_math(ast, lang, workdir, limit))
            ):
                return JSONResponse(
                    status_code=422,
                    content={
                        "detail": f"pandoc failed: {stderr[-STDERR_TAIL_CHARS:]}",
                        "refused_math_indices": indices,
                        "refused_math_indices_complete": not _has_math_definitions(ast, indices),
                        "rejection": "undefined_command",
                    },
                )
            raise HTTPException(
                status_code=422, detail=f"pandoc failed: {stderr[-STDERR_TAIL_CHARS:]}"
            )
        pdf = output.read_bytes()

    return Response(
        content=pdf,
        media_type="application/pdf",
        headers={"X-Pdf-Standard": "ua-1", "X-Pdf-Engine": ENGINE},
    )


@app.post("/render/docx")
def render_docx(
    file: Annotated[UploadFile, File(description="Pandoc JSON AST")],
    lang: Annotated[str, Form(description="BCP 47 document language")] = "pt-BR",
) -> Response:
    content = file.file.read()
    _parse_ast(content, RAW_DOCX_FORMATS, "OpenXML")
    _check_lang(lang)
    if missing := _missing_docx_components():
        raise HTTPException(status_code=503, detail=f"missing: {', '.join(missing)}")

    with tempfile.TemporaryDirectory(prefix="docx-") as tmp:
        workdir = Path(tmp)
        output = workdir / "document.docx"
        command = [
            "pandoc",
            "--from",
            "json",
            "--to",
            "docx",
            "--standalone",
            # No file or network reads: images and includes in the AST stay out.
            "--sandbox",
            f"--template={DOCX_TEMPLATE_PATH}",
            f"--lua-filter={REPEATED_TITLE_FILTER_PATH}",
            "--metadata",
            f"lang={lang}",
            "-o",
            str(output),
        ]
        try:
            result = subprocess.run(
                command,
                input=content,
                capture_output=True,
                cwd=workdir,
                env={**os.environ, "TMPDIR": str(workdir)},
                timeout=RENDER_TIMEOUT_SECONDS,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise HTTPException(
                status_code=504, detail=f"rendering exceeded {RENDER_TIMEOUT_SECONDS}s"
            ) from exc
        if result.returncode != 0 or not output.is_file():
            stderr = result.stderr.decode("utf-8", errors="replace").strip()
            LOG.warning(
                "pandoc docx failed (%s): %s", result.returncode, stderr[-STDERR_TAIL_CHARS:]
            )
            raise HTTPException(
                status_code=422, detail=f"pandoc failed: {stderr[-STDERR_TAIL_CHARS:]}"
            )
        docx = output.read_bytes()

    return Response(content=docx, media_type=DOCX_MEDIA_TYPE)
