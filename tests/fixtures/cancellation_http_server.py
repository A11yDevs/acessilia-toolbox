"""Test-only TCP authorities and an explicit fault-injecting HTTP gateway.

Lifecycle setup uses the real qualified durable store; no SQLite/version,
SDK, journal or transport mocks. These factories are never production routes.
"""

from __future__ import annotations

import asyncio
import json
import os
import time
from pathlib import Path

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import Response

from tests.fixtures.durable_http_server import create_test_app as durable_app

AUTHORITY = "X-Acessilia-Authority-Id"


def create_authority():
    app = durable_app()
    store = app.state.durable_operations
    for item in json.loads(os.environ["CANCEL_SETUP"]):
        operation, task, state = item
        store.admit(
            operation_id=operation,
            task_id=task,
            capability_id="document.structure.extract",
            capability_version=1,
            contract_binding={"id": "document.structure.extract", "version": 1},
            provider_id="stub",
            provider_binding={"id": "stub", "version": "1.0"},
            input_artifact_id="sha256:" + "a" * 64,
        )
        work = store.acquire(
            operation_id=operation,
            task_id=task,
            worker_id="qualification-worker",
            lease_ttl_s=600,
            max_physical_concurrency=32,
            now=time.time() - (1000 if state == "reconciling" else 0),
        )
        assert work is not None
        if state == "finished":
            store.complete_attempt(
                operation_id=operation,
                ownership_generation=work.ownership_generation,
                worker_id=work.worker_id,
                outcome="finished",
                result_inline={"qualified": True},
            )
            store.confirm_attempt_terminated(
                attempt_id=work.attempt_id,
                evidence_kind="worker_exit_confirmed",
                evidence_detail="deterministic qualification worker completed",
            )
    store.reconcile(max_physical_concurrency=32)

    @app.middleware("http")
    async def record_ingress(request, call_next):
        response = await call_next(request)
        with Path(os.environ["CANCEL_INGRESS"]).open("a") as stream:
            stream.write(
                json.dumps(
                    {
                        "method": request.method,
                        "path": request.url.path,
                        "status": response.status_code,
                    }
                )
                + "\n"
            )
        return response

    return app


def create_gateway():
    app = FastAPI()
    control = Path(os.environ["CANCEL_GATEWAY_CONTROL"])

    @app.api_route("/{path:path}", methods=["GET", "POST"])
    async def forward(path: str, request: Request):
        mode = control.read_text()
        with control.with_suffix(".requests").open("a") as stream:
            stream.write(json.dumps([request.method, path, mode]) + "\n")
        is_cancel = request.method == "POST" and path.endswith(":cancel")
        target = (
            "http://127.0.0.1:8102" if is_cancel and mode == "swap" else ("http://127.0.0.1:8101")
        )
        headers = dict(request.headers)
        headers.pop("host", None)
        if is_cancel:
            if mode == "timeout":
                await asyncio.sleep(3)
                return Response(status_code=504)
            if mode == "401":
                headers["authorization"] = "Bearer wrong"
            if mode == "404":
                headers["x-acessilia-task-id"] = "wrong-task"
        async with httpx.AsyncClient() as client:
            if is_cancel and mode in {"response-b", "other-id"}:
                # Read an actual canonical response from B or another operation;
                # falsely present it as this cancel's answer. No fake SDK transport.
                source = "http://127.0.0.1:8102" if mode == "response-b" else target
                probe = await client.get(
                    source + "/v1/operations/authority",
                    headers={
                        "Authorization": "Bearer real-http-test",
                    },
                )
                headers["x-acessilia-expected-authority-id"] = probe.json()["authority_id"]
                other = path.replace("op-main", "op-other") if mode == "other-id" else path
                response = await client.get(
                    source + "/" + other.removesuffix(":cancel"), headers=headers
                )
                payload = response.json()
                payload = {
                    key: payload[key]
                    for key in (
                        "contract_version",
                        "authority_id",
                        "operation_id",
                        "state",
                        "cancel_requested",
                        "terminal",
                        "physical_execution",
                    )
                }
                return Response(
                    json.dumps(payload),
                    media_type="application/json",
                    headers={AUTHORITY: probe.json()["authority_id"]},
                )
            if is_cancel and mode in {"malformed", "UNKNOWN"}:
                probe = await client.get(
                    target + "/v1/operations/authority",
                    headers={
                        "Authorization": "Bearer real-http-test",
                    },
                )
                return Response(
                    "{"
                    if mode == "malformed"
                    else json.dumps(
                        {
                            "contract_version": "operations.v1-candidate",
                            "authority_id": "UNKNOWN",
                            "operation_id": "op-main",
                            "state": "finished",
                            "terminal": True,
                            "cancel_requested": False,
                        }
                    ),
                    media_type="application/json",
                    headers={
                        AUTHORITY: probe.json()["authority_id"]
                        if mode == "malformed"
                        else "UNKNOWN",
                    },
                )
            response = await client.request(
                request.method, target + "/" + path, headers=headers, content=await request.body()
            )
        return Response(
            response.content,
            status_code=response.status_code,
            media_type="application/json",
            headers={
                key: value
                for key, value in response.headers.items()
                if key.lower().startswith("x-acessilia-")
            },
        )

    return app
