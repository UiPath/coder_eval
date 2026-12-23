"""What a dataset-backed suite and a multi-variant experiment tally beyond the row counts.

`SuiteVerdict` is the across-row half of a suite's `Tally`: one `CriterionAggregate` per
criterion the task declared, each with the metrics a ``suite_thresholds`` block can gate on.
`ExperimentStatistics` is what arch#run-json names for an experiment: the Welch p-value between two
variants, and per task the best variant, whether it tied, the spread and every replicate score.
"""

from __future__ import annotations

from pydantic import Field

from coder_eval.schema.inputs.finite import FiniteFloat
from coder_eval.schema.records.common import Part, Score, Unmeasured


class ClassLabelStats(Part):
    """Per-class precision, recall and F1 of a classification criterion across the rows."""

    label: str = Field(description="Class label (may be a sentinel like '(none)' / '(other)').")
    precision: float = Field(ge=0.0, le=1.0, description="TP / (TP + FP); 0.0 when the denominator is 0.")
    recall: float = Field(ge=0.0, le=1.0, description="TP / (TP + FN); 0.0 when the denominator is 0.")
    f1: float = Field(ge=0.0, le=1.0, description="Harmonic mean of precision and recall; 0.0 when both are 0.")
    support: int = Field(ge=0, description="Rows where expected_label == this class.")


class ConfusionEntry(Part):
    """One cell of a classification criterion's confusion matrix."""

    expected: str = Field(description="The ground-truth label.")
    observed: str = Field(description="The label the criterion observed.")
    count: int = Field(ge=0, description="Rows with this (expected, observed) pair.")


class ThresholdCheck(Part):
    """Pass or fail for one ``{metric: min_value}`` entry of a criterion's ``suite_thresholds``."""

    metric: str = Field(description="Metric name as the criterion's aggregate emits it.")
    min_value: FiniteFloat = Field(
        description="The configured minimum; the check passes when actual_value >= min_value."
    )
    actual_value: float | None = Field(
        default=None, description="The observed value; None when the aggregate did not emit it."
    )
    passed: bool = Field(description="Whether the observed value reached the minimum.")


class CriterionAggregate(Part):
    """One criterion's across-row aggregate: its metrics, its threshold checks and its row accounting."""

    criterion_type: str = Field(description="The criterion's YAML type.")
    description: str | None = Field(
        default=None, description="The criterion's description, so stacked criteria of one type stay apart."
    )
    rows_total: int = Field(default=0, ge=0, description="Rows in the suite: the denominator a reader expects.")
    rows_excluded: int = Field(
        default=0,
        ge=0,
        description="Rows not in the aggregate: ungraded, an infrastructure error, or a misaligned grade.",
    )
    metrics: dict[str, float] = Field(default_factory=dict, description="Flat metric name -> value.")
    per_label: list[ClassLabelStats] = Field(
        default_factory=list, description="Per-class stats of a classification criterion."
    )
    confusion: list[ConfusionEntry] = Field(
        default_factory=list, description="The confusion cells of a classification criterion."
    )
    threshold_checks: list[ThresholdCheck] = Field(
        default_factory=list, description="One check per declared threshold."
    )
    passed: bool = Field(description="True when every threshold check passed; trivially True with no thresholds.")
    error: str | None = Field(
        default=None, description="Set when the criterion declared thresholds and no aggregate could be produced."
    )


class SuiteVerdict(Part):
    """The across-row verdict of one dataset-backed suite under one variant."""

    average_weighted_score: Score = Field(
        default_factory=Unmeasured,
        description=(
            "Mean weighted score over the graded rows, a terminal agent failure counted as 0.0; "
            "unmeasured when no row was graded, when the suite has ungraded rows and no measured row, or when "
            "the verdict was not evaluated because its graded rows ran different criteria."
        ),
    )
    criterion_aggregates: list[CriterionAggregate] = Field(
        default_factory=list, description="One entry per criterion whose aggregate exists, in the task's order."
    )
    passed: bool = Field(
        default=True,
        description=(
            "True when every aggregate passed its thresholds, and when none declared any; False when the "
            "verdict has a not_evaluated_reason."
        ),
    )
    not_evaluated_reason: str | None = Field(
        default=None,
        description=(
            "Why the suite has no pass/fail verdict: no row of a gated suite was measured, or its graded rows "
            "ran different criteria. None when the verdict was computed."
        ),
    )


class TaskComparison(Part):
    """One task across the experiment's variants: every replicate score and, when the task was
    compared, who won and whether it tied."""

    task_id: str = Field(description="The task compared.")
    best_variant: str | None = Field(
        default=None,
        description=(
            "The variant with the highest combined score; None when the task was not compared (fewer "
            "than two variants ran it, or one of them has no combined score)."
        ),
    )
    is_tie: bool = Field(
        description=(
            "Whether two or more compared variants reached the best combined score; False when the task "
            "was not compared."
        )
    )
    score_spread: float | None = Field(
        default=None, description="max minus min of the combined scores; None when the task was not compared."
    )
    replicate_count: int = Field(ge=0, description="The smallest replicate count across the variants.")
    per_variant_scores: dict[str, list[float]] = Field(
        default_factory=dict, description="Variant id -> each graded replicate's weighted score, errors counted as 0.0."
    )


class ExperimentStatistics(Part):
    """What a run with two or more variants records about the comparison."""

    tasks: list[TaskComparison] = Field(default_factory=list, description="One comparison per task, in task order.")
    welch_p_value: float | None = Field(
        default=None,
        description=(
            "Welch's t-test over the two variants' per-task combined scores; None unless exactly two "
            "variants each scored at least two tasks, and None when a variant has ungraded rows and no "
            "measured row."
        ),
    )
