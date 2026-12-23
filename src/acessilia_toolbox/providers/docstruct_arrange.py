"""``docstruct-arrange``: serves ``document.structure.arrange@1`` (A11yDevs/acessilia#804)."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any, ClassVar

from pydantic import BaseModel, TypeAdapter

from acessilia_toolbox.operations import structure_arrange
from acessilia_toolbox.operations.structure_arrange import (
    COMPOSITION,
    StructureArrangeRequestAdapter,
    arrange_structure,
)
from acessilia_toolbox.providers.docstruct_envelope_provider import DocstructEnvelopeProvider

CAPABILITY = "document.structure.arrange"


class DocstructArrangeProvider(DocstructEnvelopeProvider):
    capability = CAPABILITY
    label = "structure-arrange"
    composition = COMPOSITION
    request_adapters: ClassVar[Mapping[int, TypeAdapter[Any]]] = {1: StructureArrangeRequestAdapter}
    pre_cache_validated = frozenset({(CAPABILITY, 1)})

    def max_request_bytes(self) -> int:
        return structure_arrange.MAX_REQUEST_BYTES

    def configuration(self, capability_id: str, request: Any) -> dict[str, Any]:
        return {"capability": capability_id}

    def run(
        self, request: Any, raw: Mapping[str, Any], check_deadline: Callable[[], None]
    ) -> BaseModel:
        return arrange_structure(request, raw, check_deadline)


__all__ = ["CAPABILITY", "DocstructArrangeProvider"]
