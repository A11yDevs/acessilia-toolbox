"""``docstruct-visual``: serves ``document.visual.context@1`` (A11yDevs/acessilia#1135)."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any, ClassVar

from pydantic import BaseModel, TypeAdapter

from acessilia_toolbox.operations.visual_context import (
    COMPOSITION,
    VisualContextRequestAdapter,
    check_collapse_input,
    run_visual_context,
)
from acessilia_toolbox.providers.docstruct_envelope_provider import DocstructEnvelopeProvider

CAPABILITY = "document.visual.context"


class DocstructVisualProvider(DocstructEnvelopeProvider):
    capability = CAPABILITY
    label = "visual-context"
    composition = COMPOSITION
    request_adapters: ClassVar[Mapping[int, TypeAdapter[Any]]] = {1: VisualContextRequestAdapter}
    pre_cache_validated = frozenset({(CAPABILITY, 1)})

    def check_request(self, request: Any) -> None:
        check_collapse_input(request)

    def run(
        self, request: Any, raw: Mapping[str, Any], check_deadline: Callable[[], None]
    ) -> BaseModel:
        return run_visual_context(request, raw, check_deadline)


__all__ = ["CAPABILITY", "DocstructVisualProvider"]
