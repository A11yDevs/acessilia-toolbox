"""Bound materialization for adapters and stores that require bytes."""

from __future__ import annotations

import os
from typing import BinaryIO

from acessilia_toolbox.core.errors import (
    ConfigurationError,
    PayloadTooLargeError,
    UploadTooLargeError,
)

DEFAULT_MAX_IN_MEMORY_INPUT_BYTES = 64 * 1024 * 1024


def in_memory_limit() -> int:
    raw = os.getenv("TOOLBOX_MAX_IN_MEMORY_INPUT_BYTES", str(DEFAULT_MAX_IN_MEMORY_INPUT_BYTES))
    try:
        limit = int(raw)
    except ValueError as exc:
        raise ConfigurationError(
            "TOOLBOX_MAX_IN_MEMORY_INPUT_BYTES must be a positive integer"
        ) from exc
    if limit <= 0:
        raise ConfigurationError("TOOLBOX_MAX_IN_MEMORY_INPUT_BYTES must be a positive integer")
    return limit


def check_in_memory_size(size: int) -> None:
    limit = in_memory_limit()
    if size > limit:
        raise UploadTooLargeError(
            f"input exceeds the in-memory provider limit of {limit} bytes",
            max_bytes=limit,
        )


def read_in_memory(stream: BinaryIO) -> bytes:
    limit = in_memory_limit()
    stream.seek(0)
    payload = stream.read(limit + 1)
    check_in_memory_size(len(payload))
    return payload


def read_within(payload: bytes | BinaryIO, limit: int) -> bytes:
    """Materialize an input, refusing one above a capability's own ceiling.

    ``limit`` is the published contract of the capability, not the deployment's
    memory budget, so the refusal is ``payload_too_large`` (413) and stays
    distinct from ``upload_too_large``. One byte past the ceiling decides, so an
    oversized stream is never read to the end.
    """
    if isinstance(payload, bytes):
        if len(payload) > limit:
            raise _over_ceiling(limit)
        return payload
    payload.seek(0)
    data = payload.read(limit + 1)
    payload.seek(0)
    if len(data) > limit:
        raise _over_ceiling(limit)
    return data


def _over_ceiling(limit: int) -> PayloadTooLargeError:
    return PayloadTooLargeError(f"input exceeds {limit} bytes", max_bytes=limit)
