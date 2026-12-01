"""Shared relative-path validation for remote dataset providers.

Both GitHub and Hugging Face dataset providers accept caller-supplied artifact
paths and revisions and embed them into authenticated HTTP requests. This
module owns the single repository-path validation policy while keeping
provider-specific URL templates and route escaping in each adapter.

Policy:
- Callers pass raw, unencoded literal filenames and revisions; adapters
  percent-encode them once for the upstream URL.
- On the raw input: reject empty strings, leading ``/``, raw backslashes, NUL
  bytes, and empty or dot (``.``, ``..``) path segments.
- Defense in depth on recursively percent-decoded layers: reject decoded root
  escapes (leading ``/`` or ``\\``), decoded NUL bytes, and decoded ``.`` or
  ``..`` traversal segments across either ``/`` or ``\\``. Non-traversal
  literal filenames that happen to contain percent-escapes (such as
  ``dev/literal%2F.pdf``, ``dev/report%2F%2F2026.pdf``, ``dev/%2Fnotes.pdf``,
  or ``dev/report%5C2026.pdf``) remain accepted because adapters encode ``%`` as
  ``%25`` on the wire.
"""

from __future__ import annotations

import re
from urllib.parse import unquote

from acessilia_toolbox.core.errors import InvalidInputError

_DECODED_SEP_RE = re.compile(r"[/\\]")


def validate_repo_path(value: str, name: str) -> str:
    """Validate a caller-supplied relative repository path or revision."""
    if (
        not value
        or value.startswith("/")
        or "\\" in value
        or "\x00" in value
        or any(segment in {"", ".", ".."} for segment in value.split("/"))
    ):
        raise InvalidInputError(
            f"{name} must be a relative repository path without empty or dot segments",
            parameter=name,
        )

    decoded = value
    while True:
        normalized = unquote(decoded)
        if normalized == decoded:
            return value
        decoded = normalized
        if (
            decoded.startswith(("/", "\\"))
            or "\x00" in decoded
            or any(segment in {".", ".."} for segment in _DECODED_SEP_RE.split(decoded))
        ):
            raise InvalidInputError(
                f"{name} must be a relative repository path without empty or dot segments",
                parameter=name,
            )


__all__ = ["validate_repo_path"]
