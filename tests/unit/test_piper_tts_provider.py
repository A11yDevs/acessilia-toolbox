"""Unit tests for PiperTtsProvider (HTTP sidecar adapter)."""

from __future__ import annotations

from urllib.parse import parse_qs

import httpx
import pytest

from acessilia_toolbox.core.errors import (
    InvalidInputError,
    ProviderExecutionError,
    ProviderTimeoutError,
    ProviderUnavailableError,
)
from acessilia_toolbox.core.provider import ProviderDescriptor
from acessilia_toolbox.providers import create_adapter
from acessilia_toolbox.providers.piper_tts_provider import PiperTtsProvider

FAKE_WAV_HEADER = (
    b"RIFF\x24\x00\x00\x00WAVEfmt \x10\x00\x00\x00\x01\x00\x01\x00"
    b"\x22\x56\x00\x00\x44\xac\x00\x00\x02\x00\x10\x00data\x00\x00\x00\x00"
)


def paused(request: httpx.Request) -> dict[str, str]:
    """The header of a sidecar that applied the silence it was asked for."""
    form = parse_qs(request.content.decode("utf-8"))
    return {"X-Sentence-Silence-Seconds": form["sentence_silence"][0]}


def make_descriptor(**overrides: object) -> ProviderDescriptor:
    base = {
        "id": "piper-tts",
        "version": "1.2",
        "transport": "http",
        "endpoint": "http://piper-tts:5012",
        "capabilities": ["audio.synthesize"],
        "timeout_seconds": 5.0,
        "config": {
            "default_voice": "pt_BR-faber-medium",
            "default_language": "pt-BR",
        },
    }
    return ProviderDescriptor.model_validate({**base, **overrides})


def provider_with(handler) -> PiperTtsProvider:
    adapter = PiperTtsProvider(make_descriptor())
    transport = httpx.MockTransport(handler)
    adapter._client = lambda timeout=None: httpx.Client(  # type: ignore[method-assign]
        transport=transport, base_url=adapter.base_url
    )
    return adapter


class TestPiperTtsProvider:
    def test_registry_creates_piper_tts(self) -> None:
        adapter = create_adapter(make_descriptor())
        assert isinstance(adapter, PiperTtsProvider)
        assert adapter.base_url == "http://piper-tts:5012"

    def test_rejects_unknown_capability(self) -> None:
        provider = PiperTtsProvider(make_descriptor())
        with pytest.raises(ValueError, match="Unsupported capability"):
            provider.execute(
                "document.structure.extract",
                b"Hello world",
                filename="doc.txt",
                media_type="text/plain",
            )

    def test_rejects_empty_payload(self) -> None:
        provider = PiperTtsProvider(make_descriptor())
        with pytest.raises(InvalidInputError, match="no content"):
            provider.execute(
                "audio.synthesize",
                b"   \n\n  ",
                filename="doc.txt",
                media_type="text/plain",
            )

    def test_rejects_invalid_utf8(self) -> None:
        provider = PiperTtsProvider(make_descriptor())
        with pytest.raises(InvalidInputError, match="UTF-8"):
            provider.execute(
                "audio.synthesize",
                b"\xff\xfe\x00\x00",
                filename="doc.txt",
                media_type="text/plain",
            )

    def test_synthesize_success(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/version":
                return httpx.Response(
                    200,
                    json={
                        "version": "1.2.0",
                        "piper": "1.2.0",
                        "engine": "piper-onnx",
                    },
                )
            if request.url.path == "/synthesize":
                # Verify form body
                content_str = request.content.decode("utf-8")
                assert "text=" in content_str
                assert "voice=" in content_str
                return httpx.Response(
                    200,
                    content=FAKE_WAV_HEADER,
                    headers={"content-type": "audio/wav", **paused(request)},
                )
            return httpx.Response(404)

        provider = provider_with(handler)
        result = provider.execute(
            "audio.synthesize",
            b"Texto para falar em voz alta via sidecar Docker.",
            filename="documento.txt",
            media_type="text/plain",
            parameters={
                "voice": "pt_BR-edresson-low",
                "length_scale": 1.1,
                "format": "wav",
            },
        )

        assert result.backend == "piper-tts"
        assert result.document["media_type"] == "audio/wav"
        assert result.document["voice"] == "pt_BR-edresson-low"
        assert result.document["language"] == "pt-BR"
        assert result.document["size_bytes"] == len(FAKE_WAV_HEADER)
        assert "duration_seconds" in result.document
        assert result.document["toolchain"]["provider"] == "piper-tts"
        assert result.document["toolchain"]["engine"] == "piper-onnx"

        assert len(result.outputs) == 1
        output = result.outputs[0]
        assert output.filename == "documento.wav"
        assert output.media_type == "audio/wav"
        assert output.payload == FAKE_WAV_HEADER

    def test_mp3_is_the_default_format(self) -> None:
        forms: list[dict[str, list[str]]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            forms.append(parse_qs(request.content.decode("utf-8")))
            return httpx.Response(
                200,
                content=b"\xff\xf3\x44\x00",
                headers={
                    "content-type": "audio/mpeg",
                    **paused(request),
                    "X-Piper-Version": "1.9.2",
                    "X-Audio-Duration-Seconds": "4.807",
                },
            )

        result = provider_with(handler).execute(
            "audio.synthesize", b"Texto.", filename="documento.txt", media_type="text/plain"
        )

        assert forms[0]["format"] == ["mp3"]
        assert result.document["media_type"] == "audio/mpeg"
        assert result.document["duration_seconds"] == 4.807
        assert result.outputs[0].filename == "documento.mp3"
        assert result.outputs[0].media_type == "audio/mpeg"

    def test_missing_duration_is_left_out(self) -> None:
        """``audio-export@1`` takes a number or no field, never null."""

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200, content=b"\xff\xf3", headers={"content-type": "audio/mpeg", **paused(request)}
            )

        result = provider_with(handler).execute(
            "audio.synthesize", b"Texto.", filename="a.txt", media_type="text/plain"
        )
        assert "duration_seconds" not in result.document

    def test_sidecar_that_ignores_the_format_is_refused(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                content=FAKE_WAV_HEADER,
                headers={"content-type": "audio/wav", **paused(request)},
            )

        with pytest.raises(ProviderExecutionError, match="expected audio/mpeg"):
            provider_with(handler).execute(
                "audio.synthesize", b"Texto.", filename="a.txt", media_type="text/plain"
            )

    def test_plain_text_lines_and_the_pause_reach_the_sidecar(self) -> None:
        forms: list[dict[str, list[str]]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            forms.append(parse_qs(request.content.decode("utf-8")))
            return httpx.Response(200, content=b"\xff\xf3", headers={
                "content-type": "audio/mpeg", "X-Piper-Version": "1.9.2", **paused(request),
            })

        provider = provider_with(handler)
        for media_type in ("text/plain", "text/markdown"):
            provider.execute(
                "audio.synthesize", "Título\nUma frase.\n \nFim".encode(),
                filename="a.txt", media_type=media_type,
            )

        assert forms[0]["text"] == ["Título\n\nUma frase.\n\nFim"]
        assert forms[1]["text"] == ["Título\nUma frase.\n \nFim"]
        assert forms[0]["sentence_silence"] == ["0.35"]

    def test_the_pause_comes_from_the_request_then_the_configuration(self) -> None:
        """It is an effective option, so it enters the execution cache key."""
        configured = PiperTtsProvider(
            make_descriptor(config={"default_sentence_silence": "0.5"})
        )
        assert configured.effective_options()["sentence_silence"] == 0.5
        assert configured.effective_options({"sentence_silence": 0})["sentence_silence"] == 0
        default = PiperTtsProvider(make_descriptor())
        assert default.effective_options()["sentence_silence"] == 0.35

    @pytest.mark.parametrize(
        "value", [-1, 11, "nan", "inf", "-inf", "long", True, [], 10**400, -(10**400)]
    )
    def test_an_invalid_pause_is_rejected(self, value: object) -> None:
        with pytest.raises(InvalidInputError, match="sentence_silence must be"):
            PiperTtsProvider(make_descriptor()).effective_options({"sentence_silence": value})

    def test_a_sidecar_that_ignores_the_pause_is_refused(self) -> None:
        """Its audio would be cached under the key of audio with pauses."""

        def handler(request: httpx.Request) -> httpx.Response:
            headers = {"content-type": "audio/mpeg"}
            return httpx.Response(200, content=b"\xff\xf3", headers=headers)

        provider = provider_with(handler)
        with pytest.raises(ProviderExecutionError, match="ignored sentence_silence"):
            provider.execute(
                "audio.synthesize", b"Texto.", filename="a.txt", media_type="text/plain"
            )
        provider.execute(
            "audio.synthesize", b"Texto.", filename="a.txt", media_type="text/plain",
            parameters={"sentence_silence": 0},
        )

    @pytest.mark.parametrize("audio_format", ["mp3", "wav"])
    @pytest.mark.parametrize("silence", [0, 0.35, 0.123456789, 1e-7, 10])
    def test_the_pause_the_sidecar_repeats_is_accepted(
        self, silence: float, audio_format: str
    ) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            media_type = {"mp3": "audio/mpeg", "wav": "audio/wav"}[audio_format]
            headers = {"content-type": media_type, **paused(request)}
            return httpx.Response(200, content=FAKE_WAV_HEADER, headers=headers)

        result = provider_with(handler).execute(
            "audio.synthesize", b"Texto.", filename="a.txt", media_type="text/plain",
            parameters={"sentence_silence": silence, "format": audio_format},
        )
        assert result.configuration["sentence_silence"] == silence

    @pytest.mark.parametrize(
        ("requested", "reported"),
        [(0.35, bad) for bad in ("", "0", "0.4", "nan", "inf", "not a number")]
        + [(0, bad) for bad in ("", "0.35", "nan")],
    )
    def test_a_pause_other_than_the_requested_one_is_refused(
        self, requested: float, reported: str
    ) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            headers = {"content-type": "audio/mpeg", "X-Sentence-Silence-Seconds": reported}
            return httpx.Response(200, content=b"\xff\xf3", headers=headers)

        with pytest.raises(ProviderExecutionError, match="reported sentence_silence"):
            provider_with(handler).execute(
                "audio.synthesize", b"Texto.", filename="a.txt", media_type="text/plain",
                parameters={"sentence_silence": requested},
            )

    def test_audio_over_the_sidecar_budget_is_invalid_input(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(413, json={"detail": "the audio would be longer than"})

        with pytest.raises(InvalidInputError, match="the audio would be longer"):
            provider_with(handler).execute(
                "audio.synthesize", b"Texto.", filename="a.txt", media_type="text/plain"
            )

    def test_unknown_format_is_rejected(self) -> None:
        with pytest.raises(InvalidInputError, match="format must be one of"):
            PiperTtsProvider(make_descriptor()).execute(
                "audio.synthesize",
                b"Texto.",
                filename="a.txt",
                media_type="text/plain",
                parameters={"format": "ogg"},
            )

    def test_sidecar_400_raises_invalid_input(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(400, json={"detail": "Bad text input"})

        provider = provider_with(handler)
        with pytest.raises(InvalidInputError, match="Bad text input"):
            provider.execute(
                "audio.synthesize",
                b"invalid input",
                filename="doc.txt",
                media_type="text/plain",
            )

    def test_sidecar_404_raises_invalid_input(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(404, json={"detail": "Voice model 'missing-voice' not found"})

        provider = provider_with(handler)
        with pytest.raises(InvalidInputError, match="Voice model 'missing-voice' not found"):
            provider.execute(
                "audio.synthesize",
                b"some text",
                filename="doc.txt",
                media_type="text/plain",
            )

    def test_sidecar_503_raises_provider_unavailable(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(503, json={"detail": "Model loading"})

        provider = provider_with(handler)
        with pytest.raises(ProviderUnavailableError, match="Model loading"):
            provider.execute(
                "audio.synthesize",
                b"some text",
                filename="doc.txt",
                media_type="text/plain",
            )

    def test_sidecar_500_raises_provider_execution_error(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(500, json={"detail": "Inference exploded"})

        provider = provider_with(handler)
        with pytest.raises(ProviderExecutionError, match="Inference exploded"):
            provider.execute(
                "audio.synthesize",
                b"some text",
                filename="doc.txt",
                media_type="text/plain",
            )

    def test_timeout_raises_provider_timeout_error(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ReadTimeout("timed out")

        provider = provider_with(handler)
        with pytest.raises(ProviderTimeoutError, match="timed out"):
            provider.execute(
                "audio.synthesize",
                b"some text",
                filename="doc.txt",
                media_type="text/plain",
            )

    def test_connection_error_raises_provider_unavailable(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("connection refused")

        provider = provider_with(handler)
        with pytest.raises(ProviderUnavailableError, match="unreachable"):
            provider.execute(
                "audio.synthesize",
                b"some text",
                filename="doc.txt",
                media_type="text/plain",
            )

    def test_health_and_versions(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/health":
                return httpx.Response(200, json={"status": "ok", "version": "1.2.0"})
            if request.url.path == "/version":
                return httpx.Response(200, json={"version": "1.2.0", "piper": "1.2.0"})
            return httpx.Response(404)

        provider = provider_with(handler)
        versions = provider.versions()
        assert versions["version"] == "1.2.0"
        assert versions["piper"] == "1.2.0"

        health = provider.health()
        assert health.provider == "piper-tts"
        assert health.healthy is True
        assert health.version == "1.2.0"
