"""Shared bounded text-batch DTOs and limits for text capabilities.

``document.text.normalize@1`` and ``document.text.guard_repetition@1`` accept
the same ordered ``{id, text}`` batch. Keeping the DTOs here prevents either
capability module from depending on the other's request types.
"""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field, field_validator

from acessilia_toolbox.core.fingerprint import fingerprint_parameters

# The canonical home for shared text-batch DTOs. Capability modules should
# import from here; text_normalization re-exports these names only for
# compatibility with existing imports.
__all__ = [
    "MAX_EXECUTION_SECONDS",
    "MAX_ID_LENGTH",
    "MAX_PAYLOAD_BYTES",
    "MAX_TARGETS",
    "OperationalDTO",
    "TextBatchRequest",
    "TextFields",
    "TextTarget",
    "bounded_array",
]

MAX_TARGETS = 256
MAX_PAYLOAD_BYTES = 1024 * 1024
MAX_ID_LENGTH = 256
MAX_EXECUTION_SECONDS = 5.0


class OperationalDTO(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)


class TextFields(OperationalDTO):
    id: str = Field(min_length=1, max_length=MAX_ID_LENGTH)
    text: str | None = Field(max_length=MAX_PAYLOAD_BYTES)

    @field_validator("id", "text")
    @classmethod
    def valid_unicode(cls, value: str | None) -> str | None:
        if value is not None:
            # JSON can escape unpaired surrogates, which have no UTF-8 identity.
            value.encode("utf-8")
        return value


class TextTarget(TextFields):
    def fingerprint(self) -> str:
        return fingerprint_parameters({"id": self.id, "text": self.text})


def bounded_array(value: object, limit: int = MAX_TARGETS) -> object:
    """Freeze a decoded JSON array without coercing its strictly validated items."""
    if isinstance(value, list):
        if len(value) > limit:
            raise ValueError("too many targets/results")
        return tuple(value)
    return value


class TextBatchRequest(OperationalDTO):
    """A bounded, ordered batch of uniquely identified text targets."""

    targets: tuple[TextTarget, ...] = Field(max_length=MAX_TARGETS)

    @field_validator("targets", mode="before")
    @classmethod
    def freeze_targets(cls, value: object) -> object:
        return bounded_array(value)

    @field_validator("targets")
    @classmethod
    def unique_ids(cls, targets: tuple[TextTarget, ...]) -> tuple[TextTarget, ...]:
        if len({target.id for target in targets}) != len(targets):
            raise ValueError("target ids must be unique")
        return targets
