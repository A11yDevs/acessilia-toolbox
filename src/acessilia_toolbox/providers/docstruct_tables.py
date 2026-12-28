"""``docstruct-tables``: serves ``document.table.normalize`` versions 1 and 2.

Version 2 (A11yDevs/acessilia#1135) is a separate published contract that
preserves version 1 and adds the materialized-cell batch ceiling of
``assess_garble``; both versions are served by this one in-process adapter.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any, ClassVar

from pydantic import BaseModel, TypeAdapter

from acessilia_toolbox.operations.table_normalize import (
    COMPOSITION,
    CONTRACT_V2,
    PROVIDER_VERSION,
    TableNormalizeRequestAdapter,
    TableNormalizeV2RequestAdapter,
    run_table_normalize,
    run_table_normalize_v2,
)
from acessilia_toolbox.providers.docstruct_envelope_provider import DocstructEnvelopeProvider

CAPABILITY = "document.table.normalize"


class DocstructTablesProvider(DocstructEnvelopeProvider):
    implemented_version = PROVIDER_VERSION
    capability = CAPABILITY
    label = "table-normalize"
    composition = COMPOSITION
    request_adapters: ClassVar[Mapping[int, TypeAdapter[Any]]] = {
        1: TableNormalizeRequestAdapter,
        2: TableNormalizeV2RequestAdapter,
    }
    pre_cache_validated = frozenset({(CAPABILITY, 1), (CAPABILITY, 2)})

    def run(
        self, request: Any, raw: Mapping[str, Any], check_deadline: Callable[[], None]
    ) -> BaseModel:
        if request.contract == CONTRACT_V2:
            return run_table_normalize_v2(request, raw, check_deadline)
        return run_table_normalize(request, raw, check_deadline)


__all__ = ["CAPABILITY", "DocstructTablesProvider"]
