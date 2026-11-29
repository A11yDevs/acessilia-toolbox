"""Version-1 DTOs and one-pass Docstruct repetition guard, independent of Core state.

The guard cuts a degenerate generation loop (an n-gram repeated ``REPS`` or
more times) down to one copy. Version 1 fixes the parameters of the Acessilia
core's ``rep-guard`` method: no reference sources and no blank-page detection.
It is not idempotent: a second pass can collapse a run the first pass created,
so a caller applies one result once and never guards an accepted result again.
"""

from __future__ import annotations

from typing import Self

from docstruct.fusion.repetition import guard_page
from pydantic import Field, field_validator, model_validator

from acessilia_toolbox.operations.text_normalization import (
    MAX_TARGETS,
    OperationalDTO,
    TextBatchRequest,
    TextFields,
    _bounded_array,
)

#: Fixed in version 1: the core's ``rep-guard`` call (A11yDevs/acessilia#981).
REPS = 5
MAX_N = 12


class RepetitionGuardRequest(TextBatchRequest):
    pass


class RepetitionGuardObservation(TextFields):
    input_fingerprint: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    processed: bool
    tokens_cut: int = Field(ge=0)


class RepetitionGuardResult(OperationalDTO):
    results: tuple[RepetitionGuardObservation, ...] = Field(max_length=MAX_TARGETS)
    processed_count: int = Field(ge=0, le=MAX_TARGETS)
    changed_count: int = Field(ge=0, le=MAX_TARGETS)
    tokens_cut: int = Field(ge=0)

    @field_validator("results", mode="before")
    @classmethod
    def freeze_results(cls, value: object) -> object:
        return _bounded_array(value)

    @model_validator(mode="after")
    def consistent_counts(self) -> Self:
        if len({item.id for item in self.results}) != len(self.results):
            raise ValueError("result ids must be unique")
        if self.processed_count != sum(item.processed for item in self.results):
            raise ValueError("processed_count does not match observations")
        if self.changed_count != sum(bool(item.tokens_cut) for item in self.results):
            raise ValueError("changed_count does not match observations")
        if self.tokens_cut != sum(item.tokens_cut for item in self.results):
            raise ValueError("tokens_cut does not match observations")
        if any(item.tokens_cut and not item.processed for item in self.results):
            raise ValueError("an unprocessed target cannot lose tokens")
        return self


def guard_repetition(request: RepetitionGuardRequest) -> RepetitionGuardResult:
    """Return observations without mutating the request or deciding obligation state."""
    results = []
    for target in request.targets:
        text, cut = target.text, 0
        if target.text:
            text, cut, _ = guard_page(target.text, "", "", reps=REPS, max_n=MAX_N, blank=False)
        results.append(
            RepetitionGuardObservation(
                id=target.id,
                text=text,
                input_fingerprint=target.fingerprint(),
                processed=bool(target.text),
                tokens_cut=cut,
            )
        )
    return RepetitionGuardResult(
        results=tuple(results),
        processed_count=sum(item.processed for item in results),
        changed_count=sum(bool(item.tokens_cut) for item in results),
        tokens_cut=sum(item.tokens_cut for item in results),
    )
