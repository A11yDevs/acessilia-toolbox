"""The Piper sidecar's audio encoding, with the engine and the encoder replaced.

The real engine runs in the image's smoke check (``scripts/smoke_sidecar.py``).
"""

from __future__ import annotations

import hashlib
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


def mp3(pcm: bytes) -> bytes:
    """What the fake encoder gives: a frame header and the size of 64 kbit/s."""
    return b"\xff\xf3" + bytes(len(pcm) * 8000 // (2 * RATE))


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
        return mp3(pcm)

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
    (tmp_path / "pt_BR-faber-medium.onnx").write_bytes(b"model")
    (tmp_path / "pt_BR-faber-medium.onnx.json").write_bytes(b"config")
    encoder = ModuleType("lameenc")
    monkeypatch.setattr(encoder, "Encoder", FakeEncoder, raising=False)
    monkeypatch.setitem(sys.modules, "lameenc", encoder)
    FakeEncoder.created = []
    with TestClient(module.app) as test_client:
        FakeEncoder.created = []
        yield test_client


def test_mp3_is_one_stream_encoded_sentence_by_sentence(client: TestClient) -> None:
    response = client.post("/synthesize", data={"text": "Um. Dois.", "format": "mp3"})
    assert response.status_code == 200
    assert response.headers["content-type"] == "audio/mpeg"
    assert response.headers["x-audio-duration-seconds"] == "1.500"
    assert response.content == mp3(SENTENCES[0]) + mp3(SENTENCES[1]) + b"E"
    [encoder] = FakeEncoder.created
    assert (encoder.fed, encoder.rate) == (SENTENCES, RATE)


def test_the_pause_goes_only_between_sentences(client: TestClient) -> None:
    data = {"text": "Um. Dois.", "format": "mp3", "sentence_silence": "0.35"}
    response = client.post("/synthesize", data=data)
    [encoder] = FakeEncoder.created
    assert encoder.fed == [SENTENCES[0], bytes(2 * int(RATE * 0.35)), SENTENCES[1]]
    assert response.headers["x-audio-duration-seconds"] == "1.850"
    assert response.headers["x-sentence-silence-seconds"] == "0.35"


def test_the_reported_pause_is_not_rounded(client: TestClient) -> None:
    response = client.post("/synthesize", data={"text": "Um.", "sentence_silence": "0.123456789"})
    assert float(response.headers["x-sentence-silence-seconds"]) == 0.123456789


@pytest.mark.parametrize("audio_format", ["mp3", "wav"])
@pytest.mark.parametrize(
    ("silence", "seconds", "status"),
    # The two sentences last 1.5 s.
    [("0", 1.5, 200), ("0", 1.4, 413), ("0.35", 1.85, 200), ("0.35", 1.8, 413),
     ("10", 11.5, 200), ("10", 11.4, 413)],
)
def test_speech_and_silence_share_one_budget_of_time(
    client: TestClient, monkeypatch: pytest.MonkeyPatch,
    audio_format: str, silence: str, seconds: float, status: int,
) -> None:
    module = sys.modules["piper_tts_server"]
    monkeypatch.setattr(module, "MAX_AUDIO_SECONDS", seconds)
    data = {"text": "Um. Dois.", "format": audio_format, "sentence_silence": silence}
    response = client.post("/synthesize", data=data)
    assert response.status_code == status
    if status == 413:
        assert "the audio would be longer" in response.json()["detail"]
        # The refusal left the engine free for the next document.
        assert not module._inference_lock.locked()
        monkeypatch.setattr(module, "MAX_AUDIO_SECONDS", 60)
        assert client.post("/synthesize", data=data).status_code == 200


@pytest.mark.parametrize(("audio_format", "size"), [("mp3", 12000), ("wav", 2 * RATE * 3 // 2)])
def test_the_size_of_the_file_has_a_budget(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, audio_format: str, size: int
) -> None:
    module = sys.modules["piper_tts_server"]
    data = {"text": "Um. Dois.", "format": audio_format}
    for budget, status in ((size, 200), (size - 100, 413)):
        monkeypatch.setattr(module, "MAX_AUDIO_BYTES", budget)
        assert client.post("/synthesize", data=data).status_code == status


def test_the_engine_stops_at_the_budget(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An endless voice proves that the rest of the text is not spoken."""
    module = sys.modules["piper_tts_server"]
    spoken: list[int] = []

    def endless(text: str, syn_config: Any = None) -> Iterator[Any]:
        while True:
            spoken.append(1)
            yield SimpleNamespace(audio_int16_bytes=SENTENCES[0])

    voice = SimpleNamespace(config=SimpleNamespace(sample_rate=RATE), synthesize=endless)
    monkeypatch.setattr(module, "_get_voice", lambda name: voice)
    monkeypatch.setattr(module, "MAX_AUDIO_SECONDS", 3)
    assert client.post("/synthesize", data={"text": "Um."}).status_code == 413
    assert len(spoken) == 4


def test_no_configuration_lets_a_wav_pass_its_own_limit(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PIPER_MAX_AUDIO_BYTES", str(2**40))
    spec = importlib.util.spec_from_file_location("piper_tts_other", SERVER_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert module.MAX_AUDIO_BYTES < 2**32


@pytest.mark.parametrize("value", ["-0.1", "10.1", "nan"])
def test_an_invalid_pause_is_refused(client: TestClient, value: str) -> None:
    data = {"text": "Um.", "sentence_silence": value}
    assert client.post("/synthesize", data=data).status_code == 422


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


def test_health_needs_a_default_voice_that_spoke(client: TestClient) -> None:
    assert client.get("/health").status_code == 200
    version = client.get("/version").json()
    assert version["default_voice_sha256"] == hashlib.sha256(b"model").hexdigest()
    assert version["default_voice_config_sha256"] == hashlib.sha256(b"config").hexdigest()


@pytest.mark.parametrize(
    "defect", ["no-model", "no-config", "broken-model", "silent", "empty-mp3", "not-mp3"],
)
def test_health_fails_while_the_default_voice_cannot_speak(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, defect: str
) -> None:
    """The port answers in all these cases, so an open port proves nothing."""
    module = sys.modules["piper_tts_server"]

    def broken(text: str, syn_config: Any = None) -> Iterator[Any]:
        if defect == "broken-model":
            raise RuntimeError("invalid graph")
        if defect == "silent":
            return iter([])
        return iter([SimpleNamespace(audio_int16_bytes=pcm) for pcm in SENTENCES])

    voice = SimpleNamespace(config=SimpleNamespace(sample_rate=RATE), synthesize=broken)
    if defect == "no-model":
        (tmp_path / "pt_BR-faber-medium.onnx").unlink()
    elif defect == "no-config":
        (tmp_path / "pt_BR-faber-medium.onnx.json").unlink()
    elif defect.endswith("mp3"):
        output = b"" if defect == "empty-mp3" else bytes(20000)
        monkeypatch.setattr(FakeEncoder, "encode", lambda self, pcm: output)
    else:
        monkeypatch.setattr(module, "_get_voice", lambda name: voice)

    module._check_default_voice()

    health = client.get("/health")
    assert health.status_code == 503 and health.json()["detail"]
    assert "default_voice_sha256" not in client.get("/version").json()


@pytest.mark.parametrize("allowed", [False, True])
def test_a_missing_voice_is_downloaded_only_when_allowed(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, allowed: bool
) -> None:
    module = sys.modules["piper_tts_server"]
    fetched: list[str] = []

    def fetch(url: str, target: str) -> None:
        fetched.append(url)
        Path(target).write_bytes(b"x")

    monkeypatch.setattr(module, "DOWNLOAD_VOICES", allowed)
    monkeypatch.setattr(module.urllib.request, "urlretrieve", fetch)
    name = "pt_BR-edresson-low"
    module._download_model_if_missing(
        name, tmp_path / f"{name}.onnx", tmp_path / f"{name}.onnx.json"
    )
    assert len(fetched) == (2 if allowed else 0)
