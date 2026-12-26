# Piper lightweight neural TTS sidecar
# Designed for local offline speech synthesis via ONNX Runtime (< 0.1 RTF on CPU).

FROM python:3.11-slim

RUN apt-get update && \
    apt-get install -y --no-install-recommends \
        curl \
        espeak-ng && \
    apt-get clean && \
    rm -rf /var/lib/apt/lists/*

WORKDIR /app

RUN pip install --no-cache-dir \
    "fastapi>=0.115" \
    "uvicorn>=0.30" \
    "python-multipart>=0.0.9" \
    "piper-tts==1.9.2" \
    "lameenc==1.9.0" && \
    pip cache purge

# The default pt-BR voice is part of the image, so the image's digest covers it. The build
# fails if the files at this tag of rhasspy/piper-voices are not the expected ones.
ARG DEFAULT_VOICE=pt_BR-faber-medium
# The voice on the main branch there is a later one, with other digests.
ARG DEFAULT_VOICE_SHA256=858555e3a064209c57088fe6bd70c4c3dc54d03eaa00c45d5ecaf43a33f95aa7
ARG DEFAULT_VOICE_CONFIG_SHA256=7e694de195ae3fc36dd732c445eb04fb49b649854893cb5506b978f0d50a1d6f
RUN useradd --create-home --shell /bin/bash appuser && \
    mkdir -p /models && \
    curl -fsSL -o /models/${DEFAULT_VOICE}.onnx \
        https://huggingface.co/rhasspy/piper-voices/resolve/v1.0.0/pt/pt_BR/faber/medium/${DEFAULT_VOICE}.onnx && \
    curl -fsSL -o /models/${DEFAULT_VOICE}.onnx.json \
        https://huggingface.co/rhasspy/piper-voices/resolve/v1.0.0/pt/pt_BR/faber/medium/${DEFAULT_VOICE}.onnx.json && \
    echo "${DEFAULT_VOICE_SHA256}  /models/${DEFAULT_VOICE}.onnx" | sha256sum -c - && \
    echo "${DEFAULT_VOICE_CONFIG_SHA256}  /models/${DEFAULT_VOICE}.onnx.json" | sha256sum -c - && \
    chown -R appuser:appuser /home/appuser /app /models

COPY docker/piper-tts/server.py /app/server.py
RUN chown appuser:appuser /app/server.py

USER appuser
WORKDIR /app

ENV PIPER_MODELS_DIR=/models
ENV PIPER_DEFAULT_VOICE=pt_BR-faber-medium

EXPOSE 5012

HEALTHCHECK --interval=15s --timeout=5s --retries=10 --start-period=10s \
    CMD curl -fsS http://localhost:5012/health || exit 1

ENTRYPOINT ["uvicorn", "server:app", "--app-dir", "/app", "--host", "0.0.0.0", "--port", "5012"]
