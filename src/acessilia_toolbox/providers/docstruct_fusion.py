"""Thin adapter publishing the fusion-candidate@1 composition as a capability.

``docstruct-fusion`` serves ``document.fusion.candidate@1``. The composition
itself, ``compose_fusion_candidate``
(``acessilia_toolbox.operations.fusion_candidate``, merged in
A11yDevs/acessilia-toolbox#266; see ``docs/fusion-candidate-f1b.md``), is
unchanged: this adapter only binds its existing typed contract to the
capability catalogue and provider registry. It adds no retry, fallback or
additional execution boundary of its own. ``FusionError`` and its subclasses
are already the toolbox's own typed errors (``ToolboxError`` subclasses with
their own code/http_status), so they propagate unwrapped: wrapping them again
here would collapse the distinct recovery outcomes the composition deliberately
defines.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from datetime import UTC, datetime
from importlib.metadata import version
from time import perf_counter
from typing import Any

from acessilia_toolbox import __version__ as toolbox_version
from acessilia_toolbox.core.errors import (
    InvalidInputError,
    ProviderExecutionError,
    UnsupportedMediaTypeError,
)
from acessilia_toolbox.core.normalization.extraction import ExtractionResult
from acessilia_toolbox.core.provider import (
    ProviderDescriptor,
    ProviderHealth,
    require_implemented_version,
)
from acessilia_toolbox.operations.fusion_candidate import REVISION, compose_fusion_candidate

CAPABILITY = "document.fusion.candidate"
VERSION = "1.0.0"
DOCSTRUCT_VERSION = version("acessilia-docstruct")


class DocstructFusionProvider:
    """In-process adapter: binds ``fusion-candidate@1`` to the capability catalogue."""

    implemented_version = VERSION

    def __init__(self, descriptor: ProviderDescriptor) -> None:
        require_implemented_version(descriptor, self.implemented_version)
        self.descriptor = descriptor

    def execute(
        self,
        capability_id: str,
        payload: bytes,
        *,
        filename: str,
        media_type: str,
        parameters: Mapping[str, Any] | None = None,
    ) -> ExtractionResult:
        if capability_id != CAPABILITY:
            raise ProviderExecutionError(
                f"unsupported fusion-candidate capability: {capability_id}"
            )
        if media_type != "application/json":
            raise UnsupportedMediaTypeError("fusion-candidate requires application/json")
        if parameters:
            raise InvalidInputError("fusion-candidate accepts no execution parameters")

        started_at = datetime.now(UTC)
        started_clock = perf_counter()
        result = compose_fusion_candidate(payload)
        completed_at = datetime.now(UTC)

        return ExtractionResult(
            document=json.loads(result),
            backend=self.descriptor.id,
            started_at=started_at,
            completed_at=completed_at,
            duration_ms=round((perf_counter() - started_clock) * 1000),
            version=VERSION,
            configuration={"capability": capability_id, "composition": REVISION},
        )

    def versions(self) -> dict[str, str]:
        return {
            "provider": VERSION,
            "runtime": toolbox_version,
            "docstruct": DOCSTRUCT_VERSION,
            "composition": REVISION,
        }

    def health(self) -> ProviderHealth:
        return ProviderHealth(
            provider=self.descriptor.id,
            healthy=True,
            version=VERSION,
            checked_at=datetime.now(UTC),
        )


__all__ = ["CAPABILITY", "DocstructFusionProvider"]
