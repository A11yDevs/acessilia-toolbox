"""The Piper sidecar's audio encoding, with the engine and the encoder replaced.

The real engine runs in the image's smoke check (``scripts/smoke_sidecar.py``).
"""

from __future__ import annotations

import importlib.util
import io
import sys
import threading
import time
import wave
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any, ClassVar

import pytest
from fastapi.testclient import TestClient

SERVER_PATH = Path(__file__).resolve().parents[2] / "docker" / "piper-tts" / "server.py"
RATE = 22050
SENTENCES = [b"\x01\x00" * RATE, b"\x02\x00" * (RATE // 2)]


class FakeEncoder:
    """Records what the server feeds; ``flush`` marks the end of the stream."""

    created: ClassVar[list[FakeEncoder]] = []

    def __init__(self) -> None:
        self.fed: list[bytes] = []
        self.rate = 0
        FakeEncoder.created.append(self)

    def set_bit_rate(self, value: int) -> None: ...
    def set_channels(self, value: int) -> None: ...
    def silence(self) -> None: ...

    def set_in_sample_rate(self, value: int) -> None:
        self.rate = value

    def encode(self, pcm: bytes) -> bytes:
        self.fed.append(pcm)
        return b"M"

    def flush(self) -> bytes:
        return b"E"


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[TestClient]:
    monkeypatch.setenv("PIPER_MODELS_DIR", str(tmp_path))
    spec = importlib.util.spec_from_file_location("piper_tts_server", SERVER_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, "piper_tts_server", module)
    spec.loader.exec_module(module)

    def synthesize(text: str, syn_config: Any = None) -> Iterator[Any]:
        return iter([SimpleNamespace(audio_int16_bytes=pcm) for pcm in SENTENCES])

    voice = SimpleNamespace(config=SimpleNamespace(sample_rate=RATE), synthesize=synthesize)
    monkeypatch.setattr(module, "_get_voice", lambda name: voice)
    encoder = ModuleType("lameenc")
    monkeypatch.setattr(encoder, "Encoder", FakeEncoder, raising=False)
    monkeypatch.setitem(sys.modules, "lameenc", encoder)
    FakeEncoder.created = []
    with TestClient(module.app) as test_client:
        yield test_client


def test_mp3_is_one_stream_encoded_sentence_by_sentence(client: TestClient) -> None:
    response = client.post("/synthesize", data={"text": "Um. Dois.", "format": "mp3"})
    assert response.status_code == 200
    assert response.headers["content-type"] == "audio/mpeg"
    assert response.headers["x-audio-duration-seconds"] == "1.500"
    assert response.content == b"MME"
    [encoder] = FakeEncoder.created
    assert (encoder.fed, encoder.rate) == (SENTENCES, RATE)


@pytest.mark.parametrize("audio_format", ["mp3", "wav"])
def test_two_requests_never_run_the_model_at_the_same_time(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, audio_format: str
) -> None:
    """The model runs while its sentences are read, so the lock covers the encoding."""
    module = sys.modules["piper_tts_server"]
    guard, running, overlaps = threading.Lock(), [0], []

    def synthesize(text: str, syn_config: Any = None) -> Iterator[Any]:
        with guard:
            running[0] += 1
            overlaps.append(running[0])
        for pcm in SENTENCES:
            time.sleep(0.05)
            yield SimpleNamespace(audio_int16_bytes=pcm)
        with guard:
            running[0] -= 1

    voice = SimpleNamespace(config=SimpleNamespace(sample_rate=RATE), synthesize=synthesize)
    monkeypatch.setattr(module, "_get_voice", lambda name: voice)

    def request(_: int) -> int:
        data = {"text": "Um. Dois.", "format": audio_format}
        return client.post("/synthesize", data=data).status_code

    with ThreadPoolExecutor(3) as pool:
        assert list(pool.map(request, range(3))) == [200, 200, 200]
    assert overlaps == [1, 1, 1]


def test_wav_stays_the_format_of_a_request_that_names_none(client: TestClient) -> None:
    response = client.post("/synthesize", data={"text": "Um. Dois."})
    assert response.headers["content-type"] == "audio/wav"
    with wave.open(io.BytesIO(response.content)) as audio:
        assert (audio.getframerate(), audio.getnchannels()) == (RATE, 1)
        assert audio.readframes(audio.getnframes()) == b"".join(SENTENCES)


def test_unknown_format_is_refused(client: TestClient) -> None:
    assert client.post("/synthesize", data={"text": "Um.", "format": "ogg"}).status_code == 422
