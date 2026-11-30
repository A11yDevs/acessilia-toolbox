"""Validation policy for the REST multipart ``parameters`` JSON object."""

from __future__ import annotations

import json
import math
from collections.abc import Iterable
from typing import Any

from acessilia_toolbox.core.errors import InvalidInputError

MAX_PARAMETER_DEPTH = 64  # Object/array containers, including the root object.


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON object key")
        result[key] = value
    return result


def _reject_constant(value: str) -> None:
    raise ValueError("non-finite JSON constant")


def parse_parameters(raw: str | None) -> dict[str, Any]:
    """Reject ambiguous/non-finite JSON and decoder or consumer recursion pressure."""
    if not raw:
        return {}
    try:
        parsed = json.loads(raw, object_pairs_hook=_unique_object, parse_constant=_reject_constant)
        if not isinstance(parsed, dict):
            raise ValueError("parameters must be an object")
        pending: list[tuple[Any, int]] = [(parsed, 1)]
        while pending:
            value, depth = pending.pop()
            if isinstance(value, (dict, list)):
                if depth > MAX_PARAMETER_DEPTH:
                    raise ValueError("parameter nesting limit exceeded")
                children: Iterable[Any]
                if isinstance(value, dict):
                    for key in value:
                        key.encode("utf-8")
                    children = value.values()
                else:
                    children = value
                pending.extend((child, depth + 1) for child in children)
            elif isinstance(value, str):
                value.encode("utf-8")
            elif isinstance(value, float) and not math.isfinite(value):
                # The JSON decoder's float conversion can overflow for e.g. 1e999.
                raise ValueError("non-finite JSON number")
        return parsed
    except (ValueError, RecursionError) as exc:
        raise InvalidInputError(
            "parameters must be a finite UTF-8 JSON object with unique keys "
            f"and at most {MAX_PARAMETER_DEPTH} container levels"
        ) from exc
