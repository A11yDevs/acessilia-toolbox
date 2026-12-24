"""``docstruct-canonical``: serves ``document.canonical.prepare@1`` (A11yDevs/acessilia#804)."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any, ClassVar

from pydantic import BaseModel, TypeAdapter

from acessilia_toolbox.operations import canonical_prepare
from acessilia_toolbox.operations.canonical_prepare import (
    COMPOSITION,
    CanonicalPrepareRequestAdapter,
    prepare_canonical,
)
from acessilia_toolbox.providers.docstruct_envelope_provider import DocstructEnvelopeProvider

CAPABILITY = "document.canonical.prepare"


class DocstructCanonicalProvider(DocstructEnvelopeProvider):
    capability = CAPABILITY
    label = "canonical-prepare"
    composition = COMPOSITION
    request_adapters: ClassVar[Mapping[int, TypeAdapter[Any]]] = {1: CanonicalPrepareRequestAdapter}
    pre_cache_validated = frozenset({(CAPABILITY, 1)})
    names_invalid_fields = True

    def max_request_bytes(self) -> int:
        return canonical_prepare.MAX_REQUEST_BYTES

    def configuration(self, capability_id: str, request: Any) -> dict[str, Any]:
        return {"capability": capability_id}

    def run(
        self, request: Any, raw: Mapping[str, Any], check_deadline: Callable[[], None]
    ) -> BaseModel:
        return prepare_canonical(request, raw, check_deadline)


__all__ = ["CAPABILITY", "DocstructCanonicalProvider"]
