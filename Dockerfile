# Acessilia Toolbox
#
# Multi-stage build: the production image carries no ML runtime because
# providers run out of process (constitution, principle 4).

# === SQLite build stage: official sqlite.org source, >= 3.51.3 (WAL-reset fix) ===
#
# python:3.12-slim (Debian trixie) currently ships libsqlite3 3.46.1, below the
# 3.51.3 floor the durable operational store's startup guard requires
# (acessilia_toolbox.core.durable_operations_policy.require_supported_sqlite_version,
# see docs/durable-operations-store.md §2 and docs/sqlite-qualification.md). This
# stage compiles the official sqlite.org amalgamation release and overwrites
# Debian's libsqlite3.so.0 in place (same SONAME, same public C ABI), so every
# process using Python's stdlib sqlite3 module — the app, pytest, a one-off
# `python -c` probe — dynamically loads this exact, checksum-verified library
# with no Python rebuild required. Reusable for any other Python/SQLite service
# (e.g. Core's own journal) by copying this stage verbatim.
FROM python:3.12-slim AS sqlite-build
# Bump these two together when qualifying a newer release: fetch the new
# version's official SHA3-256 from https://www.sqlite.org/download.html (or,
# for a version no longer listed there, compute it once from a verified
# download and record it here — the build fails closed on any mismatch).
ARG SQLITE_VERSION=3540100
ARG SQLITE_RELEASE_YEAR=2026
ARG SQLITE_SHA3_256=92281c86e2957f9b9305890f9ac04204caa7b677cc868dc326d942689df28e30
RUN apt-get update && apt-get install -y --no-install-recommends \
        ca-certificates curl build-essential unzip \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /src
RUN curl -fsSL -o sqlite-amalgamation.zip \
        "https://www.sqlite.org/${SQLITE_RELEASE_YEAR}/sqlite-amalgamation-${SQLITE_VERSION}.zip" \
    && actual_sha3="$(openssl dgst -sha3-256 -r sqlite-amalgamation.zip | awk '{print $1}')" \
    && test "$actual_sha3" = "$SQLITE_SHA3_256" || { \
        echo "SQLite amalgamation SHA3-256 mismatch: expected $SQLITE_SHA3_256 got $actual_sha3" >&2; \
        exit 1; \
    } \
    && unzip -q sqlite-amalgamation.zip \
    && mv "sqlite-amalgamation-${SQLITE_VERSION}"/* . \
    && gcc -O2 -fPIC \
        -DSQLITE_ENABLE_FTS5 -DSQLITE_ENABLE_JSON1 -DSQLITE_THREADSAFE=1 -DSQLITE_DQS=0 \
        -c sqlite3.c -o sqlite3.o \
    && gcc -shared -Wl,-soname,libsqlite3.so.0 -o libsqlite3.so.0.8.6 sqlite3.o -lm -lpthread -ldl \
    && strip --strip-unneeded libsqlite3.so.0.8.6

FROM python:3.12-slim AS base

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1

WORKDIR /app

# Build metadata injected by CI (optional, for provenance labels).
ARG GIT_COMMIT
ARG IMAGE_TAG
ENV GIT_COMMIT=${GIT_COMMIT} IMAGE_TAG=${IMAGE_TAG}

# System dependencies:
#   poppler-utils — PDF builder for the filesystem artifact store.
#   curl          — used by the image HEALTHCHECK below and by the compose
#                   healthchecks, which probe /v1/health with curl.
# GL libraries are not required: the toolbox ships no ML runtimes, and PyMuPDF
# is not a mandatory dependency.
RUN apt-get update && apt-get install -y --no-install-recommends \
    poppler-utils \
    curl \
    && rm -rf /var/lib/apt/lists/*

# Overwrite Debian's below-floor libsqlite3.so.0 with the qualified official
# build from the sqlite-build stage above (same SONAME, dynamically loaded by
# Python's stdlib sqlite3 module at import time — no Python rebuild). This
# must land before anything below runs Python code against sqlite3. The
# multiarch triplet is resolved at RUN time (not hardcoded) so the override
# lands correctly on both amd64 and arm64 buildx targets.
#
# SQLITE_PATCH_ENABLED exists only so the qualification test suite
# (tests/integration/test_sqlite_wal_qualification.py) can build a genuine
# "unqualified" comparison image from this SAME Dockerfile/base stage, to
# prove the application's startup guard really fails closed against the real
# unpatched library — never leave it at "0" for an image that is actually run.
ARG SQLITE_PATCH_ENABLED=1
COPY --from=sqlite-build /src/libsqlite3.so.0.8.6 /tmp/libsqlite3.so.0.8.6
RUN set -eux; \
    if [ "$SQLITE_PATCH_ENABLED" = "1" ]; then \
        case "$(uname -m)" in \
            x86_64) triplet=x86_64-linux-gnu ;; \
            aarch64) triplet=aarch64-linux-gnu ;; \
            *) echo "unsupported arch for sqlite override: $(uname -m)" >&2; exit 1 ;; \
        esac; \
        install -m 0644 /tmp/libsqlite3.so.0.8.6 "/usr/lib/${triplet}/libsqlite3.so.0.8.6"; \
        ldconfig; \
        python3 -c "import sqlite3,sys; c=sqlite3.connect(':memory:'); e=c.execute('SELECT sqlite_version()').fetchone()[0]; v=min(sqlite3.sqlite_version_info[:3],tuple(map(int,e.split('.')))); sys.exit(0 if v>=(3,51,3) else f'effective sqlite3 {v} is below 3.51.3')"; \
    fi; \
    rm -f /tmp/libsqlite3.so.0.8.6

# uv only exports the locked dependency set; pip installs it with hashes
# verified, so the image gets exactly what uv.lock pins (including the
# acessilia-docstruct release wheel) instead of a fresh resolution.
COPY --from=ghcr.io/astral-sh/uv:0.11.17@sha256:03bdc89bb9798628846e60c3a9ad19006c8c3c724ccd2985a33145c039a0577b /uv /usr/local/bin/uv

COPY pyproject.toml README.md uv.lock ./
COPY src/ ./src/
COPY schemas/ ./schemas/

# Core install without ML runtimes or provider client libraries.
# API extras bring only uvicorn and FastAPI; storage (boto3) and
# cache (redis) stay optional. --locked fails the build if uv.lock is stale.
RUN pip install --upgrade pip \
    && uv export --locked --no-dev --no-emit-project --format requirements-txt \
        -o /tmp/requirements.txt \
    && pip install --require-hashes -r /tmp/requirements.txt \
    && pip install --no-deps "." \
    && rm -rf ~/.cache /tmp/requirements.txt

# === Production image: stateless, model-free, ~200 MB ===
FROM base AS production

# Which pip extras to install. Override at build time to enable optional
# provider client libraries such as storage (boto3) or cache (redis).
#   docker build --build-arg TOOLBOX_EXTRAS="api,storage,cache" ...
ARG TOOLBOX_EXTRAS=api

RUN if [ -n "$TOOLBOX_EXTRAS" ]; then \
        extras=$(echo "$TOOLBOX_EXTRAS" | tr ',' '\n' | sed 's/^/--extra /' | tr '\n' ' '); \
        uv export --locked --no-dev --no-emit-project --format requirements-txt \
            $extras -o /tmp/requirements.txt \
        && pip install --no-cache-dir --require-hashes -r /tmp/requirements.txt \
        && rm -f /tmp/requirements.txt; \
    fi

COPY . .
EXPOSE 8002
ENV TOOLBOX_PORT=8002
# Mirrors the compose healthcheck so the image is self-describing when run
# without compose.
HEALTHCHECK --interval=30s --timeout=10s --start-period=15s --retries=3 \
    CMD curl --fail --silent http://localhost:${TOOLBOX_PORT:-8002}/v1/health || exit 1
CMD ["sh", "-c", "uvicorn acessilia_toolbox.api.app:create_app --factory --host 0.0.0.0 --port ${TOOLBOX_PORT:-8002}"]

# === Test image ===
FROM base AS test
RUN uv export --locked --no-dev --no-emit-project --format requirements-txt \
        --extra dev -o /tmp/requirements.txt \
    && pip install --require-hashes -r /tmp/requirements.txt \
    && rm -rf ~/.cache /tmp/requirements.txt
COPY . .
CMD ["pytest", "tests/", "-v"]
