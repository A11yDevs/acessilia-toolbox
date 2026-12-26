"""Piper neural TTS sidecar server.

Provides a fast HTTP API for local, offline text-to-speech synthesis via Piper and ONNX.
Produces WAV or MP3 audio for consumption by the Acessilia Toolbox.
"""

from __future__ import annotations

import hashlib
import io
import logging
import os
import threading
import urllib.request
import wave
from collections.abc import Iterable, Iterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, Any, Literal

from fastapi import FastAPI, Form, HTTPException, Response

LOG = logging.getLogger("piper_tts_serve")
logging.basicConfig(level=logging.INFO)

try:
    import importlib.metadata
    PIPER_VERSION = importlib.metadata.version("piper-tts")
except Exception:
    PIPER_VERSION = "1.2.0"

MODELS_DIR = Path(os.getenv("PIPER_MODELS_DIR", "/models"))
DEFAULT_VOICE = os.getenv("PIPER_DEFAULT_VOICE", "pt_BR-faber-medium")

#: Off by default: a voice fetched at run time is not in the image, so its digest does not
#: cover it, and the request depends on another site.
DOWNLOAD_VOICES = os.getenv("PIPER_DOWNLOAD_VOICES", "false").strip().lower() == "true"

#: Constant bit rate of the MP3: mono speech at the 16-22 kHz of the Piper voices.
MP3_BIT_RATE_KBPS = 64

#: Longest silence between sentences a request may ask for.
MAX_SENTENCE_SILENCE_SECONDS = 10.0

#: Budget of one answer, speech and silence together: it is held in memory, and the engine
#: speaks one document at a time. Four hours is about 200,000 characters, more than the
#: Toolbox's 300-second timeout allows on 4 cores.
MAX_AUDIO_SECONDS = float(os.getenv("PIPER_MAX_AUDIO_SECONDS") or 4 * 3600)
#: A WAV file cannot state a size of 4 GiB or more, whatever the configuration says.
MAX_AUDIO_BYTES = min(int(os.getenv("PIPER_MAX_AUDIO_BYTES") or 256 * 1024**2), 2**32 - 1024)
if not (MAX_AUDIO_SECONDS > 0 and MAX_AUDIO_BYTES > 0):
    raise ValueError("PIPER_MAX_AUDIO_SECONDS and PIPER_MAX_AUDIO_BYTES must be positive")

_loaded_voices: dict[str, Any] = {}
_model_lock = threading.Lock()
_inference_lock = threading.Lock()

#: SHA-256 of the default voice's model and of its configuration, set once it has spoken;
#: until then /health fails.
_default_voice_digests: dict[str, str] = {}
_default_voice_error = "the default voice was not loaded yet"

# Mapping of known popular voices to their Hugging Face paths for on-demand downloading
_KNOWN_VOICES: dict[str, str] = {
    "pt_BR-faber-medium": "pt/pt_BR/faber/medium",
    "pt_BR-edresson-low": "pt/pt_BR/edresson/low",
    "en_US-lessac-medium": "en/en_US/lessac/medium",
}


def _download_model_if_missing(voice_name: str, onnx_path: Path, json_path: Path) -> None:
    """Download known model files on demand, when that is allowed, if they are missing."""
    if not DOWNLOAD_VOICES or (onnx_path.is_file() and json_path.is_file()):
        return

    rel_path = _KNOWN_VOICES.get(voice_name)
    if not rel_path:
        return

    base_url = f"https://huggingface.co/rhasspy/piper-voices/resolve/v1.0.0/{rel_path}"
    onnx_url = f"{base_url}/{voice_name}.onnx"
    json_url = f"{base_url}/{voice_name}.onnx.json"

    MODELS_DIR.mkdir(parents=True, exist_ok=True)
    LOG.info("Model '%s' not found locally; downloading from %s...", voice_name, base_url)
    try:
        if not onnx_path.is_file():
            tmp_onnx = onnx_path.with_suffix(".tmp")
            urllib.request.urlretrieve(onnx_url, str(tmp_onnx))
            tmp_onnx.replace(onnx_path)
            LOG.info("Downloaded %s", onnx_path.name)
        if not json_path.is_file():
            tmp_json = json_path.with_suffix(".tmp")
            urllib.request.urlretrieve(json_url, str(tmp_json))
            tmp_json.replace(json_path)
            LOG.info("Downloaded %s", json_path.name)
    except Exception as exc:
        LOG.warning("Failed to auto-download voice '%s': %s", voice_name, exc)


def _get_voice(voice_name: str) -> Any:
    """Retrieve or load a PiperVoice model instance from the models directory."""
    with _model_lock:
        if voice_name in _loaded_voices:
            return _loaded_voices[voice_name]

        try:
            from piper_tts.voice import PiperVoice
        except ImportError as exc:
            raise HTTPException(
                status_code=503, detail="piper-tts library not installed"
            ) from exc

        onnx_path = MODELS_DIR / f"{voice_name}.onnx"
        json_path = MODELS_DIR / f"{voice_name}.onnx.json"

        _download_model_if_missing(voice_name, onnx_path, json_path)

        if not onnx_path.is_file():
            raise HTTPException(
                status_code=404,
                detail=(
                    f"Voice model '{voice_name}' not found at {onnx_path}. "
                    f"Ensure it is present in {MODELS_DIR}."
                ),
            )

        config_path = str(json_path) if json_path.is_file() else None
        try:
            voice = PiperVoice.load(str(onnx_path), config_path=config_path)
            _loaded_voices[voice_name] = voice
            LOG.info("Loaded voice model '%s' from %s", voice_name, onnx_path)
            return voice
        except Exception as exc:
            LOG.exception("Failed to load voice '%s': %s", voice_name, exc)
            raise HTTPException(
                status_code=500,
                detail=f"Failed to load voice model '{voice_name}': {exc}",
            ) from exc


class AudioTooLongError(Exception):
    """The audio of the request does not fit the budget of one answer."""


def _within_budget(
    sentences: Iterable[bytes], sample_rate: int, output_bytes_per_second: float
) -> Iterator[bytes]:
    """Pass the PCM on, and stop before the piece that would exceed the budget."""
    limit = min(MAX_AUDIO_SECONDS, MAX_AUDIO_BYTES / output_bytes_per_second)
    seconds = 0.0
    for pcm in sentences:
        seconds += len(pcm) / (2 * sample_rate)
        if seconds > limit:
            raise AudioTooLongError(
                f"the audio would be longer than the {limit:.0f} seconds this service "
                "accepts in this format; shorten the text or sentence_silence"
            )
        yield pcm


def _spoken_pcm(
    chunks: Iterable[Any], sample_rate: int, sentence_silence: float = 0.0
) -> Iterator[bytes]:
    """The 16-bit PCM of each sentence, with ``sentence_silence`` seconds between two.

    ``PiperVoice.synthesize`` gives one chunk per sentence and adds no silence.
    """
    # Whole samples: half a 16-bit sample would turn the rest into noise.
    silence = bytes(2 * int(sample_rate * sentence_silence))
    for index, chunk in enumerate(chunks):
        if index and silence:
            yield silence
        yield chunk.audio_int16_bytes


def _encode_wav(sentences: Iterable[bytes], sample_rate: int) -> bytes:
    """Write the PCM of the sentences as one WAV file."""
    wav_io = io.BytesIO()
    with wave.open(wav_io, "wb") as wav_file:
        wav_file.setframerate(sample_rate)
        wav_file.setsampwidth(2)
        wav_file.setnchannels(1)
        for pcm in sentences:
            wav_file.writeframes(pcm)
    return wav_io.getvalue()


def _encode_mp3(sentences: Iterable[bytes], sample_rate: int) -> tuple[bytes, float]:
    """Encode the PCM of the sentences as one MP3 stream; returns it and its seconds.

    Each sentence is encoded as it is spoken, so a long document never holds its
    PCM audio in memory, and a single encoder leaves no gap between sentences.
    """
    import lameenc

    encoder = lameenc.Encoder()
    encoder.set_bit_rate(MP3_BIT_RATE_KBPS)
    encoder.set_in_sample_rate(sample_rate)
    encoder.set_channels(1)
    encoder.silence()
    encoded = bytearray()
    pcm_bytes = 0
    for pcm in sentences:
        pcm_bytes += len(pcm)
        encoded += encoder.encode(pcm)
    encoded += encoder.flush()
    return bytes(encoded), pcm_bytes / (2 * sample_rate)


def _sha256(path: Path) -> str:
    with path.open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


def _check_default_voice() -> None:
    """Load the default voice and speak one word with it, the way a request does."""
    global _default_voice_error
    _default_voice_digests.clear()
    try:
        voice = _get_voice(DEFAULT_VOICE)
        with _inference_lock:
            sample_rate = voice.config.sample_rate
            audio, seconds = _encode_mp3(
                _spoken_pcm(voice.synthesize("Pronto."), sample_rate), sample_rate
            )
        if seconds <= 0:
            raise RuntimeError("the default voice produced no audio")
        # At a constant bit rate the size follows from the time; a frame starts with 11 set bits.
        expected = seconds * MP3_BIT_RATE_KBPS * 1000 / 8
        if len(audio) < expected or audio[0] != 0xFF or audio[1] & 0xE0 != 0xE0:
            raise RuntimeError(
                f"the encoder gave no valid MP3: {len(audio)} bytes for {seconds:.2f} s"
            )
        _default_voice_digests.update(
            default_voice_sha256=_sha256(MODELS_DIR / f"{DEFAULT_VOICE}.onnx"),
            default_voice_config_sha256=_sha256(MODELS_DIR / f"{DEFAULT_VOICE}.onnx.json"),
        )
    except HTTPException as exc:
        _default_voice_error = str(exc.detail)
    except Exception as exc:
        _default_voice_error = f"{type(exc).__name__}: {exc}"
    if not _default_voice_digests:
        LOG.error("Default voice '%s' is not usable: %s", DEFAULT_VOICE, _default_voice_error)
    else:
        LOG.info("Default voice '%s' ready: %s", DEFAULT_VOICE, _default_voice_digests)


@asynccontextmanager
async def lifespan(app: FastAPI):
    LOG.info("Starting Piper TTS sidecar (models dir: %s)...", MODELS_DIR)
    MODELS_DIR.mkdir(parents=True, exist_ok=True)
    _check_default_voice()
    yield
    with _model_lock:
        _loaded_voices.clear()


app = FastAPI(title="piper-tts", lifespan=lifespan)


@app.get("/health")
def health():
    """Healthy only after the default voice spoke in this process."""
    if not _default_voice_digests:
        raise HTTPException(status_code=503, detail=_default_voice_error)
    return {"status": "ok", "version": "1.2.0", "models_dir": str(MODELS_DIR)}


@app.get("/version")
def version():
    return {
        "version": "1.2.0",
        "piper": PIPER_VERSION,
        "engine": "piper-onnx",
        "default_voice": DEFAULT_VOICE,
        **_default_voice_digests,
    }


@app.post("/synthesize")
def synthesize(
    text: Annotated[str, Form()],
    voice: Annotated[str, Form()] = DEFAULT_VOICE,
    speaker_id: Annotated[int | None, Form()] = None,
    length_scale: Annotated[float | None, Form()] = None,
    noise_scale: Annotated[float | None, Form()] = None,
    noise_w: Annotated[float | None, Form()] = None,
    sentence_silence: Annotated[float, Form(ge=0, le=MAX_SENTENCE_SILENCE_SECONDS)] = 0.0,
    format: Annotated[Literal["wav", "mp3"], Form()] = "wav",
):
    clean_text = text.strip()
    if not clean_text:
        raise HTTPException(status_code=400, detail="Text cannot be empty")

    piper_voice = _get_voice(voice)

    syn_config = None
    if any(v is not None for v in (speaker_id, length_scale, noise_scale, noise_w)):
        try:
            from piper_tts.config import SynthesisConfig
            syn_kwargs: dict[str, Any] = {}
            if speaker_id is not None:
                syn_kwargs["speaker_id"] = speaker_id
            if length_scale is not None:
                syn_kwargs["length_scale"] = length_scale
            if noise_scale is not None:
                syn_kwargs["noise_scale"] = noise_scale
            if noise_w is not None:
                syn_kwargs["noise_w_scale"] = noise_w
            syn_config = SynthesisConfig(**syn_kwargs)
        except Exception as exc:
            LOG.warning(
                "Failed to initialize SynthesisConfig: %s; proceeding with voice defaults",
                exc,
            )

    headers = {
        "X-Piper-Version": PIPER_VERSION,
        "X-Piper-Engine": "piper-onnx",
        # The caller compares it with what it asked for, so it must not be rounded.
        "X-Sentence-Silence-Seconds": str(sentence_silence),
    }
    sample_rate = piper_voice.config.sample_rate
    try:
        with _inference_lock:
            sentences = _spoken_pcm(
                piper_voice.synthesize(clean_text, syn_config=syn_config),
                sample_rate,
                sentence_silence,
            )
            output_rate = MP3_BIT_RATE_KBPS * 1000 / 8 if format == "mp3" else 2 * sample_rate
            sentences = _within_budget(sentences, sample_rate, output_rate)
            if format == "mp3":
                audio, seconds = _encode_mp3(sentences, sample_rate)
                headers["X-Audio-Duration-Seconds"] = f"{seconds:.3f}"
            else:
                audio = _encode_wav(sentences, sample_rate)
    except AudioTooLongError as exc:
        raise HTTPException(status_code=413, detail=str(exc)) from exc
    except Exception as exc:
        LOG.exception("Synthesis error: %s", exc)
        raise HTTPException(status_code=500, detail=f"Synthesis failed: {exc}") from exc

    media_type = "audio/mpeg" if format == "mp3" else "audio/wav"
    return Response(content=audio, media_type=media_type, headers=headers)
