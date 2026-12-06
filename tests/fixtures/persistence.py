"""Real artifact publication with deterministic provider and cancellation hooks."""

from datetime import UTC, datetime

from acessilia_toolbox.core.capability import CapabilityManifest, CapabilityRegistry
from acessilia_toolbox.core.executor import CapabilityExecutor
from acessilia_toolbox.core.normalization.extraction import BinaryOutput, ExtractionResult
from acessilia_toolbox.core.provider import ProviderDescriptor, ProviderHealth, ProviderRegistry
from acessilia_toolbox.providers.storage import FilesystemArtifactStore
from tests.fixtures.documents import published_document

CAPABILITY = "document.structure.extract"
PAYLOAD = b"%PDF-persistence-fixture"
PDF = "application/pdf"
OUTPUTS = (
    BinaryOutput(b"first binary", "application/octet-stream", "one.bin"),
    BinaryOutput(b"second binary", "application/octet-stream", "two.bin"),
)


class RecordingCache:
    def __init__(self, after_put=None):
        self.entries = {}
        self.puts = []
        self.after_put = after_put

    def get(self, key):
        return self.entries.get(key)

    def put(self, key, value):
        self.entries[key] = value
        self.puts.append(key)
        if self.after_put is not None:
            self.after_put()


class ObservedFilesystemStore(FilesystemArtifactStore):
    def __init__(self, root, after_write=None):
        super().__init__(root)
        self.attempts = []
        self.written = []
        self.after_write = after_write

    def put(self, payload, *, media_type="application/octet-stream", filename=None):
        self.attempts.append(payload)
        ref = super().put(payload, media_type=media_type, filename=filename)
        self.written.append(ref)
        if self.after_write is not None:
            self.after_write(ref)
        return ref


class PersistenceProvider:
    def __init__(self, outputs):
        self.outputs = outputs
        self.calls = 0
        self.document = published_document()
        # Matches the version reported below and by versions(); the cached-
        # identity check compares this against the reported provider version.
        self.document["extractor"]["version"] = "1.0.0"

    def execute(self, capability_id, payload, *, filename, media_type, parameters=None):
        self.calls += 1
        now = datetime.now(UTC)
        return ExtractionResult(
            document=self.document, backend="docling", started_at=now, completed_at=now,
            duration_ms=1, version="1.0.0", outputs=self.outputs,
        )

    def versions(self):
        return {"provider": "1.0.0"}

    def health(self):
        return ProviderHealth(provider="docling", healthy=True, checked_at=datetime.now(UTC))


def persistence_executor(store, cache, *, outputs=OUTPUTS, by_reference=True):
    capabilities = CapabilityRegistry([CapabilityManifest.model_validate({
        "id": CAPABILITY, "version": 1, "description": "Persistence fixture.",
        "input": {"schema": "artifact/document@1", "media_types": [PDF]},
        "output": {"schema": "artifact/structured-document@1", "by_reference": by_reference},
        "execution": {"deterministic": True, "idempotent": True, "cacheable": True},
    })])
    providers = ProviderRegistry([ProviderDescriptor(
        id="docling", version="1.0.0", capabilities=[CAPABILITY],
    )])
    provider = PersistenceProvider(outputs)
    executor = CapabilityExecutor(
        capabilities, providers, lambda _: provider, store=store, cache=cache
    )
    return executor, provider
