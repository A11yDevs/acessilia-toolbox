"""Real TCP HTTP and process/container restarts on the qualified Dockerfile image.

Run explicitly, serialized: TOOLBOX_DURABLE_TEST_IMAGE=toolbox-identity-255:local
test-heavy .venv/bin/pytest tests/integration/test_durable_http_process.py -q
No runtime/version monkeypatches are used. Host reboot/power loss is not tested.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx
import jsonschema
import pytest

ROOT = Path(__file__).resolve().parents[2]
IMAGE = os.environ.get("TOOLBOX_DURABLE_TEST_IMAGE")
pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not IMAGE, reason="qualified image required"),
]
AUTHORITY = "X-Acessilia-Authority-Id"
EXPECTED = "X-Acessilia-Expected-Authority-Id"
PROFILE = {"X-Acessilia-Operations-Profile": "operations.v1-candidate"}
HEADERS = {
    "Authorization": "Bearer real-http-test",
    "X-Acessilia-Task-Id": "task-http",
    "X-Acessilia-Operation-Id": "op-http",
}
ENDPOINT = "/v1/capabilities/document.structure.extract:execute"


def validate_contract(response: httpx.Response, name: str) -> None:
    schema = json.loads((ROOT / "tests/fixtures/durable_contract" / f"{name}.json").read_text())
    jsonschema.validate(response.json(), schema, format_checker=jsonschema.FormatChecker())


def docker(*args: str) -> str:
    return subprocess.check_output(
        ["docker", *args], text=True, stderr=subprocess.STDOUT, timeout=60
    )


class Server:
    def __init__(
        self, path: Path, *, mode: str | None = None, build: str = "before",
        core_root: Path | None = None,
        core_volume: str | None = None,
    ) -> None:
        self.path = path
        self.mode = mode
        self.build = build
        self.core_root = core_root
        self.core_volume = core_volume
        self.container = ""
        self.client: httpx.Client

    def start(self) -> None:
        env = ["-e", f"GIT_COMMIT={self.build}"]
        if self.mode is not None:
            env += ["-e", f"TOOLBOX_OUTPUT_VALIDATION={self.mode}"]
        if self.core_root is not None:
            env += [
                "--mount", f"type=bind,source={self.core_root},target=/core,readonly",
                "-e", "TOOLBOX_MAX_CONCURRENT_EXECUTIONS=1",
            ]
        if self.core_volume is not None:
            env += [
                "--mount", f"type=volume,source={self.core_volume},target=/durable",
                "-e", "DURABLE_HTTP_CORE_JOURNAL=/durable/core/history.db",
            ]
        self.container = docker(
            "create",
            "--cpus=2",
            "--memory=512m",
            "-p",
            "127.0.0.1::8002",
            "--mount",
            f"type=bind,source={ROOT},target=/workspace,readonly",
            "--mount",
            f"type=bind,source={self.path},target=/state",
            "-w",
            "/workspace",
            "-e",
            "PYTHONPATH=/workspace/src:/workspace",
            "-e",
            "DURABLE_HTTP_STATE=/state",
            "-e",
            "TOOLBOX_API_KEY=real-http-test",
            "-e",
            "TOOLBOX_DURABLE_OPERATIONS_DB="
            + ("/durable/ops.db" if self.core_volume else "/state/ops.db"),
            "-e",
            "TOOLBOX_DURABLE_MIN_FREE_DISK_BYTES=0",
            *env,
            str(IMAGE),
            "python",
            "-m",
            "uvicorn",
            "tests.fixtures.core_boundary_server:create_test_app" if self.core_root
            else "tests.fixtures.durable_http_server:create_test_app",
            "--factory",
            "--host",
            "0.0.0.0",
            "--port",
            "8002",
            "--log-level",
            "warning",
        ).strip()
        docker("start", self.container)
        port = docker("port", self.container, "8002/tcp").strip().rsplit(":", 1)[1]
        self.client = httpx.Client(base_url=f"http://127.0.0.1:{port}", headers=HEADERS, timeout=40)
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            try:
                if self.client.get("/v1/health").status_code == 200:
                    return
            except httpx.TransportError:
                pass
            time.sleep(0.1)
        raise AssertionError(docker("logs", self.container))

    def stop(self, *, kill: bool = False) -> None:
        if self.container:
            self.client.close()
            docker("kill" if kill else "stop", self.container)
            docker("rm", self.container)
            self.container = ""

    def execute(self, *, headers=None, parameters=None, filename="doc.pdf") -> httpx.Response:
        return self.client.post(
            ENDPOINT,
            headers=headers or {},
            files={"file": (filename, b"%PDF-test", "application/pdf")},
            data={"provider": "stub", "parameters": json.dumps(parameters or {})},
        )

    def identity(self) -> str:
        result = self.client.get("/v1/operations/authority")
        assert result.status_code == 200, result.text
        assert result.headers[AUTHORITY] == result.json()["authority_id"]
        return result.json()["authority_id"]


@pytest.fixture
def server(tmp_path: Path):
    server = Server(tmp_path)
    try:
        server.start()
        yield server
    finally:
        if server.container:
            docker("rm", "-f", server.container)


def test_real_http_restart_upgrade_clone_restore_and_replacement(server: Server) -> None:
    authority = server.identity()
    first = server.execute(headers={EXPECTED: authority})
    assert first.status_code == 200, first.text
    assert first.headers[AUTHORITY] == authority
    server.stop()
    backup = server.path / "backup.db"
    shutil.copyfile(server.path / "ops.db", backup)
    server.build = "after-upgrade"
    server.start()
    assert server.identity() == authority
    retry = server.execute(headers={EXPECTED: authority})
    assert retry.json() == first.json()
    assert (server.path / "calls").read_text().splitlines() == ["executed"]
    status = server.client.get("/v1/operations/op-http", headers={EXPECTED: authority})
    validate_contract(status, "operation-status")
    assert status.json()["state"] == "finished"
    assert status.json()["attempt"]["execution_attempt_number"] == 1
    result = server.client.get("/v1/operations/op-http/result", headers={EXPECTED: authority})
    assert result.status_code == 200
    validate_contract(result, "operation-result")
    assert result.json()["document"] == first.json()["document"]
    server.stop()
    # Independent clone/restore replaces the physical file at the original endpoint.
    backup.replace(server.path / "ops.db")
    server.start()
    clone_authority = server.identity()
    assert clone_authority != authority
    refused = server.execute(headers={EXPECTED: authority})
    assert refused.status_code == 409 and refused.json()["code"] == "authority_mismatch"
    assert (server.path / "calls").read_text().splitlines() == ["executed"]
    server.stop()
    # Administrative in-place restore protocol rotates identity even with the same inode.
    docker(
        "run",
        "--rm",
        "--cpus=2",
        "--memory=512m",
        "--mount",
        f"type=bind,source={ROOT},target=/workspace,readonly",
        "--mount",
        f"type=bind,source={server.path},target=/state",
        "-e",
        "PYTHONPATH=/workspace/src",
        str(IMAGE),
        "python",
        "/workspace/scripts/renew_restored_store_identity.py",
        "/state/ops.db",
    )
    server.start()
    assert server.identity() not in {authority, clone_authority}
    server.stop()
    # An independently initialized replacement DB must also reject the old binding.
    (server.path / "ops.db").unlink()
    server.start()
    assert server.identity() not in {authority, clone_authority}
    assert server.execute(headers={EXPECTED: authority}).status_code == 409


def test_auth_unknown_authority_scope_and_legacy_profile(server: Server) -> None:
    authority = server.identity()
    upload = server.client.post(
        "/v1/artifacts", files={"file": ("doc.pdf", b"%PDF-test", "application/pdf")}
    )
    assert upload.status_code == 503
    assert upload.json()["details"]["admission_committed"] is False
    assert not (server.path / "calls").exists()
    anonymous = httpx.get(server.client.base_url.join("/v1/operations/authority"))
    assert anonymous.status_code == 401 and AUTHORITY not in anonymous.headers
    wrong_key = server.client.get(
        "/v1/operations/op-http", headers={"Authorization": "Bearer wrong"}
    )
    assert wrong_key.status_code == 401 and AUTHORITY not in wrong_key.headers
    assert server.execute(headers={EXPECTED: "unknown"}).status_code == 409
    assert not (server.path / "calls").exists()
    assert server.execute().status_code == 200
    for suffix in ("", "/result"):
        scoped = server.client.get(
            f"/v1/operations/op-http{suffix}", headers={"X-Acessilia-Task-Id": "other-task"}
        )
        assert scoped.status_code == 404
        assert "task-http" not in scoped.text
    assert server.execute(parameters={"changed": True}).status_code == 400
    assert server.execute(parameters={"changed": True}, headers=PROFILE).status_code == 409
    # A storage identity that becomes unknown is a refusal with no positive header.
    docker(
        "exec",
        server.container,
        "python",
        "-c",
        "import sqlite3; c=sqlite3.connect('/state/ops.db'); "
        "c.execute('DELETE FROM store_metadata'); c.commit()",
    )
    unknown = server.execute(headers={EXPECTED: authority})
    assert unknown.status_code == 503
    assert AUTHORITY not in unknown.headers
    assert (server.path / "calls").read_text().splitlines() == ["executed"]


def test_cancellation_survives_killed_api_process_without_reexecution(server: Server) -> None:
    authority = server.identity()
    with ThreadPoolExecutor(max_workers=1) as pool:
        owner = pool.submit(server.execute, parameters={"blocked": True})
        deadline = time.monotonic() + 15
        while not (server.path / "entered").exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert (server.path / "entered").exists()
        cancelled = server.client.post(
            "/v1/operations/op-http:cancel", headers={EXPECTED: authority}
        )
        assert cancelled.status_code == 200
        assert cancelled.json()["state"] == "cancel_requested"
        assert cancelled.json()["cancel_requested"]
        # Actual SIGKILL; physical termination is not inferred from a lease/deadline.
        docker("kill", server.container)
        with pytest.raises(httpx.TransportError):
            owner.result(timeout=10)
    server.client.close()
    docker("rm", server.container)
    server.container = ""
    server.start()
    assert server.identity() == authority
    # Advance the persisted lease for a deterministic crash-reconciliation check.
    docker(
        "exec",
        server.container,
        "python",
        "-c",
        "import sqlite3; c=sqlite3.connect('/state/ops.db'); "
        "c.execute('UPDATE operations SET lease_expires_at=0'); c.commit()",
    )
    status = server.client.get("/v1/operations/op-http", headers={EXPECTED: authority})
    assert status.json()["state"] == "cancelled"
    assert status.json()["physical_execution"] == "possibly_active"
    result = server.client.get("/v1/operations/op-http/result", headers={EXPECTED: authority})
    assert result.status_code == 409 and result.json()["code"] == "operation_cancelled"
    retry = server.execute(parameters={"blocked": True}, headers={EXPECTED: authority})
    assert retry.status_code == 409
    assert (server.path / "calls").read_text().splitlines() == ["executed"]


def test_invalid_output_enforce_is_retained_across_restart(server: Server) -> None:
    server.stop()
    server.mode = "enforce"
    server.start()
    first = server.execute(parameters={"invalid": True})
    assert first.status_code == 502, first.text
    assert first.json()["code"] == "provider_output_invalid"
    server.stop()
    server.start()
    second = server.execute(parameters={"invalid": True})
    assert second.status_code == 502 and second.json() == first.json()
    assert (server.path / "calls").read_text().splitlines() == ["executed"]


def test_observe_remains_process_default(server: Server) -> None:
    observed = server.execute(parameters={"invalid": True})
    assert observed.status_code == 200, observed.text
    assert observed.json()["document"] == {"invalid": True}
    late = server.client.post("/v1/operations/op-http:cancel")
    assert late.json()["state"] == "finished" and not late.json()["cancel_requested"]
    versioned = server.client.post(
        "/v1/operations/op-http:cancel", headers={**PROFILE, EXPECTED: server.identity()}
    )
    validate_contract(versioned, "operation-cancel-response")
