# Audio Synthesize Capability (`audio.synthesize`)

> A Brazilian Portuguese translation is available in [audio-synthesize.pt-br.md](audio-synthesize.pt-br.md).

The `audio.synthesize` capability converts plain text or markdown content into
spoken audio artifacts (`audio/mpeg` or `audio/wav`), providing accessible spoken
representations of documents.

## Overview

Following the architectural principles of the Acessilia ecosystem:
- **Principle 4 of the Constitution (Provider Isolation):** Lightweight cloud or standard
  libraries run in-process, while heavy neural engines and machine learning runtimes
  run out-of-process in dedicated sidecars.
- **Principle 5 (Artifact Reference Travel):** Synthesized binary audio is stored
  directly in the configured artifact store (MinIO or local filesystem fallback).
  The capability response returns an immutable artifact reference (`audio-export@1`),
  never inlining audio bytes into API or MCP payloads.
- **ADR-0003 & Issue #73:** Eliminates the operational deviation of in-process audio
  synthesis inside the agentic core, centralizing execution in the Toolbox.

---

## Providers

| Provider | Transport | Output Format | Offline / Local | Engine |
|---|---|---|---|---|
| `piper-tts` (primary) | `http` (sidecar) | `audio/mpeg` (MP3, default) or `audio/wav` | Yes (100% Offline) | Piper ONNX Runtime |
| `edge-tts` (off by default) | `in_process` | `audio/mpeg` (MP3) | No (Cloud API) | Microsoft Edge Speech Service |

`piper-tts` speaks the document on the server itself. `edge-tts` sends its text to
Microsoft, so a deployment serves it only with `TOOLBOX_EDGE_TTS_ENABLED=true` in its
`.env`. The Toolbox never switches from one to the other: a request names its provider,
a failure of Piper is reported as a failure, and a request for `edge-tts` while it is off
fails with `provider_not_found`.

### 1. `edge-tts` (In-Process)

`edge-tts` communicates with Microsoft's speech service via WebSockets, requiring
no local neural model weights (~70KB Python package).

Before you turn it on, decide whether your documents may leave the server, tell your
users, and allow the server to reach `speech.platform.bing.com`. Then set
`TOOLBOX_EDGE_TTS_ENABLED=true`, recreate the container, and install the optional
`audio` extra in the image (build argument `TOOLBOX_EXTRAS`) or the environment:

```bash
pip install "acessilia-toolbox[audio]"
```

**Features:**
- Paragraph-level chunking (default 1500 characters) with sentence boundary splitting
  for oversized paragraphs.
- Asynchronous chunk synthesis with bounded concurrency (`concurrency=5`).
- Concatenation of audio parts into a unified MP3 stream.

**Parameters:**
| Parameter | Type | Default | Description |
|---|---|---|---|
| `voice` | `str` | `pt-BR-FranciscaNeural` | Voice identifier (e.g. `pt-BR-AntonioNeural`, `en-US-AriaNeural`) |
| `language` | `str` | `pt-BR` | Language code (e.g. `pt-BR`, `en-US`) |
| `rate` | `str \| float` | `null` | Speed adjustment (e.g. `"+20%"`, `1.2`, `"-10%"`) |
| `volume` | `str \| float` | `null` | Volume adjustment (e.g. `"+10%"`, `0.8`) |
| `pitch` | `str \| int` | `null` | Pitch adjustment (e.g. `"+50Hz"`, `"-20Hz"`) |
| `chunk_size` | `int` | `1500` | Maximum character length per text chunk |
| `concurrency` | `int` | `5` | Maximum concurrent chunk synthesis requests |

---

### 2. `piper-tts` (Docker HTTP Sidecar)

`piper-tts` provides local, low-latency, offline neural text-to-speech using ONNX
Runtime (< 0.1 Real-Time Factor on modern CPUs).

Per Principle 4, it runs as an isolated HTTP sidecar service:
- **Dockerfile:** `docker/piper-tts.Dockerfile`
- **Default Port:** `5012`
- **Default Model:** `pt_BR-faber-medium` (part of the image, in `/models`; the build checks its digest)
- **Published Image:** `ghcr.io/a11ydevs/acessilia-toolbox-piper-tts`

**Configuration (`.env`):**

```bash
PIPER_TTS_URL=http://piper-tts:5012
PIPER_TTS_PORT=5012
# PIPER_TTS_IMAGE=ghcr.io/a11ydevs/acessilia-toolbox-piper-tts:develop
#PIPER_DOWNLOAD_VOICES=false
#PIPER_SENTENCE_SILENCE=0.35
#PIPER_MAX_AUDIO_SECONDS=14400
#PIPER_MAX_AUDIO_BYTES=268435456
```

**Parameters:**
| Parameter | Type | Default | Description |
|---|---|---|---|
| `voice` | `str` | `pt_BR-faber-medium` | Voice model name in `/models` (e.g. `pt_BR-edresson-low`) |
| `language` | `str` | `pt-BR` | Language tag |
| `format` | `str` | `mp3` | `mp3` (64 kbit/s mono) or `wav` |
| `speaker_id` | `int` | `null` | Multi-speaker voice ID (for voices with multiple speakers) |
| `length_scale` | `float` | `null` | Speed/duration scale (e.g. `1.1` for slower, `0.9` for faster) |
| `noise_scale` | `float` | `null` | Phoneme noise scale (default `0.667`) |
| `noise_w` | `float` | `null` | Phoneme width noise scale (default `0.8`) |
| `sentence_silence` | `float` | `0.35` | Seconds of silence between sentences, from `0` to `10` |

The default of `sentence_silence` is `PIPER_SENTENCE_SILENCE`, read by the Toolbox; recreate
its container after a change. The value is part of the cache key, so a new one takes effect on
documents already spoken. In `text/plain`, each line is a sentence of its own: a title or a
line of code without a final stop does not run into the next line. In `text/markdown`, only a
blank line separates.

`0` adds no silence, but the lines of `text/plain` still end sentences.

The Toolbox and the sidecar must be updated together. The sidecar repeats the silence it
applied in `X-Sentence-Silence-Seconds`, and the call fails, with nothing stored, when that is
not the requested one. An older sidecar does not send the header: a call with silence fails,
and one with `sentence_silence` `0` is accepted, since that sidecar adds none.

One answer has a budget, speech and silence together: `PIPER_MAX_AUDIO_SECONDS` (4 hours,
about 200,000 characters) and `PIPER_MAX_AUDIO_BYTES` (256 MiB, about 1 h 40 min of WAV at
22,050 Hz; 4 hours of MP3 take 115 MB). The sidecar reads both, stops as soon as the audio
exceeds one of them and answers 413; the Toolbox reports it as invalid input. Production uses
the defaults, since it runs the sidecar without environment.

`/health` answers 200 only after the default voice loaded and one word became a valid MP3 in
that process; otherwise it answers 503 with the reason. `/version` reports the SHA-256 of that
voice's model and of its configuration, which go to the `toolchain` of each result.

The Compose files mount no volume on `/models`: a named volume is filled from the image only
once, and would keep that voice after an update of the image.

Another voice must be in `/models`. With `PIPER_DOWNLOAD_VOICES=true` the sidecar downloads
the known ones (`pt_BR-edresson-low`, `en_US-lessac-medium`) when a request names them; they
are lost when the container is recreated. It is
off by default, and production does not use it: the image's digest does not cover such a file.

The sidecar encodes the MP3 sentence by sentence into one stream, so a long document does
not hold its uncompressed audio in memory. It speaks one document at a time: a request
waits for the one before it, and the wait counts in the 300-second timeout. On a
4-core machine a 10,265-character text (12 minutes of audio) took 25 seconds.

---

## Output Schema (`schemas/audio-export@1.json`)

The output metadata complies with `schemas/audio-export@1.json`:

```json
{
  "artifact_id": "sha256:d8a2...3f",
  "media_type": "audio/mpeg",
  "size_bytes": 105432,
  "duration_seconds": 12.45,
  "voice": "pt-BR-FranciscaNeural",
  "language": "pt-BR",
  "chunk_count": 3,
  "toolchain": {
    "provider": "edge-tts",
    "edge_tts": "6.1.12"
  }
}
```

---

## API Execution Example

Execute via REST:

```bash
curl -X POST http://localhost:8000/v1/capabilities/audio.synthesize:execute \
  -F "file=@capitulo1.txt;type=text/plain" \
  -F 'parameters={"voice":"pt_BR-faber-medium"}' \
  -F "provider=piper-tts"
```

The response contains the execution metadata and the binary artifact ID. The audio
file can then be retrieved via `/v1/artifacts/{artifact_id}`.
