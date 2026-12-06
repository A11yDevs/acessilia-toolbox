"""Run in fresh qualified processes; the actual Core journal and SDK, no guard mocks."""

import asyncio
import json
import sqlite3
import sys
from pathlib import Path

from acessilia_core.ports import remote_operation
from acessilia_sdk.toolbox import (
    ToolboxAuthoritySubstituted,
    ToolboxCapabilityClient,
    ToolboxTimeout,
)
from acessilia_sdk.toolbox.clients import ToolboxArtifactClient
from backend.config.settings import settings
from backend.services import operation_journal as journal
from backend.services.operation_registry import JobOperations, OperationRegistry

assert settings.data_dir == Path("/durable/core")
assert sqlite3.sqlite_version_info >= (3, 51, 3)


class Client(ToolboxCapabilityClient):
    provider_key = "toolbox_provider"


async def main():
    mode = sys.argv[1]
    blocked = mode in {"blocked", "blocked-resume"}
    task = "core-blocked" if blocked else "core-http"
    options = {"base_url": "http://127.0.0.1:8002", "api_key": "real-http-test", "retries": 0}
    artifacts = ToolboxArtifactClient(**options)
    client = Client(**options, provider="stub", timeout_seconds=1 if mode == "blocked" else 10)
    try:
        if mode == "stage":
            source = Path("/state/source.pdf")
            source.write_bytes(b"%PDF-core-boundary")
            artifact = await artifacts.upload(source)
            Path("/state/input-ref").write_text(artifact)
            print(json.dumps({"artifact": artifact}))
            return
        artifact = Path("/state/input-ref").read_text()
        operations = JobOperations(task, OperationRegistry())
        try:
            with remote_operation(
                operations, "primary", capability="document.structure.extract",
                request_fingerprint="blocked-input" if blocked else "immutable-input",
                verify_authority=True,
            ):
                result = await client._execute(
                    "document.structure.extract", artifact_id=artifact,
                    parameters={"blocked": True} if blocked else {},
                )
            outcome = "finished"
            assert result["status"] == "succeeded"
        except ToolboxTimeout:
            assert mode == "blocked"
            outcome = "unresolved"
        except ToolboxAuthoritySubstituted:
            assert mode == "replacement"
            outcome = "substituted"
        entry = journal.lookup(task, "primary").entry
        print(json.dumps({"outcome": outcome, "operation_id": entry.operation_id,
                          "authority": entry.authority, "state": entry.state,
                          "sqlite_version": sqlite3.sqlite_version,
                          "sqlite_source_id": sqlite3.connect(":memory:").execute(
                              "SELECT sqlite_source_id()"
                          ).fetchone()[0]}))
    finally:
        await client.close()
        await artifacts.close()


asyncio.run(main())
