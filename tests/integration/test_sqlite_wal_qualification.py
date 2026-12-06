"""Real SQLite >= 3.51.3 deployment qualification for the durable WAL store (#255/#257).

Builds and runs the project's ACTUAL ``Dockerfile`` (``production`` target) and asserts
against real container output. No ``monkeypatch`` anywhere in this file: it is evidence
that the startup guard (``acessilia_toolbox.core.durable_operations_policy``) behaves
correctly against genuinely different ``libsqlite3`` builds, not a substitute for it.

``Dockerfile`` compiles the official sqlite.org amalgamation release (checksum-verified
against the SHA3-256 published on https://www.sqlite.org/download.html) and overwrites
Debian's below-floor ``libsqlite3.so.0`` with it. The ``SQLITE_PATCH_ENABLED`` build arg
exists ONLY so this suite can build a genuine "unqualified" comparison image from the
same Dockerfile/base stage, proving the guard really fails closed against the real
unpatched library (Debian trixie's bundled 3.46.1) and really passes against the real
qualified one — see docs/sqlite-qualification.md for the full procedure, evidence, and
the Core-reuse runbook.

Heavy (builds Docker images) and therefore opt-in and skipped by default, per the
project's local-resource policy. Run explicitly:

    test-heavy env TOOLBOX_RUN_SQLITE_IMAGE_QUALIFICATION=1 \\
        .venv/bin/python -m pytest tests/integration/test_sqlite_wal_qualification.py -v
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any, cast

import pytest

pytestmark = pytest.mark.skipif(
    os.environ.get("TOOLBOX_RUN_SQLITE_IMAGE_QUALIFICATION") != "1",
    reason=(
        "builds real Docker images; opt in with "
        "TOOLBOX_RUN_SQLITE_IMAGE_QUALIFICATION=1 (see docs/sqlite-qualification.md); "
        "run through the test-heavy wrapper"
    ),
)

REPO_ROOT = Path(__file__).resolve().parents[2]
QUALIFIED_TAG = "acessilia-toolbox:sqlite-qualification-test-qualified"
UNQUALIFIED_TAG = "acessilia-toolbox:sqlite-qualification-test-unqualified"
MINIMUM_VERSION = (3, 51, 3)
READY_PORT = 18102

_VERSION_PROBE = """
import json
from acessilia_toolbox.core.durable_operations_policy import (
    inspect_effective_sqlite_version,
    require_supported_sqlite_version,
    SqliteVersionUnsupportedError,
)
try:
    info = require_supported_sqlite_version()
    print(json.dumps({
        "accepted": True,
        "engine_version": info.engine_version,
        "source_id": info.source_id,
    }))
except SqliteVersionUnsupportedError as exc:
    info = inspect_effective_sqlite_version()
    print(json.dumps({
        "accepted": False,
        "engine_version": info.engine_version,
        "source_id": info.source_id,
        "code": exc.code,
        "http_status": exc.http_status,
    }))
"""


def _require_docker() -> None:
    if shutil.which("docker") is None:
        pytest.skip("docker CLI not available")


@pytest.fixture(scope="module", autouse=True)
def _docker_available() -> None:
    _require_docker()


def _build_production_image(tag: str, *, patch_enabled: str) -> None:
    subprocess.run(
        [
            "docker",
            "build",
            "--target",
            "production",
            "--build-arg",
            f"SQLITE_PATCH_ENABLED={patch_enabled}",
            "-t",
            tag,
            str(REPO_ROOT),
        ],
        check=True,
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
    )


@pytest.fixture(scope="module")
def qualified_image() -> str:
    _build_production_image(QUALIFIED_TAG, patch_enabled="1")
    return QUALIFIED_TAG


@pytest.fixture(scope="module")
def unqualified_image() -> str:
    _build_production_image(UNQUALIFIED_TAG, patch_enabled="0")
    return UNQUALIFIED_TAG


def _run_probe(tag: str) -> dict[str, object]:
    result = subprocess.run(
        ["docker", "run", "--rm", tag, "python3", "-c", _VERSION_PROBE],
        check=True,
        capture_output=True,
        text=True,
        timeout=60,
    )
    return cast("dict[str, Any]", json.loads(result.stdout))


def test_qualified_image_real_effective_sqlite_meets_floor(qualified_image: str) -> None:
    """The official, checksum-verified sqlite.org build is really what Python loads."""
    result = _run_probe(qualified_image)
    assert result["accepted"] is True
    version = tuple(int(p) for p in str(result["engine_version"]).split(".")[:3])
    assert version >= MINIMUM_VERSION
    assert result["source_id"]


def test_unqualified_image_real_effective_sqlite_is_rejected_fail_closed(
    unqualified_image: str,
) -> None:
    """Debian trixie's real bundled 3.46.1 is genuinely rejected, not simulated."""
    result = _run_probe(unqualified_image)
    assert result["accepted"] is False
    version = tuple(int(p) for p in str(result["engine_version"]).split(".")[:3])
    assert version < MINIMUM_VERSION
    assert result["code"] == "configuration_error"
    assert result["http_status"] == 500


def test_unqualified_image_app_process_refuses_to_start_durable_store(
    unqualified_image: str,
) -> None:
    """Opting into the durable store on an unqualified image crashes at startup.

    The guard runs inside ``DurableOperationStore.__init__`` (via the app factory),
    strictly before uvicorn can accept any connection — so an orchestrator never
    observes a half-up process, only a fast, explicit crash loop.
    """
    result = subprocess.run(
        [
            "docker",
            "run",
            "--rm",
            "-e",
            "TOOLBOX_DURABLE_OPERATIONS_DB=/tmp/durable/ops.db",
            "-e",
            "TOOLBOX_ALLOW_UNAUTHENTICATED=1",
            unqualified_image,
        ],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode != 0
    assert "SqliteVersionUnsupportedError" in result.stderr
    assert "3.51.3" in result.stderr


@pytest.fixture
def running_qualified_container(qualified_image: str) -> Iterator[str]:
    name = "toolbox-sqlite-qualification-test-positive"
    subprocess.run(["docker", "rm", "-f", name], capture_output=True, check=False)
    subprocess.run(
        [
            "docker",
            "run",
            "-d",
            "--rm",
            "--name",
            name,
            "-e",
            "TOOLBOX_DURABLE_OPERATIONS_DB=/tmp/durable/ops.db",
            "-e",
            "TOOLBOX_DURABLE_AUTHORITY_ID=qual-test",
            "-e",
            "TOOLBOX_ALLOW_UNAUTHENTICATED=1",
            "-p",
            f"{READY_PORT}:8002",
            qualified_image,
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    try:
        yield name
    finally:
        subprocess.run(["docker", "stop", name], capture_output=True, check=False)


def _exec_json(container: str, code: str) -> dict[str, object]:
    for _ in range(20):
        result = subprocess.run(
            ["docker", "exec", container, "python3", "-c", code],
            capture_output=True,
            text=True,
            timeout=30,
        )
        if result.returncode == 0:
            return cast("dict[str, Any]", json.loads(result.stdout))
        time.sleep(0.5)
    raise AssertionError(f"docker exec never succeeded: {result.stderr}")


def test_qualified_image_durable_store_matches_single_host_wal_profile(
    running_qualified_container: str,
) -> None:
    """Verifies the exact single-host WAL PRAGMA profile against a live, running process.

    WAL, synchronous=FULL, busy_timeout=5000, foreign_keys=ON,
    journal_size_limit=64MiB, mmap_size=0 — Toolbox #255/#257's pinned profile.
    """
    probe = """
import json
from acessilia_toolbox.core.durable_operations import DurableStoreConfig, DurableOperationStore
cfg = DurableStoreConfig.from_env()
store = DurableOperationStore(cfg)
store.initialize()
print(json.dumps(store.inspect_pragmas()))
"""
    pragmas = _exec_json(running_qualified_container, probe)
    assert pragmas["journal_mode"] == "wal"
    assert pragmas["synchronous"] == 2  # FULL
    assert pragmas["busy_timeout"] == 5000
    assert pragmas["foreign_keys"] == 1
    assert pragmas["journal_size_limit"] == 64 * 1024 * 1024
    assert pragmas["mmap_size"] == 0
    version = tuple(int(p) for p in str(pragmas["sqlite_version"]).split(".")[:3])
    assert version >= MINIMUM_VERSION
    assert pragmas["sqlite_source_id"]


def test_qualified_image_readiness_reports_ready_with_source_id(
    running_qualified_container: str,
) -> None:
    probe = """
import json
from acessilia_toolbox.core.durable_operations import (
    DurableOperationStore,
    DurableStoreConfig,
    check_durable_store_readiness,
)
cfg = DurableStoreConfig.from_env()
# The real app process (PID 1 in this container) already initializes the store
# at startup; initializing again here is idempotent and removes any race with
# this independent probe process racing that startup.
DurableOperationStore(cfg).initialize()
r = check_durable_store_readiness(cfg)
print(json.dumps(r.to_dict()))
"""
    readiness = _exec_json(running_qualified_container, probe)
    assert readiness["ready"] is True
    assert readiness["wal_mode"] is True
    assert readiness["sqlite_source_id"]
