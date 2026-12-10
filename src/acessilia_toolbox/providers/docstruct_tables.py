"""``docstruct-tables``: serves ``document.table.normalize@1`` (A11yDevs/acessilia#1135)."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any

from pydantic import BaseModel

from acessilia_toolbox.operations.table_normalize import (
    COMPOSITION,
    TableNormalizeRequestAdapter,
    run_table_normalize,
)
from acessilia_toolbox.providers.docstruct_envelope_provider import DocstructEnvelopeProvider

CAPABILITY = "document.table.normalize"


class DocstructTablesProvider(DocstructEnvelopeProvider):
    capability = CAPABILITY
    label = "table-normalize"
    composition = COMPOSITION
    request_adapter = TableNormalizeRequestAdapter
    pre_cache_validated = frozenset({(CAPABILITY, 1)})

    def run(
        self, request: Any, raw: Mapping[str, Any], check_deadline: Callable[[], None]
    ) -> BaseModel:
        return run_table_normalize(request, raw, check_deadline)


__all__ = ["CAPABILITY", "DocstructTablesProvider"]
