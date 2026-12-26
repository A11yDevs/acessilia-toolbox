"""Text synthesis materializes byte-only inputs within the executor's limit."""

from __future__ import annotations

import sys
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path
from types import ModuleType
from typing import Any

import httpx
import pytest
from tests.unit.test_edge_tts_provider import make_descriptor as edge_descriptor
from tests.unit.test_piper_tts_provider import make_descriptor as piper_descriptor

from acessilia_toolbox.core.capability import CapabilityRegistry
from acessilia_toolbox.core.errors import UploadTooLargeError
from acessilia_toolbox.core.executor import CapabilityExecutor
from acessilia_toolbox.core.provider import ProviderAdapter, ProviderRegistry
from acessilia_toolbox.providers.edge_tts_provider import EdgeTtsProvider
from acessilia_toolbox.providers.piper_tts_provider import PiperTtsProvider
from acessilia_toolbox.providers.storage import FilesystemArtifactStore

ROOT = Path(__file__).resolve().parents[2]
TEXT = "Hello from text synthesis."


@dataclass
class SynthesisCase:
    adapter: ProviderAdapter
    synthesized: list[str]
    audio: bytes
    media_type: str


@pytest.fixture(params=["edge-tts", "piper-tts"])
def synthesis_case(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> SynthesisCase:
    synthesized: list[str] = []
    audio = b"ID3_MOCK_AUDIO"
    if request.param == "edge-tts":
        edge = ModuleType("edge_tts")
        monkeypatch.setattr(edge, "__version__", "6.1.12", raising=False)
        monkeypatch.setitem(sys.modules, "edge_tts", edge)

        def synthesize(self: EdgeTtsProvider, **kwargs: Any) -> bytes:
            synthesized.extend(kwargs["chunks"])
            return audio

        monkeypatch.setattr(EdgeTtsProvider, "_synthesize_all", synthesize)
        return SynthesisCase(EdgeTtsProvider(edge_descriptor()), synthesized, audio, "audio/mpeg")

    def handler(request: httpx.Request) -> httpx.Response:
        from urllib.parse import parse_qs

        if request.url.path == "/version":
            return httpx.Response(200, json={"version": "1.2.0", "piper": "1.2.0"})
        if request.url.path == "/synthesize":
            form = parse_qs(request.content.decode("utf-8"))
            synthesized.extend(form["text"])
            return httpx.Response(
                200,
                content=audio,
                headers={
                    "content-type": "audio/mpeg",
                    "X-Sentence-Silence-Seconds": form["sentence_silence"][0],
                },
            )
        pytest.fail(f"unexpected Piper request: {request.url.path}")

    def client(self: PiperTtsProvider, timeout: float | None = None) -> httpx.Client:
        return httpx.Client(transport=httpx.MockTransport(handler), base_url=self.base_url)

    monkeypatch.setattr(PiperTtsProvider, "_client", client)
    return SynthesisCase(
        PiperTtsProvider(piper_descriptor()), synthesized, audio, "audio/mpeg"
    )


def executor_for(case: SynthesisCase, store: FilesystemArtifactStore) -> CapabilityExecutor:
    return CapabilityExecutor(
        CapabilityRegistry.from_directory(ROOT / "capabilities"),
        ProviderRegistry([case.adapter.descriptor]),
        lambda _: case.adapter,
        store=store,
    )


@pytest.mark.parametrize("streamed", [False, True], ids=["bytes", "stream"])
def test_tts_accepts_equivalent_bytes_and_streams(
    synthesis_case: SynthesisCase, tmp_path: Path, streamed: bool
) -> None:
    store = FilesystemArtifactStore(tmp_path / "artifacts")
    payload = BytesIO(TEXT.encode()) if streamed else TEXT.encode()
    result = executor_for(synthesis_case, store).execute(
        "audio.synthesize", payload, filename="speech.txt", media_type="text/plain",
        provider_id=synthesis_case.adapter.descriptor.id,
    )

    assert synthesis_case.synthesized == [TEXT]
    assert result.status == "succeeded"
    [audio_ref] = [ref for ref in result.artifacts if ref.media_type == synthesis_case.media_type]
    assert store.get(audio_ref.artifact_id) == synthesis_case.audio
    assert result.document["artifact_id"] == audio_ref.artifact_id
    if isinstance(payload, BytesIO):
        assert not payload.closed


@pytest.mark.parametrize("streamed", [False, True], ids=["bytes", "stream"])
def test_oversized_tts_input_is_rejected_before_synthesis(
    synthesis_case: SynthesisCase, tmp_path: Path, streamed: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TOOLBOX_MAX_IN_MEMORY_INPUT_BYTES", "8")
    store = FilesystemArtifactStore(tmp_path / "artifacts")
    payload = BytesIO(TEXT.encode()) if streamed else TEXT.encode()
    with pytest.raises(UploadTooLargeError, match="in-memory provider limit"):
        executor_for(synthesis_case, store).execute(
            "audio.synthesize", payload, filename="speech.txt", media_type="text/plain",
            provider_id=synthesis_case.adapter.descriptor.id,
        )

    assert synthesis_case.synthesized == []
    assert not list(store.root.rglob("*.meta.json"))
    if isinstance(payload, BytesIO):
        assert not payload.closed
