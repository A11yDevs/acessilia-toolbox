"""A real REST app wired to a durable operational store, for #255 HTTP tests."""

from __future__ import annotations

import sqlite3
import threading
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from acessilia_toolbox.api.app import create_app
from acessilia_toolbox.core import durable_operations, durable_operations_policy
from acessilia_toolbox.core.capability import CapabilityManifest, CapabilityRegistry
from acessilia_toolbox.core.durable_operations import DurableOperationStore
from acessilia_toolbox.core.durable_operations_policy import (
    DurableStoreConfig,
    RetentionPolicy,
    SqliteRuntimeInfo,
)
from acessilia_toolbox.core.executor import CapabilityExecutor
from acessilia_toolbox.core.provider import ProviderDescriptor, ProviderRegistry
from tests.fixtures.execution import CAPABILITY, MANIFEST, StubProvider
from tests.fixtures.execution import PDF as PDF

HEADERS = {
    "Authorization": "Bearer durable-test",
    "X-Acessilia-Task-Id": "task-durable",
    "X-Acessilia-Operation-Id": "op-durable",
    "X-Acessilia-Attempt-Id": "attempt-1",
}
PAYLOAD = b"%PDF-durable"
ENDPOINT = f"/v1/capabilities/{CAPABILITY}:execute"


@pytest.fixture(autouse=True)
def _qualified_sqlite_if_older_host(monkeypatch: pytest.MonkeyPatch) -> None:
    """Use native SQLite >= 3.51.3 untouched when available; simulate only on older hosts."""
    if sqlite3.sqlite_version_info[:3] >= (3, 51, 3):
        return
    fake = SqliteRuntimeInfo(
        version="3.51.3", version_info=(3, 51, 3), engine_version="3.51.3", meets_minimum=True
    )
    monkeypatch.setattr(durable_operations_policy, "inspect_effective_sqlite_version", lambda: fake)
    monkeypatch.setattr(durable_operations, "inspect_effective_sqlite_version", lambda: fake)


def open_durable_store(db_path: Path) -> DurableOperationStore:
    store = DurableOperationStore(
        DurableStoreConfig(
            db_path=db_path,
            min_free_disk_bytes=0,
            retention=RetentionPolicy(result_ttl_s=60.0, marker_ttl_s=300.0, artifact_grace_s=15.0),
        )
    )
    store.initialize()
    return store


def build_app(db_path: Path, *, calls: list[tuple[str, int]] | None = None):
    capabilities = CapabilityRegistry(
        [
            CapabilityManifest.model_validate(MANIFEST),
            CapabilityManifest.model_validate({**MANIFEST, "version": 2}),
        ]
    )
    providers = ProviderRegistry(
        [
            ProviderDescriptor(id=name, version="1.0", capabilities=[CAPABILITY])
            for name in ("stub", "other")
        ]
    )
    call_log = calls if calls is not None else []

    class CountingProvider(StubProvider):
        def execute(self, *args, **kwargs):
            version = kwargs.pop("capability_version", 1)
            call_log.append((self.descriptor.id, version))
            return replace(super().execute(*args, **kwargs), version=self.descriptor.version)

    store = open_durable_store(db_path)
    app = create_app(capabilities, providers, durable_store=store)
    app.state.executor = CapabilityExecutor(capabilities, providers, CountingProvider)
    app.state.execution_slots = threading.BoundedSemaphore(4)
    app.state.test_calls = call_log
    app.state.test_durable_store = store
    return app


@pytest.fixture
def client(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    _qualified_sqlite_if_older_host: None,
) -> Iterator[TestClient]:
    monkeypatch.setattr("acessilia_toolbox.api.auth.TOOLBOX_API_KEY", "durable-test")
    app = build_app(tmp_path / "ops.db")
    with TestClient(app) as transport:
        yield transport
    app.state.test_durable_store.close()
