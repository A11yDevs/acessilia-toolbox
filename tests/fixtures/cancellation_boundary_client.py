"""Qualified TCP driver; every Core cancel/recovery runs in a fresh interpreter.

Authority lifecycle fixtures use actual store admission, fenced acquisition,
completion and reconciliation. The gateway injects explicit wire faults over
TCP. No production implementation is patched or replaced.
"""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import subprocess
import sys
import time
from dataclasses import asdict
from pathlib import Path

import httpx

SCRIPT = str(Path(__file__).resolve())
AUTH = {"Authorization": "Bearer real-http-test"}
EXPECTED = "X-Acessilia-Expected-Authority-Id"
PROFILE = {"X-Acessilia-Operations-Profile": "operations.v1-candidate"}
A = "http://127.0.0.1:8101"
B = "http://127.0.0.1:8102"
GATEWAY = "http://127.0.0.1:8103"


async def core_action(options):
    root = options["root"]
    os.environ.update(
        DATA_DIR=root + "/core",
        LOGS_DIR=root + "/logs",
        TEMP_DIR=root + "/tmp",
        TOOLBOX_BASE_URLS=options.get("endpoints", GATEWAY + "," + B),
        TOOLBOX_API_KEY="real-http-test",
        TOOLBOX_CANCEL_TIMEOUT_SECONDS="0.8",
    )
    from acessilia_sdk.toolbox import ToolboxOperationClient
    from backend.services import operation_journal as journal
    from backend.services.operation_registry import operation_registry
    from backend.services.remote_cancellation import cancel_task_operations

    task, operation, authority = options["task"], options["operation"], options["authority"]
    assert operation_registry.active(task) == operation_registry.possibly_active(task) == []
    if options["action"] == "reserve":
        journal.reserve(
            task,
            "primary",
            authority=authority,
            candidate_operation_id=operation,
            verify_authority=True,
        )
        journal.mark_submitted(task, "primary", operation, authority=authority)
        result = {}
    else:
        client = ToolboxOperationClient(
            endpoints=options.get("endpoints", GATEWAY + "," + B),
            api_key="real-http-test",
            retries=0,
        )
        try:
            evidence = await client.cancel(
                operation,
                task_id=task,
                expected_authority_id=authority,
                verify_authority=True,
                timeout_seconds=0.8,
            )
        finally:
            await client.close()
        summary = await cancel_task_operations(task)
        result = {"sdk": asdict(evidence), "summary": summary}
    entry = journal.lookup(task, "primary").entry
    assert entry is not None
    result.update(
        journal_state=entry.state,
        operation_id=entry.operation_id,
        authority=entry.authority,
        verify_authority=entry.verify_authority,
        sqlite_version=sqlite3.sqlite_version,
    )
    print(json.dumps(result))


def child(root, action, task, authority, operation="op-main", endpoints=None):
    options = {
        "root": str(root),
        "action": action,
        "task": task,
        "authority": authority,
        "operation": operation,
    }
    if endpoints:
        options["endpoints"] = endpoints
    output = subprocess.check_output(
        [sys.executable, SCRIPT, "core", json.dumps(options)],
        text=True,
        stderr=subprocess.STDOUT,
        timeout=10,
    )
    return json.loads(output.strip().splitlines()[-1])


def snapshot(path):
    with sqlite3.connect(path) as connection:
        return {
            table: connection.execute(f"SELECT * FROM {table} ORDER BY rowid").fetchall()
            for table in ("operations", "execution_attempts")
        }


def ingress(path):
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def wait_ready(url, process):
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        assert process.poll() is None, "HTTP fixture exited during startup"
        try:
            if httpx.get(url + "/v1/health").status_code == 200:
                return
        except httpx.TransportError:
            pass
        time.sleep(0.05)
    raise AssertionError("HTTP fixture did not become ready")


def run(scenario):
    root = Path("/durable/rv07") / scenario
    root.mkdir(parents=True)
    control = root / "gateway-mode"
    control.write_text("pass")
    processes = []
    logs = []
    task = "core-cancel-" + scenario
    setup = [["op-main", task, "running"], ["op-other", task, "running"]]
    if scenario == "positive":
        setup += [
            ["op-reconciling", task + "-reconciling", "reconciling"],
            ["op-finished", task + "-finished", "finished"],
        ]
    try:
        for name, port in (("a", 8101), ("b", 8102), ("gateway", 8103)):
            directory = root / name
            directory.mkdir()
            log = (directory / "server.log").open("w")
            logs.append(log)
            env = dict(
                os.environ,
                PYTHONPATH="/workspace/src:/workspace",
                DURABLE_HTTP_STATE=str(directory),
                TOOLBOX_DURABLE_OPERATIONS_DB=str(directory / "ops.db"),
                CANCEL_SETUP=json.dumps(setup),
                CANCEL_INGRESS=str(directory / "ingress"),
                CANCEL_GATEWAY_CONTROL=str(control),
            )
            factory = "create_gateway" if name == "gateway" else "create_authority"
            process = subprocess.Popen(
                [
                    sys.executable,
                    "-m",
                    "uvicorn",
                    "tests.fixtures.cancellation_http_server:" + factory,
                    "--factory",
                    "--host",
                    "127.0.0.1",
                    "--port",
                    str(port),
                    "--log-level",
                    "warning",
                ],
                env=env,
                stdout=log,
                stderr=log,
            )
            processes.append(process)
            wait_ready(f"http://127.0.0.1:{port}", process)
        with httpx.Client(headers=AUTH, timeout=5) as http:
            authority = http.get(A + "/v1/operations/authority").json()["authority_id"]
            authority_b = http.get(B + "/v1/operations/authority").json()["authority_id"]
            assert authority != authority_b
            before_a, before_b = snapshot(root / "a/ops.db"), snapshot(root / "b/ops.db")
            child(root, "reserve", task, authority)

            def cancel(mode="pass", **kwargs):
                control.write_text(mode)
                return child(root, "cancel", task, authority, **kwargs)

            def inconclusive(result):
                assert result["sdk"]["state"] == result["summary"] == "failed", result
                assert result["sdk"]["error"], result
                assert result["journal_state"] == "unresolved", result
                assert result["operation_id"] == "op-main" and result["authority"] == authority
                assert result["verify_authority"] is True

            results = []
            if scenario == "isolation":
                # Candidate scope/auth/identity refusals must not persist cancel intent.
                base = {**AUTH, **PROFILE, EXPECTED: authority}
                for changes, status in (
                    ({}, 400),
                    ({"X-Acessilia-Task-Id": "wrong"}, 404),
                    ({"X-Acessilia-Task-Id": task, EXPECTED: authority_b}, 409),
                    ({"X-Acessilia-Task-Id": task, "Authorization": "Bearer wrong"}, 401),
                ):
                    response = http.post(
                        A + "/v1/operations/op-main:cancel", headers={**base, **changes}
                    )
                    assert response.status_code == status, response.text
                    assert snapshot(root / "a/ops.db") == before_a
                response = http.post(
                    A + "/v1/operations/op-main:cancel",
                    headers={**AUTH, **PROFILE, "X-Acessilia-Task-Id": task},
                )
                assert response.status_code == 400, response.text
                assert snapshot(root / "a/ops.db") == before_a
                result = cancel(endpoints=B + "," + GATEWAY)  # discover B, then locate A
                assert result["summary"] == "requested", result
                assert result["sdk"]["state"] == "running"
                assert snapshot(root / "b/ops.db") == before_b
                assert not [row for row in ingress(root / "b/ingress") if row["method"] == "POST"]
                results.append(result)
            elif scenario == "swap":
                result = cancel("swap")
                inconclusive(result)
                assert snapshot(root / "a/ops.db") == before_a
                assert snapshot(root / "b/ops.db") == before_b
                posts = [row for row in ingress(root / "b/ingress") if row["method"] == "POST"]
                assert len(posts) == 2 and all(row["status"] == 409 for row in posts)
                # Exactly one mutation attempt per SDK/app call, no second endpoint probe/POST.
                assert not [
                    row
                    for row in ingress(root / "b/ingress")
                    if row["method"] == "GET" and row["path"] == "/v1/operations/authority"
                ][1:]
                results.append(result)
            elif scenario in {"correlation", "inconclusive"}:
                modes = (
                    ("response-b", "other-id")
                    if scenario == "correlation"
                    else (
                        "401",
                        "404",
                        "timeout",
                        "malformed",
                        "UNKNOWN",
                    )
                )
                for mode in modes:
                    result = cancel(mode)
                    inconclusive(result)
                    assert snapshot(root / "a/ops.db") == before_a
                    assert snapshot(root / "b/ops.db") == before_b
                    results.append({"mode": mode, **result})
                assert not [row for row in ingress(root / "b/ingress") if row["method"] == "POST"]
                if scenario == "inconclusive":
                    assert (
                        len(
                            [
                                row
                                for row in ingress(root / "b/ingress")
                                if row["path"] == "/v1/operations/authority"
                            ]
                        )
                        == 1
                    )
            elif scenario == "positive":
                for operation, job, lifecycle, physical in (
                    ("op-main", task, "running", "active"),
                    ("op-reconciling", task + "-reconciling", "reconciling", "possibly_active"),
                    ("op-finished", task + "-finished", "finished", "drained"),
                ):
                    if operation != "op-main":
                        child(root, "reserve", job, authority, operation)
                    # Capture the real canonical wire payload without adding a task echo.
                    response = http.post(
                        A + f"/v1/operations/{operation}:cancel",
                        headers={
                            **AUTH,
                            **PROFILE,
                            EXPECTED: authority,
                            "X-Acessilia-Task-Id": job,
                        },
                    )
                    payload = response.json()
                    assert response.status_code == 200, payload
                    assert payload["state"] == lifecycle, payload
                    assert payload["terminal"] is (lifecycle == "finished"), payload
                    assert payload["cancel_requested"] is (lifecycle != "finished"), payload
                    assert payload["physical_execution"] == physical, payload
                    assert "task_id" not in payload
                    result = child(root, "cancel", job, authority, operation)
                    assert not result["sdk"]["error"], result
                    assert result["sdk"]["state"] == lifecycle, result
                    assert result["sdk"]["terminal"] is (lifecycle == "finished")
                    assert result["summary"] == (
                        "finished" if lifecycle == "finished" else "requested"
                    )
                    assert result["journal_state"] == (
                        "finished" if lifecycle == "finished" else "cancel_requested"
                    ), result
                    results.append({"wire": payload, **result})
                assert snapshot(root / "b/ops.db") == before_b
            elif scenario == "restart":
                # Reservation/submission and cancel run in different Core interpreters.
                result = cancel(endpoints=B)
                inconclusive(result)
                assert snapshot(root / "b/ops.db") == before_b
                recovered = cancel(endpoints=B + "," + GATEWAY)
                assert recovered["authority"] == authority
                assert recovered["operation_id"] == "op-main"
                assert recovered["journal_state"] == "cancel_requested"
                assert recovered["summary"] == "requested", recovered
                assert snapshot(root / "b/ops.db") == before_b
                assert not [row for row in ingress(root / "b/ingress") if row["method"] == "POST"]
                results.extend([result, recovered])
        print(
            json.dumps(
                {
                    "scenario": scenario,
                    "passed": True,
                    "authority_a": authority,
                    "authority_b": authority_b,
                    "results": results,
                }
            )
        )
    except BaseException:
        for log in logs:
            log.flush()
            print(Path(log.name).read_text(), file=sys.stderr)
        raise
    finally:
        for process in reversed(processes):
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)
        for log in logs:
            log.close()


if __name__ == "__main__":
    if sys.argv[1] == "core":
        asyncio.run(core_action(json.loads(sys.argv[2])))
    else:
        run(sys.argv[1])
