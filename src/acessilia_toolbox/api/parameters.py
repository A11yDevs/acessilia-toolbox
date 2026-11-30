"""Validation policy for the REST multipart ``parameters`` JSON object."""

from __future__ import annotations

import json
import math
from collections.abc import Iterable
from typing import Any

from acessilia_toolbox.core.errors import InvalidInputError

MAX_PARAMETER_DEPTH = 64  # Object/array containers, including the root object.


class _ParameterPolicyError(ValueError):
    """One input-free reason selected by this policy, never by user text."""


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise _ParameterPolicyError("duplicate_keys")
        result[key] = value
    return result


def _reject_constant(value: str) -> None:
    raise _ParameterPolicyError("non_finite")


def parse_parameters(raw: str | None) -> dict[str, Any]:
    """Reject ambiguous/non-finite JSON and decoder or consumer recursion pressure."""
    if not raw:
        return {}
    try:
        parsed = json.loads(raw, object_pairs_hook=_unique_object, parse_constant=_reject_constant)
        if not isinstance(parsed, dict):
            raise _ParameterPolicyError("object")
        pending: list[tuple[Any, int]] = [(parsed, 1)]
        while pending:
            value, depth = pending.pop()
            if isinstance(value, (dict, list)):
                if depth > MAX_PARAMETER_DEPTH:
                    raise _ParameterPolicyError("depth")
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
                raise _ParameterPolicyError("non_finite")
        return parsed
    except (ValueError, RecursionError) as exc:
        details: dict[str, Any] = {}
        if isinstance(exc, _ParameterPolicyError):
            reason = str(exc)
        elif isinstance(exc, json.JSONDecodeError):
            reason = "syntax"
            details.update(line=exc.lineno, column=exc.colno)
        elif isinstance(exc, UnicodeError):
            reason = "unicode"
        elif isinstance(exc, RecursionError):
            reason = "depth"
        else:
            # Includes the decoder's integer digit limit; do not copy its text.
            reason = "number"
        raise InvalidInputError(
            f"invalid parameters ({reason}); expected a finite JSON object with unique keys, "
            f"UTF-8 encodable decoded strings and at most {MAX_PARAMETER_DEPTH} container levels",
            reason=reason, **details,
        ) from exc
