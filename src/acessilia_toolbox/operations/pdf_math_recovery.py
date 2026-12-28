"""Bounded recovery of a PDF/UA whose renderer refuses a formula.

Formulas come from OCR and vision models, and one that LaTeX refuses fails the whole
document. The caller can authorize replacing formulas by their literal text. When the
renderer names the formula a compile error stopped at, the search shows that formula as
text and renders again, so each refused formula costs one render. Otherwise it falls
back to the previous search: it first establishes a file the renderer accepts, then
restores formulas by halves, the largest unresolved group first.

The outcome is always the last file the renderer accepted, together with exactly the
formulas that file shows as text. Moved from the Core's ``pandoc_exporter``, with the
same order and attempt budget; the time limit is new, because the search now runs inside
one request.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal

from acessilia_toolbox.core.errors import ProviderTimeoutError, RenderRejectedError

StopReason = Literal["complete", "attempts", "time"]


@dataclass(frozen=True)
class RecoveredPdf:
    content: bytes
    degraded: frozenset[int]
    attempts: int
    stopped_by: StopReason


class MathRecovery:
    """One search. ``render`` receives the formulas to show as text."""

    def __init__(
        self,
        render: Callable[[frozenset[int]], bytes],
        *,
        total: int,
        suspects: frozenset[int],
        max_attempts: int,
        renders_left_in_time: Callable[[], int],
        initial_refused: frozenset[int] = frozenset(),
    ) -> None:
        self._render = render
        self._total = total
        self._suspects = suspects
        self._max_attempts = max_attempts
        self._renders_left_in_time = renders_left_in_time
        self._everything = frozenset(range(total))
        self._attempts = 0
        self._accepted: tuple[bytes, frozenset[int]] | None = None
        self._refused: set[int] = {index for index in initial_refused if 0 <= index < total}
        self._pending: list[list[int]] = []
        self._failed_formula: int | None = None

    def run(self) -> RecoveredPdf:
        if self._refused:
            if self._follow_culprits():
                self._refine()
        else:
            self._establish()
            self._refine()
        assert self._accepted is not None
        content, degraded = self._accepted
        return RecoveredPdf(content, degraded, self._attempts, self._stop_reason())

    def _room(self) -> int:
        """How many more renders the attempt and the time budgets allow."""
        return min(self._max_attempts - self._attempts, self._renders_left_in_time())

    def _stop_reason(self) -> StopReason:
        if not self._pending:
            return "complete"
        return "attempts" if self._attempts >= self._max_attempts else "time"

    def _try(self, degraded: frozenset[int]) -> bool:
        self._attempts += 1
        try:
            content = self._render(degraded)
        except RenderRejectedError as exc:
            culprit = exc.details.get("formula")
            self._failed_formula = (
                culprit
                if isinstance(culprit, int)
                and not isinstance(culprit, bool)
                and 0 <= culprit < self._total
                else None
            )
            return False
        self._failed_formula = None
        self._accepted = (content, degraded)
        return True

    def _follow_culprits(self) -> bool:
        """Degrade the formulas the renderer names, keeping room for an accepted file.

        Returns whether the remaining untested formulas may be refined: false when the
        last allowed render went to the version with every formula as text before they
        were proven to hold a refused formula.
        """
        while self._accepted is None:
            if self._room() < 1:
                raise ProviderTimeoutError("No time left to recover the PDF/UA.")
            degraded = frozenset(self._refused)
            if degraded == self._everything:
                self._attempts += 1
                self._accepted = (self._render(self._everything), self._everything)
                return True
            if self._room() == 1:
                self._accept_everything()
                # The remaining formulas are untested, so this is not complete.
                self._pending.append(sorted(self._everything - self._refused))
                return False
            if self._try(degraded):
                return True
            culprit = self._failed_formula
            if culprit is not None and culprit not in degraded:
                self._refused.add(culprit)
                continue
            if self._room() < 1:
                raise ProviderTimeoutError("No time left to recover the PDF/UA.")
            self._accept_everything()
            # ``degraded`` was refused, so the remaining formulas hold a culprit.
            self._settle(sorted(self._everything - self._refused))
            return True
        return True

    def _accept_everything(self) -> None:
        self._attempts += 1
        self._accepted = (self._render(self._everything), self._everything)

    def _settle(self, group: list[int]) -> None:
        """Record a group that is known to hold a refused formula."""
        if len(group) == 1:
            self._refused.add(group[0])
        elif group:
            self._pending.append(group)

    def _halves(self) -> tuple[list[int], list[int]]:
        # Formulas without MathML are the likely culprits. The hint is ignored when it
        # covers most of the document, as after an outage of math.convert.
        if 0 < len(self._suspects) <= self._total // 2:
            return sorted(self._everything - self._suspects), sorted(self._suspects)
        middle = self._total // 2
        return list(range(middle)), list(range(middle, self._total))

    def _establish(self) -> None:
        """Get a first accepted file, or raise the renderer's refusal."""
        if self._room() < 1:
            raise ProviderTimeoutError("No time left to recover the PDF/UA.")
        left, right = self._halves()
        probed = 0
        # A single formula has no halves, and the last render is kept for the
        # document without any formula, the one most likely to be accepted.
        if self._total > 1 and self._room() >= 2:
            probed += 1
            if self._try(frozenset(right)):
                self._settle(right)
                return
            if self._room() >= 2:
                probed += 1
                if self._try(frozenset(left)):
                    self._settle(left)
                    return
        if self._room() < 1:
            raise ProviderTimeoutError("No time left to recover the PDF/UA.")
        self._attempts += 1
        self._accepted = (self._render(self._everything), self._everything)
        if probed == 2:
            self._settle(left)
            self._settle(right)
        else:
            self._settle(list(range(self._total)))

    def _refine(self) -> None:
        # Invariant: the accepted file degrades exactly ``refused`` and ``pending``.
        while self._pending and self._room() >= 1:
            position = max(
                range(len(self._pending)),
                key=lambda i: (len(self._pending[i]), -self._pending[i][0]),
            )
            group = self._pending.pop(position)
            middle = len(group) // 2
            left, right = group[:middle], group[middle:]
            others = frozenset(self._refused.union(*self._pending))
            if self._try(others | frozenset(right)):
                self._settle(right)
                continue
            if self._room() < 1:
                self._pending.append(group)
                break
            if self._try(others | frozenset(left)):
                self._settle(left)
                continue
            self._settle(left)
            self._settle(right)


__all__ = ["MathRecovery", "RecoveredPdf", "StopReason"]
