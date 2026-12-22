"""pdf.validate.pdf_ua: the verapdf adapter and its sidecar's report normalization."""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from acessilia_toolbox.core.capability import CapabilityRegistry
from acessilia_toolbox.core.errors import (
    InvalidInputError,
    ProviderExecutionError,
    ProviderTimeoutError,
    ProviderUnavailableError,
)
from acessilia_toolbox.core.executor import CapabilityExecutor
from acessilia_toolbox.core.provider import ProviderDescriptor, ProviderRegistry
from acessilia_toolbox.providers import create_adapter
from acessilia_toolbox.providers.verapdf import VeraPdfProvider

PROJECT_ROOT = Path(__file__).resolve().parents[2]
SERVER_PATH = PROJECT_ROOT / "docker" / "verapdf-validate" / "server.py"
FIXTURES = PROJECT_ROOT / "tests" / "fixtures" / "verapdf"
SCHEMA_PATH = PROJECT_ROOT / "schemas" / "pdf-validation-report@1.json"
SCHEMA_PATH_V2 = PROJECT_ROOT / "schemas" / "pdf-validation-report@2.json"
CAPABILITY = "pdf.validate.pdf_ua"
PDF_BYTES = b"%PDF-1.7\n% fake\n%%EOF\n"
SUPPLEMENT_NAME = "Acessilia PDF/UA-1 supplement"
VERSIONS = {
    "version": "1.0.0",
    "verapdf": "1.30.2",
    "supplement": "sha256:" + "a" * 64,
    "capability": CAPABILITY,
}
SUPPLEMENT = {
    "name": SUPPLEMENT_NAME,
    "hash": "sha256:" + "a" * 64,
    "applicable": True,
    "ran": True,
    "error": None,
    "summary": {"passed_rules": 0, "failed_rules": 1, "passed_checks": 0, "failed_checks": 1},
    "failures": [
        {
            "specification": "ISO_14289_1",
            "clause": "7.6",
            "test_number": 101,
            "description": "ListNumbering must be a PDF 1.7 value",
            "object": "SEL",
            "test": "ListNumbering == null || [...]",
            "tags": ["structure", "list"],
            "failed_checks": 1,
            "checks": [
                {
                    "context": "root/document[0]/L[0]",
                    "message": "ListNumbering Ordered is not a PDF 1.7 value",
                }
            ],
        }
    ],
}
SUPPLEMENT_DID_NOT_RUN = {
    **SUPPLEMENT,
    "ran": False,
    "error": "verapdf exited 1 running the supplement",
    "summary": None,
    "failures": [],
}
REPORT = {
    "compliant": False,
    "profile": "ua1",
    "profile_name": "PDF/UA-1 validation profile",
    "statement": "PDF file is not compliant with Validation Profile requirements.",
    "summary": {"passed_rules": 100, "failed_rules": 1, "passed_checks": 29, "failed_checks": 1},
    "failures": [
        {
            "specification": "ISO 14289-1:2014",
            "clause": "7.1",
            "test_number": 11,
            "description": "StructTreeRoot required",
            "object": "PDDocument",
            "test": "containsStructTreeRoot == true",
            "tags": ["structure"],
            "failed_checks": 1,
            "checks": [{"context": "root/document[0]", "message": "missing"}],
        }
    ],
    "supplement": SUPPLEMENT,
}


class MemoryCache:
    def __init__(self) -> None:
        self.data: dict[str, Any] = {}

    def get(self, key: str) -> Any:
        return self.data.get(key)

    def put(self, key: str, value: Any) -> None:
        self.data[key] = value


def descriptor() -> ProviderDescriptor:
    return ProviderDescriptor.model_validate(
        {
            "id": "verapdf",
            "version": "1.0",
            "transport": "http",
            "endpoint": "http://verapdf-validate:5008",
            "timeout_seconds": 5.0,
            "capabilities": [CAPABILITY],
            "media_types": ["application/pdf"],
        }
    )


def sidecar(
    validate: Callable[[httpx.Request], httpx.Response] | None = None,
    *,
    versions: dict[str, str] | None = None,
) -> tuple[Callable[[httpx.Request], httpx.Response], list[httpx.Request]]:
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if request.url.path == "/version":
            return httpx.Response(200, json=versions or VERSIONS)
        if request.url.path == "/validate":
            if validate is not None:
                return validate(request)
            return httpx.Response(200, json=REPORT)
        return httpx.Response(200, json={"status": "ok", "version": "1.0.0"})

    return handler, calls


def provider_with(handler: Callable[[httpx.Request], httpx.Response]) -> VeraPdfProvider:
    adapter = VeraPdfProvider(descriptor())
    transport = httpx.MockTransport(handler)
    adapter._client = lambda timeout=None: httpx.Client(  # type: ignore[method-assign]
        transport=transport, base_url=adapter.base_url
    )
    return adapter


def validate_pdf(
    adapter: VeraPdfProvider, *, capability_version: int = 1, **parameters: Any
) -> Any:
    return adapter.execute(
        CAPABILITY,
        PDF_BYTES,
        filename="relatorio.pdf",
        media_type="application/pdf",
        parameters=parameters,
        capability_version=capability_version,
    )


def executor_with(adapter: VeraPdfProvider, cache: MemoryCache) -> CapabilityExecutor:
    return CapabilityExecutor(
        CapabilityRegistry.from_directory(PROJECT_ROOT / "capabilities"),
        ProviderRegistry([adapter.descriptor]),
        lambda _: adapter,
        cache=cache,
    )


def run(executor: CapabilityExecutor, *, capability_version: int | None = None) -> Any:
    """Execute through the full stack; the default, like REST and MCP, is the latest version."""
    return executor.execute(
        CAPABILITY,
        PDF_BYTES,
        filename="relatorio.pdf",
        media_type="application/pdf",
        capability_version=capability_version,
    )


# ── Adapter ─────────────────────────────────────────────────────────────


def test_factory_creates_the_adapter() -> None:
    assert isinstance(create_adapter(descriptor()), VeraPdfProvider)


def test_adapter_returns_the_report_with_the_validator_identity() -> None:
    handler, calls = sidecar()
    result = validate_pdf(provider_with(handler), profile="ua2")

    assert result.outputs == ()
    assert result.document["compliant"] is False
    assert result.document["failures"][0]["clause"] == "7.1"
    assert result.document["validator"] == {
        "name": "veraPDF",
        "version": "1.0.0",
        "verapdf": "1.30.2",
    }
    validate_call = next(call for call in calls if call.url.path == "/validate")
    assert b'name="profile"\r\n\r\nua2' in validate_call.content


def test_report_matches_the_published_schema() -> None:
    jsonschema = pytest.importorskip("jsonschema")
    handler, _ = sidecar()
    document = validate_pdf(provider_with(handler)).document
    jsonschema.validate(document, json.loads(SCHEMA_PATH.read_text()))


def test_v1_drops_the_supplement_even_though_the_sidecar_reports_it() -> None:
    """Version 1 keeps its published schema and result (#124)."""
    handler, _ = sidecar()
    result = validate_pdf(provider_with(handler))
    assert "supplement" not in result.document


def test_v2_reports_the_supplement_next_to_the_standard_verdict() -> None:
    handler, _ = sidecar()
    result = validate_pdf(provider_with(handler), capability_version=2)

    assert result.document["compliant"] is False
    assert result.document["supplement"] == SUPPLEMENT


def test_v2_report_matches_its_published_schema() -> None:
    jsonschema = pytest.importorskip("jsonschema")
    handler, _ = sidecar()
    document = validate_pdf(provider_with(handler), capability_version=2).document
    jsonschema.validate(document, json.loads(SCHEMA_PATH_V2.read_text()))


def test_old_sidecar_fails_v2_explicitly_but_leaves_v1_working() -> None:
    """A sidecar that predates #124 never reports ``supplement`` at all."""
    old_report = {key: value for key, value in REPORT.items() if key != "supplement"}
    handler, _ = sidecar(lambda _: httpx.Response(200, json=old_report))

    with pytest.raises(ProviderExecutionError, match=r"lacks \['supplement'\]"):
        validate_pdf(provider_with(handler), capability_version=2)

    result = validate_pdf(provider_with(handler))
    assert result.document["compliant"] is False


def test_unknown_capability_version_is_rejected() -> None:
    handler, calls = sidecar()
    with pytest.raises(ProviderExecutionError, match=r"pdf\.validate\.pdf_ua@3"):
        validate_pdf(provider_with(handler), capability_version=3)
    assert not calls


def test_version_probe_reports_the_supplement_hash_only_for_v2() -> None:
    handler, _ = sidecar()
    adapter = provider_with(handler)

    v1 = adapter.reported_versions(capability_id=CAPABILITY, capability_version=1)
    v2 = adapter.reported_versions(capability_id=CAPABILITY, capability_version=2)

    assert v1 is not None and "supplement" not in v1
    assert v2 is not None and v2["supplement"] == VERSIONS["supplement"]


def test_unknown_profile_is_rejected_before_calling_the_sidecar() -> None:
    handler, calls = sidecar()
    with pytest.raises(InvalidInputError, match="profile"):
        validate_pdf(provider_with(handler), profile="1b")
    assert not calls


def test_versions_cover_the_verapdf_release() -> None:
    handler, _ = sidecar()
    versions = provider_with(handler).versions()
    assert versions == {"provider": "1.0.0", "version": "1.0.0", "verapdf": "1.30.2"}


@pytest.mark.parametrize("status", [400, 413, 422])
def test_rejected_pdf_is_an_input_error(status: int) -> None:
    handler, _ = sidecar(lambda _: httpx.Response(status, json={"detail": "not a PDF"}))
    with pytest.raises(InvalidInputError, match="not a PDF"):
        validate_pdf(provider_with(handler))


@pytest.mark.parametrize(
    ("status", "error"),
    [
        (504, ProviderTimeoutError),
        (503, ProviderUnavailableError),
        (500, ProviderExecutionError),
    ],
)
def test_sidecar_failures_map_to_provider_errors(status: int, error: type[Exception]) -> None:
    handler, _ = sidecar(lambda _: httpx.Response(status, json={"detail": "boom"}))
    with pytest.raises(error):
        validate_pdf(provider_with(handler))


def test_incomplete_report_is_an_execution_error() -> None:
    handler, _ = sidecar(lambda _: httpx.Response(200, json={"compliant": True}))
    with pytest.raises(ProviderExecutionError, match="lacks"):
        validate_pdf(provider_with(handler))


def test_unreachable_sidecar_is_unavailable() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    with pytest.raises(ProviderUnavailableError):
        validate_pdf(provider_with(handler))


# ── Executor ────────────────────────────────────────────────────────────


def test_capability_runs_through_the_executor_and_caches_the_report() -> None:
    handler, calls = sidecar()
    cache = MemoryCache()
    executor = executor_with(provider_with(handler), cache)

    first = run(executor)
    second = run(executor)

    assert first.document["compliant"] is False
    assert not first.provenance.cache_hit
    assert second.provenance.cache_hit
    assert sum(call.url.path == "/validate" for call in calls) == 1


def test_verapdf_upgrade_changes_the_cache_key() -> None:
    cache = MemoryCache()
    handler, _ = sidecar()
    before = run(executor_with(provider_with(handler), cache))
    upgraded, calls = sidecar(versions={**VERSIONS, "verapdf": "1.32.0"})
    after = run(executor_with(provider_with(upgraded), cache))

    assert before.provenance.cache_key != after.provenance.cache_key
    assert not after.provenance.cache_hit
    assert any(call.url.path == "/validate" for call in calls)


def test_version_1_still_works_against_the_same_report() -> None:
    """Pinning ``version=1`` through the executor keeps the published @1 result."""
    handler, _ = sidecar()
    cache = MemoryCache()
    result = run(executor_with(provider_with(handler), cache), capability_version=1)

    assert result.document["compliant"] is False
    assert "supplement" not in result.document
    assert result.provenance.capability_version == 1


def test_supplement_hash_change_is_a_new_v2_cache_key_only() -> None:
    """Editing the supplement profile invalidates @2 cache entries, not @1 (#124)."""
    cache = MemoryCache()
    handler, _ = sidecar()
    before_v1 = run(executor_with(provider_with(handler), cache), capability_version=1)
    before_v2 = run(executor_with(provider_with(handler), cache), capability_version=2)

    edited, calls = sidecar(versions={**VERSIONS, "supplement": "sha256:" + "b" * 64})
    after_v1 = run(executor_with(provider_with(edited), cache), capability_version=1)
    after_v2 = run(executor_with(provider_with(edited), cache), capability_version=2)

    assert before_v2.provenance.cache_key != after_v2.provenance.cache_key
    assert not after_v2.provenance.cache_hit
    assert before_v1.provenance.cache_key == after_v1.provenance.cache_key
    assert after_v1.provenance.cache_hit
    assert sum(call.url.path == "/validate" for call in calls) == 1


def test_v2_supplement_that_did_not_run_is_not_cached() -> None:
    """A failed supplement is returned but retried, not replayed for the TTL (#337)."""
    cache = MemoryCache()
    handler, calls = sidecar(
        lambda _: httpx.Response(200, json={**REPORT, "supplement": SUPPLEMENT_DID_NOT_RUN})
    )
    executor = executor_with(provider_with(handler), cache)

    first = run(executor)
    second = run(executor)

    assert first.document["supplement"]["ran"] is False
    assert first.provenance.cache_key is None
    assert second.provenance.cache_hit is False
    assert not cache.data
    assert sum(call.url.path == "/validate" for call in calls) == 2


def test_v2_ua2_supplement_not_applicable_is_cached() -> None:
    """Not applicable is not a failure: the ua2 report stays cacheable (#337)."""
    cache = MemoryCache()
    not_applicable = {
        **SUPPLEMENT,
        "applicable": False,
        "ran": False,
        "summary": None,
        "failures": [],
    }
    handler, calls = sidecar(
        lambda _: httpx.Response(
            200,
            json={
                **REPORT,
                "profile": "ua2",
                "profile_name": "PDF/UA-2 + Tagged PDF validation profile",
                "supplement": not_applicable,
            },
        )
    )
    executor = executor_with(provider_with(handler), cache)

    run(executor)
    second = run(executor)

    assert second.provenance.cache_hit is True
    assert sum(call.url.path == "/validate" for call in calls) == 1


def test_v1_keeps_its_caching_behaviour_when_the_supplement_did_not_run() -> None:
    """Version 1's result carries no supplement, so #337 leaves it unchanged."""
    cache = MemoryCache()
    handler, calls = sidecar(
        lambda _: httpx.Response(200, json={**REPORT, "supplement": SUPPLEMENT_DID_NOT_RUN})
    )
    executor = executor_with(provider_with(handler), cache)

    first = run(executor, capability_version=1)
    second = run(executor, capability_version=1)

    assert "supplement" not in first.document
    assert second.provenance.cache_hit is True
    assert sum(call.url.path == "/validate" for call in calls) == 1


# ── Sidecar server ──────────────────────────────────────────────────────


def load_server(name: str = "verapdf_validate_server") -> Any:
    spec = importlib.util.spec_from_file_location(name, SERVER_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def server() -> Any:
    return load_server()


def fixture(name: str) -> dict[str, Any]:
    return json.loads((FIXTURES / f"{name}.json").read_text())


def test_normalizes_a_compliant_verapdf_report(server: Any) -> None:
    report = server.normalize_report(fixture("compliant"), "ua1")
    assert report["compliant"] is True
    assert report["profile_name"] == "PDF/UA-1 validation profile"
    assert report["summary"] == {
        "passed_rules": 106,
        "failed_rules": 0,
        "passed_checks": 235,
        "failed_checks": 0,
    }
    assert report["failures"] == []


def test_normalizes_a_non_compliant_verapdf_report(server: Any) -> None:
    report = server.normalize_report(fixture("non-compliant"), "ua1")
    assert report["compliant"] is False
    assert report["summary"]["failed_rules"] == len(report["failures"]) == 6
    structure = next(
        f for f in report["failures"] if f["clause"] == "7.1" and f["test_number"] == 11
    )
    assert structure["specification"] == "ISO 14289-1:2014"
    assert structure["checks"] == [
        {
            "context": "root/document[0]",
            "message": "StructTreeRoot entry is not present in the document catalog",
        }
    ]
    # The temporary path veraPDF reports must not leak into the result.
    assert "document.pdf" not in json.dumps(report)


def test_caps_the_listed_checks_but_keeps_the_true_count(server: Any) -> None:
    raw = fixture("non-compliant")
    rule = raw["report"]["jobs"][0]["validationResult"][0]["details"]["ruleSummaries"][0]
    rule["checks"] = [dict(rule["checks"][0], context=f"page[{i}]") for i in range(50)]
    rule["failedChecks"] = 50

    failure = server.normalize_report(raw, "ua1")["failures"][0]
    assert failure["failed_checks"] == 50
    assert len(failure["checks"]) == server.MAX_CHECKS_PER_RULE


def test_accepts_the_pre_1_26_single_result_object(server: Any) -> None:
    raw = fixture("compliant")
    job = raw["report"]["jobs"][0]
    job["validationResult"] = job["validationResult"][0]
    assert server.normalize_report(raw, "ua1")["compliant"] is True


def test_unparsable_pdf_is_a_caller_error(server: Any) -> None:
    with pytest.raises(server.ReportError, match="PARSE") as excinfo:
        server.normalize_report(fixture("parse-error"), "ua1")
    assert excinfo.value.caller_error


def test_report_without_jobs_is_a_server_error(server: Any) -> None:
    with pytest.raises(server.ReportError) as excinfo:
        server.normalize_report({"report": {"jobs": []}}, "ua1")
    assert not excinfo.value.caller_error


# ── Acessilia PDF/UA-1 supplement (#124) ─────────────────────────────────


def test_normalizes_a_failing_supplement_report(server: Any) -> None:
    section = server.normalize_supplement_report(fixture("supplement-ordered"))
    assert section["applicable"] is True
    assert section["ran"] is True
    assert section["error"] is None
    assert section["summary"]["failed_rules"] == len(section["failures"]) == 1
    assert section["failures"][0]["clause"] == "7.6"
    assert "Ordered" in section["failures"][0]["checks"][0]["message"]


def test_normalizes_a_passing_supplement_report(server: Any) -> None:
    section = server.normalize_supplement_report(fixture("supplement-decimal"))
    assert section["applicable"] is True
    assert section["ran"] is True
    assert section["error"] is None
    assert section["summary"]["failed_rules"] == 0
    assert section["failures"] == []


def test_supplement_with_the_wrong_profile_name_is_a_report_error(server: Any) -> None:
    with pytest.raises(server.ReportError, match="expected one"):
        server.normalize_supplement_report(fixture("non-compliant"))


def test_run_verapdf_attaches_the_supplement_for_ua1(
    server: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    reports = iter(["non-compliant", "supplement-ordered"])
    commands: list[list[str]] = []

    def fake_run(command: list[str], **_: Any) -> subprocess.CompletedProcess[bytes]:
        commands.append(command)
        stdout = (FIXTURES / f"{next(reports)}.json").read_bytes()
        return subprocess.CompletedProcess(command, 1, stdout=stdout, stderr=b"")

    monkeypatch.setattr(server.subprocess, "run", fake_run)
    pdf = tmp_path / "document.pdf"
    pdf.write_bytes(PDF_BYTES)

    report = server.run_verapdf(pdf, "ua1")

    assert len(commands) == 2
    assert commands[0][1:5] == ["--format", "json", "--flavour", "ua1"]
    assert commands[1][1:3] == ["--format", "json"]
    assert commands[1][3] == "--profile"
    assert report["supplement"]["applicable"] is True
    assert report["supplement"]["ran"] is True
    assert report["supplement"]["failures"]


def test_run_verapdf_marks_the_supplement_not_applicable_for_ua2(
    server: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    commands: list[list[str]] = []

    def fake_run(command: list[str], **_: Any) -> subprocess.CompletedProcess[bytes]:
        commands.append(command)
        stdout = (FIXTURES / "non-compliant-ua2.json").read_bytes()
        return subprocess.CompletedProcess(command, 1, stdout=stdout, stderr=b"")

    monkeypatch.setattr(server.subprocess, "run", fake_run)
    pdf = tmp_path / "document.pdf"
    pdf.write_bytes(PDF_BYTES)

    report = server.run_verapdf(pdf, "ua2")

    assert len(commands) == 1
    assert report["supplement"] == {
        "name": server.SUPPLEMENT_NAME,
        "hash": server.supplement_hash(),
        "applicable": False,
        "ran": False,
        "error": None,
        "summary": None,
        "failures": [],
    }


def test_supplement_failure_does_not_lose_the_standard_result(
    server: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A supplement that errors out must not be mistaken for zero failures."""
    reports = iter(["compliant", "parse-error"])

    def fake_run(command: list[str], **_: Any) -> subprocess.CompletedProcess[bytes]:
        stdout = (FIXTURES / f"{next(reports)}.json").read_bytes()
        return subprocess.CompletedProcess(command, 1, stdout=stdout, stderr=b"")

    monkeypatch.setattr(server.subprocess, "run", fake_run)
    pdf = tmp_path / "document.pdf"
    pdf.write_bytes(PDF_BYTES)

    report = server.run_verapdf(pdf, "ua1")

    assert report["compliant"] is True
    supplement = report["supplement"]
    assert supplement["ran"] is False
    assert supplement["error"] is not None
    assert supplement["summary"] is None
    assert supplement["failures"] == []


def test_supplement_does_not_start_once_the_shared_budget_is_spent(
    server: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    section = server._run_supplement(Path("/nonexistent.pdf"), 0.1)
    assert section["ran"] is False
    assert section["applicable"] is True
    assert "budget" in section["error"]


def test_supplement_timeout_is_reported_without_raising(
    server: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def fake_run(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        raise subprocess.TimeoutExpired(cmd=command, timeout=kwargs.get("timeout", 0))

    monkeypatch.setattr(server.subprocess, "run", fake_run)
    section = server._run_supplement(tmp_path / "document.pdf", 30.0)
    assert section["ran"] is False
    assert section["applicable"] is True
    assert "exceeded" in section["error"]


@pytest.fixture
def client(server: Any) -> TestClient:
    return TestClient(server.app)


def post_pdf(client: TestClient, body: bytes, **data: str) -> httpx.Response:
    return client.post("/validate", files={"file": ("a.pdf", body, "application/pdf")}, data=data)


@pytest.mark.parametrize(
    ("body", "data"),
    [
        (b"", {}),
        (b"<html>not a pdf</html>", {}),
        (PDF_BYTES, {"profile": "1b"}),
    ],
    ids=["empty", "no-pdf-header", "unknown-profile"],
)
def test_server_rejects_bad_requests(client: TestClient, body: bytes, data: dict[str, str]) -> None:
    assert post_pdf(client, body, **data).status_code == 400


def fake_verapdf(
    monkeypatch: pytest.MonkeyPatch,
    server: Any,
    report: str,
    *,
    flavour: str = "ua1",
    supplement_report: str | None = None,
) -> list[list[str]]:
    """Replace the CLI with one that returns stored veraPDF reports.

    ``supplement_report`` names the fixture served for the second,
    ``--profile`` call that a ``ua1`` validation also makes; ``report`` always
    serves the first, ``--flavour`` call. When ``supplement_report`` is
    omitted, the supplement call reuses ``report``, whose ``profileName`` does
    not match the supplement's, so it surfaces as a non-fatal "did not run".
    """
    commands: list[list[str]] = []

    def fake_run(command: list[str], **_: Any) -> subprocess.CompletedProcess[bytes]:
        commands.append(command)
        if "--profile" in command:
            name = supplement_report or report
            stdout = (FIXTURES / f"{name}.json").read_bytes()
            return subprocess.CompletedProcess(command, 1, stdout=stdout, stderr=b"")
        assert command[1:5] == ["--format", "json", "--flavour", flavour]
        stdout = (FIXTURES / f"{report}.json").read_bytes()
        return subprocess.CompletedProcess(command, 1, stdout=stdout, stderr=b"")

    monkeypatch.setattr(server.shutil, "which", lambda _: "/usr/bin/verapdf")
    monkeypatch.setattr(server.subprocess, "run", fake_run)
    return commands


@pytest.mark.parametrize(
    ("profile", "report", "profile_name", "expected_commands"),
    [
        ("ua1", "non-compliant", "PDF/UA-1 validation profile", 2),
        ("ua2", "non-compliant-ua2", "PDF/UA-2 + Tagged PDF validation profile", 1),
    ],
)
def test_server_passes_each_profile_to_verapdf(
    client: TestClient,
    server: Any,
    monkeypatch: pytest.MonkeyPatch,
    profile: str,
    report: str,
    profile_name: str,
    expected_commands: int,
) -> None:
    commands = fake_verapdf(monkeypatch, server, report, flavour=profile)
    response = post_pdf(client, PDF_BYTES, profile=profile)

    assert response.status_code == 200, response.text
    assert len(commands) == expected_commands
    body = response.json()
    assert body["profile"] == profile
    assert body["profile_name"] == profile_name
    assert body["compliant"] is False
    assert body["supplement"]["applicable"] is (profile == "ua1")


def test_server_includes_the_supplement_result_for_ua1(
    client: TestClient, server: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_verapdf(monkeypatch, server, "non-compliant", supplement_report="supplement-ordered")
    response = post_pdf(client, PDF_BYTES, profile="ua1")
    assert response.status_code == 200, response.text
    supplement = response.json()["supplement"]
    assert supplement["ran"] is True
    assert supplement["failures"]


@pytest.mark.parametrize(
    ("profile", "report"),
    [("ua1", "non-compliant"), ("ua2", "non-compliant-ua2")],
)
def test_missing_supplement_profile_keeps_the_standard_verdict(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, profile: str, report: str
) -> None:
    """An unreadable supplement profile costs the supplement, never the verdict (#337)."""
    monkeypatch.setenv("VERAPDF_UA1_SUPPLEMENT_PATH", str(tmp_path / "missing-supplement.xml"))
    fresh = load_server("verapdf_validate_server_missing_profile")
    commands: list[list[str]] = []

    def fake_run(command: list[str], **_: Any) -> subprocess.CompletedProcess[bytes]:
        commands.append(command)
        stdout = (FIXTURES / f"{report}.json").read_bytes()
        return subprocess.CompletedProcess(command, 1, stdout=stdout, stderr=b"")

    monkeypatch.setattr(fresh.shutil, "which", lambda _: "/usr/bin/verapdf")
    monkeypatch.setattr(fresh.subprocess, "run", fake_run)
    response = post_pdf(TestClient(fresh.app), PDF_BYTES, profile=profile)

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["compliant"] is False
    supplement = body["supplement"]
    assert supplement["hash"] == ""
    assert supplement["applicable"] is (profile == "ua1")
    assert supplement["ran"] is False
    if profile == "ua1":
        assert "cannot read the supplement profile" in supplement["error"]
    else:
        assert supplement["error"] is None
    # A profile that cannot be read is never handed to veraPDF.
    assert len(commands) == 1


def test_server_rejects_a_report_for_another_profile(
    client: TestClient, server: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_verapdf(monkeypatch, server, "non-compliant-ua2")
    response = post_pdf(client, PDF_BYTES, profile="ua1")
    assert response.status_code == 500
    assert "PDF/UA-1" in response.json()["detail"]


def test_report_with_several_matching_results_is_a_server_error(server: Any) -> None:
    raw = fixture("compliant")
    results = raw["report"]["jobs"][0]["validationResult"]
    results.append(dict(results[0], compliant=False))
    with pytest.raises(server.ReportError, match="expected one") as excinfo:
        server.normalize_report(raw, "ua1")
    assert not excinfo.value.caller_error


def test_server_streams_the_upload_and_stops_at_the_size_limit(
    client: TestClient, server: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    commands = fake_verapdf(monkeypatch, server, "compliant")
    monkeypatch.setattr(server, "UPLOAD_CHUNK_BYTES", 16)
    monkeypatch.setattr(server, "MAX_PDF_BYTES", 64)

    assert post_pdf(client, PDF_BYTES + b"x" * 64).status_code == 413
    assert not commands
    # A body spanning several chunks is copied whole; the header check still applies.
    assert post_pdf(client, PDF_BYTES + b"x" * 30).status_code == 200
    assert post_pdf(client, b"x" * 20 + b"%PDF-1.7").status_code == 200
    assert post_pdf(client, b"x" * 60).status_code == 400


def test_server_maps_a_parse_failure_to_422(
    client: TestClient, server: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fake_run(command: list[str], **_: Any) -> subprocess.CompletedProcess[bytes]:
        assert command[1:5] == ["--format", "json", "--flavour", "ua1"]
        stdout = (FIXTURES / "parse-error.json").read_bytes()
        return subprocess.CompletedProcess(command, 7, stdout=stdout, stderr=b"")

    monkeypatch.setattr(server.shutil, "which", lambda _: "/usr/bin/verapdf")
    monkeypatch.setattr(server.subprocess, "run", fake_run)
    response = post_pdf(client, PDF_BYTES)
    assert response.status_code == 422
    assert "PARSE" in response.json()["detail"]


def test_server_maps_a_missing_report_to_500(
    client: TestClient, server: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fake_run(command: list[str], **_: Any) -> subprocess.CompletedProcess[bytes]:
        return subprocess.CompletedProcess(command, 2, stdout=b"", stderr=b"bad arguments")

    monkeypatch.setattr(server.shutil, "which", lambda _: "/usr/bin/verapdf")
    monkeypatch.setattr(server.subprocess, "run", fake_run)
    response = post_pdf(client, PDF_BYTES)
    assert response.status_code == 500
    assert "bad arguments" in response.json()["detail"]


def test_server_reports_503_without_verapdf(
    client: TestClient, server: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(server.shutil, "which", lambda _: None)
    assert client.get("/health").status_code == 503
    assert post_pdf(client, PDF_BYTES).status_code == 503
