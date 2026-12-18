"""``execution.json`` folded from the runner's own lines (arch#execution-json).

A pure function over the ``src: runner`` lines of one replicate plus what the runner knows and
no line carries. It never reads a harness line: the trajectory is folded from those, and the two
derived records come from one pass over one file.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime

from coder_eval.kernel.errors import execution_error
from coder_eval.kernel.timing import elapsed_ms
from coder_eval.schema.records.common import Cost, FailureBoundary, Outcome, Usage
from coder_eval.schema.records.execution import (
    CommandResult,
    EarlyStopInfo,
    EnvironmentInfo,
    ExecutionRecord,
    Identity,
    PhaseTiming,
    PlanRef,
)
from coder_eval.schema.records.extension import HarnessInfo
from coder_eval.schema.records.stream import (
    EarlyStopFired,
    OutcomeEvent,
    Phase,
    PhaseEnded,
    PhaseStarted,
    RunnerEvent,
    RunnerLine,
)


TORN_STREAM_REASON = "the stream ended without an outcome event"
"""What a replicate whose runner never closed the stream is recorded as."""

_SETUP_PHASES: tuple[Phase, ...] = ("build", "pre_run")
_AGENT_PHASES: tuple[Phase, ...] = ("turns",)
_TEARDOWN_PHASES: tuple[Phase, ...] = ("post_run",)


def fold_execution(
    lines: Iterable[RunnerLine],
    *,
    identity: Identity,
    plan_ref: PlanRef,
    environment: EnvironmentInfo,
    harness: HarnessInfo,
    usage: Usage,
    cost: Cost,
    log_tail: str | None = None,
) -> ExecutionRecord:
    """The execution record these runner lines describe.

    ``usage`` and ``cost`` come from the trajectory, which is the one place tokens are counted.
    A ``TIMEOUT`` outcome makes that cost a floor (`execution_cost`). A stream with no ``outcome``
    line folds ``CRASHED``: the runner died before it could say how the phase ended, and a record
    that guessed ``COMPLETED`` would launder that.
    """
    ordered = list(lines)
    final = _last(ordered, OutcomeEvent)
    started_at = ordered[0].t if ordered else None
    ended_at = final.t if final is not None else (ordered[-1].t if ordered else None)
    outcome = final.outcome if final is not None else Outcome.CRASHED
    return ExecutionRecord(
        identity=identity,
        plan_ref=plan_ref,
        outcome=outcome,
        error=final.error
        if final is not None
        else execution_error(outcome=Outcome.CRASHED, message=TORN_STREAM_REASON, boundary=FailureBoundary.FRAMEWORK),
        log_tail=log_tail,
        started_at=started_at,
        ended_at=ended_at,
        timing=_timing(ordered, started_at, ended_at),
        environment=environment,
        harness=harness,
        pre_run=_commands(ordered, _SETUP_PHASES),
        post_run=_commands(ordered, _TEARDOWN_PHASES),
        early_stop=_last_info(ordered),
        dialog=final.dialog if final is not None else None,
        workspace=final.workspace if final is not None else None,
        model_turns=final.model_turns if final is not None else None,
        usage=usage,
        cost=execution_cost(cost, outcome),
    )


def execution_cost(cost: Cost, outcome: Outcome) -> Cost:
    """The cost an execution of ``outcome`` records: a floor on ``TIMEOUT``, else ``cost`` itself.

    The kill lost an in-flight generation that no price holds. Every path that puts a
    trajectory's cost on an execution goes through this function.
    """
    return cost.model_copy(update={"complete": False}) if outcome is Outcome.TIMEOUT else cost


def _timing(lines: list[RunnerLine], started_at: datetime | None, ended_at: datetime | None) -> PhaseTiming:
    """Each bucket is its phases' durations added; a phase with no end is unmeasured."""
    return PhaseTiming(
        setup_ms=_phases_ms(lines, _SETUP_PHASES),
        agent_ms=_phases_ms(lines, _AGENT_PHASES),
        teardown_ms=_phases_ms(lines, _TEARDOWN_PHASES),
        total_ms=max(0.0, elapsed_ms(started_at, ended_at)) if started_at and ended_at else None,
    )


def _phases_ms(lines: list[RunnerLine], phases: tuple[Phase, ...]) -> float | None:
    """The wall clock these phases took, over every bracket of them. ``None`` when none closed."""
    opens: dict[Phase, datetime] = {}
    total: float | None = None
    for line in lines:
        if isinstance(line, PhaseStarted) and line.phase in phases:
            opens[line.phase] = line.t
        elif isinstance(line, PhaseEnded) and line.phase in phases and line.phase in opens:
            total = (total or 0.0) + max(0.0, elapsed_ms(opens.pop(line.phase), line.t))
    return total


def _commands(lines: list[RunnerLine], phases: tuple[Phase, ...]) -> list[CommandResult]:
    """The results the matching ``phase_ended`` lines carried, in the order the phases closed.

    ``pre_run`` runs inside the workspace build, so its results close on either setup phase.
    """
    return [
        command for line in lines if isinstance(line, PhaseEnded) and line.phase in phases for command in line.commands
    ]


def _last_info(lines: list[RunnerLine]) -> EarlyStopInfo | None:
    fired = _last(lines, EarlyStopFired)
    return fired.info if fired is not None else None


def _last[T: RunnerEvent](lines: list[RunnerLine], kind: type[T]) -> T | None:
    return next((line for line in reversed(lines) if isinstance(line, kind)), None)
