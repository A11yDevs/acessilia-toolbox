"""Request validation performed before a capability reaches its provider."""

from __future__ import annotations

from pathlib import Path
from typing import BinaryIO

from acessilia_toolbox.core.capability import CapabilityManifest
from acessilia_toolbox.core.errors import InvalidInputError, UnsupportedMediaTypeError


def validate_input(
    manifest: CapabilityManifest,
    payload: bytes | BinaryIO,
    filename: str,
    media_type: str,
) -> None:
    """Reject an empty payload, an unsafe filename or an unsupported media type."""
    if not isinstance(payload, bytes):
        payload.seek(0)
        first = payload.read(1)
        payload.seek(0)
        if not first:
            raise InvalidInputError("empty payload", capability=manifest.id)
    elif not payload:
        raise InvalidInputError("empty payload", capability=manifest.id)

    # Uploads are untrusted: reject path traversal before the name reaches disk.
    if not filename or filename != Path(filename).name or filename in {".", ".."}:
        raise InvalidInputError(f"unsafe filename: {filename!r}", capability=manifest.id)

    accepted = manifest.input.media_types
    if accepted and media_type not in accepted:
        raise UnsupportedMediaTypeError(
            f"{manifest.id} does not accept {media_type}",
            capability=manifest.id,
            media_type=media_type,
            accepted=accepted,
        )
