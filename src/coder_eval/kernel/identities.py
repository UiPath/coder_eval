"""The two identities every stored trajectory holds (arch#trajectory-json-atif-coder).

**Identity 1, tokens.** A turn's usage is its steps' deltas plus the reconciliation residual,
and the root usage is the turns'. If the two disagree the record claims two different bills for
one run.

Identity 1 checks a stored record, not the fold that produced it: the reducer computes a turn's
residual from the same two numbers this compares, so what it just built holds by construction.

A turn's split by model, when it has one, adds up to the turn's usage.

**Identity 2, wall clock.** head + generation + tool + tail is the turn's own duration. If the
four buckets sum under the turn, some interval is booked nowhere; over it, one is booked twice.
"""

from __future__ import annotations

import math

from coder_eval.schema.records import views
from coder_eval.schema.records.atif import Trajectory
from coder_eval.schema.records.common import PRICED_BUCKETS, Reconciliation, Timing, Usage, sum_usage
from coder_eval.schema.records.extension import TurnEntry, agent_extension


TOLERANCE_MS = 1e-6
"""How far the four buckets may sit from the turn they tile. Floating-point noise, nothing more."""


def check_identities(trajectory: Trajectory) -> list[str]:
    """Every way this trajectory's own numbers disagree with each other. Empty when they do not."""
    extension = views.trajectory_extension(trajectory)
    if extension is None:
        return ["the trajectory carries no coder_eval extension, so nothing states its totals"]
    problems: list[str] = []
    for entry in extension.turns:
        problems += _turn_tokens(trajectory, entry)
        problems += _turn_models(entry)
        problems += _turn_clock(entry)
    problems += _root_tokens(extension.usage, extension.turns)
    return problems


def _turn_tokens(trajectory: Trajectory, entry: TurnEntry) -> list[str]:
    """A turn's usage is its steps' deltas, on every thread, plus its residual."""
    deltas = [
        extension.usage
        for step in views.agent_steps(trajectory, entry.turn, entry.attempt)
        if (extension := agent_extension(step)) is not None
    ]
    return _compare(f"turn {entry.turn} attempt {entry.attempt}", entry.usage, sum_usage(*deltas), entry.reconciliation)


def _turn_models(entry: TurnEntry) -> list[str]:
    """A turn's split by model adds up to its usage."""
    if entry.by_model is None:
        return []
    summed = sum_usage(*[spend.usage for spend in entry.by_model.values()])
    return _compare(f"turn {entry.turn} attempt {entry.attempt} by model", entry.usage, summed, None)


def _root_tokens(total: Usage, turns: list[TurnEntry]) -> list[str]:
    """The root total is its turns' totals, with no residual of its own.

    Each turn's usage is already the authoritative figure for that turn, so the root residual is
    the sum of the per-turn ones — a record of what went unattributed, not a second addend.
    """
    return _compare("the trajectory", total, sum_usage(*[entry.usage for entry in turns]), None)


def _compare(where: str, total: Usage, parts: Usage, residual: Reconciliation | None) -> list[str]:
    problems: list[str] = []
    for bucket in PRICED_BUCKETS:
        reported: int | None = getattr(total, bucket)
        if reported is None:
            continue
        summed: int = getattr(parts, bucket) or 0
        booked = summed + (getattr(residual, bucket) if residual is not None else 0)
        if booked != reported:
            problems.append(
                f"{where}: {bucket} reports {reported} but its parts book {booked} "
                + f"({summed} summed plus {booked - summed} reconciled). "
                + "The token identity says a total is exactly what its parts plus the residual add to."
            )
    return problems


def _turn_clock(entry: TurnEntry) -> list[str]:
    """The four buckets tile the turn, once a generation was measured at all."""
    timing = entry.timing
    if timing.generation_ms is None:
        return _bounded_by_the_turn(entry, timing)
    if timing.head_ms is None or timing.tail_ms is None or entry.duration_ms is None:
        return [
            f"turn {entry.turn} attempt {entry.attempt}: generation is measured "
            + f"({timing.generation_ms:.4f} ms) but head, tail or the turn's own duration is not, "
            + "so the four buckets cannot be checked against the turn they tile."
        ]
    booked = timing.head_ms + timing.generation_ms + (timing.tool_ms or 0.0) + timing.tail_ms
    if math.isclose(booked, entry.duration_ms, abs_tol=TOLERANCE_MS):
        return []
    return [
        f"turn {entry.turn} attempt {entry.attempt}: the four buckets sum to {booked:.4f} ms "
        + f"against a {entry.duration_ms:.4f} ms turn (off by {booked - entry.duration_ms:+.4f} ms). "
        + "A sum UNDER the turn means some interval is booked nowhere; a sum OVER it means one is "
        + "booked twice."
    ]


def _bounded_by_the_turn(entry: TurnEntry, timing: Timing) -> list[str]:
    """With no generation measured the four cannot tile, but they still cannot overflow the turn.

    Unmeasured generation is exactly where a harness's own stamps are least trustworthy, so the
    weaker rule matters most there: whatever was measured has to fit inside the wall clock the
    kernel timed, or some interval is booked twice.
    """
    measured = [bucket for bucket in (timing.head_ms, timing.tool_ms, timing.tail_ms) if bucket is not None]
    if not measured or entry.duration_ms is None:
        return []
    booked = sum(measured)
    if booked <= entry.duration_ms + TOLERANCE_MS:
        return []
    return [
        f"turn {entry.turn} attempt {entry.attempt}: no generation was measured, but the buckets "
        + f"that were sum to {booked:.4f} ms inside a {entry.duration_ms:.4f} ms turn. "
        + "A bucket cannot outlast the turn it belongs to, so one interval is booked twice."
    ]
