"""The one place an outcome and a verdict become a status (arch#status-derived-never-stored).

Status is derived, never stored: an execution fact outranks grading, because a detached grade
re-runs the criteria over a trajectory it did not produce and must never launder a run that
crashed, timed out or blew a budget into a pass. Both tables are total over their key sets and
assert it at import, so a new :class:`~coder_eval.schema.records.common.Outcome` or
:class:`FinalStatus` member fails the build until it is classified.
"""

from __future__ import annotations

from collections.abc import Sequence
from enum import StrEnum
from typing import Final, Literal, get_args

from coder_eval.schema.records.common import INFRA_BOUNDARIES, FailureBoundary, Outcome
from coder_eval.schema.records.execution import ExecutionRecord
from coder_eval.schema.records.grade import Grade


class FinalStatus(StrEnum):
    """What a replicate is reported as (the 0.12.7 ``final_status``). The closed set every surface reads."""

    SUCCESS = "SUCCESS"
    FAILURE = "FAILURE"
    ERROR = "ERROR"
    BUILD_FAILED = "BUILD_FAILED"
    TIMEOUT = "TIMEOUT"
    TOOL_CALLS_EXHAUSTED = "TOOL_CALLS_EXHAUSTED"
    MODEL_TURNS_EXHAUSTED = "MODEL_TURNS_EXHAUSTED"
    TOKEN_BUDGET_EXCEEDED = "TOKEN_BUDGET_EXCEEDED"  # noqa: S105 — a budget name, not a credential
    COST_BUDGET_EXCEEDED = "COST_BUDGET_EXCEEDED"
    NOT_GRADED = "NOT_GRADED"


ReportBucket = Literal["succeeded", "failed", "error", "infra_error", "ungraded"]
"""The five reporting buckets. ``ungraded`` and ``infra_error`` leave both sides of every rate."""

UNMEASURED_BUCKETS: Final[frozenset[ReportBucket]] = frozenset({"ungraded", "infra_error"})
"""The buckets that carry no verdict: every rate, experiment score and suite aggregate leaves them out."""

ERROR_BUCKETS: Final[frozenset[ReportBucket]] = frozenset({"error", "infra_error"})
"""The buckets of a row whose agent or infrastructure failed: their end line is a WARNING; the end of the run
prints their tip."""

FAILED_BUCKETS: Final[frozenset[ReportBucket]] = frozenset({"failed", "error"})
"""The buckets of a failing verdict or a terminal agent failure; a suite counts such a row with no results as 0.0."""

_SUCCEEDED_BUCKETS: Final[frozenset[ReportBucket]] = frozenset({"succeeded"})

assert sorted(get_args(ReportBucket)) == sorted([*UNMEASURED_BUCKETS, *FAILED_BUCKETS, *_SUCCEEDED_BUCKETS]), (  # noqa: S101 — a partition, checked at import
    "The bucket sets do not partition ReportBucket"
)


_EXECUTION_FACT_STATUS: dict[Outcome, FinalStatus] = {
    Outcome.CRASHED: FinalStatus.ERROR,
    Outcome.TIMEOUT: FinalStatus.TIMEOUT,
    Outcome.BUILD_FAILED: FinalStatus.BUILD_FAILED,
    Outcome.TOKEN_BUDGET: FinalStatus.TOKEN_BUDGET_EXCEEDED,
    Outcome.COST_BUDGET: FinalStatus.COST_BUDGET_EXCEEDED,
    Outcome.ENDED_BEFORE_FIRST_TURN: FinalStatus.NOT_GRADED,
    Outcome.REFUSED: FinalStatus.ERROR,
}
"""Outcomes that describe the agent phase. They outrank any verdict."""

EXECUTION_FACT_OUTCOMES: frozenset[Outcome] = frozenset(_EXECUTION_FACT_STATUS)
"""The agent phase ended in a way no verdict can change: a crash, a timeout, a budget, a build, a
plan refusal, or a dialog that ended before the agent's first turn.

The one definition of "an execution fact that decides the status: no verdict is graded".
`grading.grade.build_grade` reads it to decide that a criterion result is a diagnostic rather than
a score, so the two cannot disagree about which run still earns a verdict.
"""

_CAP_STATUS: dict[Outcome, FinalStatus] = {
    Outcome.TOOL_CALL_CAP: FinalStatus.TOOL_CALLS_EXHAUSTED,
    Outcome.MODEL_TURN_CAP: FinalStatus.MODEL_TURNS_EXHAUSTED,
}
"""Outcomes subordinate to the verdict: they refine a FAIL and are overridden by a PASS."""

_VERDICT_LED_OUTCOMES: frozenset[Outcome] = frozenset({Outcome.COMPLETED, Outcome.STOPPED_EARLY})
"""Outcomes that say nothing about the verdict."""

assert set(_EXECUTION_FACT_STATUS) | set(_CAP_STATUS) | _VERDICT_LED_OUTCOMES == set(Outcome), (  # noqa: S101 — totality, checked at import
    "Unclassified Outcome member"
)

_STATUS_BUCKETS: dict[FinalStatus, ReportBucket] = {
    FinalStatus.SUCCESS: "succeeded",
    FinalStatus.FAILURE: "failed",
    FinalStatus.ERROR: "error",
    FinalStatus.BUILD_FAILED: "error",
    FinalStatus.TIMEOUT: "failed",
    FinalStatus.TOOL_CALLS_EXHAUSTED: "failed",
    FinalStatus.MODEL_TURNS_EXHAUSTED: "failed",
    FinalStatus.TOKEN_BUDGET_EXCEEDED: "failed",
    FinalStatus.COST_BUDGET_EXCEEDED: "failed",
    FinalStatus.NOT_GRADED: "ungraded",
}

assert set(_STATUS_BUCKETS) == set(FinalStatus), "Missing report bucket for a FinalStatus member"  # noqa: S101 — totality, checked at import


def status(execution: ExecutionRecord, grades: Sequence[Grade]) -> FinalStatus:
    """The replicate's status. The last grade is the current verdict; earlier ones are history."""
    execution_fact = _EXECUTION_FACT_STATUS.get(execution.outcome)
    if execution_fact is not None:
        return execution_fact
    if not grades:
        return FinalStatus.NOT_GRADED
    if grades[-1].verdict == "PASS":
        return FinalStatus.SUCCESS
    return _CAP_STATUS.get(execution.outcome, FinalStatus.FAILURE)


def report_bucket(value: FinalStatus, *, boundary: FailureBoundary | None) -> ReportBucket:
    """Which reporting bucket a row falls in: its status's, except that an error on provider,
    sandbox or framework infrastructure is ``infra_error``. Only ``error`` moves,
    so a boundary can never take a verdict out of a rate."""
    bucket = _STATUS_BUCKETS[value]
    return "infra_error" if bucket == "error" and boundary in INFRA_BOUNDARIES else bucket
