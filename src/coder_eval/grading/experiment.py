"""The cross-variant statistics of a run: per task the best variant, a tie, the spread; Welch.

The replicates of one (task, variant) fold by the experiment's rule: an errored row counts as
0.0, and only an ungraded row or an infrastructure error leaves, so a variant that errored more
never scores higher for it.
"""

from __future__ import annotations

import statistics
from collections.abc import Sequence

from coder_eval.grading.stats import welch_t_test
from coder_eval.schema.records.common import Measured
from coder_eval.schema.records.index import RowSummary
from coder_eval.schema.records.suite import ExperimentStatistics, TaskComparison
from coder_eval.schema.status import UNMEASURED_BUCKETS


def measured_scores(rows: Sequence[RowSummary]) -> list[float]:
    """The score of every graded row, an error counted as 0.0; an ungraded row and an
    infrastructure error leave both sides."""
    return [
        row.weighted_score.value if isinstance(row.weighted_score, Measured) else 0.0
        for row in rows
        if row.category not in UNMEASURED_BUCKETS
    ]


def task_comparisons(rows: Sequence[RowSummary]) -> list[TaskComparison]:
    """One comparison per task, in first-seen task order, over every variant that ran it.

    Only a task that every variant that ran it scored, with at least two such variants, has a
    winner, a tie or a spread.
    """
    by_task: dict[str, dict[str, list[RowSummary]]] = {}
    for row in rows:
        by_task.setdefault(row.task_id, {}).setdefault(row.variant_id or "", []).append(row)
    comparisons: list[TaskComparison] = []
    for task_id, variants in by_task.items():
        per_variant = {variant: measured_scores(reps) for variant, reps in variants.items()}
        folded = {variant: statistics.fmean(scores) for variant, scores in per_variant.items() if scores}
        best, top, spread = None, 0, None
        if len(variants) >= 2 and len(folded) == len(variants):
            best = max(folded, key=lambda variant: (folded[variant], variant))
            top = sum(1 for score in folded.values() if score == folded[best])
            spread = max(folded.values()) - min(folded.values())
        comparisons.append(
            TaskComparison(
                task_id=task_id,
                best_variant=best,
                is_tie=top > 1,
                score_spread=spread,
                replicate_count=min(len(reps) for reps in variants.values()),
                per_variant_scores=per_variant,
            )
        )
    return comparisons


def welch_between(rows: Sequence[RowSummary]) -> float | None:
    """Welch's p-value between exactly two variants' per-task folded scores, else ``None``."""
    variants = sorted({row.variant_id for row in rows if row.variant_id is not None})
    if len(variants) != 2:
        return None
    series = {variant: [] for variant in variants}
    for comparison in task_comparisons(rows):
        for variant, scores in comparison.per_variant_scores.items():
            if scores and variant in series:
                series[variant].append(statistics.fmean(scores))
    return welch_t_test(series[variants[0]], series[variants[1]])


def experiment_statistics(rows: Sequence[RowSummary]) -> ExperimentStatistics | None:
    """The record for a run with two or more variants; ``None`` for a single-variant run."""
    variants = {row.variant_id for row in rows if row.variant_id is not None}
    if len(variants) < 2:
        return None
    return ExperimentStatistics(tasks=task_comparisons(rows), welch_p_value=welch_between(rows))
