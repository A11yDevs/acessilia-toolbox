"""Version-1 DTOs and one-pass Docstruct normalization, independent of Core state."""

from __future__ import annotations

from typing import Self

from docstruct.text.norm_fix import norm_fix
from pydantic import Field, field_validator, model_validator

from acessilia_toolbox.operations.text_batch import (
    MAX_EXECUTION_SECONDS,
    MAX_ID_LENGTH,
    MAX_PAYLOAD_BYTES,
    MAX_TARGETS,
    OperationalDTO,
    TextBatchRequest,
    TextFields,
    TextTarget,
    bounded_array,
)

# Re-exported for compatibility with existing imports. New code should import
# the shared DTOs and limits from operations.text_batch.
__all__ = [
    "MAX_EXECUTION_SECONDS",
    "MAX_ID_LENGTH",
    "MAX_PAYLOAD_BYTES",
    "MAX_TARGETS",
    "NormalizationObservation",
    "NormalizationRequest",
    "NormalizationResult",
    "OperationalDTO",
    "TextBatchRequest",
    "TextFields",
    "TextTarget",
    "bounded_array",
    "normalize_text",
]


class NormalizationRequest(TextBatchRequest):
    pass


class NormalizationObservation(TextFields):
    input_fingerprint: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    processed: bool
    changed: bool


class NormalizationResult(OperationalDTO):
    results: tuple[NormalizationObservation, ...] = Field(max_length=MAX_TARGETS)
    processed_count: int = Field(ge=0, le=MAX_TARGETS)
    changed_count: int = Field(ge=0, le=MAX_TARGETS)

    @field_validator("results", mode="before")
    @classmethod
    def freeze_results(cls, value: object) -> object:
        return bounded_array(value)

    @model_validator(mode="after")
    def consistent_counts(self) -> Self:
        if len({item.id for item in self.results}) != len(self.results):
            raise ValueError("result ids must be unique")
        if self.processed_count != sum(item.processed for item in self.results):
            raise ValueError("processed_count does not match observations")
        if self.changed_count != sum(item.changed for item in self.results):
            raise ValueError("changed_count does not match observations")
        if any(item.changed and not item.processed for item in self.results):
            raise ValueError("an unprocessed target cannot change")
        return self


def normalize_text(request: NormalizationRequest) -> NormalizationResult:
    """Return observations without mutating the request or deciding obligation state."""
    results = []
    for target in request.targets:
        processed = bool(target.text)
        text = norm_fix(target.text) if target.text else target.text
        results.append(
            NormalizationObservation(
                id=target.id,
                text=text,
                input_fingerprint=target.fingerprint(),
                processed=processed,
                changed=text != target.text,
            )
        )
    return NormalizationResult(
        results=tuple(results),
        processed_count=sum(item.processed for item in results),
        changed_count=sum(item.changed for item in results),
    )
