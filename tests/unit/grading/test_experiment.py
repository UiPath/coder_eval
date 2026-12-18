"""The experiment statistics: folded replicates, the best variant, ties, the spread, Welch."""

from __future__ import annotations

from typing import Any

import pytest

from coder_eval.grading.experiment import experiment_statistics, measured_scores, task_comparisons, welch_between
from coder_eval.schema.records.common import FailureBoundary, Measured, ReplicateKey, Unmeasured
from coder_eval.schema.records.index import RowSummary
from coder_eval.schema.status import FinalStatus, report_bucket


def row(
    task_id: str,
    variant: str,
    status: FinalStatus,
    score: float | None,
    *,
    replicate: int = 0,
    boundary: FailureBoundary | None = None,
) -> RowSummary:
    return RowSummary(
        key=ReplicateKey(variant_id=variant, task_id=task_id, replicate=replicate),
        category=report_bucket(status, boundary=boundary),
        task_id=task_id,
        variant_id=variant,
        replicate_index=replicate,
        status=status,
        weighted_score=Measured(value=score) if score is not None else Unmeasured(),
    )


def rows(*specs: tuple[str, str, str, float | None]) -> list[RowSummary]:
    return [
        row(task, variant, FinalStatus[status], score, replicate=index)
        for index, (task, variant, status, score) in enumerate(specs)
    ]


def comparison_for(task_id: str, found: list[Any]):
    (one,) = [c for c in found if c.task_id == task_id]
    return one


class TestMeasuredScores:
    def test_an_errored_row_drags_the_average_down_like_a_miss(self) -> None:
        clean = measured_scores(rows(("a", "v", "SUCCESS", 1.0), ("b", "v", "FAILURE", 0.0)))
        errored = measured_scores(rows(("a", "v", "SUCCESS", 1.0), ("b", "v", "ERROR", None)))
        assert sum(clean) / len(clean) == 0.5
        assert sum(errored) / len(errored) == 0.5, (
            "an infrastructure-failure night must not score HIGHER than a clean one"
        )

    def test_a_build_failure_is_a_miss_too(self) -> None:
        scores = measured_scores(rows(("a", "v", "SUCCESS", 1.0), ("b", "v", "BUILD_FAILED", None)))
        assert scores == [1.0, 0.0]

    def test_an_ungraded_row_leaves_both_sides(self) -> None:
        assert measured_scores(rows(("a", "v", "SUCCESS", 1.0), ("b", "v", "NOT_GRADED", None))) == [1.0]

    def test_an_infra_error_leaves_both_sides(self) -> None:
        infra = row("b", "v", FinalStatus.ERROR, None, boundary=FailureBoundary.PROVIDER)
        assert measured_scores([row("a", "v", FinalStatus.SUCCESS, 1.0), infra]) == [1.0]

    def test_a_fully_ungraded_set_has_no_scores(self) -> None:
        assert measured_scores(rows(("a", "v", "NOT_GRADED", None))) == []


class TestTaskComparisons:
    def test_one_comparison_per_task_with_the_best_variant(self) -> None:
        found = task_comparisons(
            rows(
                ("t1", "a", "SUCCESS", 0.8),
                ("t1", "b", "SUCCESS", 0.6),
                ("t2", "a", "FAILURE", 0.2),
                ("t2", "b", "SUCCESS", 0.9),
            )
        )
        assert [c.task_id for c in found] == ["t1", "t2"]
        assert (comparison_for("t1", found).best_variant, comparison_for("t2", found).best_variant) == ("a", "b")
        assert comparison_for("t1", found).score_spread == pytest.approx(0.2)
        assert comparison_for("t1", found).is_tie is False

    def test_equal_top_scores_are_a_tie(self) -> None:
        (found,) = task_comparisons(rows(("t1", "a", "SUCCESS", 0.8), ("t1", "b", "SUCCESS", 0.8)))
        assert found.is_tie is True
        assert found.best_variant == "b", "0.12.7's (score, id) max names the tie, never the input order"
        assert found.score_spread == 0.0
        swapped = task_comparisons(rows(("t1", "b", "SUCCESS", 0.8), ("t1", "a", "SUCCESS", 0.8)))
        assert swapped[0].best_variant == "b"

    def test_three_replicates_fold_into_one_score_per_variant(self) -> None:
        reps = [row("t", "v", FinalStatus.SUCCESS, s, replicate=i) for i, s in enumerate([0.5, 0.7, 0.9])]
        (found,) = task_comparisons(reps)
        assert found.per_variant_scores == {"v": [0.5, 0.7, 0.9]}
        assert found.replicate_count == 3

    def test_replicate_count_degrades_on_mixed_lengths(self) -> None:
        a = [row("t", "a", FinalStatus.SUCCESS, 0.8, replicate=r) for r in range(3)]
        b = [row("t", "b", FinalStatus.SUCCESS, 0.9, replicate=r) for r in range(5)]
        (found,) = task_comparisons(a + b)
        assert found.replicate_count == 3

    def test_errors_separate_from_failures_in_the_folded_score(self) -> None:
        """A failed row scores what it scored; an errored row scores 0.0; both stay in the fold."""
        (found,) = task_comparisons(rows(("t", "a", "FAILURE", 0.3), ("t", "a", "ERROR", None)))
        assert found.per_variant_scores["a"] == [0.3, 0.0]

    def test_the_spread_still_sees_a_fully_errored_arm(self) -> None:
        (found,) = task_comparisons(rows(("a", "x", "SUCCESS", 0.8), ("a", "y", "ERROR", None)))
        assert found.score_spread == pytest.approx(0.8)
        assert found.best_variant == "x"

    def test_no_winner_when_nothing_was_scored(self) -> None:
        (found,) = task_comparisons(rows(("a", "x", "NOT_GRADED", None), ("a", "y", "NOT_GRADED", None)))
        assert (found.best_variant, found.is_tie, found.score_spread) == (None, False, None)
        assert found.per_variant_scores == {"x": [], "y": []}

    def test_an_infra_errored_variant_leaves_the_task_not_compared(self) -> None:
        """A variant whose replicates all infra-errored has no folded score, so the other has no opponent."""
        infra = [
            row("t", "b", FinalStatus.ERROR, None, replicate=r, boundary=FailureBoundary.PROVIDER) for r in range(2)
        ]
        (found,) = task_comparisons([row("t", "a", FinalStatus.SUCCESS, 0.9), *infra])
        assert (found.best_variant, found.is_tie, found.score_spread) == (None, False, None)
        assert found.per_variant_scores == {"a": [0.9], "b": []}

    def test_one_infra_errored_replicate_still_leaves_the_variant_scored(self) -> None:
        scored = [
            row("t", "b", FinalStatus.ERROR, None, replicate=0, boundary=FailureBoundary.PROVIDER),
            row("t", "b", FinalStatus.SUCCESS, 0.4, replicate=1),
        ]
        (found,) = task_comparisons([row("t", "a", FinalStatus.SUCCESS, 0.9), *scored])
        assert found.best_variant == "a"
        assert found.score_spread == pytest.approx(0.5)

    def test_a_task_run_by_one_variant_only_is_not_compared(self) -> None:
        found = task_comparisons(
            rows(("t1", "a", "SUCCESS", 0.8), ("t1", "b", "SUCCESS", 0.6), ("t2", "a", "SUCCESS", 0.9))
        )
        assert comparison_for("t1", found).best_variant == "a"
        solo = comparison_for("t2", found)
        assert (solo.best_variant, solo.is_tie, solo.score_spread) == (None, False, None)
        assert solo.per_variant_scores == {"a": [0.9]}

    def test_a_single_replicate_is_unchanged(self) -> None:
        (found,) = task_comparisons(rows(("t", "v", "SUCCESS", 0.42)))
        assert found.per_variant_scores == {"v": [0.42]}
        assert found.replicate_count == 1


class TestWelchBetween:
    def test_two_variants_over_two_tasks_each_give_a_p_value(self) -> None:
        found = welch_between(
            rows(
                ("t1", "a", "SUCCESS", 0.9),
                ("t2", "a", "SUCCESS", 0.8),
                ("t3", "a", "SUCCESS", 0.85),
                ("t1", "b", "SUCCESS", 0.2),
                ("t2", "b", "SUCCESS", 0.3),
                ("t3", "b", "SUCCESS", 0.25),
            )
        )
        assert found is not None
        assert 0.0 <= found < 0.05

    def test_one_variant_is_none(self) -> None:
        assert welch_between(rows(("t1", "a", "SUCCESS", 0.9), ("t2", "a", "SUCCESS", 0.8))) is None

    def test_three_variants_is_none(self) -> None:
        assert (
            welch_between(rows(("t", "a", "SUCCESS", 0.9), ("t", "b", "SUCCESS", 0.8), ("t", "c", "SUCCESS", 0.7)))
            is None
        )

    def test_fewer_than_two_scored_tasks_on_a_side_is_none(self) -> None:
        assert welch_between(rows(("t1", "a", "SUCCESS", 0.9), ("t1", "b", "SUCCESS", 0.1))) is None

    def test_an_ungraded_task_is_not_a_scored_task(self) -> None:
        found = welch_between(
            rows(
                ("t1", "a", "SUCCESS", 0.9),
                ("t2", "a", "NOT_GRADED", None),
                ("t1", "b", "SUCCESS", 0.1),
                ("t2", "b", "SUCCESS", 0.2),
            )
        )
        assert found is None

    def test_the_series_are_per_task_folds_not_per_replicate(self) -> None:
        """Three replicates of one task are one point on each side, so two tasks are needed."""
        reps = [
            row("t", v, FinalStatus.SUCCESS, s, replicate=i) for v in ("a", "b") for i, s in enumerate([0.5, 0.6, 0.7])
        ]
        assert welch_between(reps) is None


class TestExperimentStatistics:
    def test_a_single_variant_run_records_none(self) -> None:
        assert experiment_statistics(rows(("t", "a", "SUCCESS", 1.0))) is None

    def test_two_variants_record_comparisons_and_the_p_value(self) -> None:
        found = experiment_statistics(
            rows(
                ("t1", "a", "SUCCESS", 0.9),
                ("t2", "a", "SUCCESS", 0.8),
                ("t1", "b", "SUCCESS", 0.2),
                ("t2", "b", "SUCCESS", 0.3),
            )
        )
        assert found is not None
        assert [c.task_id for c in found.tasks] == ["t1", "t2"]
        assert found.welch_p_value is not None

    def test_three_variants_record_comparisons_without_a_p_value(self) -> None:
        found = experiment_statistics(
            rows(("t", "a", "SUCCESS", 0.9), ("t", "b", "SUCCESS", 0.8), ("t", "c", "SUCCESS", 0.7))
        )
        assert found is not None
        assert len(found.tasks) == 1
        assert found.welch_p_value is None
