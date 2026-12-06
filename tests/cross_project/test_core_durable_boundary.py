"""Focal real TCP Core/SDK <-> Toolbox qualification, not the F0-F11 matrix."""

import json
import os
import subprocess
import time
from pathlib import Path

import pytest
from tests.integration.test_durable_http_process import EXPECTED, Server, docker

CORE_ROOT = os.environ.get("ACESSILIA_CORE_ROOT")
pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        not CORE_ROOT or not os.environ.get("TOOLBOX_DURABLE_TEST_IMAGE"),
        reason="requires isolated Core source and qualified image",
    ),
]


def core(server, mode):
    try:
        output = docker(
            "exec", "-e",
            "PYTHONPATH=/tmp/core-http-deps:/core/libs/sdk/src:/core/libs/core/src:"
            "/core/libs/docstruct/src:/core",
            "-e", "DATA_DIR=/durable/core", "-e", "LOGS_DIR=/durable/logs",
            "-e", "TEMP_DIR=/durable/tmp",
            server.container, "python", "/workspace/tests/fixtures/core_boundary_client.py", mode,
        )
    except subprocess.CalledProcessError as exc:
        pytest.fail(exc.output)
    return json.loads(output.strip().splitlines()[-1])


def install_core_dependencies(server):
    # Test-only dependencies; Toolbox's environment remains isolated.
    docker(
        "exec", server.container, "python", "-m", "pip", "install", "--quiet",
        "--no-deps", "--target", "/tmp/core-http-deps",
        "loguru==0.7.3", "Babel==2.18.0", "httpx==0.27.2", "sniffio==1.3.1",
    )


def physical_slots(server):
    return json.loads(docker(
        "exec", server.container, "python", "-c",
        "import json, sqlite3; c=sqlite3.connect('/durable/ops.db'); "
        "print(json.dumps(c.execute(\"SELECT authority_id, operation_id, physical_state "
        "FROM execution_attempts "
        "WHERE physical_state IN ('ACTIVE', 'POSSIBLY_ACTIVE')\").fetchall()))",
    ))


@pytest.fixture
def server(tmp_path):
    # WAL shared memory requires a local filesystem in the container's kernel;
    # Docker Desktop's host bind mounts do not provide that qualification.
    volume = docker("volume", "create").strip()
    server = Server(tmp_path, core_root=Path(CORE_ROOT), core_volume=volume)
    try:
        server.start()
        install_core_dependencies(server)
        yield server
    finally:
        if server.container:
            docker("rm", "-f", server.container)
        docker("volume", "rm", volume)


def test_real_core_journal_discovery_admission_response_restart_and_physical_budget(server):
    identity = server.identity()
    assert core(server, "stage")["artifact"]
    assert not (server.path / "calls").exists()  # staging is not execution
    first = core(server, "execute")
    assert first["outcome"] == first["state"] == "finished"
    assert first["authority"] == identity
    resumed = core(server, "execute")  # fresh Core interpreter and empty registry
    assert resumed["operation_id"] == first["operation_id"]
    assert resumed["authority"] == identity
    assert (server.path / "calls").read_text().splitlines() == ["executed"]
    observations = [
        json.loads(line) for line in (server.path / "intent-observed").read_text().splitlines()
    ]
    assert len(observations) == 2
    assert observations[0]["row"] == ["submitted", identity]
    assert observations[1]["row"] == ["finished", identity]
    retained = server.client.get(
        f"/v1/operations/{first['operation_id']}/result",
        headers={EXPECTED: identity, "X-Acessilia-Task-Id": "core-http"},
    )
    assert retained.status_code == 200 and retained.headers["X-Acessilia-Authority-Id"] == identity

    blocked = core(server, "blocked")
    assert blocked["outcome"] == blocked["state"] == "unresolved"
    status = server.client.get(
        f"/v1/operations/{blocked['operation_id']}",
        headers={EXPECTED: identity, "X-Acessilia-Task-Id": "core-blocked"},
    )
    assert status.json()["physical_execution"] == "active"
    assert len(physical_slots(server)) == 1
    # A timeout of Core's wait cannot free the running provider's single slot.
    refused = server.client.post(
        "/v1/capabilities/document.structure.extract:execute",
        headers={"X-Acessilia-Operation-Id": "next-op", EXPECTED: identity},
        data={"artifact_id": (server.path / "input-ref").read_text(), "provider": "stub"},
    )
    assert refused.status_code == 503
    assert (server.path / "calls").read_text().splitlines() == ["executed", "executed"]
    (server.path / "release").touch()
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        status = server.client.get(
            f"/v1/operations/{blocked['operation_id']}",
            headers={EXPECTED: identity, "X-Acessilia-Task-Id": "core-blocked"},
        )
        if status.json()["state"] == "finished" and status.json()["physical_execution"] not in {
            "active", "possibly_active",
        }:
            break
        time.sleep(0.05)
    assert status.json()["state"] == "finished"
    assert physical_slots(server) == [], (
        json.dumps(status.json()) + docker("logs", server.container)
    )
    recovered = core(server, "blocked-resume")
    assert recovered["operation_id"] == blocked["operation_id"]
    assert recovered["state"] == "finished"
    assert (server.path / "calls").read_text().splitlines() == ["executed", "executed"]

    # Actual server-enforced discovery 409 at the same URL, not a fake 200.
    server.stop()
    docker(
        "run", "--rm", "--cpus=1", "--memory=256m", "--mount",
        f"type=volume,source={server.core_volume},target=/durable",
        os.environ["TOOLBOX_DURABLE_TEST_IMAGE"], "python", "-c",
        "import os, shutil; shutil.copyfile('/durable/ops.db', '/durable/restore.db'); "
        "os.replace('/durable/restore.db', '/durable/ops.db')",
    )
    server.start()  # Core still addresses exactly http://127.0.0.1:8002.
    install_core_dependencies(server)
    assert server.identity() != identity
    replacement = core(server, "replacement")
    assert replacement["outcome"] == "substituted"
    assert replacement["operation_id"] == first["operation_id"]
    assert replacement["authority"] == identity
    assert (server.path / "calls").read_text().splitlines() == ["executed", "executed"]
    print(json.dumps({
        "core_sqlite_version": first["sqlite_version"],
        "core_sqlite_source_id": first["sqlite_source_id"],
        "intent_observed_before_execution": True,
        "timeout_resume_operation_id": blocked["operation_id"],
        "provider_executions": 2,
        "physical_capacity_refusal_http": refused.status_code,
        "replacement_outcome": replacement["outcome"],
    }))
