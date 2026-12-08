"""Shared structural-execution contract and deterministic provider double."""

from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

from acessilia_toolbox.core.normalization.extraction import ExtractionResult
from acessilia_toolbox.core.provider import ProviderDescriptor, ProviderHealth
from tests.fixtures.documents import FakeDocument

PDF = "application/pdf"
CAPABILITY = "document.structure.extract"

MANIFEST = {
    "id": CAPABILITY,
    "version": 1,
    "description": "Extract document structure.",
    "input": {"schema": "artifact/document@1", "media_types": [PDF]},
    "output": {"schema": "artifact/structured-document@1"},
    "semantics": {"requires": ["document_available"], "produces": ["structured"]},
    "providers": [{"id": "docling"}],
}


class StubProvider:
    def __init__(self, descriptor: ProviderDescriptor) -> None:
        self.descriptor = descriptor

    def execute(
        self,
        capability_id: str,
        payload: bytes,
        *,
        filename: str,
        media_type: str,
        parameters: Mapping[str, Any] | None = None,
    ) -> ExtractionResult:
        timestamp = datetime(2026, 9, 6, tzinfo=UTC)
        return ExtractionResult(
            document=FakeDocument(),
            backend="docling",
            started_at=timestamp,
            completed_at=timestamp,
            duration_ms=7,
            version="1.32.0",
            configuration={"component_versions": {"docling": "2.124.0"}},
        )

    def health(self) -> ProviderHealth:
        return ProviderHealth(
            provider=self.descriptor.id,
            healthy=True,
            version="1.32.0",
            checked_at=datetime.now(UTC),
        )

    def versions(self) -> dict[str, str]:
        return {"provider": "1.32.0", "docling": "2.124.0"}


