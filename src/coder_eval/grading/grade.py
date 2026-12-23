"""From a list of criterion results to one :class:`~coder_eval.schema.records.grade.Grade`.

The weighted score over the gating criteria, the gate that turns it into a verdict, and the
positional diagnostics vector a terminally failed run gets instead of a scored criteria list.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime

from coder_eval.grading.checkers import result
from coder_eval.schema.inputs.criteria import BaseSuccessCriterion
from coder_eval.schema.inputs.limits import DEFAULT_STOP_EARLY_GATE_THRESHOLD
from coder_eval.schema.records.common import Measured, Score, Unmeasured
from coder_eval.schema.records.execution import ExecutionRecord
from coder_eval.schema.records.grade import CriterionResult, Gate, Grade, Grader, Integrity, is_unrunnable
from coder_eval.schema.status import EXECUTION_FACT_OUTCOMES


NOT_POST_FAILURE_REASON = "the criterion is not a deterministic, read-only artifact check"
"""Why a criterion has no diagnostic result after a terminal agent failure."""

REFERENCE_COMPARISON = "reference_comparison"
"""The criterion type whose score is carried onto the row as ``reference_similarity``."""


def weighted_score(results: Sequence[CriterionResult]) -> Score:
    """The weight-weighted mean over the gating results that measured something or could not run.

    An unrunnable result (:func:`is_unrunnable`) counts 0.0; its own score stays ``Unmeasured``.
    A ``not_evaluated`` result is left out. ``Unmeasured`` when no gating result measured or
    failed to run — never a zero, which would read as a measured failure (R04). A gating result
    carries a positive weight (`CriterionResult` holds it), so a non-empty mean never divides by
    zero.
    """
    return _weighted_mean(
        [
            (r.weight, r.score.value if isinstance(r.score, Measured) else 0.0)
            for r in results
            if r.gating and (isinstance(r.score, Measured) or is_unrunnable(r))
        ]
    )


def _weighted_mean(pairs: Sequence[tuple[float, float]]) -> Score:
    """The weight-weighted mean of ``(weight, value)`` pairs, or ``Unmeasured`` when there are none."""
    if not pairs:
        return Unmeasured()
    total_weight = sum(weight for weight, _ in pairs)
    return Measured(value=sum(weight * value for weight, value in pairs) / total_weight)


def _binarised_score(results: Sequence[CriterionResult]) -> Score:
    """The weighted share of the decided gating results that passed their own ``pass_threshold``.

    Each result counts 1.0 when it passed and 0.0 otherwise, before it is weighted. Thus a
    ``gate_threshold`` of 1.0 is exactly "every armed criterion passed", and a fractional score
    cannot clear a gate that its own criterion failed. A result is decided when ``passed`` is not
    ``None``: an unrunnable criterion counts as failed. ``Unmeasured`` when no result was decided
    (R04).
    """
    return _weighted_mean([(r.weight, 1.0 if r.passed else 0.0) for r in results if r.gating and r.passed is not None])


def select_gate(
    execution: ExecutionRecord | None,
    criteria: Sequence[BaseSuccessCriterion],
    results: Sequence[CriterionResult],
) -> Gate:
    """The gate the legacy projection already describes: armed when the run stopped early.

    ``kind="armed"`` weighs only the criteria that armed the monitor and compares the weighted
    share of them that passed against the threshold that stop ran under; ``kind="all"`` asks
    whether every gating criterion that produced a verdict passed. Both gates leave out a
    ``not_evaluated`` result (a disabled judge, the placeholder after a terminal agent failure),
    and both count an ``unrunnable`` result (a trajectory criterion graded without a trajectory)
    as failed. Both fail closed when nothing was decided: a row earns its PASS.

    Raises:
        ValueError: ``results`` and ``criteria`` are not the same length.
    """
    if len(results) != len(criteria):
        raise ValueError(
            f"a gate needs one result per criterion, positionally: got {len(results)} for {len(criteria)} criteria"
        )
    early_stop = execution.early_stop if execution is not None else None
    if early_stop is not None:
        armed = [res for criterion, res in zip(criteria, results, strict=True) if criterion.is_stop_armed]
        threshold = early_stop.gate_threshold or DEFAULT_STOP_EARLY_GATE_THRESHOLD
        score = _binarised_score(armed)
        passed = isinstance(score, Measured) and score.value >= threshold
        return Gate(kind="armed", passed=passed, threshold=threshold)
    decided = [res.passed for res in results if res.gating and res.passed is not None]
    return Gate(kind="all", passed=bool(decided) and all(decided), threshold=DEFAULT_STOP_EARLY_GATE_THRESHOLD)


def not_evaluated(criterion: BaseSuccessCriterion, reason: str) -> CriterionResult:
    """The placeholder a criterion gets when a terminal agent failure stopped it from running."""
    return result(
        criterion,
        score=None,
        passed=None,
        status="not_evaluated",
        details=f"Not evaluated after terminal agent failure: {reason}.",
    )


def diagnostics_for(criteria: Sequence[BaseSuccessCriterion]) -> list[tuple[int, BaseSuccessCriterion]]:
    """The positions whose criterion runs after a failure (`BaseSuccessCriterion.runs_after_failure`).

    Only those run after an execution fact that outranks any verdict (`schema.status`) — which
    excludes the judges and every command the task author did not declare `read_only`.
    """
    return [(index, c) for index, c in enumerate(criteria) if c.runs_after_failure()]


def weave_diagnostics(
    criteria: Sequence[BaseSuccessCriterion], checked: Sequence[CriterionResult]
) -> list[CriterionResult]:
    """One entry per criterion: the diagnostic result where one ran, a placeholder elsewhere.

    ``checked`` is positionally aligned with :func:`diagnostics_for`'s selection.

    Raises:
        ValueError: ``checked`` does not have one result per runnable criterion.
    """
    runnable = diagnostics_for(criteria)
    if len(checked) != len(runnable):
        raise ValueError(f"post-failure grading returned {len(checked)} results for {len(runnable)} criteria")
    by_position = dict(zip((index for index, _ in runnable), checked, strict=True))
    return [
        by_position[index] if index in by_position else not_evaluated(criterion, NOT_POST_FAILURE_REASON)
        for index, criterion in enumerate(criteria)
    ]


def reference_similarity(results: Sequence[CriterionResult]) -> Score:
    """The first ``reference_comparison`` score, which the row carries beside the verdict."""
    for res in results:
        if res.type == REFERENCE_COMPARISON:
            return res.score
    return Unmeasured()


def build_grade(
    *,
    criteria: Sequence[BaseSuccessCriterion],
    results: Sequence[CriterionResult],
    execution: ExecutionRecord | None,
    grader: Grader,
    graded_at: datetime,
    integrity: Integrity | None = None,
    duration_ms: float | None = None,
) -> Grade:
    """Fold the criterion results into the record the store appends.

    After an execution fact — the outcomes `schema.status` says outrank any verdict, a failure or a
    dialog that ended before the first turn — the results are diagnostics: they land in
    ``diagnostics``, ``criteria`` stays empty and the gate has nothing to weigh, so the verdict is
    ``FAIL``. A capped or early-stopped run is not an execution fact: it is graded normally, and
    its armed gate is what decides it.

    ``results`` is positional with ``criteria`` in both cases. After a terminal failure the caller
    runs only :func:`diagnostics_for`'s subset — a judge must not be paid for after a crash — and
    passes what :func:`weave_diagnostics` made of it, which is why a short list is refused here
    rather than silently misaligning the vector a reader indexes by.

    Raises:
        ValueError: ``results`` and ``criteria`` are not the same length.
    """
    if len(results) != len(criteria):
        raise ValueError(
            f"a grade needs one result per criterion, positionally: got {len(results)} for "
            + f"{len(criteria)} criteria. After a terminal failure, weave the diagnostics first."
        )
    diagnostic = execution is not None and execution.outcome in EXECUTION_FACT_OUTCOMES
    scored: Sequence[CriterionResult] = [] if diagnostic else results
    gate = select_gate(execution, [] if diagnostic else criteria, scored)
    return Grade(
        graded_at=graded_at,
        duration_ms=duration_ms,
        grader=grader,
        integrity=integrity,
        criteria=list(scored),
        weighted_score=weighted_score(scored),
        gate=gate,
        verdict="PASS" if gate.passed else "FAIL",
        diagnostics=list(results) if diagnostic else [],
        reference_similarity=reference_similarity(scored),
    )
