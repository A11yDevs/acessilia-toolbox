"""Shared JSON decoding and decoded-object policy for invocation parameters."""

from __future__ import annotations

import json
import math
from collections.abc import Iterable
from typing import Any

from acessilia_toolbox.core.errors import InvalidInputError

MAX_PARAMETER_DEPTH = 64  # Object/array containers, including the root object.
MAX_PARAMETER_BYTES = 1024 * 1024  # UTF-8 encoded parameter text, before decoding.
MAX_PARAMETER_NODES = 100_000  # Decoded values visited, including repeated subtrees.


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


def _invalid(
    exc: ValueError | RecursionError, max_depth: int, max_bytes: int, max_nodes: int,
) -> InvalidInputError:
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
        # Includes the interpreter's integer digit limit; never copy its text.
        reason = "number"
    return InvalidInputError(
        "invalid parameters "
        f"({reason}); expected a finite JSON object with unique keys, "
        f"UTF-8 encodable decoded strings, at most {max_depth} container levels, "
        f"{max_bytes} encoded bytes and {max_nodes} decoded values",
        reason=reason, **details,
    )


def validate_parameters(
    parsed: object, *, max_depth: int = MAX_PARAMETER_DEPTH,
    max_nodes: int = MAX_PARAMETER_NODES, max_bytes: int = MAX_PARAMETER_BYTES,
) -> dict[str, Any]:
    """Validate a decoded JSON object; lost duplicate keys cannot be recovered."""
    try:
        if not isinstance(parsed, dict):
            raise _ParameterPolicyError("object")
        pending: list[tuple[Any, int]] = [(parsed, 1)]
        visited = 0
        while pending:
            value, depth = pending.pop()
            visited += 1
            if visited > max_nodes:
                raise _ParameterPolicyError("nodes")
            if isinstance(value, (dict, list)):
                if depth > max_depth:
                    raise _ParameterPolicyError("depth")
                children: Iterable[Any]
                if isinstance(value, dict):
                    for key in value:
                        if not isinstance(key, str):
                            raise _ParameterPolicyError("keys")
                        key.encode("utf-8")
                    children = value.values()
                else:
                    children = value
                pending.extend((child, depth + 1) for child in children)
            elif isinstance(value, str):
                value.encode("utf-8")
            elif isinstance(value, float):
                if not math.isfinite(value):
                    raise _ParameterPolicyError("non_finite")
            elif isinstance(value, int):
                # Match the decoder's configured digit limit for direct callers.
                str(value)
            elif value is not None:
                raise _ParameterPolicyError("type")
        return parsed
    except (ValueError, RecursionError) as exc:
        raise _invalid(exc, max_depth, max_bytes, max_nodes) from exc


def decode_json_object(
    raw: str, *, max_depth: int = MAX_PARAMETER_DEPTH,
    max_bytes: int = MAX_PARAMETER_BYTES, max_nodes: int = MAX_PARAMETER_NODES,
) -> dict[str, Any]:
    """Decode at the original text boundary, while duplicate pairs still exist."""
    try:
        if len(raw) > max_bytes or len(raw.encode("utf-8")) > max_bytes:
            raise _ParameterPolicyError("bytes")
        parsed = json.loads(raw, object_pairs_hook=_unique_object, parse_constant=_reject_constant)
    except (ValueError, RecursionError) as exc:
        raise _invalid(exc, max_depth, max_bytes, max_nodes) from exc
    return validate_parameters(
        parsed, max_depth=max_depth, max_nodes=max_nodes, max_bytes=max_bytes,
    )


def parse_parameters(raw: str | None) -> dict[str, Any]:
    """Decode optional parameter text; omission and an empty field mean an object."""
    return decode_json_object(raw) if raw else {}
