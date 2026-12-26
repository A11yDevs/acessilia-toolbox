"""HTTP adapter for the out-of-process Piper neural TTS sidecar.

Calls the piper-tts sidecar container to synthesize plain text into MP3 (the
default) or WAV audio.
Keeps the Toolbox model-free (Principle 4 of the Constitution).
"""

from __future__ import annotations

import io
import logging
import math
import wave
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from time import perf_counter
from typing import Any, ClassVar

import httpx

from acessilia_toolbox.core.errors import (
    InvalidInputError,
    ProviderExecutionError,
    ProviderTimeoutError,
    ProviderUnavailableError,
)
from acessilia_toolbox.core.fingerprint import fingerprint_bytes
from acessilia_toolbox.core.normalization.extraction import BinaryOutput, ExtractionResult
from acessilia_toolbox.core.provider import ProviderDescriptor, ProviderHealth
from acessilia_toolbox.providers.http_support import (
    format_http_error,
    note_answer,
    note_if_never_connected,
)

LOG = logging.getLogger(__name__)

SYNTHESIZE_PATH = "/synthesize"
HEALTH_PATH = "/health"
VERSION_PATH = "/version"

DEFAULT_PIPER_VOICE = "pt_BR-faber-medium"
DEFAULT_PIPER_LANGUAGE = "pt-BR"
DEFAULT_AUDIO_FORMAT = "mp3"
#: ``format`` parameter -> media type the sidecar must answer with.
AUDIO_FORMATS: dict[str, str] = {"mp3": "audio/mpeg", "wav": "audio/wav"}
DURATION_HEADER = "X-Audio-Duration-Seconds"
#: Seconds of silence between sentences, titles and lines, and the longest accepted.
DEFAULT_SENTENCE_SILENCE = 0.35
MAX_SENTENCE_SILENCE = 10.0
SENTENCE_SILENCE_HEADER = "X-Sentence-Silence-Seconds"


def _compute_wav_duration(payload: bytes) -> float | None:
    """Read the duration in seconds from standard WAV PCM header."""
    try:
        with wave.open(io.BytesIO(payload), "rb") as wf:
            frames = wf.getnframes()
            rate = wf.getframerate()
            if rate > 0:
                return round(frames / float(rate), 3)
    except Exception:
        pass
    return None


def _header_duration(response: httpx.Response) -> float | None:
    """The duration the sidecar measured on the PCM audio, when it reports one."""
    try:
        seconds = float(response.headers.get(DURATION_HEADER, ""))
    except ValueError:
        return None
    return seconds if math.isfinite(seconds) and seconds >= 0 else None


def _sentence_silence(value: Any) -> float:
    """The silence as a number: ``"0.5"`` and ``0.5`` are the same effective option.

    Their cache keys still differ, because the key also has the parameters as sent.
    """
    try:
        seconds = float(value)
    except (TypeError, ValueError, OverflowError):
        seconds = math.nan
    if isinstance(value, bool) or not 0 <= seconds <= MAX_SENTENCE_SILENCE:
        raise InvalidInputError(
            f"sentence_silence must be from 0 to {MAX_SENTENCE_SILENCE:g} seconds, "
            f"got {value!r}",
            capability="audio.synthesize",
        )
    return seconds


def _lines_as_sentences(text: str) -> str:
    """Put a blank line after each line, where Piper ends a sentence.

    Piper reads a single line break as a space, so a line without a final stop, such
    as a title or a line of code, would run into the next one.
    """
    return "\n\n".join(line for line in text.splitlines() if line.strip())


def _canonical_piper_components(raw: Mapping[str, str]) -> dict[str, str]:
    """Extract comparable runtime identity shared by /version and /synthesize headers.

    ``/version`` returns server wrapper metadata (``version``, ``default_voice``)
    alongside the synthesis package/engine (``piper``, ``engine``), whereas
    ``/synthesize`` emits ``X-Piper-Version`` (the ``piper`` package version) and
    ``X-Piper-Engine``. Keeping only comparable runtime fields avoids spurious
    pre/post component drift while preserving ``voice`` in ``effective_options``.
    """
    components: dict[str, str] = {}
    piper_version = raw.get("piper", "").strip()
    server_version = raw.get("version", "").strip()
    if piper_version:
        components["piper"] = piper_version
    elif server_version:
        components["version"] = server_version
    engine = raw.get("engine", "").strip()
    if engine:
        components["engine"] = engine
    return components


class PiperTtsProvider:
    """HTTP client adapter for the out-of-process Piper TTS sidecar."""

    # Text decoding needs bytes; the executor owns bounded materialization.
    supports_streaming_input = False
    backend: ClassVar[str] = "piper-tts"
    version_policy: ClassVar[str] = "verified"

    def __init__(self, descriptor: ProviderDescriptor) -> None:
        self.descriptor = descriptor
        self.base_url = (descriptor.endpoint or "").rstrip("/")
        self._version_cache: dict[str, str] | None = None

    def _client(self, timeout: float | None = None) -> httpx.Client:
        return httpx.Client(
            base_url=self.base_url,
            timeout=timeout or self.descriptor.timeout_seconds,
        )

    def effective_options(
        self, parameters: Mapping[str, Any] | None = None
    ) -> dict[str, Any]:
        """Resolve effective voice, language, and synthesis parameters (#169/#210)."""
        params = dict(parameters or {})
        config = self.descriptor.config or {}
        options: dict[str, Any] = {
            "voice": str(
                params.get("voice") or config.get("default_voice") or DEFAULT_PIPER_VOICE
            ),
            "language": str(
                params.get("language")
                or config.get("default_language")
                or DEFAULT_PIPER_LANGUAGE
            ),
            "format": str(
                params.get("format") or config.get("default_format") or DEFAULT_AUDIO_FORMAT
            ),
        }
        for opt_key in ("speaker_id", "length_scale", "noise_scale", "noise_w"):
            if opt_key in params and params[opt_key] is not None:
                options[opt_key] = params[opt_key]
        # Always present: the pause is part of the cache key, so audio stored with
        # another one is not reused.
        silence = params.get("sentence_silence")
        if silence is None:
            silence = config.get("default_sentence_silence")
        options["sentence_silence"] = _sentence_silence(
            DEFAULT_SENTENCE_SILENCE if silence is None else silence
        )
        return options

    def execute(
        self,
        capability_id: str,
        payload: bytes,
        *,
        filename: str,
        media_type: str,
        parameters: Mapping[str, Any] | None = None,
    ) -> ExtractionResult:
        if capability_id != "audio.synthesize":
            raise ValueError(f"Unsupported capability: {capability_id}")

        started_at = datetime.now(UTC)
        started_clock = perf_counter()

        params = dict(parameters or {})
        options = self.effective_options(params)
        voice = str(options["voice"])
        language = str(options["language"])
        audio_format = str(options["format"])
        audio_media_type = AUDIO_FORMATS.get(audio_format)
        if audio_media_type is None:
            raise InvalidInputError(
                f"format must be one of {sorted(AUDIO_FORMATS)}, got {audio_format!r}",
                capability=capability_id,
            )

        try:
            text = payload.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise InvalidInputError(
                f"payload is not valid UTF-8 text: {exc}", capability=capability_id
            ) from exc

        clean_text = text.strip()
        if not clean_text:
            raise InvalidInputError(
                "text payload contains no content to synthesize", capability=capability_id
            )

        # In Markdown a single line break continues the paragraph.
        if media_type == "text/plain":
            clean_text = _lines_as_sentences(clean_text)

        form_data: dict[str, Any] = {
            "text": clean_text,
            "voice": voice,
            "format": audio_format,
            "sentence_silence": str(options["sentence_silence"]),
        }
        for opt_key in ("speaker_id", "length_scale", "noise_scale", "noise_w"):
            if opt_key in options:
                form_data[opt_key] = str(options[opt_key])

        with self._client() as client:
            audio, duration_seconds, synthesis_versions = self._synthesize(
                client, form_data, audio_media_type
            )
            live_versions = synthesis_versions or self._fetch_server_versions(client)

        completed_at = datetime.now(UTC)
        duration_ms = round((perf_counter() - started_clock) * 1000)
        canonical_components = (
            _canonical_piper_components(live_versions) if live_versions else {}
        )
        toolchain = dict(live_versions) if live_versions else {"version": self.descriptor.version}

        document: dict[str, Any] = {
            "artifact_id": fingerprint_bytes(audio),
            "media_type": audio_media_type,
            "size_bytes": len(audio),
            "voice": voice,
            "language": language,
            "toolchain": {
                "provider": self.descriptor.id,
                **toolchain,
            },
        }

        if duration_seconds is not None:
            document["duration_seconds"] = duration_seconds

        stem = Path(filename).stem or "audio"
        binary_output = BinaryOutput(
            payload=audio,
            media_type=audio_media_type,
            filename=f"{stem}.{audio_format}",
        )

        reported_version = (
            canonical_components.get("piper") or canonical_components.get("version")
        )
        return ExtractionResult(
            document=document,
            backend=self.descriptor.id,
            started_at=started_at,
            completed_at=completed_at,
            duration_ms=duration_ms,
            version=reported_version or self.descriptor.version,
            version_verified=bool(reported_version),
            reported_components=canonical_components,
            configuration={
                "capability": capability_id,
                **params,
                **options,
            },
            outputs=(binary_output,),
        )

    def _synthesize(
        self, client: httpx.Client, data: dict[str, Any], media_type: str
    ) -> tuple[bytes, float | None, dict[str, str] | None]:
        try:
            response = client.post(SYNTHESIZE_PATH, data=data)
            note_answer(response, unavailable_is_final=True)
        except httpx.TimeoutException as exc:
            note_if_never_connected(exc)
            raise ProviderTimeoutError(
                f"piper-tts synthesis timed out: {exc}", provider=self.descriptor.id
            ) from exc
        except httpx.RequestError as exc:
            note_if_never_connected(exc)
            raise ProviderUnavailableError(
                f"piper-tts sidecar unreachable: {exc}", provider=self.descriptor.id
            ) from exc

        if response.status_code == 400:
            raise InvalidInputError(
                format_http_error(self.descriptor.id, response, action="rejected input"),
                capability="audio.synthesize",
            )
        if response.status_code == 404:
            raise InvalidInputError(
                format_http_error(self.descriptor.id, response, action="model or voice not found"),
                capability="audio.synthesize",
            )
        if response.status_code == 413:
            raise InvalidInputError(
                format_http_error(self.descriptor.id, response, action="refused the audio"),
                capability="audio.synthesize",
            )
        if response.status_code == 503:
            raise ProviderUnavailableError(
                format_http_error(self.descriptor.id, response, action="unavailable"),
                provider=self.descriptor.id,
            )
        if not response.is_success:
            raise ProviderExecutionError(
                format_http_error(self.descriptor.id, response, action="failed"),
                provider=self.descriptor.id,
            )

        # A sidecar older than the ``format`` field ignores it and answers WAV:
        # storing that as MP3, or caching it under the MP3 key, would outlive the
        # mismatch.
        returned = response.headers.get("content-type", "").split(";")[0].strip().lower()
        if returned != media_type:
            raise ProviderExecutionError(
                f"piper-tts returned {returned or 'no media type'}, expected {media_type}; "
                "update the piper-tts sidecar",
                provider=self.descriptor.id,
            )

        # The same holds for the pause: the sidecar repeats the one it applied.
        self._check_sentence_silence(
            float(data["sentence_silence"]), response.headers.get(SENTENCE_SILENCE_HEADER)
        )

        piper_v = (response.headers.get("X-Piper-Version") or "").strip()
        piper_eng = (response.headers.get("X-Piper-Engine") or "").strip()
        synthesis_versions: dict[str, str] | None = None
        if piper_v:
            synthesis_versions = {"piper": piper_v}
            if piper_eng:
                synthesis_versions["engine"] = piper_eng
            self._version_cache = dict(synthesis_versions)

        duration = (
            _compute_wav_duration(response.content)
            if media_type == AUDIO_FORMATS["wav"]
            else _header_duration(response)
        )
        return response.content, duration, synthesis_versions

    def _check_sentence_silence(self, requested: float, reported: str | None) -> None:
        """Refuse audio whose pause is not the requested one, before it is stored.

        A sidecar older than the parameter reports nothing and adds no silence, so its
        answer is right only for a request without silence.
        """
        if reported is None:
            if requested == 0:
                return
            problem = "ignored sentence_silence"
        else:
            try:
                applied = float(reported)
            except ValueError:
                applied = math.nan
            if applied == requested:
                return
            problem = f"reported sentence_silence {reported!r}, expected {requested}"
        raise ProviderExecutionError(
            f"piper-tts {problem}; update the piper-tts sidecar", provider=self.descriptor.id
        )

    def _fetch_server_versions(self, client: httpx.Client) -> dict[str, str] | None:
        """Query /version directly without reusing stale cached metadata."""
        try:
            resp = client.get(VERSION_PATH, timeout=5.0)
            if resp.is_success:
                data = resp.json()
                if isinstance(data, dict):
                    cleaned = {
                        str(k): v.strip()
                        for k, v in data.items()
                        if isinstance(v, str) and v.strip()
                    }
                    if cleaned.get("piper") or cleaned.get("version"):
                        self._version_cache = dict(cleaned)
                        return cleaned
        except Exception:
            pass
        return None

    def _server_versions(self, client: httpx.Client | None = None) -> dict[str, str]:
        if self._version_cache is not None:
            return self._version_cache

        if client is not None:
            live = self._fetch_server_versions(client)
            if live is not None:
                return live
        return {"version": self.descriptor.version}

    def reported_versions(self) -> dict[str, str] | None:
        """Query live /version freshly and return canonical comparable identity (#210)."""
        with self._client(timeout=5.0) as client:
            live = self._fetch_server_versions(client)
        if not live:
            return None
        canonical = _canonical_piper_components(live)
        version = canonical.get("piper") or canonical.get("version")
        if not version:
            return None
        return {"provider": version, **canonical}

    def versions(self) -> dict[str, str]:
        if self._version_cache is not None:
            return {"provider": self.descriptor.id, **self._version_cache}
        with self._client(timeout=5.0) as client:
            srv = self._server_versions(client)
            return {"provider": self.descriptor.id, **srv}

    def health(self) -> ProviderHealth:
        checked_at = datetime.now(UTC)
        try:
            with self._client(timeout=5.0) as client:
                resp = client.get(self.descriptor.health_path)
                healthy = resp.is_success
                detail = None if healthy else f"HTTP {resp.status_code}"
                version = (
                    resp.json().get("version", self.descriptor.version)
                    if healthy
                    else self.descriptor.version
                )
        except Exception as exc:
            healthy = False
            detail = f"sidecar unreachable: {exc}"
            version = self.descriptor.version

        return ProviderHealth(
            provider=self.descriptor.id,
            healthy=healthy,
            version=version,
            detail=detail,
            checked_at=checked_at,
        )


__all__ = ["PiperTtsProvider"]
