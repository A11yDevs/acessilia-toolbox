"""veraPDF sidecar that checks a PDF against the PDF/UA validation profiles.

veraPDF is pinned by docker/verapdf-validate.Dockerfile. ``/version`` reports
its release together with this server's version; the adapter feeds both into
the execution cache key, so a veraPDF upgrade re-validates instead of serving
a verdict produced by older rules.

A non-compliant PDF is a successful validation: the report says what failed.
Only a file veraPDF cannot read (not a PDF, damaged, encrypted) is a caller
error.

On the ``ua1`` profile, every validation also runs the Acessilia PDF/UA-1
supplement (A11yDevs/acessilia-toolbox#124): a second, narrower veraPDF run
with ``--profile profiles/acessilia-ua1-supplement.xml``, covering Matterhorn
Protocol 1.1 checks the published PDF/UA-1 profile does not run
(``ListNumbering`` first). Its result is reported in its own ``supplement``
section, never folded into the standard profile's ``compliant`` verdict, and
the two runs share ``VALIDATE_TIMEOUT_SECONDS`` as one budget so the sidecar
never doubles its advertised per-file limit. The ``ua2`` profile has no
supplement; the report says so explicitly rather than omitting the section,
so a caller can never read "not applicable" as "no failures". A caller on an
older contract version that does not know about the supplement is unaffected:
it is reported alongside the standard fields, which keep their own meaning.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
from functools import lru_cache
from pathlib import Path
from time import perf_counter
from typing import Annotated, Any

from fastapi import FastAPI, File, Form, HTTPException, UploadFile

SERVER_VERSION = "1.1.0"
VERAPDF = os.environ.get("VERAPDF_BIN", "verapdf")
VALIDATE_TIMEOUT_SECONDS = int(os.environ.get("VERAPDF_TIMEOUT_SECONDS", "240"))
MAX_PDF_BYTES = int(os.environ.get("VERAPDF_MAX_PDF_BYTES", str(200 * 1024 * 1024)))
# veraPDF lists every failed check of a rule; a badly tagged book has thousands.
# The rule summary keeps the true count, the report keeps the first few contexts.
MAX_CHECKS_PER_RULE = int(os.environ.get("VERAPDF_MAX_CHECKS_PER_RULE", "5"))
# Profiles this capability exposes: veraPDF's --flavour value and the prefix of
# the profileName it reports, which picks the matching result from the report.
PROFILES = {
    "ua1": ("ua1", "PDF/UA-1"),
    "ua2": ("ua2", "PDF/UA-2"),
}
UPLOAD_CHUNK_BYTES = 1024 * 1024
STDERR_TAIL_CHARS = 2000

# The Acessilia PDF/UA-1 supplement (#124): a custom veraPDF profile run only
# for "ua1", next to the standard profile. Its name must match the <name> the
# profile XML declares, which is how veraPDF's own report names the result.
SUPPLEMENT_NAME = "Acessilia PDF/UA-1 supplement"
SUPPLEMENT_PROFILE_PATH = Path(
    os.environ.get("VERAPDF_UA1_SUPPLEMENT_PATH")
    or Path(__file__).parent / "profiles" / "acessilia-ua1-supplement.xml"
)
# Below this many seconds left in the shared budget, the supplement does not
# start: a partial run would not leave enough time to read its own result.
MIN_SUPPLEMENT_BUDGET_SECONDS = 5.0

LOG = logging.getLogger("verapdf_validate")
logging.basicConfig(level=logging.INFO)

app = FastAPI(title="verapdf-validate")


class ReportError(ValueError):
    """veraPDF ran but produced no usable validation result."""

    def __init__(self, message: str, *, caller_error: bool) -> None:
        super().__init__(message)
        self.caller_error = caller_error


@lru_cache(maxsize=1)
def toolchain() -> dict[str, str]:
    """veraPDF release and the supplement profile's identity; computed once per process."""
    try:
        result = subprocess.run(
            [VERAPDF, "--version"], capture_output=True, text=True, timeout=60, check=False
        )
        match = re.search(r"veraPDF\s+(\S+)", result.stdout)
        verapdf = match.group(1) if match else ""
    except (OSError, subprocess.TimeoutExpired):
        verapdf = ""
    return {"verapdf": verapdf, "supplement": _supplement_identity()}


@lru_cache(maxsize=1)
def supplement_hash() -> str:
    """Content identity of the supplement profile XML.

    Enters ``/version``, the ``supplement`` report section and (through the
    adapter's version probe) the execution cache key, so an edit to the
    profile is a new cache entry rather than a stale reused verdict.
    """
    return "sha256:" + hashlib.sha256(SUPPLEMENT_PROFILE_PATH.read_bytes()).hexdigest()


def _supplement_identity() -> str:
    """The supplement profile hash, or ``""`` when the profile cannot be read.

    An unreadable profile is a deployment misconfiguration: it must cost the
    supplement, never the standard verdict, so no path may raise from here.
    """
    try:
        return supplement_hash()
    except OSError:
        return ""


@app.get("/health")
def health() -> dict[str, Any]:
    if shutil.which(VERAPDF) is None:
        raise HTTPException(status_code=503, detail=f"missing: {VERAPDF}")
    return {"status": "ok", "version": SERVER_VERSION}


@app.get("/version")
def version() -> dict[str, str]:
    return {"version": SERVER_VERSION, **toolchain(), "capability": "pdf.validate.pdf_ua"}


def _int(value: Any) -> int:
    return value if isinstance(value, int) else 0


def _failure(rule: dict[str, Any]) -> dict[str, Any]:
    checks = [
        {"context": str(check.get("context", "")), "message": str(check.get("errorMessage", ""))}
        for check in rule.get("checks") or []
        if isinstance(check, dict) and check.get("status") == "failed"
    ]
    return {
        "specification": str(rule.get("specification", "")),
        "clause": str(rule.get("clause", "")),
        "test_number": _int(rule.get("testNumber")),
        "description": str(rule.get("description", "")),
        "object": str(rule.get("object", "")),
        "test": str(rule.get("test", "")),
        "tags": [str(tag) for tag in rule.get("tags") or []],
        "failed_checks": _int(rule.get("failedChecks")),
        "checks": checks[:MAX_CHECKS_PER_RULE],
    }


def _validation_results(raw: dict[str, Any]) -> list[Any]:
    """The report's ``validationResult`` entries, or raise why there are none.

    Shared by the standard and supplement normalizers: both read the same
    veraPDF JSON shape, differing only in which named result they pick.
    """
    try:
        job = raw["report"]["jobs"][0]
    except (KeyError, IndexError, TypeError) as exc:
        raise ReportError("veraPDF report has no job", caller_error=False) from exc

    results = job.get("validationResult")
    # Older releases emit an object, 1.26+ a list with one entry per profile.
    if isinstance(results, dict):
        results = [results]
    if not results:
        exception = job.get("taskException") or {}
        kind = str(exception.get("type", "")).upper()
        message = str(exception.get("exceptionMessage") or exception.get("exception") or "")
        # PARSE and ENCRYPTION describe the uploaded file; anything else is ours.
        caller_error = kind in {"PARSE", "ENCRYPTION"}
        raise ReportError(
            f"veraPDF could not validate the file ({kind or 'unknown'}): {message}",
            caller_error=caller_error,
        )
    return results


def normalize_report(raw: dict[str, Any], profile: str) -> dict[str, Any]:
    """Reduce veraPDF's JSON report for one file to the capability's contract.

    The report names the file by its temporary path, so nothing from
    ``itemDetails`` is carried over.
    """
    results = _validation_results(raw)

    # 1.30 returns exactly one result per --flavour. Match it by name anyway, so
    # a release that adds a profile can never pass another profile's numbers off
    # as the requested one.
    prefix = PROFILES[profile][1]
    matching = [
        item
        for item in results
        if isinstance(item, dict) and str(item.get("profileName", "")).startswith(prefix)
    ]
    if len(matching) != 1:
        names = [item.get("profileName") for item in results if isinstance(item, dict)]
        raise ReportError(
            f"expected one {prefix} result in the veraPDF report, got {names}",
            caller_error=False,
        )
    result = matching[0]
    details = result.get("details") or {}
    rules = details.get("ruleSummaries") or []
    return {
        "compliant": bool(result.get("compliant")),
        "profile": profile,
        "profile_name": str(result.get("profileName", "")),
        "statement": str(result.get("statement", "")),
        "summary": {
            "passed_rules": _int(details.get("passedRules")),
            "failed_rules": _int(details.get("failedRules")),
            "passed_checks": _int(details.get("passedChecks")),
            "failed_checks": _int(details.get("failedChecks")),
        },
        "failures": [
            _failure(rule)
            for rule in rules
            if isinstance(rule, dict) and str(rule.get("status", "")).lower() == "failed"
        ],
    }


def _supplement_section(
    *,
    applicable: bool,
    ran: bool,
    error: str | None,
    summary: dict[str, int] | None = None,
    failures: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """One ``supplement`` report section; every return path goes through here.

    ``ran`` is ``False`` both when the supplement does not apply (``ua2``,
    ``error`` stays ``None``) and when it failed to run on ``ua1`` (``error``
    names why). Either way ``summary`` and ``failures`` stay empty, so neither
    case can be read as "the supplement ran and found nothing".
    """
    return {
        "name": SUPPLEMENT_NAME,
        "hash": _supplement_identity(),
        "applicable": applicable,
        "ran": ran,
        "error": error,
        "summary": summary,
        "failures": failures or [],
    }


def normalize_supplement_report(raw: dict[str, Any]) -> dict[str, Any]:
    """Reduce veraPDF's custom-profile report to the supplement's own section."""
    results = _validation_results(raw)
    matching = [
        item
        for item in results
        if isinstance(item, dict) and str(item.get("profileName", "")) == SUPPLEMENT_NAME
    ]
    if len(matching) != 1:
        names = [item.get("profileName") for item in results if isinstance(item, dict)]
        raise ReportError(
            f"expected one {SUPPLEMENT_NAME!r} result in the veraPDF report, got {names}",
            caller_error=False,
        )
    result = matching[0]
    details = result.get("details") or {}
    rules = details.get("ruleSummaries") or []
    return _supplement_section(
        applicable=True,
        ran=True,
        error=None,
        summary={
            "passed_rules": _int(details.get("passedRules")),
            "failed_rules": _int(details.get("failedRules")),
            "passed_checks": _int(details.get("passedChecks")),
            "failed_checks": _int(details.get("failedChecks")),
        },
        failures=[
            _failure(rule)
            for rule in rules
            if isinstance(rule, dict) and str(rule.get("status", "")).lower() == "failed"
        ],
    )


def _run_supplement(pdf: Path, remaining_seconds: float) -> dict[str, Any]:
    """Run the Acessilia PDF/UA-1 supplement within what the standard run left.

    A supplement failure never loses the standard result: every path here
    returns a report section instead of raising.
    """
    try:
        supplement_hash()
    except OSError as exc:
        return _supplement_section(
            applicable=True,
            ran=False,
            error=f"cannot read the supplement profile: {exc}",
        )
    if remaining_seconds < MIN_SUPPLEMENT_BUDGET_SECONDS:
        return _supplement_section(
            applicable=True,
            ran=False,
            error=f"no time left in the {VALIDATE_TIMEOUT_SECONDS}s validation budget",
        )
    command = [VERAPDF, "--format", "json", "--profile", str(SUPPLEMENT_PROFILE_PATH), str(pdf)]
    try:
        result = subprocess.run(
            command, capture_output=True, cwd=pdf.parent, timeout=remaining_seconds, check=False
        )
    except subprocess.TimeoutExpired:
        return _supplement_section(
            applicable=True,
            ran=False,
            error=(
                f"supplement validation exceeded its {remaining_seconds:.0f}s "
                "share of the budget"
            ),
        )
    try:
        raw = json.loads(result.stdout)
    except (UnicodeDecodeError, json.JSONDecodeError):
        stderr = result.stderr.decode("utf-8", errors="replace").strip()
        LOG.warning(
            "verapdf supplement failed (%s): %s", result.returncode, stderr[-STDERR_TAIL_CHARS:]
        )
        return _supplement_section(
            applicable=True,
            ran=False,
            error=f"verapdf exited {result.returncode} running the supplement",
        )
    try:
        return normalize_supplement_report(raw)
    except ReportError as exc:
        return _supplement_section(applicable=True, ran=False, error=str(exc))


def run_verapdf(pdf: Path, profile: str) -> dict[str, Any]:
    """Validate one file and return the normalized report.

    For ``ua1`` this also runs the supplement, inside the same
    ``VALIDATE_TIMEOUT_SECONDS`` budget as the standard run: the two
    executions never add up to more than the single budget the provider's own
    timeout assumes (#124).
    """
    command = [VERAPDF, "--format", "json", "--flavour", PROFILES[profile][0], str(pdf)]
    started = perf_counter()
    try:
        result = subprocess.run(
            command,
            capture_output=True,
            cwd=pdf.parent,
            timeout=VALIDATE_TIMEOUT_SECONDS,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise HTTPException(
            status_code=504, detail=f"validation exceeded {VALIDATE_TIMEOUT_SECONDS}s"
        ) from exc
    # Exit codes: 0 compliant, 1 not compliant, 7 unreadable file; the JSON
    # report is what decides, the code only explains a missing report.
    try:
        raw = json.loads(result.stdout)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        stderr = result.stderr.decode("utf-8", errors="replace").strip()
        LOG.warning("verapdf failed (%s): %s", result.returncode, stderr[-STDERR_TAIL_CHARS:])
        raise HTTPException(
            status_code=500,
            detail=f"verapdf exited {result.returncode}: {stderr[-STDERR_TAIL_CHARS:]}",
        ) from exc
    try:
        report = normalize_report(raw, profile)
    except ReportError as exc:
        raise HTTPException(status_code=422 if exc.caller_error else 500, detail=str(exc)) from exc

    if profile != "ua1":
        report["supplement"] = _supplement_section(applicable=False, ran=False, error=None)
        return report

    remaining = VALIDATE_TIMEOUT_SECONDS - (perf_counter() - started)
    report["supplement"] = _run_supplement(pdf, remaining)
    return report


@app.post("/validate")
def validate(
    file: Annotated[UploadFile, File(description="PDF to validate")],
    profile: Annotated[str, Form(description="Validation profile: ua1 or ua2")] = "ua1",
) -> dict[str, Any]:
    if profile not in PROFILES:
        raise HTTPException(
            status_code=400,
            detail=f"unknown profile {profile!r}; expected one of {sorted(PROFILES)}",
        )
    with tempfile.TemporaryDirectory(prefix="verapdf-") as tmp:
        pdf = Path(tmp) / "document.pdf"
        _save_upload(file, pdf)
        if shutil.which(VERAPDF) is None:
            raise HTTPException(status_code=503, detail=f"missing: {VERAPDF}")
        return run_verapdf(pdf, profile)


def _save_upload(file: UploadFile, destination: Path) -> None:
    """Copy the upload to disk in chunks, so an oversized body never sits in memory."""
    total = 0
    head = b""
    with destination.open("wb") as out:
        while chunk := file.file.read(UPLOAD_CHUNK_BYTES):
            total += len(chunk)
            if total > MAX_PDF_BYTES:
                raise HTTPException(status_code=413, detail=f"PDF exceeds {MAX_PDF_BYTES} bytes")
            if len(head) < 1024:
                head += chunk[: 1024 - len(head)]
            out.write(chunk)
    if total == 0:
        raise HTTPException(status_code=400, detail="empty PDF payload")
    # PDF readers accept the header anywhere in the first kilobyte.
    if b"%PDF-" not in head:
        raise HTTPException(status_code=400, detail="payload is not a PDF (no %PDF- header)")
