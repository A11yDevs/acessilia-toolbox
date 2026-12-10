"""Measure the cost of docstruct's ``collapse`` as used by visual context.

``document.visual.context@1`` bounds the characters given to
:func:`docstruct.fusion.repetition.collapse` (``MAX_COLLAPSE_INPUT_CHARS``)
because the call cannot be interrupted. This script measures the shape that
costs most so the bound can be derived from data instead of estimated.

Method: each sample wraps one ``collapse`` call in a single ``(process_time,
perf_counter)`` interval, with ``refs`` built exactly as
``acessilia_toolbox.operations.visual_context`` builds them, so the wall clock of
a sample always covers its own CPU time. Rows are interleaved round by round, so
every row meets the same host conditions; the table then reports the fastest and
the slowest sample of each row, and the ratio between them is the spread of this
host over the run.

The expensive shape is the one the collapse cannot cut: the description repeats a
token that one source list repeats at least as often, in one-character tokens on
both sides, with the description taking two thirds of the characters.

Run from the repository root::

    python scripts/measure_collapse_cost.py

Times depend on the host and on what else it is running. Read the result as the
ratio between the 30 s budget and the measured CPU time, not as an absolute
value.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from dataclasses import dataclass
from pathlib import Path

from docstruct.fusion.repetition import collapse, token_norm

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from acessilia_toolbox.operations.visual_context import (
    COLLAPSE_MAX_N,
    COLLAPSE_REPS,
    MAX_COLLAPSE_INPUT_CHARS,
)

#: Share of the character budget given to the description in the worst shape.
WORST_SHARE = 2 / 3
#: Clock resolution allowance: below this the two clocks are the same reading.
CLOCK_TOLERANCE = 0.005
#: Below this the two clocks are the same reading and the ratio is not reported.
MEANINGFUL = 0.05


@dataclass(frozen=True)
class Spec:
    """One row: a total character budget and how it is split."""

    label: str
    total: int
    split: str
    refs_from: str
    description: str
    scene: list[str]
    surrounding: list[str]


def tokens(characters: int) -> str:
    """The most tokens a description can hold in ``characters`` characters."""
    return "a " * (characters // 2)


def entries(count: int) -> list[str]:
    """The most source tokens a character count can hold: one per entry."""
    return ["a"] * count


def sample(spec: Spec) -> dict[str, float]:
    """One paired wall clock and CPU measurement of a single collapse call."""
    refs = [
        token_norm(" ".join(spec.scene)).split(),
        token_norm(" ".join(spec.surrounding)).split(),
    ]
    cpu_start = time.process_time()
    wall_start = time.perf_counter()
    _, cut = collapse(spec.description, refs, COLLAPSE_REPS, COLLAPSE_MAX_N)
    wall = time.perf_counter() - wall_start
    cpu = time.process_time() - cpu_start
    # Both clocks are read around the same call, so the wall clock covers the CPU
    # time. They differ in resolution, so a call of a few milliseconds can show a
    # few microseconds more CPU than wall; anything larger means the interval was
    # measured wrong.
    if wall + CLOCK_TOLERANCE < cpu:  # pragma: no cover - measurement defect
        raise AssertionError("wall clock below its own CPU time")
    return {"wall": round(wall, 3), "cpu": round(cpu, 3), "cut": float(cut)}


def specs() -> list[Spec]:
    """The published rows: the worst shape at each level, then why it is the worst."""
    built: list[Spec] = []
    for total in (4_000, 5_000, 6_000, 7_000, 8_000):
        characters = int(total * WORST_SHARE)
        description = tokens(characters)
        built.append(
            Spec(
                f"worst shape at {total}",
                total,
                f"description {len(description)} chars, {total - len(description)}"
                " one-character source entries",
                "scene_text",
                description,
                entries(total - len(description)),
                [],
            )
        )
    # Shares of the same 6,000 characters: the two-thirds split is the maximum.
    for share in (1 / 3, 1 / 2):
        characters = int(6_000 * share)
        description = tokens(characters)
        built.append(
            Spec(
                f"share {share:.2f} of 6000",
                6_000,
                f"description {len(description)} chars, {6_000 - len(description)}"
                " one-character source entries",
                "scene_text",
                description,
                entries(6_000 - len(description)),
                [],
            )
        )
    # The same 6,000 characters with the sources in surrounding_text instead.
    description = tokens(int(6_000 * WORST_SHARE))
    built.append(
        Spec(
            "worst shape, refs in surrounding_text",
            6_000,
            f"description {len(description)} chars, {6_000 - len(description)}"
            " one-character source entries",
            "surrounding_text",
            description,
            [],
            entries(6_000 - len(description)),
        )
    )
    # The same 6,000 characters with the sources split between both fields.
    source = 6_000 - len(description)
    built.append(
        Spec(
            "worst shape, refs split between both",
            6_000,
            f"description {len(description)} chars, {source} one-character source entries",
            "scene_text + surrounding_text",
            description,
            entries(source // 2),
            entries(source - source // 2),
        )
    )
    # The same 6,000 characters in eight-character words: a quarter of the tokens,
    # and the source repeats the same word so the collapse cannot cut either.
    words = "palavra " * (3_000 // 8)
    built.append(
        Spec(
            "eight-character words, half each",
            6_000,
            f"description {len(words) - 1} chars, one source entry of {len(words) - 1}",
            "scene_text",
            words,
            [words],
            [],
        )
    )
    return built


def measure(runs: int) -> dict[str, list[dict[str, float]]]:
    """Interleave every row so the host conditions are the same for all of them."""
    collected = {spec.label: [] for spec in specs()}
    for _ in range(runs):
        for spec in specs():
            collected[spec.label].append(sample(spec))
    return collected


def report(runs: int, limit: int) -> None:
    collected = measure(runs)
    print(f"MAX_COLLAPSE_INPUT_CHARS={limit} docstruct collapse cost, paired wall and CPU\n")
    header = f"{'row':<38} {'total':>6} {'split':<62} {'refs':<30} {'cpu':>13} {'wall':>13}"
    print(header)
    for spec in specs():
        samples = sorted(collected[spec.label], key=lambda one: one["cpu"])
        fastest, slowest = samples[0], samples[-1]
        cpu = f"{fastest['cpu']:.2f} / {slowest['cpu']:.2f}"
        wall = f"{fastest['wall']:.2f} / {slowest['wall']:.2f}"
        if slowest["cpu"] < MEANINGFUL:
            cpu = wall = "<0.005"
        print(
            f"{spec.label:<38} {spec.total:>6} {spec.split:<62} {spec.refs_from:<30}"
            f" {cpu:>13} {wall:>13}"
        )
    ratios = [
        one["wall"] / one["cpu"]
        for samples in collected.values()
        for one in samples
        if one["cpu"] >= MEANINGFUL
    ]
    spreads = [
        sorted(samples, key=lambda one: one["cpu"])[-1]["cpu"]
        / sorted(samples, key=lambda one: one["cpu"])[0]["cpu"]
        for samples in collected.values()
    ]
    print("\ncpu and wall are the fastest and the slowest sample of each row, from one run")
    print(
        f"wall clock over CPU time, samples above {MEANINGFUL} s:"
        f" {min(ratios):.2f} to {max(ratios):.2f}"
    )
    print(f"slowest over fastest sample, per row: {min(spreads):.2f} to {max(spreads):.2f}")
    print(f"load average: {os.getloadavg()[0]:.2f}")
    print("use --json to print the samples")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runs", type=int, default=2, help="interleaved rounds (default 2)")
    parser.add_argument("--json", action="store_true", help="print the samples as JSON")
    args = parser.parse_args()
    if args.json:
        print(json.dumps(measure(args.runs), indent=1))
        return
    report(args.runs, MAX_COLLAPSE_INPUT_CHARS)


if __name__ == "__main__":
    main()
