"""Bounded operation snapshots: no retained exception instances or live result graphs."""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel

from acessilia_toolbox.core import errors
from acessilia_toolbox.core.errors import ToolboxError

ERROR_SNAPSHOT_BYTES = 4096


def bounded_json(value: Any, limit: int) -> bytes | None:
    """Stop encoding after the retained-payload budget is exceeded.

    This bounds retained bytes, not transient serializer allocations or the
    already-produced response. An individual JSON string can exceed the limit
    before the encoder yields it.
    """
    payload = bytearray()
    try:
        for chunk in json.JSONEncoder(ensure_ascii=True, allow_nan=False).iterencode(value):
            encoded = chunk.encode("ascii")
            if len(payload) + len(encoded) > limit:
                return None
            payload.extend(encoded)
    except (TypeError, ValueError, RecursionError):
        return None
    return bytes(payload)


@dataclass(frozen=True)
class ResultSnapshot:
    payload: bytes
    model: type[BaseModel] | None

    @classmethod
    def capture(cls, result: Any, limit: int) -> ResultSnapshot | None:
        model = type(result) if isinstance(result, BaseModel) else None
        try:
            value = result.model_dump(mode="json") if model is not None else result
            payload = bounded_json(value, limit)
        except (TypeError, ValueError, RecursionError):
            return None
        return None if payload is None else cls(payload, model)

    def restore(self) -> Any:
        if self.model is not None:
            return self.model.model_validate_json(self.payload)
        return json.loads(self.payload)


@dataclass(frozen=True)
class ErrorSnapshot:
    payload: bytes
    error_type: type[ToolboxError] | None

    @classmethod
    def capture(cls, error: Exception) -> ErrorSnapshot:
        if not isinstance(error, ToolboxError):
            # Arbitrary exception args/attributes can retain provider state,
            # traceback frames and secrets. Keep only the ordinary 500 outcome.
            return cls(b'{"message":"operation failed"}', None)
        known = getattr(errors, type(error).__name__, None)
        error_type = type(error) if known is type(error) else ToolboxError
        payload = bounded_json(
            {"message": error.message, "details": error.details}, ERROR_SNAPSHOT_BYTES
        )
        if payload is None:
            payload = b'{"message":"operation failed; replay details omitted"}'
        return cls(payload, error_type)

    def restore(self) -> Exception:
        value = json.loads(self.payload)
        if self.error_type is None:
            return RuntimeError(value["message"])
        return self.error_type(value["message"], **value.get("details", {}))
