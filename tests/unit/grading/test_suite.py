"""The suite verdict: aggregates, the classification overlay, thresholds, row accounting.

The writer is the store's and the markdown is the reports'. The
`tasks/sentiment_classification.yaml` golden numbers are derived from its dataset rows.
"""

from __future__ import annotations

import json
import statistics
from pathlib import Path
from typing import Any

import pytest

from coder_eval.env.workspace import EnvWorkspace
from coder_eval.grading.checkers import NO_TRAJECTORY, Evidence, result, unrunnable
from coder_eval.grading.classification import ClassificationMatch
from coder_eval.grading.experiment import measured_scores, welch_between
from coder_eval.grading.grade import weighted_score
from coder_eval.grading.suite import (
    MISSING_AGGREGATE,
    NO_MEASURED_ROW,
    aggregate,
    attach_row_accounting,
    evaluate_thresholds,
    failed_row_result,
    gate_verdict,
    grade_suite,
    missing_aggregator,
    overlay_classification_metrics,
    with_verdicts,
)
from coder_eval.schema.inputs.criteria import (
    ClassificationMatchCriterion,
    FileExistsCriterion,
    SkillTriggeredCriterion,
)
from coder_eval.schema.inputs.criteria.base import BaseSuccessCriterion
from coder_eval.schema.inputs.task import TaskDefinition
from coder_eval.schema.records.common import FailureBoundary, Measured, ReplicateKey, Unmeasured, score_value
from coder_eval.schema.records.grade import ClassificationDetail, CriterionResult, Grade, Grader
from coder_eval.schema.records.index import RowSummary, Tally
from coder_eval.schema.records.suite import CriterionAggregate, SuiteVerdict, ThresholdCheck
from coder_eval.schema.records.tally import tallies
from coder_eval.schema.status import FinalStatus, report_bucket
from tests import factories
from tests.unit.grading.conftest import READ_FAULTS, Plant, UnreadableWorkspace


REPO = Path(__file__).resolve().parents[3]

OTHER_KEY = ReplicateKey(variant_id="default", task_id="s/r2", replicate=0)
"""A second row's key, so a row's own criteria are not the other rows'."""


def file_exists(description: str = "c") -> FileExistsCriterion:
    return FileExistsCriterion(description=description, path="a.txt")


def skill(**overrides: Any) -> SkillTriggeredCriterion:
    fields: dict[str, Any] = {"description": "foo activation", "skill_name": "foo", "expected_skill": "foo"}
    return SkillTriggeredCriterion(**(fields | overrides))


def classification(**overrides: Any) -> ClassificationMatchCriterion:
    fields: dict[str, Any] = {
        "description": "c",
        "path": "result.txt",
        "expected_label": "positive",
        "allowed_labels": ["positive", "negative"],
    }
    return ClassificationMatchCriterion(**(fields | overrides))


def labelled(criterion: BaseSuccessCriterion, expected: str, observed: str) -> CriterionResult:
    return result(
        criterion,
        score=1.0 if expected == observed else 0.0,
        detail=ClassificationDetail(observed_label=observed, expected_label=expected),
    )


def scored(criterion: BaseSuccessCriterion, score: float | None, *, error: str | None = None) -> CriterionResult:
    return result(criterion, score=score, status="evaluated" if score is not None else "not_evaluated", error=error)


def row(status: FinalStatus, weighted: float | None, suite_id: str = "s", **overrides: Any) -> RowSummary:
    defaults: dict[str, Any] = {
        "key": factories.KEY,
        "suite_id": suite_id,
        "category": report_bucket(status, boundary=None),
        "task_id": "s/r",
        "variant_id": "default",
        "status": status,
        "weighted_score": Measured(value=weighted) if weighted is not None else Unmeasured(),
    }
    return RowSummary(**(defaults | overrides))


def graded_row(
    results: list[CriterionResult], *, status: FinalStatus = FinalStatus.SUCCESS
) -> tuple[RowSummary, Grade]:
    measured = [score_value(r.score) for r in results if isinstance(r.score, Measured)]
    weighted = sum(measured) / len(measured) if measured else None
    grade = factories.grade(
        criteria=results, weighted_score=Measured(value=weighted) if weighted is not None else Unmeasured()
    )
    return row(status, weighted), grade


def error_row() -> tuple[RowSummary, Grade | None]:
    return row(FinalStatus.ERROR, None), None


class TestAggregate:
    def test_the_baseline_stats_over_the_measured_scores(self) -> None:
        criterion = file_exists()
        agg = aggregate(criterion, [scored(criterion, s) for s in (1.0, 0.0, 0.5, 1.0)])
        assert agg is not None
        assert agg.criterion_type == "file_exists"
        assert agg.metrics["count"] == 4.0
        assert agg.metrics["mean"] == pytest.approx(0.625)
        assert agg.metrics["median"] == pytest.approx(0.75)
        assert agg.metrics["std"] == pytest.approx(0.4145780988)
        assert (agg.metrics["min"], agg.metrics["max"]) == (0.0, 1.0)
        assert agg.passed is True

    def test_an_empty_slice_is_none(self) -> None:
        assert aggregate(file_exists(), []) is None

    def test_an_unmeasured_score_contributes_nothing(self) -> None:
        criterion = file_exists()
        agg = aggregate(criterion, [scored(criterion, None), scored(criterion, 1.0)])
        assert agg is not None
        assert agg.metrics["count"] == 1.0

    def test_a_single_score_has_zero_std(self) -> None:
        criterion = file_exists()
        agg = aggregate(criterion, [scored(criterion, 0.3)])
        assert agg is not None
        assert agg.metrics["std"] == 0.0


class TestTheClassificationOverlay:
    def test_it_emits_classification_metrics(self) -> None:
        criterion = skill()
        rows = [labelled(criterion, "yes", "yes"), labelled(criterion, "yes", "no"), labelled(criterion, "no", "no")]
        agg = aggregate(criterion, rows)
        assert agg is not None
        assert agg.metrics["accuracy"] == pytest.approx(2 / 3)
        assert agg.metrics["recall.yes"] == pytest.approx(0.5)
        assert agg.metrics["precision.yes"] == pytest.approx(1.0)
        assert agg.metrics["recall.no"] == pytest.approx(1.0)
        assert agg.metrics["precision.no"] == pytest.approx(0.5)
        assert agg.metrics["mean"] == pytest.approx(2 / 3)
        assert [stats.label for stats in agg.per_label] == ["no", "yes"]
        assert sum(stats.support for stats in agg.per_label) == 3
        assert [(c.expected, c.observed, c.count) for c in agg.confusion] == [
            ("no", "no", 1),
            ("yes", "no", 1),
            ("yes", "yes", 1),
        ]

    def test_rows_without_a_label_leave_the_baseline_alone(self) -> None:
        criterion = skill()
        agg = aggregate(criterion, [scored(criterion, 1.0), scored(criterion, 0.0)])
        assert agg is not None
        assert "accuracy" not in agg.metrics
        assert agg.per_label == []

    def test_the_overlay_on_a_base_with_no_pairs_is_the_base(self) -> None:
        base = CriterionAggregate(criterion_type="x", passed=True)
        assert overlay_classification_metrics(base, []) is base

    def test_micro_macro_and_weighted_f1_where_the_three_diverge(self) -> None:
        """Imbalanced classes: per-label F1 differ, so the three averages do too."""
        criterion = classification()
        pairs = [("a", "a")] * 4 + [("a", "b")] * 2 + [("b", "b")] * 1 + [("b", "a")] * 1
        agg = aggregate(criterion, [labelled(criterion, e, o) for e, o in pairs])
        assert agg is not None
        f1_a, f1_b = agg.metrics["f1.a"], agg.metrics["f1.b"]
        assert f1_a == pytest.approx(8 / 11)
        assert f1_b == pytest.approx(2 / 5)
        assert agg.metrics["macro_f1"] == pytest.approx((f1_a + f1_b) / 2)
        assert agg.metrics["weighted_f1"] == pytest.approx((6 * f1_a + 2 * f1_b) / 8)
        assert agg.metrics["micro_f1"] == pytest.approx(5 / 8)
        assert len({agg.metrics["macro_f1"], agg.metrics["weighted_f1"], agg.metrics["micro_f1"]}) == 3


class TestThresholds:
    def test_no_thresholds_pass_trivially(self) -> None:
        agg = CriterionAggregate(criterion_type="x", metrics={"mean": 0.1}, passed=False)
        checked = evaluate_thresholds(agg, None)
        assert (checked.threshold_checks, checked.passed) == ([], True)

    def test_each_threshold_is_checked_against_its_metric(self) -> None:
        agg = CriterionAggregate(criterion_type="x", metrics={"accuracy": 0.667, "recall.negative": 0.5}, passed=True)
        checked = evaluate_thresholds(agg, {"accuracy": 0.5, "recall.negative": 0.8})
        by_metric = {check.metric: check for check in checked.threshold_checks}
        assert by_metric["accuracy"].passed is True
        assert by_metric["recall.negative"].passed is False
        assert by_metric["recall.negative"].actual_value == pytest.approx(0.5)
        assert checked.passed is False

    def test_a_threshold_on_a_missing_metric_fails_with_no_value(self) -> None:
        checked = evaluate_thresholds(CriterionAggregate(criterion_type="x", passed=True), {"does_not_exist": 0.5})
        (check,) = checked.threshold_checks
        assert (check.actual_value, check.passed, checked.passed) == (None, False, False)

    def test_equal_to_the_minimum_passes(self) -> None:
        checked = evaluate_thresholds(
            CriterionAggregate(criterion_type="x", metrics={"m": 0.5}, passed=True), {"m": 0.5}
        )
        assert checked.passed is True


class TestRowAccounting:
    def test_aggregate_defaults_are_zero(self) -> None:
        agg = CriterionAggregate(criterion_type="x", passed=True)
        assert (agg.rows_total, agg.rows_excluded) == (0, 0)

    def test_attach_row_accounting_with_excluded_rows(self) -> None:
        agg = attach_row_accounting(
            CriterionAggregate(criterion_type="x", passed=True), rows_total=4, rows_aggregated=3, rows_completed=3
        )
        assert (agg.rows_total, agg.rows_excluded) == (4, 1)
        assert agg.metrics["completion_rate"] == 0.75

    def test_a_failed_row_is_aggregated_and_still_not_completed(self) -> None:
        """4 rows, 1 failed: all 4 are in the aggregate (0 excluded), 3 completed (3/4)."""
        agg = attach_row_accounting(
            CriterionAggregate(criterion_type="x", passed=True), rows_total=4, rows_aggregated=4, rows_completed=3
        )
        assert (agg.rows_total, agg.rows_excluded) == (4, 0)
        assert agg.metrics["completion_rate"] == 0.75

    def test_zero_rows_leave_completion_rate_unmeasured(self) -> None:
        agg = attach_row_accounting(
            CriterionAggregate(criterion_type="x", passed=True), rows_total=0, rows_aggregated=0, rows_completed=0
        )
        assert "completion_rate" not in agg.metrics

    def test_a_completion_rate_gate_over_zero_rows_fails_closed(self) -> None:
        agg = attach_row_accounting(
            CriterionAggregate(criterion_type="x", passed=True), rows_total=0, rows_aggregated=0, rows_completed=0
        )
        checked = evaluate_thresholds(agg, {"completion_rate": 0.5})
        (check,) = checked.threshold_checks
        assert (check.actual_value, check.passed, checked.passed) == (None, False, False)

    def test_the_missing_aggregator_fails_every_check_and_names_why(self) -> None:
        stub = missing_aggregator(skill(), {"accuracy": 0.9, "recall.foo": 0.5})
        assert stub.error == MISSING_AGGREGATE
        assert stub.passed is False
        assert [(c.metric, c.actual_value, c.passed) for c in stub.threshold_checks] == [
            ("accuracy", None, False),
            ("recall.foo", None, False),
        ]


class TestGradeSuite:
    def test_all_passed(self) -> None:
        criterion = file_exists()
        rows = [graded_row([scored(criterion, 1.0)]) for _ in range(3)]
        verdict = grade_suite(rows, [criterion])
        assert score_value(verdict.average_weighted_score) == 1.0
        assert verdict.passed is True
        (agg,) = verdict.criterion_aggregates
        assert (agg.rows_total, agg.rows_excluded) == (3, 0)

    def test_mixed_outcomes_count_the_errored_row_as_zero(self) -> None:
        criterion = file_exists()
        rows = [
            graded_row([scored(criterion, 1.0)]),
            graded_row([scored(criterion, 0.4)], status=FinalStatus.FAILURE),
            error_row(),
        ]
        verdict = grade_suite(rows, [criterion])
        assert score_value(verdict.average_weighted_score) == pytest.approx((1.0 + 0.4 + 0.0) / 3)
        (agg,) = verdict.criterion_aggregates
        assert (agg.rows_total, agg.rows_excluded) == (3, 0)
        assert agg.metrics["mean"] == pytest.approx((1.0 + 0.4 + 0.0) / 3)
        assert agg.metrics["completion_rate"] == pytest.approx(2 / 3)

    def test_an_empty_suite(self) -> None:
        verdict = grade_suite([], [file_exists()])
        assert isinstance(verdict.average_weighted_score, Unmeasured)
        assert verdict.criterion_aggregates == []
        assert verdict.passed is True

    def test_no_criteria_means_no_aggregates_and_a_vacuous_pass(self) -> None:
        verdict = grade_suite([graded_row([])], [])
        assert verdict.criterion_aggregates == []
        assert verdict.passed is True

    def test_each_stacked_instance_aggregates_its_own_column(self) -> None:
        """Two criteria of one type: sliced by position and told apart by description, never pooled."""
        a, b = file_exists("crit-A"), file_exists("crit-B")
        rows = [graded_row([scored(a, 1.0), scored(b, 0.0)]) for _ in range(2)]
        verdict = grade_suite(rows, [a, b])
        by_description = {agg.description: agg for agg in verdict.criterion_aggregates}
        assert set(by_description) == {"crit-A", "crit-B"}
        assert by_description["crit-A"].metrics["mean"] == 1.0
        assert by_description["crit-B"].metrics["mean"] == 0.0

    def test_a_row_whose_criteria_count_differs_is_excluded_from_the_aggregates_only(self) -> None:
        a, b = file_exists("crit-A"), file_exists("crit-B")
        rows = [graded_row([scored(a, 1.0), scored(b, 1.0)]), graded_row([scored(a, 0.0)])]
        verdict = grade_suite(rows, [a, b])
        assert all(agg.rows_excluded == 1 for agg in verdict.criterion_aggregates)
        assert verdict.criterion_aggregates[0].metrics["mean"] == 1.0
        assert score_value(verdict.average_weighted_score) == 0.5, "its own weighted score still counts"

    def test_a_row_with_another_criterion_type_at_a_position_is_excluded_from_every_aggregate(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        a, b = file_exists("crit-A"), file_exists("crit-B")
        other = skill()
        rows = [graded_row([scored(a, 1.0), scored(b, 1.0)]), graded_row([scored(other, 0.0), scored(b, 0.0)])]
        verdict = grade_suite(rows, [a, b])
        assert all((agg.rows_excluded, agg.metrics["mean"]) == (1, 1.0) for agg in verdict.criterion_aggregates)
        assert score_value(verdict.average_weighted_score) == 0.5, "its own weighted score still counts"
        assert "criterion 0 is 'skill_triggered' where the suite has 'file_exists'" in caplog.text

    def test_the_classification_aggregate_and_a_trivial_pass_without_thresholds(self) -> None:
        criterion = classification()
        rows = [graded_row([labelled(criterion, e, o)]) for e, o in _mislabeled()]
        verdict = grade_suite(rows, [criterion])
        (agg,) = verdict.criterion_aggregates
        assert agg.criterion_type == "classification_match"
        assert agg.metrics["accuracy"] == pytest.approx(2 / 3)
        assert (agg.threshold_checks, agg.passed, verdict.passed) == ([], True, True)

    @pytest.mark.parametrize(("error", "reason"), READ_FAULTS)
    async def test_an_unreadable_label_is_a_miss_in_the_accuracy(
        self, workspace: EnvWorkspace, plant: Plant, error: OSError, reason: str
    ) -> None:
        criterion = classification()
        plant(**{"result.txt": "positive"})
        readable = await ClassificationMatch().check(criterion, Evidence(workspace=workspace))
        unreadable = await ClassificationMatch().check(criterion, Evidence(workspace=UnreadableWorkspace(error)))
        rows = [graded_row([readable]), graded_row([readable]), graded_row([unreadable])]
        (agg,) = grade_suite(rows, [criterion]).criterion_aggregates
        assert agg.metrics["accuracy"] == pytest.approx(2 / 3)
        assert [(c.expected, c.observed, c.count) for c in agg.confusion] == [
            ("positive", "(other)", 1),
            ("positive", "positive", 2),
        ]

    def test_thresholds_all_pass(self) -> None:
        criterion = classification(suite_thresholds={"accuracy": 0.5, "f1.positive": 0.5})
        verdict = grade_suite([graded_row([labelled(criterion, e, o)]) for e, o in _mislabeled()], [criterion])
        (agg,) = verdict.criterion_aggregates
        assert agg.passed is True
        assert verdict.passed is True
        assert all(check.passed for check in agg.threshold_checks)

    def test_one_threshold_fails_the_suite(self) -> None:
        criterion = classification(suite_thresholds={"accuracy": 0.5, "recall.negative": 0.8})
        verdict = grade_suite([graded_row([labelled(criterion, e, o)]) for e, o in _mislabeled()], [criterion])
        (agg,) = verdict.criterion_aggregates
        assert (agg.passed, verdict.passed) == (False, False)


class TestErrorRowDenominator:
    """A failed row is a measured failure in the aggregate, and it still lowers ``completion_rate``."""

    @staticmethod
    def _rows(criterion: BaseSuccessCriterion) -> list[tuple[RowSummary, Grade | None]]:
        return [
            graded_row([labelled(criterion, "yes", "yes")]),
            graded_row([labelled(criterion, "yes", "no")], status=FinalStatus.FAILURE),
            graded_row([labelled(criterion, "no", "no")]),
            error_row(),
        ]

    def test_the_error_row_is_a_wrong_prediction_in_the_recall_denominator(self) -> None:
        """The pairs are (yes, yes), (yes, no), (no, no) and the error row's (yes, (none)).

        ``skill()`` expects ``yes``, so recall.yes = tp / (tp + fn) = 1 / (1 + 2).
        """
        criterion = skill()
        (agg,) = grade_suite(
            self._rows(criterion), [criterion], row_criteria={factories.KEY: [criterion]}
        ).criterion_aggregates
        assert sum(stats.support for stats in agg.per_label) == 4
        assert agg.metrics["recall.yes"] == pytest.approx(1 / 3)
        assert agg.metrics["accuracy"] == pytest.approx(2 / 4)
        assert ("yes", "(none)", 1) in [(c.expected, c.observed, c.count) for c in agg.confusion]
        assert (agg.rows_total, agg.rows_excluded) == (4, 0)
        assert agg.metrics["completion_rate"] == 0.75

    def test_a_completion_rate_gate_fails_when_too_many_errored(self) -> None:
        criterion = skill(suite_thresholds={"completion_rate": 0.95})
        assert grade_suite(self._rows(criterion), [criterion]).passed is False

    def test_a_completion_rate_gate_passes_when_few_errored(self) -> None:
        criterion = skill(suite_thresholds={"completion_rate": 0.5})
        assert grade_suite(self._rows(criterion), [criterion]).passed is True

    def test_all_rows_errored_give_a_zero_aggregate_whose_gate_fails(self) -> None:
        criterion = skill(suite_thresholds={"completion_rate": 0.95})
        verdict = grade_suite([error_row(), error_row()], [criterion])
        (agg,) = verdict.criterion_aggregates
        assert agg.error is None
        assert (agg.rows_total, agg.rows_excluded) == (2, 0)
        assert (agg.metrics["mean"], agg.metrics["completion_rate"]) == (0.0, 0.0)
        check = next(c for c in agg.threshold_checks if c.metric == "completion_rate")
        assert (check.actual_value, check.passed) == (0.0, False)
        assert (agg.passed, verdict.passed) == (False, False)

    def test_the_missing_aggregator_carries_the_injected_completion_rate(self) -> None:
        criterion = skill(suite_thresholds={"completion_rate": 0.95})
        ungraded = (row(FinalStatus.NOT_GRADED, None), None)
        verdict = grade_suite([ungraded, ungraded], [criterion])
        (agg,) = verdict.criterion_aggregates
        assert agg.error is not None
        assert (agg.passed, agg.rows_total, agg.rows_excluded) == (False, 2, 2)
        assert agg.metrics["completion_rate"] == 0.0
        check = next(c for c in agg.threshold_checks if c.metric == "completion_rate")
        assert (check.actual_value, check.passed) == (0.0, False)
        assert verdict.passed is False

    def test_all_rows_errored_without_thresholds_is_an_ungated_suite(self) -> None:
        verdict = grade_suite([error_row(), error_row()], [skill()])
        (agg,) = verdict.criterion_aggregates
        assert (agg.threshold_checks, agg.passed) == ([], True)
        assert verdict.passed is True
        assert verdict.average_weighted_score == Measured(value=0.0)


class TestFailedRows:
    """A terminal agent failure counts against the suite; a row nobody measured does not."""

    def test_a_timed_out_row_is_a_wrong_prediction(self) -> None:
        """The review's example: 5 correct rows and 5 timeouts under ``accuracy: 0.6``.

        Each timeout's grade has ``criteria=[]`` and its label only in ``diagnostics``. Before, the
        suite read accuracy 5/5 and passed. Now it is 5/10 = 0.5 < 0.6, and the mean is 5/10.
        """
        criterion = classification(suite_thresholds={"accuracy": 0.6})
        correct = [graded_row([labelled(criterion, "positive", "positive")]) for _ in range(5)]
        timed_out = [
            (
                row(FinalStatus.TIMEOUT, None),
                factories.grade(
                    criteria=[],
                    weighted_score=Unmeasured(),
                    verdict="FAIL",
                    diagnostics=[labelled(criterion, "positive", "positive")],
                ),
            )
            for _ in range(5)
        ]
        verdict = grade_suite(correct + timed_out, [criterion], row_criteria={factories.KEY: [criterion]})
        (agg,) = verdict.criterion_aggregates
        assert agg.metrics["accuracy"] == pytest.approx(5 / 10)
        assert agg.metrics["recall.positive"] == pytest.approx(5 / 10)
        assert [(c.expected, c.observed, c.count) for c in agg.confusion] == [
            ("positive", "(none)", 5),
            ("positive", "positive", 5),
        ]
        assert score_value(verdict.average_weighted_score) == pytest.approx(5 / 10)
        assert agg.metrics["completion_rate"] == pytest.approx(5 / 10)
        assert (agg.passed, verdict.passed) == (False, False)

    @pytest.mark.parametrize("status", [FinalStatus.NOT_GRADED, FinalStatus.ERROR])
    def test_an_ungraded_or_infra_row_stays_out(self, status: FinalStatus) -> None:
        """An infrastructure error is an ERROR on an infrastructure boundary."""
        criterion = file_exists()
        boundary = FailureBoundary.PROVIDER if status is FinalStatus.ERROR else None
        out = row(status, None, category=report_bucket(status, boundary=boundary))
        assert out.category in ("ungraded", "infra_error")
        verdict = grade_suite([graded_row([scored(criterion, 1.0)]), (out, None)], [criterion])
        assert score_value(verdict.average_weighted_score) == 1.0
        (agg,) = verdict.criterion_aggregates
        assert agg.metrics["count"] == 1.0
        assert (agg.rows_total, agg.rows_excluded) == (2, 1)
        assert agg.metrics["completion_rate"] == 0.5

    def test_a_misaligned_nonempty_grade_stays_excluded(self, caplog: pytest.LogCaptureFixture) -> None:
        """A FAILURE row whose non-empty grade is the wrong length is not a failed row."""
        a, b = file_exists("crit-A"), file_exists("crit-B")
        rows = [graded_row([scored(a, 1.0), scored(b, 1.0)]), graded_row([scored(a, 0.2)], status=FinalStatus.FAILURE)]
        verdict = grade_suite(rows, [a, b])
        assert all((agg.rows_excluded, agg.metrics["count"]) == (1, 1.0) for agg in verdict.criterion_aggregates)
        assert score_value(verdict.average_weighted_score) == pytest.approx((1.0 + 0.2) / 2)
        assert "the row is excluded from the aggregates" in caplog.text

    def test_a_failed_row_without_a_label_adds_no_pair(self, caplog: pytest.LogCaptureFixture) -> None:
        """Its own criterion aligns and has no label: a 0.0 in the score stats, no pair, no warning."""
        plain = file_exists()
        failed_row = row(FinalStatus.ERROR, None, key=OTHER_KEY)
        rows = [graded_row([labelled(plain, "positive", "positive")]), (failed_row, None)]
        (agg,) = grade_suite(rows, [plain], row_criteria={failed_row.key: [plain]}).criterion_aggregates
        assert agg.metrics["mean"] == pytest.approx((1.0 + 0.0) / 2)
        assert [(c.expected, c.observed, c.count) for c in agg.confusion] == [("positive", "positive", 1)]
        assert "no expected label" not in caplog.text

    @pytest.mark.parametrize("own_length", [None, 2], ids=["missing", "misaligned"])
    def test_a_failed_row_without_its_own_aligned_criteria_adds_no_pair(
        self, own_length: int | None, caplog: pytest.LogCaptureFixture
    ) -> None:
        """The suite's criterion is row 1's, so its label is not the failed row's: no pair, a warning."""
        suite_criterion = classification(expected_label="positive")
        failed_row = row(FinalStatus.ERROR, None, key=OTHER_KEY)
        own = [classification(expected_label="negative"), file_exists()][: own_length or 0]
        row_criteria = {failed_row.key: own} if own_length else {}
        rows = [graded_row([labelled(suite_criterion, "positive", "positive")]), (failed_row, None)]
        verdict = grade_suite(rows, [suite_criterion], row_criteria=row_criteria)
        (agg,) = verdict.criterion_aggregates
        assert (agg.metrics["count"], agg.metrics["mean"]) == (2.0, pytest.approx(0.5))
        assert [(c.expected, c.observed, c.count) for c in agg.confusion] == [("positive", "positive", 1)]
        assert score_value(verdict.average_weighted_score) == pytest.approx(0.5)
        assert "no expected label" in caplog.text

    def test_a_failed_row_takes_the_expected_label_of_its_own_criterion(self) -> None:
        """A dataset suite: each row expects its own label, and the suite's criteria are row 1's."""
        suite_criterion = classification(expected_label="positive")
        own = classification(expected_label="negative")
        failed_row = row(FinalStatus.ERROR, None, key=OTHER_KEY)
        rows = [graded_row([labelled(suite_criterion, "positive", "positive")]), (failed_row, None)]
        (agg,) = grade_suite(rows, [suite_criterion], row_criteria={failed_row.key: [own]}).criterion_aggregates
        assert [(c.expected, c.observed, c.count) for c in agg.confusion] == [
            ("negative", "(none)", 1),
            ("positive", "positive", 1),
        ]

    def test_the_synthetic_result_follows_its_criterion(self) -> None:
        criterion = FileExistsCriterion(description="c", path="a.txt", weight=2.0, pass_threshold=0.5)
        found = failed_row_result(criterion)
        assert (found.score, found.passed, found.weight, found.pass_threshold) == (Measured(value=0.0), False, 2.0, 0.5)
        assert found.detail is None
        labelled_result = failed_row_result(skill(expected_skill=""))
        assert labelled_result.detail == ClassificationDetail(expected_label="no", observed_label="(none)")


class TestUnrunnableRows:
    """A row whose gating criterion could not run is a wrong prediction, not a dropped row."""

    def test_an_unrunnable_skill_triggered_row_counts_as_failed(self) -> None:
        criterion = skill(suite_thresholds={"accuracy": 0.6})
        correct = [graded_row([labelled(criterion, "yes", "yes")]) for _ in range(5)]
        unrun = [graded_row([unrunnable(criterion, NO_TRAJECTORY)], status=FinalStatus.FAILURE) for _ in range(5)]
        verdict = grade_suite(correct + unrun, [criterion], row_criteria={factories.KEY: [criterion]})
        (agg,) = verdict.criterion_aggregates
        assert agg.metrics["count"] == 10
        assert agg.metrics["accuracy"] == pytest.approx(5 / 10)
        assert [(c.expected, c.observed, c.count) for c in agg.confusion] == [("yes", "(none)", 5), ("yes", "yes", 5)]
        assert agg.metrics["completion_rate"] == 0.5
        assert verdict.passed is False

    def test_a_completion_rate_gate_fails_when_no_row_ran_the_criterion(self) -> None:
        criterion = skill(suite_thresholds={"completion_rate": 0.9})
        rows = [graded_row([unrunnable(criterion, NO_TRAJECTORY)], status=FinalStatus.FAILURE) for _ in range(4)]
        verdict = grade_suite(rows, [criterion])
        (agg,) = verdict.criterion_aggregates
        assert agg.metrics["completion_rate"] == 0.0
        (check,) = agg.threshold_checks
        assert (check.metric, check.passed) == ("completion_rate", False)
        assert verdict.passed is False

    def test_completion_is_counted_per_criterion(self) -> None:
        first, second = skill(), file_exists()
        rows = [
            graded_row([unrunnable(first, NO_TRAJECTORY), scored(second, 1.0)], status=FinalStatus.FAILURE)
            for _ in range(2)
        ]
        verdict = grade_suite(rows, [first, second])
        assert [agg.metrics["completion_rate"] for agg in verdict.criterion_aggregates] == [0.0, 1.0]

    def test_a_non_gating_criterion_that_could_not_run_is_not_completed(self) -> None:
        criterion = skill(weight=0.0)
        rows = [graded_row([scored(criterion, 1.0)]), graded_row([unrunnable(criterion, NO_TRAJECTORY)])]
        verdict = grade_suite(rows, [criterion])
        (agg,) = verdict.criterion_aggregates
        assert agg.metrics["completion_rate"] == 0.5

    def test_the_missing_aggregator_counts_a_row_that_could_not_run_as_not_completed(self) -> None:
        """A migrated 0.12.7 row with no task config can hold a non-gating result that no row scores."""
        criterion = skill(suite_thresholds={"completion_rate": 0.5})
        rows = [graded_row([unrunnable(skill(weight=0.0), NO_TRAJECTORY)]) for _ in range(2)]
        verdict = grade_suite(rows, [criterion])
        (agg,) = verdict.criterion_aggregates
        assert agg.error == MISSING_AGGREGATE
        assert agg.metrics["completion_rate"] == 0.0
        assert verdict.passed is False

    def test_a_row_without_its_own_criteria_counts_unlabelled(self) -> None:
        criterion = skill()
        verdict = grade_suite(
            [graded_row([unrunnable(criterion, NO_TRAJECTORY)], status=FinalStatus.FAILURE)], [criterion]
        )
        (agg,) = verdict.criterion_aggregates
        assert (agg.metrics["count"], agg.metrics["mean"]) == (1.0, 0.0)
        assert agg.confusion == []

    def test_an_unrunnable_non_gating_result_is_left_out(self) -> None:
        criterion = skill(weight=0.0)
        verdict = grade_suite(
            [graded_row([unrunnable(criterion, NO_TRAJECTORY)])], [criterion], row_criteria={factories.KEY: [criterion]}
        )
        assert verdict.criterion_aggregates == []

    @staticmethod
    def weighed_row(results: list[CriterionResult], status: FinalStatus) -> tuple[RowSummary, Grade]:
        """A row and its grade, both carrying the score the grader computes."""
        weighted = weighted_score(results)
        return row(status, None, weighted_score=weighted), factories.grade(criteria=results, weighted_score=weighted)

    def test_a_row_whose_only_gating_criterion_is_unrunnable_scores_zero_in_the_average(self) -> None:
        criterion = file_exists()
        passing = self.weighed_row([scored(criterion, 1.0)], FinalStatus.SUCCESS)
        unrun = self.weighed_row([unrunnable(criterion, NO_TRAJECTORY)], FinalStatus.FAILURE)
        verdict = grade_suite([passing, unrun], [criterion])
        assert verdict.average_weighted_score == Measured(value=0.5)

    def test_the_suite_average_and_the_experiment_scores_agree(self) -> None:
        guard = skill()
        rows = [
            self.weighed_row([result(guard, score=1.0)], FinalStatus.SUCCESS),
            self.weighed_row([unrunnable(guard, NO_TRAJECTORY)], FinalStatus.FAILURE),
            self.weighed_row([result(guard, score=0.0)], FinalStatus.FAILURE),
        ]
        experiment = statistics.fmean(measured_scores([summary for summary, _ in rows]))
        assert grade_suite(rows, [guard]).average_weighted_score == Measured(value=experiment)
        assert experiment == pytest.approx(1 / 3)


class TestUngradedRows:
    def test_an_ungraded_row_has_no_grade_and_leaves_the_average(self) -> None:
        criterion = file_exists()
        rows = [graded_row([scored(criterion, 1.0)]), (row(FinalStatus.NOT_GRADED, None), None)]
        verdict = grade_suite(rows, [criterion])
        assert score_value(verdict.average_weighted_score) == 1.0
        (agg,) = verdict.criterion_aggregates
        assert (agg.rows_total, agg.rows_excluded) == (2, 1)

    def test_a_fully_ungraded_suite_has_no_average(self) -> None:
        verdict = grade_suite([(row(FinalStatus.NOT_GRADED, None), None)], [file_exists()])
        assert isinstance(verdict.average_weighted_score, Unmeasured)

    @staticmethod
    def _stored_verdict(graded: list[tuple[RowSummary, Grade | None]]) -> SuiteVerdict | None:
        """The verdict `with_verdicts` stores for suite ``s``, over a tally built as `for_variant` builds it."""
        task = TaskDefinition(
            task_id="s/r", description="d", initial_prompt="go", suite_id="s", success_criteria=[file_exists()]
        )
        plan = factories.plan(tasks=[factories.task_plan(task=task, load_error=None)])
        return with_verdicts(tallies([r for r, _ in graded]), graded, plan).by_variant_suite["default/s"].suite

    @staticmethod
    def _crashed_and_ungraded() -> list[tuple[RowSummary, Grade | None]]:
        """Under `execute`: a crash lands in the error bucket with no grade, beside an ungraded row."""
        return [(row(FinalStatus.ERROR, None, has_grade=False), None), (row(FinalStatus.NOT_GRADED, None), None)]

    def test_a_suite_nothing_measured_has_no_average_though_a_row_crashed(self) -> None:
        verdict = self._stored_verdict(self._crashed_and_ungraded())
        assert verdict is not None
        assert isinstance(verdict.average_weighted_score, Unmeasured)

    def test_one_graded_row_measures_the_average_with_the_crash_as_zero(self) -> None:
        summary, grade = graded_row([scored(file_exists(), 1.0)])
        graded = [*self._crashed_and_ungraded(), (summary.model_copy(update={"has_grade": True}), grade)]
        verdict = self._stored_verdict(graded)
        assert verdict is not None
        assert verdict.average_weighted_score == Measured(value=0.5)


def suite_tally(verdict: SuiteVerdict | None, *, graded: int = 1) -> Tally:
    """One suite's tally: ``graded`` succeeded rows, or one ungraded row when ``graded`` is 0."""
    counts = {"rows": graded, "succeeded": graded} if graded else {"rows": 1, "ungraded": 1}
    return Tally(**counts, graded=graded, suite=verdict)


class TestTheGateVerdict:
    """`gate_verdict`: the one gate word of a suite on every surface."""

    def test_no_verdict_is_none(self) -> None:
        assert gate_verdict(suite_tally(None)) is None

    def test_a_passed_verdict_with_a_threshold_check_passes(self) -> None:
        criterion = FileExistsCriterion(description="c", path="a.txt", suite_thresholds={"mean": 0.5})
        verdict = grade_suite([graded_row([scored(criterion, 1.0)])], [criterion])
        assert gate_verdict(suite_tally(verdict)) == "passed"

    def test_a_passed_verdict_with_aggregates_and_no_threshold_check_is_ungated(self) -> None:
        criterion = file_exists()
        verdict = grade_suite([graded_row([scored(criterion, 1.0)])], [criterion])
        assert verdict.criterion_aggregates
        assert gate_verdict(suite_tally(verdict)) is None

    def test_a_passed_verdict_with_no_aggregate_is_ungated(self) -> None:
        assert gate_verdict(suite_tally(SuiteVerdict(passed=True))) is None

    def test_a_failed_threshold_with_graded_rows_fails(self) -> None:
        criterion = FileExistsCriterion(description="c", path="a.txt", suite_thresholds={"mean": 0.5})
        verdict = grade_suite([graded_row([scored(criterion, 0.0)])], [criterion])
        assert gate_verdict(suite_tally(verdict)) == "failed"

    def test_a_failed_verdict_with_no_graded_row_is_not_evaluated(self) -> None:
        check = ThresholdCheck(metric="accuracy", min_value=0.9, actual_value=None, passed=False)
        aggregate = CriterionAggregate(criterion_type="file_exists", passed=False, threshold_checks=[check])
        verdict = SuiteVerdict(passed=False, criterion_aggregates=[aggregate])
        assert gate_verdict(suite_tally(verdict, graded=0)) == "not evaluated"

    def test_a_failed_verdict_with_no_aggregate_is_still_gated(self) -> None:
        assert gate_verdict(suite_tally(SuiteVerdict(passed=False))) == "failed"

    @staticmethod
    def _stored_tally(graded: list[tuple[RowSummary, Grade | None]], *, gated: bool = True) -> Tally:
        """Suite ``s``'s tally as `with_verdicts` stores it, with one criterion gated at a mean of 0.5
        unless ``gated`` is false."""
        criterion: dict[str, Any] = {"type": "file_exists", "description": "c", "path": "a.txt"}
        if gated:
            criterion["suite_thresholds"] = {"mean": 0.5}
        task = TaskDefinition(
            task_id="s/r", description="d", initial_prompt="go", suite_id="s", success_criteria=[criterion]
        )
        plan = factories.plan(tasks=[factories.task_plan(task=task, load_error=None)])
        return with_verdicts(tallies([r for r, _ in graded]), graded, plan).by_variant_suite["default/s"]

    def test_a_suite_nothing_measured_is_not_evaluated_though_a_row_crashed(self) -> None:
        crashed = [(row(FinalStatus.ERROR, None, has_grade=False), None), (row(FinalStatus.NOT_GRADED, None), None)]
        tally = self._stored_tally(crashed)
        assert tally.graded == 1
        assert gate_verdict(tally) == "not evaluated"
        assert tally.suite is not None
        assert tally.suite.not_evaluated_reason == NO_MEASURED_ROW

    def test_a_gated_suite_with_no_graded_row_has_its_reason(self) -> None:
        tally = self._stored_tally([(row(FinalStatus.NOT_GRADED, None), None)])
        assert tally.graded == 0
        assert tally.suite is not None
        assert tally.suite.not_evaluated_reason == NO_MEASURED_ROW
        assert tally.suite.passed is False
        assert [agg.error for agg in tally.suite.criterion_aggregates] == [MISSING_AGGREGATE]
        assert gate_verdict(tally) == "not evaluated"

    def test_a_gated_suite_whose_rows_all_crashed_has_no_reason(self) -> None:
        tally = self._stored_tally([(row(FinalStatus.ERROR, None, has_grade=False), None)])
        assert tally.graded == 1
        assert tally.suite is not None
        assert tally.suite.not_evaluated_reason is None
        assert gate_verdict(tally) == "failed"

    def test_an_ungated_suite_with_no_graded_row_has_no_reason(self) -> None:
        tally = self._stored_tally([(row(FinalStatus.NOT_GRADED, None), None)], gated=False)
        assert tally.suite is not None
        assert tally.suite.not_evaluated_reason is None
        assert tally.suite.passed is True

    def test_one_graded_failing_row_fails(self) -> None:
        criterion = FileExistsCriterion(description="c", path="a.txt", suite_thresholds={"mean": 0.5})
        summary, grade = graded_row([scored(criterion, 0.0)])
        tally = self._stored_tally([(summary.model_copy(update={"has_grade": True}), grade)])
        assert gate_verdict(tally) == "failed"


class TestWithVerdicts:
    def test_each_variant_suite_gets_its_verdict_and_the_run_its_experiment_statistics(self) -> None:
        criterion = file_exists()
        task = TaskDefinition(
            task_id="s/r", description="d", initial_prompt="go", suite_id="s", success_criteria=[criterion]
        )
        keys = [ReplicateKey(variant_id=variant, task_id="s/r", replicate=0) for variant in ("a", "b")]
        plan = factories.plan(tasks=[factories.task_plan(key=key, task=task, load_error=None) for key in keys])
        graded = [
            (
                row(FinalStatus.SUCCESS, score, key=key, variant_id=key.variant_id),
                factories.grade(criteria=[scored(criterion, score)], weighted_score=Measured(value=score)),
            )
            for key, score in zip(keys, (1.0, 0.0), strict=True)
        ]
        result = with_verdicts(tallies([r for r, _ in graded]), graded, plan)
        verdicts = {name: tally.suite for name, tally in result.by_variant_suite.items()}
        assert set(verdicts) == {"a/s", "b/s"}
        assert [score_value(v.average_weighted_score) for v in verdicts.values() if v is not None] == [1.0, 0.0]
        assert result.experiment is not None
        assert [t.task_id for t in result.experiment.tasks] == ["s/r"]

    def test_a_failed_dataset_row_keeps_its_own_expected_label(self) -> None:
        """Row r1 expects positive and is right; row r2 expects negative and crashed before grading."""
        tasks = {
            row_id: TaskDefinition(
                task_id=f"s/{row_id}",
                description="d",
                initial_prompt="go",
                suite_id="s",
                success_criteria=[classification(expected_label=label)],
            )
            for row_id, label in (("r1", "positive"), ("r2", "negative"))
        }
        keys = {row_id: ReplicateKey(variant_id="default", task_id=f"s/{row_id}", replicate=0) for row_id in tasks}
        plan = factories.plan(
            tasks=[factories.task_plan(key=keys[row_id], task=task, load_error=None) for row_id, task in tasks.items()]
        )
        right = labelled(tasks["r1"].success_criteria[0], "positive", "positive")
        graded = [
            (row(FinalStatus.SUCCESS, 1.0, key=keys["r1"]), factories.grade(criteria=[right])),
            (row(FinalStatus.ERROR, None, key=keys["r2"]), None),
        ]
        result = with_verdicts(tallies([r for r, _ in graded]), graded, plan)
        verdict = result.by_variant_suite["default/s"].suite
        assert verdict is not None
        (agg,) = verdict.criterion_aggregates
        assert [(c.expected, c.observed, c.count) for c in agg.confusion] == [
            ("negative", "(none)", 1),
            ("positive", "positive", 1),
        ]
        assert score_value(verdict.average_weighted_score) == pytest.approx((1.0 + 0.0) / 2)

    @staticmethod
    def _welch(*, a_has_grade: bool) -> tuple[float | None, float | None]:
        """The stored Welch p-value and the raw one: in each of two tasks, ``a`` crashed beside an
        ungraded row and ``b`` scored."""
        rows = [
            summary
            for task_id, score in (("t1", 1.0), ("t2", 0.5))
            for summary in (
                row(FinalStatus.ERROR, None, task_id=task_id, variant_id="a", has_grade=a_has_grade),
                row(FinalStatus.NOT_GRADED, None, task_id=task_id, variant_id="a"),
                row(FinalStatus.SUCCESS, score, task_id=task_id, variant_id="b", has_grade=True),
            )
        ]
        result = with_verdicts(tallies(rows), [(summary, None) for summary in rows], factories.plan(tasks=[]))
        assert result.experiment is not None
        return result.experiment.welch_p_value, welch_between(rows)

    def test_a_variant_nothing_measured_leaves_no_welch_p_value(self) -> None:
        stored, raw = self._welch(a_has_grade=False)
        assert raw is not None
        assert stored is None

    def test_two_measured_variants_keep_the_welch_p_value(self) -> None:
        stored, raw = self._welch(a_has_grade=True)
        assert raw is not None
        assert stored == raw


def _mislabeled() -> list[tuple[str, str]]:
    return [("positive", "positive"), ("negative", "negative"), ("negative", "positive")]


class TestTheSentimentGoldenNumbers:
    """`tasks/sentiment_classification.yaml` over `tasks/datasets/sentiment.jsonl`, re-derived here.

    The YAML's own header comment states ``recall(positive)=1/2``, which is wrong for a model that
    reads the texts correctly: row 3 is positive text labelled negative, so the correct model's
    (expected, observed) pairs are (positive, positive), (negative, negative), (negative, positive).
    """

    @staticmethod
    def _pairs() -> list[tuple[str, str]]:
        rows = [json.loads(line) for line in (REPO / "tasks" / "datasets" / "sentiment.jsonl").read_text().splitlines()]
        assert [r["id"] for r in rows] == ["r1", "r2", "r3"]
        correct = {"r1": "positive", "r2": "negative", "r3": "positive"}
        return [(r["expected"], correct[r["id"]]) for r in rows]

    def test_the_numbers_and_every_declared_threshold(self) -> None:
        criterion = classification(suite_thresholds={"accuracy": 0.6, "macro_f1": 0.5, "recall.positive": 0.9})
        verdict = grade_suite([graded_row([labelled(criterion, e, o)]) for e, o in self._pairs()], [criterion])
        (agg,) = verdict.criterion_aggregates
        assert agg.metrics["accuracy"] == pytest.approx(2 / 3)
        assert agg.metrics["precision.positive"] == pytest.approx(1 / 2)
        assert agg.metrics["recall.positive"] == pytest.approx(1.0)
        assert agg.metrics["precision.negative"] == pytest.approx(1.0)
        assert agg.metrics["recall.negative"] == pytest.approx(1 / 2)
        assert agg.metrics["f1.positive"] == pytest.approx(2 / 3)
        assert agg.metrics["f1.negative"] == pytest.approx(2 / 3)
        assert agg.metrics["macro_f1"] == pytest.approx(2 / 3)
        assert verdict.passed is True


GATED = FileExistsCriterion(description="c", path="a.txt", suite_thresholds={"mean": 0.5})


def _graded_with(
    key: ReplicateKey, criteria: list[BaseSuccessCriterion] | None, score: float
) -> tuple[RowSummary, Grade]:
    """A row whose grade records ``criteria`` as the ones it ran, each result scoring ``score``."""
    grader = Grader(where="host", trigger="evaluate", workspace="path", success_criteria=criteria)
    results = [scored(criterion, score) for criterion in criteria or [GATED]]
    summary = row(FinalStatus.SUCCESS, score, key=key, task_id=key.task_id, has_grade=True)
    return summary, factories.grade(criteria=results, grader=grader, weighted_score=Measured(value=score))


def _suite_of(graded: list[tuple[RowSummary, Grade | None]], planned: BaseSuccessCriterion) -> Tally:
    """Suite ``s``'s stored tally when every plan entry declares ``planned``."""
    plan = factories.plan(
        tasks=[
            factories.task_plan(
                key=summary.key,
                task=TaskDefinition(
                    task_id=summary.key.task_id,
                    description="d",
                    initial_prompt="go",
                    suite_id="s",
                    success_criteria=[planned],
                ),
                load_error=None,
            )
            for summary, _ in graded
        ]
    )
    return with_verdicts(tallies([r for r, _ in graded]), graded, plan).by_variant_suite["default/s"]


class TestTheGradedCriteria:
    """A suite's criteria are the ones its rows' grades record (ADR 0015#suite-criteria-come-from-grades)."""

    def test_rows_graded_with_different_criteria_leave_the_suite_not_evaluated(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        graded: list[tuple[RowSummary, Grade | None]] = [
            _graded_with(factories.KEY, None, 1.0),
            _graded_with(OTHER_KEY, [GATED, file_exists("second")], 1.0),
        ]
        tally = _suite_of(graded, GATED)
        verdict = tally.suite
        assert verdict is not None
        assert verdict.not_evaluated_reason == (
            "the graded rows of default/s ran different criteria; re-grade every row of the suite with one task file"
        )
        assert (verdict.passed, verdict.criterion_aggregates, verdict.average_weighted_score) == (
            False,
            [],
            Unmeasured(),
        )
        assert gate_verdict(tally) == "not evaluated"
        assert verdict.not_evaluated_reason in caplog.text

    def test_rows_with_different_criteria_and_no_threshold_leave_the_suite_ungated(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """ADR 0015#suite-gate-exists-only: a suite that declares no threshold has no gate."""
        bare = FileExistsCriterion(description="c", path="a.txt")
        graded: list[tuple[RowSummary, Grade | None]] = [
            _graded_with(factories.KEY, None, 1.0),
            _graded_with(OTHER_KEY, [bare, file_exists("second")], 1.0),
        ]
        tally = _suite_of(graded, bare)
        assert tally.suite is not None
        assert tally.suite.not_evaluated_reason is None
        assert gate_verdict(tally) is None
        assert [agg.description for agg in tally.suite.criterion_aggregates] == ["c", "second"]
        assert "ran different criteria" not in caplog.text

    def test_a_threshold_in_one_shape_only_leaves_the_suite_not_evaluated(self) -> None:
        bare = FileExistsCriterion(description="c", path="a.txt")
        graded: list[tuple[RowSummary, Grade | None]] = [
            _graded_with(factories.KEY, None, 1.0),
            _graded_with(OTHER_KEY, [GATED], 1.0),
        ]
        tally = _suite_of(graded, bare)
        assert tally.suite is not None
        assert tally.suite.not_evaluated_reason is not None
        assert gate_verdict(tally) == "not evaluated"

    def test_a_changed_threshold_alone_is_another_shape(self) -> None:
        stricter = FileExistsCriterion(description="c", path="a.txt", suite_thresholds={"mean": 0.9})
        graded: list[tuple[RowSummary, Grade | None]] = [
            _graded_with(factories.KEY, None, 1.0),
            _graded_with(OTHER_KEY, [stricter], 1.0),
        ]
        verdict = _suite_of(graded, GATED).suite
        assert verdict is not None
        assert verdict.not_evaluated_reason is not None

    def test_rows_that_differ_only_in_an_expected_label_share_one_shape(self) -> None:
        positive = classification(expected_label="positive", suite_thresholds={"accuracy": 0.5})
        negative = classification(expected_label="negative", suite_thresholds={"accuracy": 0.5})
        graded: list[tuple[RowSummary, Grade | None]] = [
            _graded_with(factories.KEY, [positive], 1.0),
            _graded_with(OTHER_KEY, [negative], 1.0),
        ]
        tally = _suite_of(graded, positive)
        assert tally.suite is not None
        assert tally.suite.not_evaluated_reason is None
        assert [agg.criterion_type for agg in tally.suite.criterion_aggregates] == ["classification_match"]

    def test_none_and_empty_thresholds_are_one_shape(self) -> None:
        bare = FileExistsCriterion(description="c", path="a.txt")
        empty = FileExistsCriterion(description="c", path="a.txt", suite_thresholds={})
        graded: list[tuple[RowSummary, Grade | None]] = [
            _graded_with(factories.KEY, [bare], 1.0),
            _graded_with(OTHER_KEY, [empty], 1.0),
        ]
        verdict = _suite_of(graded, bare).suite
        assert verdict is not None
        assert verdict.not_evaluated_reason is None

    def test_the_recorded_thresholds_gate_the_suite_not_the_plans(self) -> None:
        stricter = FileExistsCriterion(description="c", path="a.txt", suite_thresholds={"mean": 0.9})
        graded: list[tuple[RowSummary, Grade | None]] = [
            _graded_with(factories.KEY, [stricter], 0.6),
            _graded_with(OTHER_KEY, [stricter], 0.6),
        ]
        tally = _suite_of(graded, GATED)
        assert tally.suite is not None
        assert [(c.min_value, c.passed) for c in tally.suite.criterion_aggregates[0].threshold_checks] == [(0.9, False)]
        assert gate_verdict(tally) == "failed"

    def test_a_grade_that_records_no_criteria_takes_the_plans(self) -> None:
        graded: list[tuple[RowSummary, Grade | None]] = [
            _graded_with(factories.KEY, None, 1.0),
            _graded_with(OTHER_KEY, None, 0.0),
        ]
        tally = _suite_of(graded, GATED)
        assert tally.suite is not None
        assert tally.suite.not_evaluated_reason is None
        assert [(c.metric, c.min_value, c.passed) for c in tally.suite.criterion_aggregates[0].threshold_checks] == [
            ("mean", 0.5, True)
        ]

    def test_a_row_with_no_grade_is_not_part_of_the_shape(self) -> None:
        crashed = row(FinalStatus.ERROR, None, key=OTHER_KEY, task_id=OTHER_KEY.task_id)
        graded: list[tuple[RowSummary, Grade | None]] = [
            _graded_with(factories.KEY, [GATED, file_exists("second")], 1.0),
            (crashed, None),
        ]
        verdict = _suite_of(graded, GATED).suite
        assert verdict is not None
        assert verdict.not_evaluated_reason is None
        assert [agg.description for agg in verdict.criterion_aggregates] == ["c", "second"]

    def test_a_failed_row_whose_own_type_differs_at_one_position_takes_the_suites(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Its own criteria have the suite's length; a swapped type must not carry its old label."""
        plain = file_exists()
        failed_row = row(FinalStatus.ERROR, None, key=OTHER_KEY)
        rows = [graded_row([scored(plain, 1.0)]), (failed_row, None)]
        verdict = grade_suite(rows, [plain], row_criteria={failed_row.key: [skill(expected_skill="")]})
        (agg,) = verdict.criterion_aggregates
        assert agg.confusion == []
        assert agg.metrics["mean"] == pytest.approx(0.5)
        assert "has criteria of types ['skill_triggered'] for a suite of ['file_exists']" in caplog.text

    def test_an_unrunnable_row_whose_own_type_differs_takes_the_suites(self) -> None:
        plain = file_exists()
        broken = row(FinalStatus.FAILURE, 0.0, key=OTHER_KEY)
        grade = factories.grade(
            criteria=[unrunnable(plain, "boom")], weighted_score=Measured(value=0.0), verdict="FAIL"
        )
        verdict = grade_suite(
            [graded_row([scored(plain, 1.0)]), (broken, grade)], [plain], row_criteria={broken.key: [skill()]}
        )
        (agg,) = verdict.criterion_aggregates
        assert agg.confusion == []

    def test_a_failed_row_keeps_its_label_after_a_threshold_only_regrade(self) -> None:
        """The suite's criteria are a re-grade's, which only raised a threshold: the row's types still match."""
        regraded = classification(expected_label="positive", suite_thresholds={"accuracy": 0.9})
        own = classification(expected_label="negative")
        failed_row = row(FinalStatus.ERROR, None, key=OTHER_KEY)
        rows = [graded_row([labelled(regraded, "positive", "positive")]), (failed_row, None)]
        (agg,) = grade_suite(rows, [regraded], row_criteria={failed_row.key: [own]}).criterion_aggregates
        assert [(c.expected, c.observed, c.count) for c in agg.confusion] == [
            ("negative", "(none)", 1),
            ("positive", "positive", 1),
        ]
