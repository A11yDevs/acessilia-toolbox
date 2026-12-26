"""Local ``math.recognize@2`` fixture; neither a real model nor a public no-match contract.

The deterministic provider maps its fixed reading through the published @2
mapping (``operations.math_recognize``), so the result is a real
``artifact/math-recognition-result@2`` document checked in ``enforce`` mode.
"""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import sys
import threading
from datetime import UTC, datetime
from pathlib import Path

import pytest
import yaml

from acessilia_toolbox.api.app import create_app
from acessilia_toolbox.api.durable_dispatcher import DurableDispatcher
from acessilia_toolbox.core import durable_operations, durable_operations_policy
from acessilia_toolbox.core.capability import CapabilityManifest, CapabilityRegistry
from acessilia_toolbox.core.durable_operations import DurableOperationStore
from acessilia_toolbox.core.durable_operations_policy import DurableStoreConfig, RetentionPolicy
from acessilia_toolbox.core.errors import ToolboxError
from acessilia_toolbox.core.executor import CapabilityExecutor
from acessilia_toolbox.core.normalization.extraction import ExtractionResult
from acessilia_toolbox.core.provider import ProviderDescriptor, ProviderHealth, ProviderRegistry
from acessilia_toolbox.operations.math_recognize import (
    build_math_recognition_document,
    parse_math_recognize_v2_request,
)
from acessilia_toolbox.providers.storage import FilesystemArtifactStore

PNG = b"\x89PNG\r\n\x1a\nlocal-qualification-crop"
TASK = "async-task"
OPERATION = "async-operation"
PROVIDER = "deterministic-math-test"
HEADERS = {"Authorization": "Bearer durable-test", "X-Acessilia-Task-Id": TASK}
MANIFEST = Path("capabilities/math.recognize.v2.yaml")


class NoRecognitionError(ToolboxError):
    """Internal fixture outcome only: do not publish this as a supported wire code."""

    code = "fixture_no_recognition"
    http_status = 422


def build_slice(
    root: Path, *, fail_provider: bool = False, no_match: bool = False,
    provider_barrier: tuple[threading.Event, threading.Event] | None = None,
    absent: bool = False,
):
    manifest = CapabilityManifest.model_validate(
        yaml.safe_load(MANIFEST.read_text())
    )
    manifest.providers = []
    capabilities = CapabilityRegistry([manifest])
    descriptor = ProviderDescriptor(
        id=PROVIDER, version="1.0.0", capabilities=["math.recognize"],
        # Stands for a remote service: what it raises proves nothing by itself.
        transport="http", endpoint="http://provider",
    )
    providers = ProviderRegistry([descriptor])

    class DeterministicMath:
        def __init__(self, descriptor):
            self.descriptor = descriptor

        def versions(self):
            return {"provider": "1.0.0"}

        def health(self):
            return ProviderHealth(
                provider=PROVIDER, healthy=True, version="1.0.0", checked_at=datetime.now(UTC)
            )

        def execute(self, capability_id, payload, *, media_type, parameters=None,
                    capability_version=1, **kwargs):
            if fail_provider:
                raise AssertionError("result recovery must never invoke the provider")
            assert capability_id == "math.recognize"
            assert capability_version == 2
            assert payload == PNG
            with (root / "provider-calls.txt").open("a") as witness:
                witness.write("called\n")
                witness.flush()
                os.fsync(witness.fileno())
            if provider_barrier is not None:
                entered, release = provider_barrier
                entered.set()
                assert release.wait(5)
            if no_match:
                raise NoRecognitionError("no formula recognized by the deterministic test provider")
            request = parse_math_recognize_v2_request(
                media_type=media_type, parameters=parameters
            )
            reading = {"outcome": "legitimate_absence"} if absent else {"latex": "x^2"}
            stamp = datetime(2026, 12, 7, tzinfo=UTC)
            return ExtractionResult(
                document=build_math_recognition_document(
                    reading, request, provider=PROVIDER, provider_version="1.0.0"
                ),
                backend=PROVIDER,
                started_at=stamp, completed_at=stamp, duration_ms=1, version="1.0.0",
            )

    durable = DurableOperationStore(DurableStoreConfig(
        root / "operations.db", min_free_disk_bytes=0,
        retention=RetentionPolicy(result_ttl_s=60, marker_ttl_s=300, artifact_grace_s=15),
    ))
    durable.initialize()
    artifacts = FilesystemArtifactStore(root / "artifacts")
    runner = CapabilityExecutor(capabilities, providers, DeterministicMath, store=artifacts)
    dispatcher = DurableDispatcher(durable, runner, max_physical_concurrency=1)
    return dispatcher, capabilities, providers, artifacts


def app_for(dispatcher, capabilities, providers, artifacts):
    app = create_app(capabilities, providers, store=artifacts, durable_store=dispatcher.durable)
    app.state.executor = dispatcher.runner
    app.state.execution_slots = dispatcher.slots

    class ForbiddenRegistry:
        def __getattr__(self, name):
            raise AssertionError(f"durable execution touched volatile registry: {name}")

    app.state.operations = ForbiddenRegistry()
    return app


async def submit(dispatcher, artifacts, *, operation_id=OPERATION, **kwargs):
    ref = artifacts.put(PNG, media_type="image/png", filename="crop.png")
    return await dispatcher.submit(
        operation_id=operation_id, task_id=TASK, provider_id=PROVIDER,
        input_artifact_id=ref.artifact_id,
        expected_authority_id=dispatcher.durable.authority_id,
        no_cache=True, **kwargs,
    )


def calls(root: Path) -> list[str]:
    witness = root / "provider-calls.txt"
    return witness.read_text().splitlines() if witness.exists() else []


def main() -> None:
    """Independent test processes. Older hosts simulate the observation, explicitly.

    This exercises actual process/file boundaries but is NOT qualification of
    the required native SQLite floor; production guards are never patched.
    """
    root, mode = Path(sys.argv[1]), sys.argv[2]
    with pytest.MonkeyPatch.context() as patch:
        if sqlite3.sqlite_version_info[:3] < (3, 51, 3):
            fake = durable_operations_policy.SqliteRuntimeInfo(
                version="3.51.3", version_info=(3, 51, 3),
                engine_version="3.51.3", meets_minimum=True,
            )
            patch.setattr(durable_operations, "inspect_effective_sqlite_version", lambda: fake)
            patch.setattr(
                durable_operations_policy, "inspect_effective_sqlite_version", lambda: fake
            )
        dispatcher, _, _, artifacts = build_slice(root)
        if mode == "submit":
            record = asyncio.run(submit(dispatcher, artifacts))
            print(json.dumps({"authority_id": record.authority_id, "state": record.state}))
        elif mode == "crash_after_acquire":
            work = dispatcher.durable.acquire_next(
                worker_id="crashed-before-provider", lease_ttl_s=0.05,
                max_physical_concurrency=1,
            )
            assert work is not None
            os._exit(137)
        elif mode == "execute_lost_reply":
            assert asyncio.run(dispatcher.run_once()).state == "finished"
            # No response is delivered. A separate file records actual provider entry.
        else:
            raise AssertionError(mode)
        dispatcher.durable.close()


if __name__ == "__main__":
    main()
