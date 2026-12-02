"""Core and SDK against a real Toolbox HTTP server during storage failure.

Run with ACESSILIA_CORE_PYTHON and ACESSILIA_CORE_ROOT pointing at a separate
Core environment/checkout. Extraction and S3 are stubbed; orchestration,
multipart transport, REST execution and inline output handling are real.
"""

from __future__ import annotations

import os
import socket
import subprocess
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from threading import Thread
from time import monotonic, sleep
from typing import Any
from unittest.mock import Mock

import pytest
import uvicorn
from botocore.exceptions import ClientError, NoCredentialsError
from tests.fixtures.storage import s3_store

from acessilia_toolbox.api.app import create_app
from acessilia_toolbox.core.artifact import NullCache
from acessilia_toolbox.core.capability import CapabilityManifest, CapabilityRegistry
from acessilia_toolbox.core.errors import ProviderUnavailableError
from acessilia_toolbox.core.normalization.extraction import ExtractionResult
from acessilia_toolbox.core.provider import ProviderDescriptor, ProviderRegistry
from acessilia_toolbox.providers.storage import FilesystemArtifactStore

pytestmark = [
    pytest.mark.e2e,
    pytest.mark.skipif(
        not os.getenv("ACESSILIA_CORE_PYTHON"), reason="requires a separate Core environment"
    ),
]

CORE_CHECK = """
import asyncio
import sys
from pathlib import Path
from acessilia_sdk.toolbox.clients import ToolboxArtifactClient, ToolboxStructureClient
from backend.core.manifest.toolbox_extractor import ToolboxManifestExtractor

async def main():
    url, filename = sys.argv[1:]
    artifacts = ToolboxArtifactClient(base_url=url, api_key="storage-outage-test", retries=0)
    structure = ToolboxStructureClient(
        base_url=url, api_key="storage-outage-test", provider="docling", retries=0
    )
    try:
        result = await ToolboxManifestExtractor(
            client=structure, artifact_client=artifacts, use_artifact_store=True
        )._extract_async(Path(filename), dual_fusion=False)
        assert result.document["document"]["text"] == "extraction completed"
        assert result.configuration["artifact_upload_error"]
        assert result.configuration["use_artifact_store"] is False
        assert result.artifact_id is None
        ref = result.document["artifacts"][0]
        assert ref["storage_backend"] is None and ref["uri"] is None
        print("Core extraction succeeded after upload and JSON persistence failed")
    finally:
        await artifacts.close()
        await structure.close()

asyncio.run(main())
"""

SDK_CLASSIFICATION_CHECK = """
import asyncio
import sys
from pathlib import Path
from acessilia_sdk.toolbox.clients import ToolboxArtifactClient, ToolboxStructureClient
from acessilia_sdk.toolbox.endpoints import ToolboxEndpoint
from acessilia_sdk.toolbox.errors import ToolboxError, ToolboxProviderUnavailable, ToolboxTimeout
from backend.core.manifest.toolbox_extractor import ToolboxManifestExtractor

async def main():
    primary, secondary, filename, expected, caller = sys.argv[1:]
    failovers = []
    artifacts = ToolboxArtifactClient(
        endpoints=[ToolboxEndpoint(primary, "storage-outage-test"),
                   ToolboxEndpoint(secondary, "storage-outage-test")],
        retries=1, retry_backoff_seconds=0,
        on_failover=lambda *args: failovers.append(args),
    )
    structure = ToolboxStructureClient(
        base_url=primary, api_key="storage-outage-test", provider="docling", retries=1,
        retry_backoff_seconds=0,
    )
    core_artifacts = ToolboxArtifactClient(
        base_url=primary, api_key="storage-outage-test", retries=1, retry_backoff_seconds=0,
    )
    try:
        if expected == "503":
            assert caller == "upload"
            assert (await artifacts.upload(Path(filename))).startswith("sha256:")
            assert len(failovers) == 1
        else:
            calls = {
                "upload": lambda: artifacts.upload(Path(filename)),
                "extract": lambda: ToolboxManifestExtractor(
                    client=structure, artifact_client=core_artifacts, use_artifact_store=True
                )._extract_async(Path(filename), dual_fusion=False),
            }
            try:
                await calls[caller]()
            except ToolboxError as error:
                assert not isinstance(error, (ToolboxProviderUnavailable, ToolboxTimeout))
                assert expected in str(error)
                assert "PRIVATE_STORAGE_MARKER" not in str(error)
            else:
                raise AssertionError("non-availability failure must stop, not degrade/retry")
            assert failovers == []
        print("storage classification preserved across Toolbox/SDK/Core HTTP boundary")
    finally:
        await artifacts.close()
        await core_artifacts.close()
        await structure.close()

asyncio.run(main())
"""


@contextmanager
def toolbox_server(app: Any) -> Iterator[str]:
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        server = uvicorn.Server(uvicorn.Config(app, log_level="error"))
        thread = Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        thread.start()
        try:
            deadline = monotonic() + 10
            while not server.started and thread.is_alive() and monotonic() < deadline:
                sleep(0.01)
            assert server.started, "Toolbox HTTP server did not start"
            yield f"http://127.0.0.1:{listener.getsockname()[1]}"
        finally:
            server.should_exit = True
            thread.join(timeout=10)
            assert not thread.is_alive()


def core_environment() -> dict[str, str]:
    environment = dict(os.environ)
    # Local runs can target the immutable consumer's sources without replacing
    # Toolbox's own docstruct/SDK environment. CI uses its separate installed venv.
    if source_path := os.getenv("ACESSILIA_CORE_PYTHONPATH"):
        environment["PYTHONPATH"] = source_path
    return environment


@pytest.mark.parametrize(
    "failure,status",
    [
        ("programming", 500),
        ("credentials", 500),
        ("permissions", 500),
        ("request", 502),
        ("network", 503),
    ],
)
def test_sdk_and_core_do_not_retry_failover_or_resend_permanent_storage_failures(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failure: str,
    status: int,
) -> None:
    from acessilia_toolbox.api import auth

    monkeypatch.setattr(auth, "TOOLBOX_API_KEY", "storage-outage-test")
    primary_store = s3_store()
    private = "PRIVATE_STORAGE_MARKER https://access:secret@private.test/bucket"
    if failure == "network":
        error = ConnectionError(private)
    elif failure == "credentials":
        error = NoCredentialsError()
    elif failure in {"permissions", "request"}:
        error = ClientError(
            {
                "Error": {
                    "Code": "AccessDenied" if failure == "permissions" else "InvalidRequest",
                    "Message": private,
                }
            },
            "PutObject",
        )
    else:
        error = TypeError(private)
    attempts = Mock(side_effect=error)
    primary_store._client.put_object = attempts
    backup = Mock(wraps=FilesystemArtifactStore(tmp_path / "secondary"))
    providers = ProviderRegistry(
        [
            ProviderDescriptor(
                id="docling",
                version="1.37.0",
                capabilities=["document.structure.extract"],
            ),
            ProviderDescriptor(id="filesystem", version="1.0", capabilities=["artifact.store"]),
        ]
    )
    primary = create_app(providers=providers, store=primary_store, cache=NullCache())
    secondary = create_app(providers=providers, store=backup, cache=NullCache())
    adapter = Mock()
    primary.state.executor._adapter_factory = adapter
    source = tmp_path / "sample.pdf"
    source.write_bytes(b"%PDF-test")
    callers = ["upload"] if status == 503 else ["upload", "extract"]
    with toolbox_server(primary) as first, toolbox_server(secondary) as second:
        for caller in callers:
            # Reset between callers so the attempt count belongs to one caller.
            attempts.reset_mock()
            backup.reset_mock()
            completed = subprocess.run(
                [
                    os.environ["ACESSILIA_CORE_PYTHON"],
                    "-c",
                    SDK_CLASSIFICATION_CHECK,
                    first,
                    second,
                    str(source),
                    str(status),
                    caller,
                ],
                cwd=Path(os.environ["ACESSILIA_CORE_ROOT"]),
                capture_output=True,
                text=True,
                timeout=60,
                check=False,
                env=core_environment(),
            )
            assert completed.returncode == 0, completed.stdout + completed.stderr
            output = completed.stdout + completed.stderr
            for marker in ("PRIVATE_STORAGE_MARKER", "private.test", "secret"):
                assert marker not in output
            # Availability uses two primary attempts then the secondary. Each
            # permanent-failure caller performs exactly one upload and stops.
            assert attempts.call_count == (2 if status == 503 else 1)
            assert backup.put_stream.call_count == int(status == 503)
    adapter.assert_not_called()  # No Core direct-input resend/extraction.


def test_core_direct_extraction_survives_json_storage_outage(tmp_path, monkeypatch):
    from acessilia_toolbox.api import auth

    monkeypatch.setattr(auth, "TOOLBOX_API_KEY", "storage-outage-test")
    provider = Mock()
    now = datetime.now(UTC)
    provider.versions.return_value = {"provider": "test"}
    provider.execute.return_value = ExtractionResult(
        document={"pages": [], "elements": [], "text": "extraction completed"},
        backend="docling",
        started_at=now,
        completed_at=now,
        duration_ms=1,
        version="test",
    )
    store = Mock()
    store.put.side_effect = ProviderUnavailableError("S3 offline; local fallback disabled")
    store.put_stream.side_effect = ProviderUnavailableError("S3 offline; local fallback disabled")
    app = create_app(
        capabilities=CapabilityRegistry(
            [
                CapabilityManifest.model_validate(
                    {
                        "id": "document.structure.extract",
                        "version": 1,
                        "description": "Test extraction",
                        "input": {"schema": "input", "media_types": ["application/pdf"]},
                        "output": {"schema": "output"},
                    }
                )
            ]
        ),
        providers=ProviderRegistry(
            [
                ProviderDescriptor(
                    id="docling",
                    capabilities=["document.structure.extract"],
                )
            ]
        ),
        store=store,
        cache=NullCache(),
    )
    app.state.executor._adapter_factory = lambda _: provider
    source = tmp_path / "sample.pdf"
    source.write_bytes(b"%PDF-test")
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        server = uvicorn.Server(uvicorn.Config(app, log_level="error"))
        thread = Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        thread.start()
        try:
            deadline = monotonic() + 10
            while not server.started and thread.is_alive() and monotonic() < deadline:
                sleep(0.01)
            assert server.started, "Toolbox HTTP server did not start"
            url = f"http://127.0.0.1:{listener.getsockname()[1]}"
            completed = subprocess.run(
                [os.environ["ACESSILIA_CORE_PYTHON"], "-c", CORE_CHECK, url, str(source)],
                cwd=Path(os.environ["ACESSILIA_CORE_ROOT"]),
                capture_output=True,
                text=True,
                timeout=60,
                check=False,
                env=core_environment(),
            )
            assert completed.returncode == 0, completed.stdout + completed.stderr
        finally:
            server.should_exit = True
            thread.join(timeout=10)
            assert not thread.is_alive()
    assert store.put_stream.call_count == 1  # Streaming input upload.
    assert store.put.call_count == 1  # Output JSON persistence.
    provider.execute.assert_called_once()
