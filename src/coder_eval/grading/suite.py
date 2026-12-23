"""A suite's across-row verdict: one aggregate per criterion, gated by its ``suite_thresholds``.

`aggregate` is the stats every criterion gets for free; `overlay_classification_metrics`
adds accuracy, per-label precision/recall/F1 and the confusion cells for a criterion whose rows
carry a `ClassificationDetail`; `grade_suite` slices the rows by criterion position and gates;
`with_verdicts` attaches each (variant, suite) verdict and the experiment statistics to the tallies,
and `for_variant` narrows an index that holds them to one variant;
`gate_verdict` is the one gate verdict every surface reads.

Rationale: docs/adr/0015-tallies-suites-and-experiments.md#suite-mean-counts-measured
"""

from __future__ import annotations

import logging
import statistics
from collections import defaultdict
from collections.abc import Mapping, Sequence
from typing import Literal

from coder_eval.grading.checkers import scored_zero
from coder_eval.grading.classification import expected_label_of
from coder_eval.grading.experiment import experiment_statistics
from coder_eval.schema.inputs.criteria.base import BaseSuccessCriterion
from coder_eval.schema.inputs.criteria.files import SENTINEL_NONE
from coder_eval.schema.records.common import Measured, ReplicateKey, Unmeasured
from coder_eval.schema.records.grade import ClassificationDetail, CriterionResult, Grade, is_unrunnable
from coder_eval.schema.records.index import RowSummary, RunIndex, Tallies, Tally
from coder_eval.schema.records.plan import Plan
from coder_eval.schema.records.suite import (
    ClassLabelStats,
    ConfusionEntry,
    CriterionAggregate,
    SuiteVerdict,
    ThresholdCheck,
)
from coder_eval.schema.records.tally import tallies, unmeasured_set, variant_suite_key
from coder_eval.schema.status import FAILED_BUCKETS, UNMEASURED_BUCKETS


logger = logging.getLogger(__name__)

MISSING_AGGREGATE = "Criterion checker did not produce an aggregate, so thresholds cannot be evaluated."

FAILED_ROW_DETAILS = "the row ended in a terminal agent failure"

NO_MEASURED_ROW = "0 measured rows"
"""Why a gated suite that measured nothing has no pass/fail verdict."""


def aggregate(criterion: BaseSuccessCriterion, per_row: Sequence[CriterionResult]) -> CriterionAggregate | None:
    """The basic stats over the rows' measured scores; ``None`` when no row measured one.

    ``count``, ``mean``, ``median``, ``std`` (population), ``min`` and ``max``: every criterion
    gets a thresholdable floor. A row whose score is unmeasured contributes nothing.
    """
    scores = [result.score.value for result in per_row if isinstance(result.score, Measured)]
    if not scores:
        return None
    base = CriterionAggregate(
        criterion_type=criterion.type,
        description=criterion.description,
        metrics={
            "count": float(len(scores)),
            "mean": statistics.fmean(scores),
            "median": statistics.median(scores),
            "std": statistics.pstdev(scores) if len(scores) > 1 else 0.0,
            "min": min(scores),
            "max": max(scores),
        },
        passed=True,
    )
    return overlay_classification_metrics(base, per_row)


def overlay_classification_metrics(base: CriterionAggregate, per_row: Sequence[CriterionResult]) -> CriterionAggregate:
    """Accuracy, macro/weighted/micro F1, per-label precision/recall/F1 and the confusion cells.

    Read from the rows carrying a `ClassificationDetail`; ``base`` comes back unchanged when none
    does. Precision, recall and F1 are 0.0 where their denominator is 0.
    """
    pairs = [
        (result.detail.expected_label, result.detail.observed_label)
        for result in per_row
        if isinstance(result.detail, ClassificationDetail)
    ]
    if not pairs:
        return base
    metrics = dict(base.metrics)
    per_label: list[ClassLabelStats] = []
    micro_tp = micro_fp = micro_fn = 0
    for label in sorted({name for pair in pairs for name in pair}):
        tp = sum(1 for expected, observed in pairs if expected == label and observed == label)
        fp = sum(1 for expected, observed in pairs if expected != label and observed == label)
        fn = sum(1 for expected, observed in pairs if expected == label and observed != label)
        precision = tp / (tp + fp) if (tp + fp) else 0.0
        recall = tp / (tp + fn) if (tp + fn) else 0.0
        f1 = _f1(precision, recall)
        support = sum(1 for expected, _ in pairs if expected == label)
        per_label.append(ClassLabelStats(label=label, precision=precision, recall=recall, f1=f1, support=support))
        metrics[f"precision.{label}"] = precision
        metrics[f"recall.{label}"] = recall
        metrics[f"f1.{label}"] = f1
        micro_tp, micro_fp, micro_fn = micro_tp + tp, micro_fp + fp, micro_fn + fn

    total_support = sum(stats.support for stats in per_label)
    micro_precision = micro_tp / (micro_tp + micro_fp) if (micro_tp + micro_fp) else 0.0
    micro_recall = micro_tp / (micro_tp + micro_fn) if (micro_tp + micro_fn) else 0.0
    metrics["accuracy"] = sum(1 for expected, observed in pairs if expected == observed) / len(pairs)
    metrics["macro_f1"] = sum(stats.f1 for stats in per_label) / len(per_label)
    metrics["weighted_f1"] = (
        sum(stats.f1 * stats.support for stats in per_label) / total_support if total_support else 0.0
    )
    metrics["micro_f1"] = _f1(micro_precision, micro_recall)

    counts: dict[tuple[str, str], int] = defaultdict(int)
    for pair in pairs:
        counts[pair] += 1
    confusion = [
        ConfusionEntry(expected=expected, observed=observed, count=count)
        for (expected, observed), count in sorted(counts.items())
    ]
    return base.model_copy(update={"metrics": metrics, "per_label": per_label, "confusion": confusion})


def _f1(precision: float, recall: float) -> float:
    return 2 * precision * recall / (precision + recall) if (precision + recall) else 0.0


def evaluate_thresholds(agg: CriterionAggregate, thresholds: Mapping[str, float] | None) -> CriterionAggregate:
    """The aggregate with one check per threshold; a metric the aggregate lacks fails with no value."""
    if not thresholds:
        return agg.model_copy(update={"threshold_checks": [], "passed": True})
    checks = [
        ThresholdCheck(
            metric=metric, min_value=minimum, actual_value=actual, passed=actual is not None and actual >= minimum
        )
        for metric, minimum in thresholds.items()
        for actual in (agg.metrics.get(metric),)
    ]
    return agg.model_copy(update={"threshold_checks": checks, "passed": all(check.passed for check in checks)})


def attach_row_accounting(
    agg: CriterionAggregate, rows_total: int, rows_aggregated: int, rows_completed: int
) -> CriterionAggregate:
    """The suite's denominator on the aggregate, and ``completion_rate`` as a gateable metric.

    ``rows_excluded`` is the rows not in the aggregate: ungraded, an infrastructure error, or a
    misaligned grade. ``completion_rate`` is ``rows_completed`` (rows whose criterion produced
    its own result; a row whose criterion could not run is not completed) over ``rows_total``, so
    a failed row, which is in the aggregate as a 0.0, still lowers it and a ``completion_rate``
    threshold can fail the suite. No rows leave the rate unmeasured, so it is absent, never 0.0
    (R04).
    """
    metrics = {**agg.metrics, **({"completion_rate": rows_completed / rows_total} if rows_total else {})}
    return agg.model_copy(
        update={"rows_total": rows_total, "rows_excluded": rows_total - rows_aggregated, "metrics": metrics}
    )


def missing_aggregator(criterion: BaseSuccessCriterion, thresholds: Mapping[str, float]) -> CriterionAggregate:
    """The stub for a criterion that declared thresholds and produced no aggregate: every check fails."""
    return CriterionAggregate(
        criterion_type=criterion.type,
        description=criterion.description,
        threshold_checks=[
            ThresholdCheck(metric=metric, min_value=minimum, actual_value=None, passed=False)
            for metric, minimum in thresholds.items()
        ],
        passed=False,
        error=MISSING_AGGREGATE,
    )


def failed_row_result(
    criterion: BaseSuccessCriterion, *, labelled: bool = True, details: str = FAILED_ROW_DETAILS
) -> CriterionResult:
    """The measured 0.0 a failed row adds at ``criterion``'s position; never stored in a grade.

    Weight, threshold and gating follow the criterion. When ``labelled``, a classification
    criterion's result carries its expected label against the observed ``SENTINEL_NONE``, so the
    row is a wrong prediction; any other result carries no label. ``details`` says why the row failed.
    """
    expected = expected_label_of(criterion) if labelled else None
    detail = None if expected is None else ClassificationDetail(expected_label=expected, observed_label=SENTINEL_NONE)
    return scored_zero(criterion, details=details, detail=detail)


def grade_suite(
    rows: Sequence[tuple[RowSummary, Grade | None]],
    criteria: Sequence[BaseSuccessCriterion],
    row_criteria: Mapping[ReplicateKey, Sequence[BaseSuccessCriterion]] | None = None,
) -> SuiteVerdict:
    """One suite's verdict over its rows under one variant.

    A row in ``UNMEASURED_BUCKETS`` leaves the mean and every aggregate. A failed row (in
    ``FAILED_BUCKETS``, with no grade or ``criteria=[]``) is a measured 0.0 in the mean and adds
    :func:`failed_row_result` at each position, built from its own criterion in ``row_criteria``
    when that list has the suite's type at each position; else from the suite's, with no label and
    a warning.
    Any other row's results are sliced by position, and a gating result that could not run
    (``status="error"``, unmeasured) is a failed row's result at that position. A non-empty grade
    of another length, or with another criterion type at a position, is excluded from the
    aggregates, and its own weighted score stays in the mean. ``passed`` is true when every
    aggregate passed and when no criterion declared thresholds at all.
    """
    counted = [(row, grade) for row, grade in rows if row.category not in UNMEASURED_BUCKETS]
    failed = [row for row, grade in counted if _failed(row, grade)]
    graded = [(r, grade) for r, grade in counted if grade is not None and _aligned(grade, criteria)]
    measured = [
        g.weighted_score.value
        for r, g in counted
        if g is not None and not _failed(r, g) and isinstance(g.weighted_score, Measured)
    ] + [0.0] * len(failed)
    own_criteria = row_criteria or {}
    synthetic = [_failed_row_results(row, own_criteria.get(row.key), criteria) for row in failed]
    aggregates: list[CriterionAggregate] = []
    for index, criterion in enumerate(criteria):
        per_row = [_scored(grade.criteria[index], index, own_criteria.get(r.key), criteria) for r, grade in graded]
        per_row += [results[index] for results in synthetic]
        thresholds = criterion.suite_thresholds
        completed = sum(not is_unrunnable(grade.criteria[index]) for _, grade in graded)
        found = aggregate(criterion, per_row)
        if found is None:
            if thresholds:
                stub = attach_row_accounting(
                    missing_aggregator(criterion, thresholds), len(rows), len(per_row), completed
                )
                aggregates.append(evaluate_thresholds(stub, thresholds).model_copy(update={"passed": False}))
            continue
        accounted = attach_row_accounting(found, len(rows), len(per_row), completed)
        aggregates.append(evaluate_thresholds(accounted, thresholds))
    return SuiteVerdict(
        average_weighted_score=Measured(value=statistics.fmean(measured)) if measured else Unmeasured(),
        criterion_aggregates=aggregates,
        passed=all(agg.passed for agg in aggregates),
    )


type GateVerdict = Literal["passed", "failed", "not evaluated"]
"""What one suite's gate says. A gate that did not pass with no graded row, over an
`unmeasured_set`, or over rows graded with different criteria, was never evaluated."""


def gate_verdict(tally: Tally) -> GateVerdict | None:
    """The gate word of one ``by_variant_suite`` tally, or ``None`` when it has no gate: no verdict,
    or a passed verdict with no threshold check (an ungated suite). A verdict with a
    ``not_evaluated_reason`` is ``not evaluated``. A verdict that did not pass is always gated, so a
    stored ``passed: false`` is never hidden.
    """
    if tally.suite is None:
        return None
    if tally.suite.not_evaluated_reason is not None:
        return "not evaluated"
    if tally.suite.passed:
        return "passed" if any(agg.threshold_checks for agg in tally.suite.criterion_aggregates) else None
    return "not evaluated" if _nothing_measured(tally) else "failed"


def _nothing_measured(tally: Tally) -> bool:
    """Whether a suite that did not pass is "not evaluated": no graded row, or an `unmeasured_set`."""
    return tally.graded == 0 or unmeasured_set(tally)


def with_verdicts(base: Tallies, graded: Sequence[tuple[RowSummary, Grade | None]], plan: Plan) -> Tallies:
    """The tallies with each (variant, suite) verdict and the experiment's statistics attached.

    A row's criteria are the ones its last grade records (`Grader.success_criteria`), else its plan
    entry's. A suite's criteria are those of its first row, in plan order, whose grade records them,
    else the first plan entry's of that suite whose task resolved; a suite with neither keeps a bare
    tally. When the graded rows of one suite carry criteria of different `_suite_shape` and one of
    those shapes declares a suite threshold, its verdict has a ``not_evaluated_reason``, no
    aggregates and an unmeasured mean (ADR 0015#suite-criteria-come-from-grades); with no declared
    threshold, the suite stays ungated and its verdict is computed from the suite's criteria. One
    verdict per variant: the rows of two variants over one
    dataset are two experiments' worth of rows, never one pool. Each row's own criteria go to
    `grade_suite`, so a failed dataset row keeps its own expected label. A suite whose tally is an
    `unmeasured_set` has an `Unmeasured` mean, and the Welch p-value is ``None`` when a variant's
    tally is one (ADR 0015#rollup-one-rate-rule). A suite verdict that did not pass, over a tally with
    no graded row or an `unmeasured_set`, has the ``not_evaluated_reason`` `NO_MEASURED_ROW`.
    """
    criteria_of: dict[str, Sequence[BaseSuccessCriterion]] = {}
    row_criteria: dict[ReplicateKey, Sequence[BaseSuccessCriterion]] = {}
    for task_plan in plan.tasks:
        if task_plan.task is not None:
            row_criteria[task_plan.key] = task_plan.task.success_criteria
            if task_plan.task.suite_id is not None:
                criteria_of.setdefault(task_plan.task.suite_id, task_plan.task.success_criteria)
    recorded: dict[ReplicateKey, Sequence[BaseSuccessCriterion]] = {
        row.key: grade.grader.success_criteria
        for row, grade in graded
        if grade is not None and grade.grader.success_criteria is not None
    }
    row_criteria |= recorded
    by_variant_suite = dict(base.by_variant_suite)
    for name, tally in by_variant_suite.items():
        rows = [(row, grade) for row, grade in graded if variant_suite_key(row) == name]
        shapes = {_suite_shape(row_criteria[r.key]) for r, grade in rows if grade is not None and r.key in row_criteria}
        if len(shapes) > 1 and any(thresholds for shape in shapes for _, thresholds in shape):
            reason = (
                f"the graded rows of {name} ran different criteria; re-grade every row of the suite with one task file"
            )
            logger.warning("%s", reason)
            by_variant_suite[name] = tally.model_copy(
                update={"suite": SuiteVerdict(not_evaluated_reason=reason, passed=False)}
            )
            continue
        regraded = next((recorded[r.key] for r, _ in rows if r.key in recorded), None)
        planned = criteria_of.get(rows[0][0].suite_id or "") if rows else None
        criteria = regraded if regraded is not None else planned
        if criteria is not None:
            verdict = grade_suite(rows, criteria, row_criteria)
            if unmeasured_set(tally):
                verdict = verdict.model_copy(update={"average_weighted_score": Unmeasured()})
            if not verdict.passed and _nothing_measured(tally):
                verdict = verdict.model_copy(update={"not_evaluated_reason": NO_MEASURED_ROW})
            by_variant_suite[name] = tally.model_copy(update={"suite": verdict})
    stats = experiment_statistics([row for row, _ in graded])
    if stats is not None and any(unmeasured_set(tally) for tally in base.by_variant.values()):
        stats = stats.model_copy(update={"welch_p_value": None})
    return base.model_copy(update={"by_variant_suite": by_variant_suite, "experiment": stats})


def for_variant(index: RunIndex, variant_id: str) -> RunIndex:
    """The index narrowed to one variant's rows, in memory. A variant's rows are all of its rows, so
    its suite verdicts are the full index's, copied; no grade is read."""
    rows = [row for row in index.rows if row.key.variant_id == variant_id]
    base = tallies(rows)
    return index.model_copy(
        update={
            "rows": rows,
            "tallies": base.model_copy(
                update={
                    "by_variant_suite": {name: index.tallies.by_variant_suite[name] for name in base.by_variant_suite},
                    "experiment": experiment_statistics(rows),
                }
            ),
            "quarantined_keys": [key for key in index.quarantined_keys if key.variant_id == variant_id],
        }
    )


def _aligned(grade: Grade, criteria: Sequence[BaseSuccessCriterion]) -> bool:
    if len(grade.criteria) == len(criteria):
        return _types_agree(grade, criteria)
    if grade.criteria:
        logger.warning(
            "a grade carries %d criteria results for a suite of %d criteria; the row is excluded from the aggregates",
            len(grade.criteria),
            len(criteria),
        )
    return False


def _types_agree(grade: Grade, criteria: Sequence[BaseSuccessCriterion]) -> bool:
    for index, (found, criterion) in enumerate(zip(grade.criteria, criteria, strict=True)):
        if found.type != criterion.type:
            logger.warning(
                "a grade's criterion %d is %r where the suite has %r; the row is excluded from the aggregates",
                index,
                found.type,
                criterion.type,
            )
            return False
    return True


def _scored(
    found: CriterionResult,
    index: int,
    own: Sequence[BaseSuccessCriterion] | None,
    criteria: Sequence[BaseSuccessCriterion],
) -> CriterionResult:
    """``found``, or a failed row's result at its position when a gating criterion could not run.

    The replacement is labelled by the row's own criterion when that list has the suite's types,
    as :func:`_failed_row_results` does, so an unrunnable classification row keeps its expected label.
    """
    if not found.gating or not is_unrunnable(found):
        return found
    details = found.details or FAILED_ROW_DETAILS
    if own is not None and _types_of(own) == _types_of(criteria):
        return failed_row_result(own[index], details=details)
    return failed_row_result(criteria[index], labelled=False, details=details)


def _failed(row: RowSummary, grade: Grade | None) -> bool:
    return row.category in FAILED_BUCKETS and (grade is None or not grade.criteria)


def _failed_row_results(
    row: RowSummary, own: Sequence[BaseSuccessCriterion] | None, criteria: Sequence[BaseSuccessCriterion]
) -> list[CriterionResult]:
    if own is not None and _types_of(own) == _types_of(criteria):
        return [failed_row_result(criterion) for criterion in own]
    logger.warning(
        "failed row %s has criteria of types %s for a suite of %s; its 0.0 results carry no expected label",
        row.key,
        None if own is None else _types_of(own),
        _types_of(criteria),
    )
    return [failed_row_result(criterion, labelled=False) for criterion in criteria]


def _types_of(criteria: Sequence[BaseSuccessCriterion]) -> list[str]:
    return [criterion.type for criterion in criteria]


def _suite_shape(criteria: Sequence[BaseSuccessCriterion]) -> tuple[tuple[str, tuple[tuple[str, float], ...]], ...]:
    """The ``type`` and the ``suite_thresholds`` at each position: what a suite verdict gates on.

    A per-row value, such as a dataset row's expected label, is not part of it, and no thresholds
    are the empty ones.
    """
    return tuple((c.type, tuple(sorted((c.suite_thresholds or {}).items()))) for c in criteria)
