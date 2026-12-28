"""Strict wire primitives shared by the two C-10 docstruct capabilities.

``document.visual.context@1`` and ``document.table.normalize@1``
(A11yDevs/acessilia#1135, phase 1) publish the same envelope rules: one flat,
closed object per operation, every property required unless stated otherwise,
duplicate keys and non-finite or unencodable values rejected, and a binding
computed over the request JSON *as received*.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from functools import partial
from importlib.metadata import version
from typing import Annotated, Any

from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    SerializerFunctionWrapHandler,
    TypeAdapter,
    ValidationError,
    model_serializer,
    model_validator,
)

from acessilia_toolbox.core.errors import InvalidInputError, UploadTooLargeError
from acessilia_toolbox.core.fingerprint import canonical_json, fingerprint_bytes
from acessilia_toolbox.operations.text_batch import MAX_ID_LENGTH, bounded_array

DOCSTRUCT_VERSION = version("acessilia-docstruct")
#: The docstruct release these compositions are defined over. Running them on
#: any other one would publish decisions under the wrong ``composition``, so the
#: providers report themselves unavailable instead.
PINNED_DOCSTRUCT_VERSION = "0.6.8"
PROVIDER_VERSION = "1.0.0"
MAX_REQUEST_BYTES = 8 * 1024 * 1024
MAX_EXECUTION_SECONDS = 30.0
#: How much of an invalid request its error names.
MAX_REPORTED_FIELDS = 5
MAX_FIELD_STEPS = 16
_PLAIN_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,63}")

Id = Annotated[str, Field(min_length=1, max_length=MAX_ID_LENGTH)]
PageNumber = Annotated[int, Field(ge=1)]
Digest = Annotated[str, Field(pattern=r"^sha256:[0-9a-f]{64}$")]


def array(limit: int | None = None) -> BeforeValidator:
    """Accept a JSON array for a tuple field, bounded before its items are validated."""
    if limit is None:
        return BeforeValidator(lambda value: tuple(value) if isinstance(value, list) else value)
    return BeforeValidator(partial(bounded_array, limit=limit))


def _drop_default(schema: dict[str, Any]) -> None:
    schema.pop("default", None)


def omitted() -> Any:
    """The ``Field`` of a property typed ``X | SkipJsonSchema[None]``: absent, never ``null``."""
    return Field(default=None, json_schema_extra=_drop_default)


class EnvelopeDTO(BaseModel):
    """Strict, immutable, closed DTO with finite-number enforcement."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True, allow_inf_nan=False)


class OmittableDTO(EnvelopeDTO):
    """A DTO whose optional properties are omitted on the wire, never ``null``."""

    @model_validator(mode="before")
    @classmethod
    def reject_explicit_null(cls, value: object) -> object:
        if isinstance(value, Mapping):
            for name, field in cls.model_fields.items():
                if not field.is_required() and name in value and value[name] is None:
                    raise ValueError(f"{name} must be omitted rather than null")
        return value

    @model_serializer(mode="wrap")
    def omit_absent(self, handler: SerializerFunctionWrapHandler) -> Any:
        return {key: item for key, item in handler(self).items() if item is not None}


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON object key")
        result[key] = value
    return result


def _reject_constant(value: str) -> None:
    raise ValueError("non-finite JSON constant")


def _shown(part: str | int) -> str:
    """One step of a path; a key that is not a plain name may be a value, so it is hidden."""
    return str(part) if isinstance(part, int) or _PLAIN_NAME.fullmatch(part) else "?"


def _invalid_fields(raw: Any, error: ValidationError) -> list[str]:
    """Where the first invalid fields are, such as ``structure.elements.0.text``.

    Only names and positions: never the value, nor the validator's message.
    """
    paths: list[str] = []
    for item in error.errors(include_url=False, include_context=False, include_input=False):
        path: list[str] = []
        current = raw
        for part in item["loc"]:
            try:
                current = current[part]
            except (KeyError, IndexError, TypeError):
                if part != item["loc"][-1] or item["type"] != "missing":
                    # A union's tag, which is no step of the request.
                    continue
            path.append(_shown(part))
        shown = ".".join(path[:MAX_FIELD_STEPS])
        if shown and shown not in paths:
            paths.append(shown)
        if len(paths) == MAX_REPORTED_FIELDS:
            break
    return paths


def parse_envelope(
    payload: bytes,
    adapter: TypeAdapter[Any],
    label: str,
    *,
    max_bytes: int | None = None,
    name_fields: bool = False,
) -> tuple[dict[str, Any], Any]:
    """Decode and strictly validate a request; return it as received and as a DTO.

    ``max_bytes`` is the capability's own limit; ``MAX_REQUEST_BYTES`` when omitted.
    ``name_fields`` lists the invalid fields in the error's ``fields`` detail.
    """
    limit = MAX_REQUEST_BYTES if max_bytes is None else max_bytes
    if len(payload) > limit:
        raise UploadTooLargeError(f"{label} input exceeds {limit} bytes", max_bytes=limit)
    try:
        raw = json.loads(
            payload.decode("utf-8"),
            object_pairs_hook=_unique_object,
            parse_constant=_reject_constant,
        )
        # Lone surrogates have no UTF-8 identity and ``1e999`` decodes to infinity;
        # neither could be bound or echoed.
        canonical_json(raw, allow_nan=False).encode("utf-8")
        try:
            return raw, adapter.validate_python(raw)
        except ValidationError as exc:
            fields = _invalid_fields(raw, exc) if name_fields else []
            details = {"fields": fields} if fields else {}
            raise InvalidInputError(f"invalid {label} request", **details) from exc
    except (ValueError, RecursionError) as exc:
        raise InvalidInputError(f"invalid {label} request") from exc


def digest(value: Any) -> str:
    return fingerprint_bytes(canonical_json(value).encode("utf-8"))


def binding_values(
    raw: Mapping[str, Any], composition: str, *, provider: str = PROVIDER_VERSION
) -> dict[str, Any]:
    """The binding of one request: content digest, request fingerprint and versions."""
    versions = {
        "composition": composition,
        "provider": provider,
        "docstruct": DOCSTRUCT_VERSION,
    }
    content = {key: item for key, item in raw.items() if key not in ("contract", "operation")}
    return {
        "request_fingerprint": digest({"request": raw, "versions": versions}),
        "input_digest": digest(content),
        "versions": versions,
    }


__all__ = [
    "DOCSTRUCT_VERSION",
    "MAX_EXECUTION_SECONDS",
    "MAX_REQUEST_BYTES",
    "PINNED_DOCSTRUCT_VERSION",
    "PROVIDER_VERSION",
    "Digest",
    "EnvelopeDTO",
    "Id",
    "OmittableDTO",
    "PageNumber",
    "array",
    "binding_values",
    "digest",
    "omitted",
    "parse_envelope",
]
