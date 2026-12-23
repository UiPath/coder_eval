"""The weighted score, the gate and the diagnostics vector.

A result carries the weight and the gating flag that its own criterion gave it. An empty gate
fails closed (ADR 0013#all-gate-fails-no). The model-bound cases live in
`tests/unit/schema/test_criteria_models.py`.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from coder_eval.grading.checkers import NO_TRAJECTORY, error_result, result, unrunnable
from coder_eval.grading.grade import (
    NOT_POST_FAILURE_REASON,
    build_grade,
    diagnostics_for,
    not_evaluated,
    reference_similarity,
    select_gate,
    weave_diagnostics,
    weighted_score,
)
from coder_eval.schema.inputs.criteria import (
    BaseSuccessCriterion,
    CommandExecutedCriterion,
    FileExistsCriterion,
    LLMJudgeCriterion,
    ReferenceComparisonCriterion,
    RunCommandCriterion,
    StopEarlyPolicy,
)
from coder_eval.schema.records.common import Measured, Outcome, Unmeasured, score_value
from coder_eval.schema.records.execution import EarlyStopInfo
from coder_eval.schema.records.grade import CriterionResult, Grader
from tests import factories


GRADER = Grader(where="host", trigger="run", workspace="snapshot")
NOW = datetime(2026, 3, 4, 12, 0, 0, tzinfo=UTC)


def file_criterion(name: str, *, weight: float = 1.0, pass_threshold: float = 0.9) -> FileExistsCriterion:
    return FileExistsCriterion(path=f"{name}.txt", description=name, weight=weight, pass_threshold=pass_threshold)


def scored(criterion: BaseSuccessCriterion, score: float) -> CriterionResult:
    return result(criterion, score=score)


class TestWeightedScore:
    def test_equal_weights_average(self) -> None:
        criteria = [file_criterion(name) for name in "ABC"]
        results = [scored(criteria[0], 1.0), scored(criteria[1], 0.5), scored(criteria[2], 0.0)]
        assert weighted_score(results) == Measured(value=0.5)

    def test_different_weights(self) -> None:
        heavy, light = file_criterion("A", weight=3.0), file_criterion("B", weight=1.0)
        assert weighted_score([scored(heavy, 1.0), scored(light, 0.0)]) == Measured(value=0.75)

    def test_all_perfect(self) -> None:
        criteria = [file_criterion("A", weight=2.0), file_criterion("B"), file_criterion("C", weight=3.0)]
        assert weighted_score([scored(c, 1.0) for c in criteria]) == Measured(value=1.0)

    def test_all_zero(self) -> None:
        criteria = [file_criterion("A"), file_criterion("B")]
        assert weighted_score([scored(c, 0.0) for c in criteria]) == Measured(value=0.0)

    def test_a_single_criterion_is_its_own_score(self) -> None:
        assert weighted_score([scored(file_criterion("A", weight=5.0), 0.7)]) == Measured(value=0.7)

    @pytest.mark.parametrize("weight", [0.01, 1000.0])
    def test_a_weight_at_either_extreme_still_averages_to_the_one_score(self, weight: float) -> None:
        assert weighted_score([scored(file_criterion("A", weight=weight), 0.7)]) == Measured(value=0.7)

    def test_a_zero_weight_criterion_is_excluded(self) -> None:
        informational, real = file_criterion("setup", weight=0.0), file_criterion("real")
        assert weighted_score([scored(informational, 0.0), scored(real, 1.0)]) == Measured(value=1.0)

    def test_all_zero_weights_measure_nothing_rather_than_dividing(self) -> None:
        """Not ``0.0``. R04: nothing was weighed, so nothing was measured."""
        assert weighted_score([scored(file_criterion("A", weight=0.0), 1.0)]) == Unmeasured()

    def test_no_results_measure_nothing(self) -> None:
        assert weighted_score([]) == Unmeasured()

    def test_an_unmeasured_result_is_left_out_of_the_mean(self) -> None:
        measured, skipped = file_criterion("A"), file_criterion("B")
        results = [scored(measured, 0.4), not_evaluated(skipped, "no stream")]
        assert weighted_score(results) == Measured(value=0.4)

    def test_every_result_unmeasured_measures_nothing(self) -> None:
        assert weighted_score([not_evaluated(file_criterion("A"), "no stream")]) == Unmeasured()


class TestPassedIsPerCriterion:
    """Each criterion is gated on its own threshold."""

    def test_a_high_weighted_score_does_not_mask_a_failed_criterion(self) -> None:
        criteria = [file_criterion("crit-0"), file_criterion("crit-1")]
        results = [scored(criteria[0], 1.0), scored(criteria[1], 0.8)]
        assert weighted_score(results) == Measured(value=0.9)
        assert select_gate(None, criteria, results).passed is False

    def test_all_pass_when_every_criterion_meets_its_threshold(self) -> None:
        criteria = [file_criterion("crit-0"), file_criterion("crit-1")]
        results = [scored(criteria[0], 0.95), scored(criteria[1], 0.92)]
        assert select_gate(None, criteria, results).passed is True

    def test_thresholds_are_enforced_independently(self) -> None:
        critical = file_criterion("crit-0", weight=3.0, pass_threshold=1.0)
        optional = file_criterion("crit-1", pass_threshold=0.5)
        criteria = [critical, optional]
        near = [scored(critical, 0.99), scored(optional, 1.0)]
        boundary = [scored(critical, 1.0), scored(optional, 0.5)]
        assert select_gate(None, criteria, near).passed is False
        assert select_gate(None, criteria, boundary).passed is True

    def test_a_heavy_pass_cannot_rescue_a_light_failure(self) -> None:
        heavy, light = file_criterion("crit-0", weight=10.0), file_criterion("crit-1")
        results = [scored(heavy, 1.0), scored(light, 0.5)]
        assert score_value(weighted_score(results)) == pytest.approx(0.954545, abs=1e-5)
        assert select_gate(None, [heavy, light], results).passed is False

    def test_a_zero_weight_criterion_cannot_flip_the_gate(self) -> None:
        real, informational = file_criterion("crit-0"), file_criterion("crit-1", weight=0.0)
        results = [scored(real, 1.0), scored(informational, 0.0)]
        assert weighted_score(results) == Measured(value=1.0)
        assert select_gate(None, [real, informational], results).passed is True

    def test_a_zero_weight_criterion_does_not_rescue_a_gating_failure(self) -> None:
        real, informational = file_criterion("crit-0"), file_criterion("crit-1", weight=0.0)
        results = [scored(real, 0.5), scored(informational, 1.0)]
        assert select_gate(None, [real, informational], results).passed is False

    @pytest.mark.parametrize(("score", "expected"), [(0.9, True), (0.95, True), (0.89, False), (0.0, False)])
    def test_passed_is_derived_from_the_criterions_own_threshold(self, score: float, expected: bool) -> None:
        assert scored(file_criterion("A"), score).passed is expected

    def test_a_low_threshold_admits_a_partial_score(self) -> None:
        assert scored(file_criterion("A", pass_threshold=0.5), 0.6).passed is True

    def test_a_threshold_of_zero_always_passes(self) -> None:
        assert scored(file_criterion("A", pass_threshold=0.0), 0.0).passed is True

    def test_a_threshold_of_one_requires_perfection(self) -> None:
        criterion = file_criterion("A", pass_threshold=1.0)
        assert scored(criterion, 0.99).passed is False
        assert scored(criterion, 1.0).passed is True


class TestTheGateFailsClosed:
    """An empty gate is not a PASS; a row must earn its PASS."""

    def test_a_task_of_purely_informational_criteria_does_not_pass(self) -> None:
        criteria = [file_criterion("A", weight=0.0), file_criterion("B", weight=0.0)]
        results = [scored(c, 0.0) for c in criteria]
        assert select_gate(None, criteria, results).passed is False

    def test_no_criteria_at_all_does_not_pass(self) -> None:
        gate = select_gate(None, [], [])
        assert (gate.kind, gate.passed, gate.threshold) == ("all", False, 1.0)

    def test_a_row_whose_every_gating_criterion_is_undecided_does_not_pass(self) -> None:
        judge = LLMJudgeCriterion(description="j", prompt="p", enabled=False)
        results = [result(judge, score=None, status="not_evaluated", details="(skipped)")]
        assert select_gate(None, [judge], results).passed is False


class TestAnUndecidedCriterionIsLeftOutOfTheAllGate:
    """R04: a disabled judge neither passes nor fails the row."""

    def test_a_disabled_judge_beside_a_passing_criterion_passes(self) -> None:
        judge = LLMJudgeCriterion(description="j", prompt="p", enabled=False)
        criteria = [file_criterion("A"), judge]
        results = [scored(criteria[0], 1.0), result(judge, score=None, status="not_evaluated", details="(skipped)")]
        assert select_gate(None, criteria, results).passed is True

    def test_a_disabled_judge_beside_a_failing_criterion_fails(self) -> None:
        judge = LLMJudgeCriterion(description="j", prompt="p", enabled=False)
        criteria = [file_criterion("A"), judge]
        results = [scored(criteria[0], 0.0), result(judge, score=None, status="not_evaluated", details="(skipped)")]
        assert select_gate(None, criteria, results).passed is False

    def test_an_errored_criterion_still_fails(self) -> None:
        criteria = [file_criterion("A"), file_criterion("B")]
        results = [scored(criteria[0], 1.0), result(criteria[1], score=0.0, status="error", error="boom")]
        assert select_gate(None, criteria, results).passed is False


class TestAnUnrunnableCriterion:
    """A gating criterion that lacked its evidence fails the gate; its score stays unmeasured.

    The row's weighted score counts it as 0.0.
    """

    @staticmethod
    def guard(*, weight: float = 1.0) -> CommandExecutedCriterion:
        return CommandExecutedCriterion(description="ran ls", command_pattern="ls", min_count=1, weight=weight)

    def test_an_unrunnable_gating_criterion_fails_the_all_gate(self) -> None:
        guard = self.guard()
        criteria = [file_criterion("A"), guard]
        results = [scored(criteria[0], 1.0), unrunnable(guard, NO_TRAJECTORY)]
        assert select_gate(None, criteria, results).passed is False
        assert weighted_score(results) == Measured(value=0.5)
        assert results[1].score == Unmeasured()

    def test_only_an_unrunnable_gating_criterion_scores_a_measured_zero(self) -> None:
        assert weighted_score([unrunnable(self.guard(), NO_TRAJECTORY)]) == Measured(value=0.0)

    def test_an_unrunnable_non_gating_criterion_leaves_the_weighted_score(self) -> None:
        results = [scored(file_criterion("A"), 1.0), unrunnable(self.guard(weight=0.0), NO_TRAJECTORY)]
        assert weighted_score(results) == Measured(value=1.0)

    def test_a_not_evaluated_result_beside_an_unrunnable_one_is_left_out(self) -> None:
        results = [not_evaluated(file_criterion("A"), "(skipped)"), unrunnable(self.guard(), NO_TRAJECTORY)]
        assert weighted_score(results) == Measured(value=0.0)

    def test_the_unrunnable_zero_is_weighted_like_any_score(self) -> None:
        results = [scored(file_criterion("A", weight=3.0), 1.0), unrunnable(self.guard(), NO_TRAJECTORY)]
        assert weighted_score(results) == Measured(value=0.75)

    def test_a_captured_exception_is_counted_once(self) -> None:
        results = [scored(file_criterion("A"), 1.0), error_result(file_criterion("B"), RuntimeError("boom"))]
        assert weighted_score(results) == Measured(value=0.5)

    def test_an_unrunnable_armed_criterion_counts_as_failed(self) -> None:
        unrun, passing = TestTheArmedGate.armed(description="unrun"), TestTheArmedGate.armed(description="passing")
        results = [unrunnable(unrun, NO_TRAJECTORY), scored(passing, 1.0)]
        gate = select_gate(TestTheArmedGate.stopped(threshold=1.0), [unrun, passing], results)  # type: ignore[arg-type]
        assert gate.passed is False

    def test_an_unrunnable_non_gating_criterion_leaves_the_gate(self) -> None:
        guard = CommandExecutedCriterion(description="ran ls", command_pattern="ls", min_count=1, weight=0.0)
        criteria = [file_criterion("A"), guard]
        results = [scored(criteria[0], 1.0), unrunnable(guard, NO_TRAJECTORY)]
        assert select_gate(None, criteria, results).passed is True


class TestTheArmedGate:
    """`pipeline/legacy/reader.py`'s rule: the armed subset decides when the run stopped early."""

    @staticmethod
    def armed(**overrides: object) -> CommandExecutedCriterion:
        defaults: dict[str, object] = {
            "description": "armed",
            "tool_name": "Bash",
            "command_pattern": "pytest",
            "require_success": True,
            "stop_early": StopEarlyPolicy(),
        }
        return CommandExecutedCriterion(**(defaults | overrides))  # type: ignore[arg-type]

    @staticmethod
    def stopped(threshold: float = 0.6) -> object:
        return factories.execution(
            outcome=Outcome.STOPPED_EARLY,
            early_stop=EarlyStopInfo(
                reason="criterion_passed",
                deciding_criterion_type="command_executed",
                deciding_criterion_description="armed",
                sdk_turn_index=1,
                tool_call_index=2,
                elapsed_seconds=1.0,
                gate_threshold=threshold,
            ),
        )

    def test_the_armed_subset_alone_decides(self) -> None:
        armed, unarmed = self.armed(), file_criterion("other")
        results = [scored(armed, 1.0), scored(unarmed, 0.0)]
        gate = select_gate(self.stopped(), [armed, unarmed], results)  # type: ignore[arg-type]
        assert (gate.kind, gate.passed, gate.threshold) == ("armed", True, 0.6)

    def test_an_armed_score_below_the_threshold_fails(self) -> None:
        armed = self.armed()
        gate = select_gate(self.stopped(), [armed], [scored(armed, 0.5)])  # type: ignore[arg-type]
        assert (gate.kind, gate.passed) == ("armed", False)

    def test_an_unmeasured_armed_set_fails_closed(self) -> None:
        armed = self.armed()
        results = [not_evaluated(armed, "no trajectory")]
        gate = select_gate(self.stopped(), [armed], results)  # type: ignore[arg-type]
        assert gate.passed is False

    def test_a_zero_gate_threshold_falls_back_to_one(self) -> None:
        """``EarlyStopInfo`` admits 0.0; ``plan`` refuses it, and the projection reads it as 1.0."""
        armed = self.armed()
        gate = select_gate(self.stopped(threshold=0.0), [armed], [scored(armed, 1.0)])  # type: ignore[arg-type]
        assert (gate.passed, gate.threshold) == (True, 1.0)

    def test_a_fractional_armed_score_below_its_own_threshold_fails_even_above_the_gate(self) -> None:
        """One of two matches is a 0.5 score, which fails its 0.9 threshold and so counts 0."""
        armed = self.armed(min_count=2)
        gate = select_gate(self.stopped(threshold=0.5), [armed], [scored(armed, 0.5)])  # type: ignore[arg-type]
        assert gate.passed is False

    def test_a_fractional_armed_score_at_its_threshold_passes_a_full_gate(self) -> None:
        armed = self.armed(pass_threshold=0.8)
        gate = select_gate(self.stopped(threshold=1.0), [armed], [scored(armed, 0.85)])  # type: ignore[arg-type]
        assert gate.passed is True

    @pytest.mark.parametrize(("threshold", "expected"), [(0.25, True), (0.3, False)])
    def test_two_armed_criteria_weigh_their_pass_fail_not_their_scores(self, threshold: float, expected: bool) -> None:
        heavy = self.armed(description="heavy", weight=3.0)
        light = self.armed(description="light", weight=1.0)
        results = [scored(heavy, 0.8), scored(light, 1.0)]
        gate = select_gate(self.stopped(threshold=threshold), [heavy, light], results)  # type: ignore[arg-type]
        assert gate.passed is expected

    def test_an_unmeasured_armed_result_is_left_out_of_the_share(self) -> None:
        skipped, measured = self.armed(description="skipped"), self.armed(description="measured")
        results = [not_evaluated(skipped, "no trajectory"), scored(measured, 1.0)]
        gate = select_gate(self.stopped(threshold=1.0), [skipped, measured], results)  # type: ignore[arg-type]
        assert gate.passed is True

    def test_an_errored_armed_result_fails_the_share_even_at_a_zero_pass_threshold(self) -> None:
        """An errored result has ``passed=False``, so it counts 0, where 0.12.7 counts 1."""
        errored = self.armed(description="errored", pass_threshold=0.0)
        passing = self.armed(description="passing")
        results = [error_result(errored, RuntimeError("boom")), scored(passing, 1.0)]
        gate = select_gate(self.stopped(threshold=1.0), [errored, passing], results)  # type: ignore[arg-type]
        assert gate.passed is False

    def test_an_errored_armed_result_alone_fails(self) -> None:
        errored = self.armed(pass_threshold=0.0)
        results = [error_result(errored, RuntimeError("boom"))]
        gate = select_gate(self.stopped(threshold=1.0), [errored], results)  # type: ignore[arg-type]
        assert gate.passed is False

    def test_without_an_early_stop_the_gate_is_the_all_gate(self) -> None:
        criterion = file_criterion("A")
        gate = select_gate(factories.execution(), [criterion], [scored(criterion, 1.0)])  # type: ignore[arg-type]
        assert (gate.kind, gate.threshold) == ("all", 1.0)

    def test_a_result_list_that_does_not_match_the_criteria_is_refused(self) -> None:
        armed = self.armed()
        with pytest.raises(ValueError, match="one result per criterion"):
            select_gate(self.stopped(), [armed, file_criterion("other")], [scored(armed, 1.0)])  # type: ignore[arg-type]

    def test_a_terminal_failure_that_also_stopped_early_fails_without_misaligning(self) -> None:
        armed = self.armed()
        early_stop = self.stopped().early_stop  # type: ignore[attr-defined]
        grade = build_grade(
            criteria=[armed],
            results=[scored(armed, 1.0)],
            execution=factories.execution(outcome=Outcome.TIMEOUT, early_stop=early_stop),
            grader=GRADER,
            graded_at=NOW,
        )
        assert (grade.gate.kind, grade.verdict) == ("armed", "FAIL")


class TestDiagnostics:
    def test_only_deterministic_read_only_criteria_can_run_post_failure(self) -> None:
        judge = LLMJudgeCriterion(description="judge", prompt="grade it")
        criteria: list[BaseSuccessCriterion] = [file_criterion("A"), judge, file_criterion("B")]
        assert [index for index, _ in diagnostics_for(criteria)] == [0, 2]

    def test_a_run_command_runs_post_failure_only_when_declared_read_only(self) -> None:
        declared = RunCommandCriterion(description="declared", command="true", read_only=True)
        default = RunCommandCriterion(description="default", command="true")
        criteria: list[BaseSuccessCriterion] = [default, declared]
        assert [index for index, _ in diagnostics_for(criteria)] == [1]

    def test_the_vector_is_positional_with_a_placeholder_for_the_rest(self) -> None:
        judge = LLMJudgeCriterion(description="judge", prompt="grade it")
        first, last = file_criterion("A"), file_criterion("B")
        criteria: list[BaseSuccessCriterion] = [first, judge, last]
        woven = weave_diagnostics(criteria, [scored(first, 1.0), scored(last, 0.0)])
        assert [r.description for r in woven] == ["A", "judge", "B"]
        assert woven[1].status == "not_evaluated"
        assert woven[1].score == Unmeasured()
        assert NOT_POST_FAILURE_REASON in (woven[1].details or "")

    def test_a_short_checked_list_is_a_loud_error(self) -> None:
        criteria: list[BaseSuccessCriterion] = [file_criterion("A"), file_criterion("B")]
        with pytest.raises(ValueError, match="returned 1 results for 2 criteria"):
            weave_diagnostics(criteria, [scored(criteria[0], 1.0)])

    def test_a_placeholder_carries_the_reason_it_was_given(self) -> None:
        placeholder = not_evaluated(file_criterion("A"), "the sandbox was unavailable")
        assert placeholder.details == "Not evaluated after terminal agent failure: the sandbox was unavailable."
        assert placeholder.passed is None


class TestReferenceSimilarity:
    def test_the_first_reference_comparison_score_is_carried(self) -> None:
        reference = ReferenceComparisonCriterion(
            description="ref", agent_file="a.py", reference_file="a.py", pass_threshold=0.5
        )
        results = [scored(file_criterion("A"), 1.0), scored(reference, 0.42)]
        assert reference_similarity(results) == Measured(value=0.42)

    def test_without_one_it_is_unmeasured(self) -> None:
        assert reference_similarity([scored(file_criterion("A"), 1.0)]) == Unmeasured()


class TestBuildGrade:
    def test_a_completed_run_carries_its_criteria_and_a_verdict(self) -> None:
        criterion = file_criterion("A")
        grade = build_grade(
            criteria=[criterion],
            results=[scored(criterion, 1.0)],
            execution=factories.execution(),
            grader=GRADER,
            graded_at=NOW,
        )
        assert grade.verdict == "PASS"
        assert grade.weighted_score == Measured(value=1.0)
        assert [r.description for r in grade.criteria] == ["A"]
        assert grade.diagnostics == []

    def test_a_failing_criterion_makes_the_verdict_fail(self) -> None:
        criterion = file_criterion("A")
        grade = build_grade(
            criteria=[criterion],
            results=[scored(criterion, 0.0)],
            execution=factories.execution(),
            grader=GRADER,
            graded_at=NOW,
        )
        assert grade.verdict == "FAIL"

    def test_without_an_execution_record_the_results_are_still_scored(self) -> None:
        criterion = file_criterion("A")
        grade = build_grade(
            criteria=[criterion], results=[scored(criterion, 1.0)], execution=None, grader=GRADER, graded_at=NOW
        )
        assert grade.verdict == "PASS"
        assert len(grade.criteria) == 1

    def test_a_capped_run_is_still_graded(self) -> None:
        """`TOOL_CALL_CAP` is not a terminal agent failure, so the run is scored."""
        criterion = file_criterion("A")
        grade = build_grade(
            criteria=[criterion],
            results=[scored(criterion, 1.0)],
            execution=factories.execution(outcome=Outcome.TOOL_CALL_CAP),
            grader=GRADER,
            graded_at=NOW,
        )
        assert [r.description for r in grade.criteria] == ["A"]
        assert grade.diagnostics == []
        assert grade.verdict == "PASS"

    @pytest.mark.parametrize(
        "outcome", [Outcome.CRASHED, Outcome.TIMEOUT, Outcome.TOKEN_BUDGET, Outcome.COST_BUDGET, Outcome.BUILD_FAILED]
    )
    def test_every_terminal_outcome_records_diagnostics(self, outcome: Outcome) -> None:
        criterion = file_criterion("A")
        grade = build_grade(
            criteria=[criterion],
            results=[scored(criterion, 1.0)],
            execution=factories.execution(outcome=outcome),
            grader=GRADER,
            graded_at=NOW,
        )
        assert grade.criteria == []
        assert len(grade.diagnostics) == 1

    def test_a_terminal_failure_records_diagnostics_and_no_criteria(self) -> None:
        criterion = file_criterion("A")
        grade = build_grade(
            criteria=[criterion],
            results=[scored(criterion, 1.0)],
            execution=factories.execution(outcome=Outcome.CRASHED),
            grader=GRADER,
            graded_at=NOW,
        )
        assert grade.criteria == []
        assert [r.description for r in grade.diagnostics] == ["A"]
        assert grade.weighted_score == Unmeasured()
        assert grade.verdict == "FAIL"

    def test_a_vector_shorter_than_the_criteria_is_refused(self) -> None:
        """Positional alignment is what a reader indexes by; a short list would misalign it."""
        criteria: list[BaseSuccessCriterion] = [file_criterion("A"), file_criterion("B")]
        with pytest.raises(ValueError, match="one result per criterion"):
            build_grade(
                criteria=criteria,
                results=[scored(criteria[0], 1.0)],
                execution=factories.execution(outcome=Outcome.CRASHED),
                grader=GRADER,
                graded_at=NOW,
            )

    def test_a_woven_diagnostics_vector_is_what_a_terminal_failure_takes(self) -> None:
        judge = LLMJudgeCriterion(description="judge", prompt="grade it")
        artifact = file_criterion("A")
        criteria: list[BaseSuccessCriterion] = [artifact, judge]
        grade = build_grade(
            criteria=criteria,
            results=weave_diagnostics(criteria, [scored(artifact, 1.0)]),
            execution=factories.execution(outcome=Outcome.CRASHED),
            grader=GRADER,
            graded_at=NOW,
        )
        assert [r.status for r in grade.diagnostics] == ["evaluated", "not_evaluated"]

    def test_a_terminal_failure_has_no_reference_similarity(self) -> None:
        reference = ReferenceComparisonCriterion(
            description="ref", agent_file="a.py", reference_file="a.py", pass_threshold=0.5
        )
        grade = build_grade(
            criteria=[reference],
            results=[scored(reference, 0.3)],
            execution=factories.execution(outcome=Outcome.TIMEOUT),
            grader=GRADER,
            graded_at=NOW,
        )
        assert grade.reference_similarity == Unmeasured()
        assert [result.score for result in grade.diagnostics] == [Measured(value=0.3)]
