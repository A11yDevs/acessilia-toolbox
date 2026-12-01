"""A minimal CLI workspace that executes one deterministic capability."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from acessilia_toolbox import cli
from acessilia_toolbox.core.normalization.extraction import ExtractionResult
from acessilia_toolbox.core.provider import ProviderHealth
from tests.fixtures.documents import FakeDocument

CAPABILITIES = """
id: document.structure.extract
version: 1
description: Extract document structure.
input:
  schema: artifact/document@1
  media_types: [application/pdf]
output:
  schema: artifact/structured-document@1
providers:
  - id: docling
""".strip()

PROVIDERS = """
providers:
  - id: docling
    version: "1.32"
    transport: http
    endpoint: http://localhost:5001
    capabilities:
      - document.structure.extract
    config:
      secret_key: SUPERSECRET
""".strip()


class StubProvider:
    def __init__(self, descriptor: Any) -> None:
        self.descriptor = descriptor

    def execute(self, capability_id: str, payload: bytes, **_: Any) -> ExtractionResult:
        timestamp = datetime(2026, 9, 6, tzinfo=UTC)
        return ExtractionResult(
            document=FakeDocument(),
            backend="docling",
            started_at=timestamp,
            completed_at=timestamp,
            duration_ms=3,
            version="1.32.0",
            configuration={},
        )

    def health(self) -> ProviderHealth:
        return ProviderHealth(
            provider=self.descriptor.id, healthy=True, checked_at=datetime.now(UTC)
        )

    def versions(self) -> dict[str, str]:
        return {"provider": "1.32.0"}


@pytest.fixture
def workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    (tmp_path / "capabilities").mkdir()
    (tmp_path / "capabilities" / "extract.yaml").write_text(CAPABILITIES, encoding="utf-8")
    (tmp_path / "providers-config.yaml").write_text(PROVIDERS, encoding="utf-8")
    (tmp_path / "sample.pdf").write_bytes(b"%PDF-test")
    monkeypatch.setattr(cli, "create_adapter", lambda d: StubProvider(d))
    return tmp_path


def run(workspace: Path, *args: str) -> int:
    return cli.main(
        [
            "--capabilities-dir",
            str(workspace / "capabilities"),
            "--providers-config",
            str(workspace / "providers-config.yaml"),
            *args,
        ]
    )
