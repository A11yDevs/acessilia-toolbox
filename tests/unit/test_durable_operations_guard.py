"""Tests for the upstream SQLite >= 3.51.3 startup and readiness guard (Decision 3).

Verifies that:
- The guard inspects the effective loaded SQLite C library (module + engine query).
- Versions below 3.51.3 are rejected explicitly with ``SqliteVersionUnsupportedError``
  (never ``assert``, so ``python -O`` cannot disable it).
- Rejection occurs strictly BEFORE creating/opening any database file or acquiring work.
- Readiness checks (standalone and ``/v1/ready`` when durable store is opted in) block
  when SQLite is unsupported or the store is unhealthy, while default legacy runtime
  (durable store unset) and ADR-0040 ``observe`` default remain completely unaffected.
"""

from __future__ import annotations

import sqlite3
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from acessilia_toolbox.api.app import create_app
from acessilia_toolbox.core import durable_operations, durable_operations_policy
from acessilia_toolbox.core.capability import CapabilityManifest, CapabilityRegistry
from acessilia_toolbox.core.durable_operations import (
    DurableOperationStore,
    DurableStoreConfig,
    SqliteRuntimeInfo,
    SqliteVersionUnsupportedError,
    check_durable_store_readiness,
    inspect_effective_sqlite_version,
    require_supported_sqlite_version,
)
from acessilia_toolbox.core.output_validation import OutputValidator
from acessilia_toolbox.core.provider import ProviderDescriptor, ProviderHealth, ProviderRegistry
from acessilia_toolbox.providers.storage import FilesystemArtifactStore


def _fake_runtime(version: str, info: tuple[int, int, int]) -> SqliteRuntimeInfo:
    return SqliteRuntimeInfo(
        version=version,
        version_info=info,
        engine_version=version,
        meets_minimum=info >= (3, 51, 3),
    )


def test_inspect_effective_sqlite_version_queries_live_library() -> None:
    runtime = inspect_effective_sqlite_version()
    conn = sqlite3.connect(":memory:")
    try:
        engine_ver = conn.execute("SELECT sqlite_version();").fetchone()[0]
        source_id = conn.execute("SELECT sqlite_source_id();").fetchone()[0]
    finally:
        conn.close()
    assert runtime.version == sqlite3.sqlite_version
    assert runtime.engine_version == engine_ver
    assert runtime.meets_minimum is (sqlite3.sqlite_version_info[:3] >= (3, 51, 3))
    assert runtime.minimum_version == "3.51.3"
    # Provenance: source_id is the exact upstream commit/timestamp the loaded
    # libsqlite3 was built from — real query against the live process, no mocking.
    assert runtime.source_id == source_id
    assert runtime.source_id != ""


def test_require_supported_sqlite_version_real_host_reports_live_source_id() -> None:
    """Exercises the guard against whatever libsqlite3 this process actually loaded.

    No monkeypatch: on a host already shipping upstream SQLite >= 3.51.3 this
    passes against the real engine and asserts the real source_id was captured;
    on an older host it is expected to raise (covered by the parametrized
    rejection tests above using known-bad fixture versions, since this repo's
    CI/dev hosts are not guaranteed to meet the floor without the qualified
    container image built in ``Dockerfile``).
    """
    if sqlite3.sqlite_version_info[:3] < (3, 51, 3):
        pytest.skip("host libsqlite3 is below the floor; see docs/sqlite-qualification.md")
    info = require_supported_sqlite_version()
    conn = sqlite3.connect(":memory:")
    try:
        live_source_id = conn.execute("SELECT sqlite_source_id();").fetchone()[0]
    finally:
        conn.close()
    assert info.source_id == live_source_id
    assert info.source_id != ""


@pytest.mark.parametrize(
    ("version", "info"),
    [
        ("3.40.0", (3, 40, 0)),
        ("3.46.1", (3, 46, 1)),
        ("3.50.4", (3, 50, 4)),
        ("3.51.2", (3, 51, 2)),
    ],
)
def test_guard_explicitly_rejects_versions_below_3_51_3(
    monkeypatch: pytest.MonkeyPatch,
    version: str,
    info: tuple[int, int, int],
) -> None:
    monkeypatch.setattr(
        durable_operations_policy,
        "inspect_effective_sqlite_version",
        lambda: _fake_runtime(version, info),
    )
    with pytest.raises(SqliteVersionUnsupportedError) as exc_info:
        require_supported_sqlite_version()
    assert exc_info.value.code == "configuration_error"
    assert exc_info.value.http_status == 500
    assert "3.51.3" in exc_info.value.message
    assert version in exc_info.value.message


@pytest.mark.parametrize(
    ("version", "info"),
    [
        ("3.51.3", (3, 51, 3)),
        ("3.53.0", (3, 53, 0)),
        ("3.54.1", (3, 54, 1)),
    ],
)
def test_guard_accepts_upstream_3_51_3_and_newer(
    monkeypatch: pytest.MonkeyPatch,
    version: str,
    info: tuple[int, int, int],
) -> None:
    monkeypatch.setattr(
        durable_operations_policy,
        "inspect_effective_sqlite_version",
        lambda: _fake_runtime(version, info),
    )
    runtime = require_supported_sqlite_version()
    assert runtime.meets_minimum is True
    assert runtime.engine_version == version


def test_guard_blocks_before_opening_or_creating_db_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        durable_operations_policy,
        "inspect_effective_sqlite_version",
        lambda: _fake_runtime("3.46.1", (3, 46, 1)),
    )
    monkeypatch.setattr(
        durable_operations,
        "inspect_effective_sqlite_version",
        lambda: _fake_runtime("3.46.1", (3, 46, 1)),
    )
    target_dir = tmp_path / "never-created-dir"
    db_path = target_dir / "operations.db"
    config = DurableStoreConfig(db_path=db_path, authority_id="auth-guard-1")

    readiness = check_durable_store_readiness(config)
    assert readiness.ready is False
    assert readiness.reason == "sqlite_version_unsupported"
    assert not target_dir.exists()
    assert not db_path.exists()

    with pytest.raises(SqliteVersionUnsupportedError):
        DurableOperationStore(config)
    assert not target_dir.exists()
    assert not db_path.exists()


def test_guard_cannot_be_disabled_by_python_optimize_flag(tmp_path: Path) -> None:
    """Running under ``python -O`` strips ``assert``; the guard must still raise."""
    script = f"""
import sys
from pathlib import Path
from acessilia_toolbox.core import durable_operations_policy as pol
from acessilia_toolbox.core.durable_operations import (
    DurableOperationStore,
    DurableStoreConfig,
    SqliteRuntimeInfo,
    SqliteVersionUnsupportedError,
)
assert not __debug__, "expected -O mode"
pol.inspect_effective_sqlite_version = lambda: SqliteRuntimeInfo(
    version="3.46.1",
    version_info=(3, 46, 1),
    engine_version="3.46.1",
    meets_minimum=False,
)
db_path = Path({str(tmp_path / "opt_blocked.db")!r})
try:
    DurableOperationStore(DurableStoreConfig(db_path=db_path))
except SqliteVersionUnsupportedError:
    assert not db_path.exists()
    sys.exit(0)
sys.exit(1)
"""
    result = subprocess.run(
        [sys.executable, "-O", "-c", script],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, f"stdout={result.stdout!r} stderr={result.stderr!r}"


def test_acquire_next_rechecks_sqlite_guard_before_acquiring(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        durable_operations_policy,
        "inspect_effective_sqlite_version",
        lambda: _fake_runtime("3.51.3", (3, 51, 3)),
    )
    db_path = tmp_path / "ops.db"
    store = DurableOperationStore(
        DurableStoreConfig(db_path=db_path, min_free_disk_bytes=0)
    )
    try:
        store.initialize()
        store.admit(
            operation_id="op-guard-1",
            task_id="task-1",
            capability_id="math.recognize",
            capability_version=1,
            contract_binding={"id": "math.recognize", "version": 1},
            provider_id="rapid-latex-ocr",
            provider_binding={"id": "rapid-latex-ocr", "version": "1.0.0"},
            input_artifact_id="sha256:" + "a" * 64,
        )

        # Simulate runtime guard failure before acquisition.
        monkeypatch.setattr(
            durable_operations_policy,
            "inspect_effective_sqlite_version",
            lambda: _fake_runtime("3.46.1", (3, 46, 1)),
        )
        monkeypatch.setattr(
            durable_operations,
            "inspect_effective_sqlite_version",
            lambda: _fake_runtime("3.46.1", (3, 46, 1)),
        )
        with pytest.raises(SqliteVersionUnsupportedError):
            store.acquire_next(worker_id="worker-1")
        assert store.readiness().ready is False
        assert store.readiness().reason == "sqlite_version_unsupported"
    finally:
        store.close()


def test_app_startup_and_readiness_integration_preserves_legacy_default(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TOOLBOX_ALLOW_UNAUTHENTICATED", "1")
    monkeypatch.delenv("TOOLBOX_DURABLE_OPERATIONS_DB", raising=False)
    monkeypatch.delenv("TOOLBOX_OUTPUT_VALIDATION", raising=False)

    manifest = CapabilityManifest.model_validate(
        {
            "id": "document.structure.extract",
            "version": 1,
            "description": "Extract document structure.",
            "input": {"schema": "artifact/document@1", "media_types": ["application/pdf"]},
            "output": {"schema": "artifact/structured-document@1"},
        }
    )
    capabilities = CapabilityRegistry([manifest])
    providers = ProviderRegistry(
        [
            ProviderDescriptor(
                id="docling",
                version="1.0.0",
                transport="in_process",
                capabilities=["document.structure.extract"],
            )
        ]
    )

    class HealthyAdapter:
        def health(self) -> ProviderHealth:
            return ProviderHealth(provider="docling", healthy=True, checked_at=datetime.now(UTC))

    monkeypatch.setattr("acessilia_toolbox.api.rest.create_adapter", lambda _: HealthyAdapter())

    # 1. Default runtime: durable store disabled, observe default intact, /v1/ready = 200.
    assert OutputValidator().mode == "observe"
    app_default = create_app(
        capabilities, providers, store=FilesystemArtifactStore(tmp_path / "artifacts")
    )
    assert app_default.state.durable_operations is None
    with TestClient(app_default) as client:
        resp = client.get("/v1/ready")
        assert resp.status_code == 200
        assert resp.json()["status"] == "ready"

    # 2. Opt-in durable store startup under SQLite < 3.51.3 fails fast before opening DB.
    blocked_db = tmp_path / "blocked" / "ops.db"
    monkeypatch.setenv("TOOLBOX_DURABLE_OPERATIONS_DB", str(blocked_db))
    monkeypatch.setattr(
        durable_operations_policy,
        "inspect_effective_sqlite_version",
        lambda: _fake_runtime("3.46.1", (3, 46, 1)),
    )
    with pytest.raises(SqliteVersionUnsupportedError):
        create_app(capabilities, providers, store=FilesystemArtifactStore(tmp_path / "artifacts"))
    assert not blocked_db.exists()

    # 3. Opt-in durable store with SQLite >= 3.51.3 starts ready and blocks /v1/ready if closed.
    # Both bindings are patched: durable_operations_policy.require_supported_sqlite_version
    # resolves the name in its own module globals (store construction), while
    # DurableOperationStore.readiness() calls the name bound directly in durable_operations's
    # own module globals (the /v1/ready path below) — see the two previously-imported names.
    monkeypatch.setattr(
        durable_operations_policy,
        "inspect_effective_sqlite_version",
        lambda: _fake_runtime("3.54.1", (3, 54, 1)),
    )
    monkeypatch.setattr(
        durable_operations,
        "inspect_effective_sqlite_version",
        lambda: _fake_runtime("3.54.1", (3, 54, 1)),
    )
    monkeypatch.setenv("TOOLBOX_DURABLE_MIN_FREE_DISK_BYTES", "0")
    ok_db = tmp_path / "ok" / "ops.db"
    monkeypatch.setenv("TOOLBOX_DURABLE_OPERATIONS_DB", str(ok_db))
    initial = DurableOperationStore(DurableStoreConfig(db_path=ok_db, min_free_disk_bytes=0))
    initial.initialize()
    authority_id = initial.authority_id
    initial.close()
    monkeypatch.setenv("TOOLBOX_DURABLE_AUTHORITY_ID", authority_id)
    app_durable = create_app(
        capabilities, providers, store=FilesystemArtifactStore(tmp_path / "artifacts")
    )
    durable: DurableOperationStore = app_durable.state.durable_operations
    assert durable is not None
    assert durable.authority_id == authority_id
    try:
        with TestClient(app_durable) as client:
            assert client.get("/v1/ready").status_code == 200

            # If effective SQLite guard fails or store closes, /v1/ready blocks with 503.
            monkeypatch.setattr(
                durable_operations,
                "inspect_effective_sqlite_version",
                lambda: _fake_runtime("3.46.1", (3, 46, 1)),
            )
            blocked_ready = client.get("/v1/ready")
            assert blocked_ready.status_code == 503
            assert blocked_ready.json()["status"] == "unavailable"
    finally:
        durable.close()
