"""Bounded recovery of a PDF/UA whose renderer refuses a formula.

Formulas come from OCR and vision models, and one that LaTeX refuses fails the whole
document. The caller can authorize replacing formulas by their literal text. The search
keeps as many formulas as its budget allows: it first establishes a file the renderer
accepts, then restores formulas by halves, the largest unresolved group first.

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
        diagnosed: frozenset[int] = frozenset(),
        diagnosis_complete: bool | None = None,
    ) -> None:
        self._render = render
        self._total = total
        self._everything = frozenset(range(total))
        self._suspects = suspects
        self._diagnosed = diagnosed if diagnosed <= self._everything else frozenset()
        self._diagnosis_complete = diagnosis_complete
        self._max_attempts = max_attempts
        self._renders_left_in_time = renders_left_in_time
        self._attempts = 0
        self._accepted: tuple[bytes, frozenset[int]] | None = None
        self._last_rejection: str | None = None
        self._refused: set[int] = set()
        self._pending: list[list[int]] = []

    def run(self) -> RecoveredPdf:
        # Start with the usual first group plus the diagnosed formulas. If
        # the diagnosis missed a refusal, this keeps the accepted file from
        # the first probe available while trying the narrower result.
        if self._diagnosis_complete and self._diagnosed and self._room() >= 1:
            if self._diagnosed == self._everything:
                self._attempts += 1
                content = self._render(self._everything)
                self._accepted = (content, self._everything)
                return RecoveredPdf(content, self._everything, self._attempts, "complete")
            if self._try(self._diagnosed):
                assert self._accepted is not None
                content, degraded = self._accepted
                return RecoveredPdf(content, degraded, self._attempts, "complete")
            # A complete diagnostic normally identifies every refusal. If the
            # real render disagrees, spend the remaining budget on safe recovery.
            self._diagnosed = frozenset()

        if self._diagnosed and self._diagnosed < self._everything and self._room() >= 2:
            left, right = self._halves()
            group = frozenset(right) | self._diagnosed
            if self._try(group):
                if group == self._diagnosed:
                    assert self._accepted is not None
                    content, degraded = self._accepted
                    return RecoveredPdf(content, degraded, self._attempts, "complete")
                if (
                    self._diagnosis_complete is None
                    and self._room() >= 1
                    and self._try(self._diagnosed)
                ):
                    assert self._accepted is not None
                    content, degraded = self._accepted
                    return RecoveredPdf(content, degraded, self._attempts, "complete")
                self._refused.update(self._diagnosed)
                extras = sorted(group - self._diagnosed)
                if self._diagnosis_complete is False:
                    self._pending.extend([[index] for index in extras])
                else:
                    self._pending.append(extras)
                self._refine()
                assert self._accepted is not None
                content, degraded = self._accepted
                return RecoveredPdf(content, degraded, self._attempts, self._stop_reason())
            if self._last_rejection == "undefined_command":
                # The union probe failed. Try the opposite half with the known
                # refusals before spending the final slot on an all-text fallback.
                # Retrying `right` cannot help while a diagnosed formula is still math.
                self._refused.update(self._diagnosed)
                self._settle(sorted(frozenset(left) - self._diagnosed))
                left_group = frozenset(left) | self._diagnosed
                left_probed = self._room() >= 2
                if left_probed:
                    if self._try(left_group):
                        self._refine()
                        assert self._accepted is not None
                        content, degraded = self._accepted
                        return RecoveredPdf(
                            content, degraded, self._attempts, self._stop_reason()
                        )
                    if self._last_rejection != "undefined_command":
                        self._refused.clear()
                        self._pending.clear()
                        self._establish()
                        self._refine()
                        assert self._accepted is not None
                        content, degraded = self._accepted
                        return RecoveredPdf(
                            content, degraded, self._attempts, self._stop_reason()
                        )
                if left_probed:
                    self._settle(sorted(frozenset(right) - self._diagnosed))
                else:
                    right_group = sorted(frozenset(right) - self._diagnosed)
                    if right_group:
                        self._pending.append(right_group)
                if self._room() >= 1:
                    self._attempts += 1
                    self._accepted = (self._render(self._everything), self._everything)
                    self._refine()
                    assert self._accepted is not None
                    content, degraded = self._accepted
                    return RecoveredPdf(content, degraded, self._attempts, self._stop_reason())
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
            self._last_rejection = exc.details.get("rejection")
            return False
        self._accepted = (content, degraded)
        self._last_rejection = None
        return True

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
            if len(group) == 1:
                others = frozenset(self._refused.union(*self._pending))
                if not self._try(others):
                    # The accepted file differed only by restoring this formula.
                    # Keep it as text after any renderer rejection.
                    self._refused.add(group[0])
                continue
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
