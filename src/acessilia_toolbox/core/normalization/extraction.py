"""Provider extraction result consumed by the normalization builder."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any


@dataclass(frozen=True)
class BinaryOutput:
    """A file a provider produced next to its JSON document, such as a PDF.

    The executor persists it in the artifact store, so the cached result and
    the response carry a reference instead of the bytes.
    """

    payload: bytes
    media_type: str
    filename: str


@dataclass(frozen=True)
class ExtractionResult:
    """Raw output of a provider, before normalization.

    `document` holds the provider's own document object. Everything past this
    boundary works on the canonical structure instead.
    """

    document: Any
    backend: str
    started_at: datetime
    completed_at: datetime
    duration_ms: int
    version: str
    configuration: dict[str, Any] = field(default_factory=dict)
    outputs: tuple[BinaryOutput, ...] = ()
    version_verified: bool = True
    reported_components: dict[str, str] | None = None
