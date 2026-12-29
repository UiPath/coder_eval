"""``row_summary``: what each row field reads, and what a replicate with no trajectory yields."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from coder_eval.grading.grade import not_evaluated
from coder_eval.pipeline.legacy.compat import task_json_view
from coder_eval.schema.inputs.criteria import FileExistsCriterion
from coder_eval.schema.records.common import (
    Cost,
    ErrorCategory,
    FailureBoundary,
    Measured,
    Outcome,
    ReplicateKey,
    Unmeasured,
    Usage,
    score_value,
)
from coder_eval.schema.records.execution import (
    DialogInfo,
    EarlyStopInfo,
    EnvironmentInfo,
    ExecutionError,
    ExecutionRecord,
    Identity,
    PhaseTiming,
    PlanRef,
    Versions,
)
from coder_eval.schema.records.extension import Applied, HarnessInfo, Requested
from coder_eval.schema.records.grade import CriterionResult, JudgeDetail
from coder_eval.schema.records.index import (
    ROW_ERROR_MESSAGE_MAX_CHARS,
    RowSummary,
    assistant_turns,
    not_started_row,
    row_summary,
)
from coder_eval.schema.records.plan import TaskPlan
from coder_eval.schema.records.replicate import Replicate
from coder_eval.schema.status import FinalStatus
from tests import factories


def _trajectory():
    steps = [
        factories.user_step(1, 1),
        factories.tool_step(2, 1, call_id="t1"),
        factories.tool_step(3, 1, call_id="t2"),
    ]
    return factories.trajectory(steps)


def test_a_graded_row_reads_the_records_and_the_views() -> None:
    row = row_summary(
        Replicate(
            factories.task_plan(tags=["smoke"], task_path="tasks/smoke.yaml"),
            factories.execution(timing=PhaseTiming(total_ms=1500.0)),
            _trajectory(),
            (factories.grade(),),
        ),
    )
    assert row.status is FinalStatus.SUCCESS
    assert row.category == "succeeded"
    assert row.duration == 1.5
    assert row.tags == ["smoke"]
    assert row.task_path == "tasks/smoke.yaml"
    assert row.iteration_count == 1
    assert row.actual_commands == 2
    assert row.visible_turns == 3
    assert row.total_turns == 2
    assert row.has_final_reply is True
    assert isinstance(row.weighted_score, Measured)
    assert [digest.command_count for digest in row.iterations] == [2]
    assert [digest.assistant_turn_count for digest in row.iterations] == [2]


def test_a_replicate_with_no_trajectory_reports_nothing_instead_of_zero() -> None:
    row = row_summary(Replicate(factories.task_plan(), factories.execution(), None, ()))
    assert row.status is FinalStatus.NOT_GRADED
    assert row.actual_commands is None
    assert isinstance(row.commands_efficiency, Unmeasured)
    assert (row.startup_ms, row.generation_ms, row.tool_ms, row.teardown_ms) == (None, None, None, None)
    assert row.iterations == []
    assert isinstance(row.weighted_score, Unmeasured)
    assert row.has_grade is False


def test_a_diagnostic_grade_marks_the_row_graded_with_no_measured_score() -> None:
    grade = factories.grade(weighted_score=Unmeasured(), verdict="FAIL", criteria=[])
    row = row_summary(Replicate(factories.task_plan(), factories.execution(outcome=Outcome.TIMEOUT), None, (grade,)))
    assert row.has_grade is True
    assert isinstance(row.weighted_score, Unmeasured)


def test_the_row_carries_the_agent_setup_and_grading_time() -> None:
    """The agent's own turns, the workspace build and the grade: three clocks, none of them the total."""
    row = row_summary(
        Replicate(
            factories.task_plan(),
            factories.execution(timing=PhaseTiming(total_ms=1500.0, setup_ms=300.0)),
            factories.trajectory(turns=[factories.turn_entry(1), factories.turn_entry(2)]),
            (factories.grade(duration_ms=250.0),),
        ),
    )
    assert (row.agent_wall_ms, row.setup_ms, row.grading_ms) == (800.0, 300.0, 250.0)


def test_an_ungraded_row_has_no_grading_time() -> None:
    row = row_summary(Replicate(factories.task_plan(), factories.execution(), None, ()))
    assert (row.agent_wall_ms, row.grading_ms) == (None, None)


def test_the_token_buckets_and_the_derived_total() -> None:
    execution = factories.execution(usage=Usage(uncached_input=1, output=2, cache_creation=3, cache_read=4))
    row = row_summary(Replicate(factories.task_plan(), execution, None, ()))
    assert (row.input_tokens, row.output_tokens) == (1, 2)
    assert (row.cache_creation_input_tokens, row.cache_read_input_tokens) == (3, 4)
    assert row.total_tokens == 10


def test_an_unreported_usage_leaves_the_total_unmeasured() -> None:
    row = row_summary(Replicate(factories.task_plan(), factories.execution(), None, ()))
    assert row.total_tokens is None


def test_the_three_costs_add_up_to_the_row_total() -> None:
    execution = factories.execution(
        cost=Cost(usd=1.0, source="native"),
        dialog=DialogInfo(
            n_trials=1, trial_index=0, total_turns=1, stop_reason="stop_token", cost=Cost(usd=0.25, source="rate_card")
        ),
    )
    grade = factories.grade(
        criteria=[
            CriterionResult(
                type="llm_judge",
                description="d",
                weight=1.0,
                pass_threshold=0.9,
                gating=True,
                score=Measured(value=1.0),
                status="evaluated",
                detail=JudgeDetail(),
                cost=Cost(usd=0.5, source="native"),
            )
        ]
    )
    row = row_summary(Replicate(factories.task_plan(), execution, None, (grade,)))
    assert (row.agent_cost_usd, row.judge_cost_usd, row.simulator_cost_usd) == (1.0, 0.5, 0.25)
    assert row.total_cost_usd == 1.75


def _costed_row(*, agent: Cost, judge: Cost | None, simulator: Cost) -> RowSummary:
    execution = factories.execution(
        cost=agent,
        dialog=DialogInfo(n_trials=1, trial_index=0, total_turns=1, stop_reason="stop_token", cost=simulator),
    )
    grade = factories.grade(criteria=[_judged(judge)])
    return row_summary(Replicate(factories.task_plan(), execution, None, (grade,)))


def _judged(cost: Cost | None) -> CriterionResult:
    return CriterionResult(
        type="llm_judge",
        description="d",
        weight=1.0,
        pass_threshold=0.9,
        gating=True,
        score=Measured(value=1.0),
        status="evaluated",
        detail=JudgeDetail(),
        cost=cost,
    )


_PRICED = Cost(usd=0.5, source="rate_card")
_FLOOR = Cost(usd=0.5, source="rate_card", complete=False)
_LLM_JUDGE = {"type": "llm_judge", "description": "j", "prompt": "is it good?"}


def _dialog_plan(check_criteria: str, *criteria: dict[str, object]) -> TaskPlan:
    simulation = {"enabled": True, "persona": "p", "goal": "g", "check_criteria": check_criteria}
    task = factories.task(simulation=simulation, success_criteria=list(criteria))
    return factories.task_plan(task=task, load_error=None)


def _dialog_execution(outcome: Outcome = Outcome.COMPLETED) -> ExecutionRecord:
    return factories.execution(
        outcome=outcome,
        cost=_PRICED,
        dialog=DialogInfo(n_trials=1, trial_index=0, total_turns=2, stop_reason="stop_token", cost=_PRICED),
    )


@pytest.mark.parametrize(
    ("check_criteria", "complete"), [("end_of_dialog", True), ("every_turn", False), ("both", False)]
)
def test_a_judge_checked_between_turns_makes_the_row_a_floor(check_criteria: str, complete: bool) -> None:
    """The between-turn judge calls are not booked on the row, so its total is a floor."""
    grade = factories.grade(criteria=[_judged(_PRICED)])
    row = row_summary(Replicate(_dialog_plan(check_criteria, _LLM_JUDGE), _dialog_execution(), None, (grade,)))
    assert row.cost_complete is complete


@pytest.mark.parametrize(("paid", "complete"), [(True, False), (False, True)])
def test_any_criterion_that_makes_paid_calls_between_turns_makes_the_row_a_floor(
    monkeypatch: pytest.MonkeyPatch, paid: bool, complete: bool
) -> None:
    monkeypatch.setattr(FileExistsCriterion, "makes_paid_calls", paid)
    exists = {"type": "file_exists", "description": "d", "path": "x"}
    row = row_summary(Replicate(_dialog_plan("every_turn", exists), _dialog_execution(), None, (factories.grade(),)))
    assert row.cost_complete is complete


@pytest.mark.parametrize("check_criteria", ["every_turn", "both"])
@pytest.mark.parametrize("outcome", [Outcome.CRASHED, Outcome.TOKEN_BUDGET])
def test_a_dialog_that_checked_judges_between_turns_is_incomplete_when_the_last_grade_has_none(
    check_criteria: str, outcome: Outcome
) -> None:
    """A crash or a budget stop runs only the diagnostics, so the last grade holds no judge detail;
    the judges that ran between the turns are still not booked (ADR 0008#row-complete-covers-every-part)."""
    entry = _dialog_plan(check_criteria, _LLM_JUDGE)
    assert entry.task is not None
    placeholder = not_evaluated(entry.task.success_criteria[0], "the agent crashed")
    grade = factories.grade(criteria=[], diagnostics=[placeholder], verdict="FAIL")
    row = row_summary(Replicate(entry, _dialog_execution(outcome), None, (grade,)))
    assert row.judge_cost_usd is None
    assert row.cost_complete is False


@pytest.mark.parametrize(
    "criteria",
    [
        [{"type": "file_exists", "description": "c", "path": "out.txt"}],
        [{**_LLM_JUDGE, "enabled": False}],
    ],
    ids=["no judge", "a disabled judge"],
)
def test_a_dialog_that_plans_no_enabled_judge_keeps_its_cost_complete(criteria: list[dict[str, object]]) -> None:
    row = row_summary(Replicate(_dialog_plan("every_turn", *criteria), _dialog_execution(), None, ()))
    assert row.cost_complete is True


def test_a_migrated_plan_with_no_task_takes_its_cost_complete_from_its_parts() -> None:
    """A migrated entry holds no task, so no between-turn rule applies and nothing raises."""
    entry = factories.task_plan()
    assert entry.task is None
    grade = factories.grade(criteria=[_judged(_PRICED)])
    assert row_summary(Replicate(entry, _dialog_execution(), None, (grade,))).cost_complete is True
    floor = factories.grade(criteria=[_judged(_FLOOR)])
    assert row_summary(Replicate(entry, _dialog_execution(), None, (floor,))).cost_complete is False


@pytest.mark.parametrize(
    ("agent", "judge", "simulator", "complete"),
    [
        (_FLOOR, _PRICED, _PRICED, False),
        (_PRICED, _FLOOR, _PRICED, False),
        (_PRICED, _PRICED, _FLOOR, False),
        (_PRICED, _PRICED, _PRICED, True),
        (_PRICED, None, _PRICED, True),
    ],
    ids=["agent", "judge", "simulator", "none", "judge_without_cost"],
)
def test_cost_complete_is_false_when_any_part_of_the_total_is_a_floor(
    agent: Cost, judge: Cost | None, simulator: Cost, complete: bool
) -> None:
    """A judge detail that carries no cost leaves the flag as it is."""
    assert _costed_row(agent=agent, judge=judge, simulator=simulator).cost_complete is complete


@pytest.mark.parametrize(
    ("usage", "complete"), [(Usage(output=0), True), (Usage(), True), (Usage(output=1), False)], ids=str
)
def test_only_tokens_that_nothing_priced_make_a_check_a_floor(usage: Usage, complete: bool) -> None:
    grade = factories.grade(criteria=[_judged(Cost()).model_copy(update={"usage": usage})])
    row = row_summary(Replicate(factories.task_plan(), factories.execution(cost=_PRICED), None, (grade,)))
    assert row.cost_complete is complete


def test_an_unpriced_row_keeps_every_cost_none() -> None:
    row = row_summary(Replicate(factories.task_plan(), factories.execution(), None, (factories.grade(),)))
    assert (row.agent_cost_usd, row.judge_cost_usd, row.simulator_cost_usd, row.total_cost_usd) == (None,) * 4


def test_the_error_message_is_capped_for_the_index() -> None:
    error = ExecutionError(category=ErrorCategory.AGENT_CRASH, message="x" * 500)
    row = row_summary(
        Replicate(factories.task_plan(), factories.execution(outcome=Outcome.CRASHED, error=error), None, ())
    )
    assert row.error_message is not None
    assert len(row.error_message) == ROW_ERROR_MESSAGE_MAX_CHARS + 1
    assert row.error_category == "agent_crash"


def test_the_row_carries_the_boundary_and_its_bucket() -> None:
    error = ExecutionError(category=ErrorCategory.SANDBOX_SETUP_ERROR, boundary=FailureBoundary.SANDBOX, message="x")
    execution = factories.execution(outcome=Outcome.BUILD_FAILED, error=error)
    row = row_summary(Replicate(factories.task_plan(), execution, None, ()))
    assert (row.error_boundary, row.category) == (FailureBoundary.SANDBOX, "infra_error")


@pytest.mark.parametrize(
    ("outcome", "tool_calls", "max_turns"),
    [(Outcome.TOOL_CALL_CAP, True, False), (Outcome.MODEL_TURN_CAP, False, True)],
)
def test_each_cap_sets_its_own_row_flag(outcome: Outcome, tool_calls: bool, max_turns: bool) -> None:
    row = row_summary(Replicate(factories.task_plan(), factories.execution(outcome=outcome), None, ()))
    assert (row.tool_calls_exhausted, row.max_turns_exhausted) == (tool_calls, max_turns)


def test_a_completed_run_does_not_claim_a_cap() -> None:
    row = row_summary(Replicate(factories.task_plan(), factories.execution(), None, ()))
    assert (row.tool_calls_exhausted, row.max_turns_exhausted) == (False, False)


def test_an_early_stop_fills_its_four_row_fields() -> None:
    early_stop = EarlyStopInfo(
        reason="criterion_passed",
        deciding_criterion_type="file_exists",
        deciding_criterion_description="the file",
        sdk_turn_index=1,
        tool_call_index=2,
        elapsed_seconds=1.0,
        tool_calls_remaining_at_stop=7,
        gate_threshold=0.8,
    )
    row = row_summary(Replicate(factories.task_plan(), factories.execution(early_stop=early_stop), None, ()))
    assert row.stopped_early is True
    assert row.early_stop_reason == "criterion_passed"
    assert row.tool_calls_remaining_at_stop == 7
    assert row.gate_threshold == 0.8


def test_commands_efficiency_needs_both_an_actual_and_a_target() -> None:
    entry = factories.task_plan(task=factories.task(expected_commands=1), load_error=None)
    row = row_summary(Replicate(entry, factories.execution(), _trajectory(), ()))
    assert row.expected_commands == 1
    assert score_value(row.commands_efficiency) == 0.5


def test_the_harness_and_the_environment_reach_the_row() -> None:
    execution = factories.execution(
        harness=HarnessInfo(kind="codex", version="0.144.4", applied=Applied(model="gpt-5", launch_options={"a": 1})),
        environment=EnvironmentInfo(
            kind="docker", isolation="container", versions=Versions(installed_tools={"pkg": "1.0"})
        ),
    )
    row = row_summary(Replicate(factories.task_plan(), execution, None, ()))
    assert (row.harness_kind, row.harness_version, row.model_used) == ("codex", "0.144.4", "gpt-5")
    assert row.sdk_options == {"a": 1}
    assert row.installed_tools == {"pkg": "1.0"}


def test_an_empty_launch_options_dump_is_not_an_empty_dict_on_the_row() -> None:
    row = row_summary(Replicate(factories.task_plan(), factories.execution(), None, ()))
    assert row.sdk_options is None


def test_the_row_identity_comes_from_the_execution_record() -> None:
    key = ReplicateKey(variant_id="v2", task_id="other", replicate=3)
    identity = Identity(run_id="r", task_id="other", variant_id="v2", replicate=3, row_id="d1", suite_id="s1")
    execution = factories.execution(identity=identity, plan_ref=PlanRef(task_key=key, plan_digest="0" * 64))
    row = row_summary(Replicate(factories.task_plan(key=key), execution, None, ()))
    assert (row.task_id, row.variant_id, row.replicate_index) == ("other", "v2", 3)
    assert (row.row_id, row.suite_id) == ("d1", "s1")
    assert row.key == key


def test_a_record_whose_two_keys_disagree_cannot_be_built() -> None:
    """A row reads its key from one and its task from the other, so they must be one fact."""
    identity = Identity(run_id="r", task_id="other", variant_id="v2", replicate=3)
    with pytest.raises(ValidationError, match="name different replicates"):
        factories.execution(identity=identity)


def test_a_quarantined_row_says_why() -> None:
    row = row_summary(
        Replicate(factories.task_plan(), factories.execution(), None, ()), quarantine="torn grades.jsonl line"
    )
    assert row.quarantine == "torn grades.jsonl line"


def test_a_planned_key_nothing_wrote_still_has_a_row() -> None:
    row = not_started_row(factories.task_plan(tags=["smoke"]))
    assert row.status is FinalStatus.NOT_GRADED
    assert row.category == "ungraded"
    assert row.outcome is None
    assert row.quarantine is None
    assert row.tags == ["smoke"]
    assert isinstance(row.weighted_score, Unmeasured)
    assert (row.agent_wall_ms, row.setup_ms, row.grading_ms) == (None, None, None)


def _retried_trajectory():
    """One turn, two attempts: the first ran two tools, the retry ran none."""
    steps = [
        factories.user_step(1, 1),
        factories.tool_step(2, 1, call_id="t1"),
        factories.tool_step(3, 1, call_id="t2"),
        factories.user_step(4, 1, attempt=2),
        factories.agent_step(5, 1, attempt=2, message="retried"),
    ]
    return factories.trajectory(
        steps,
        turns=[
            factories.turn_entry(1, attempt=1, outcome=Outcome.CRASHED, error="boom", assistant_turns=2),
            factories.turn_entry(1, attempt=2, assistant_turns=1),
        ],
    )


def test_iteration_count_counts_turns_not_attempts() -> None:
    row = row_summary(Replicate(factories.task_plan(), factories.execution(), _retried_trajectory(), ()))
    assert row.iteration_count == 1
    assert len(row.iterations) == 2


def test_each_attempt_digest_counts_only_its_own_commands() -> None:
    row = row_summary(Replicate(factories.task_plan(), factories.execution(), _retried_trajectory(), ()))
    assert [digest.command_count for digest in row.iterations] == [2, 0]


def test_each_attempt_digest_reads_the_harness_s_own_message_count() -> None:
    row = row_summary(Replicate(factories.task_plan(), factories.execution(), _retried_trajectory(), ()))
    assert [digest.assistant_turn_count for digest in row.iterations] == [2, 1]


def test_a_crashed_attempt_digest_says_why() -> None:
    first = row_summary(Replicate(factories.task_plan(), factories.execution(), _retried_trajectory(), ())).iterations[
        0
    ]
    assert (first.crashed, first.crash_reason) == (True, "boom")


def _only_digest(outcome: Outcome, error: str) -> tuple[bool, str | None]:
    entry = factories.turn_entry(1, outcome=outcome, error=error)
    trajectory = factories.trajectory(turns=[entry])
    digest = row_summary(Replicate(factories.task_plan(), factories.execution(), trajectory, ())).iterations[0]
    return digest.crashed, digest.crash_reason


def test_a_timed_out_attempt_digest_is_a_crash() -> None:
    assert _only_digest(Outcome.TIMEOUT, "turn timed out after 300s") == (True, "turn timed out after 300s")


def test_a_stopped_attempt_digest_has_no_crash_reason() -> None:
    assert _only_digest(Outcome.TOOL_CALL_CAP, "tool-call cap reached") == (False, None)


def test_a_harness_that_counted_no_messages_leaves_the_digest_unmeasured() -> None:
    trajectory = factories.trajectory(turns=[factories.turn_entry(1, assistant_turns=None)])
    row = row_summary(Replicate(factories.task_plan(), factories.execution(), trajectory, ()))
    assert row.iterations[0].assistant_turn_count is None


@pytest.mark.parametrize(
    ("counts", "expected"),
    [((), None), ((None,), None), ((None, None), None), ((None, 2, 3), 5), ((0,), 0), ((0, None), 0)],
)
def test_assistant_turns_is_unmeasured_when_no_digest_counted(
    counts: tuple[int | None, ...], expected: int | None
) -> None:
    entries = [factories.turn_entry(turn, assistant_turns=count) for turn, count in enumerate(counts, start=1)]
    row = row_summary(Replicate(factories.task_plan(), factories.execution(), factories.trajectory(turns=entries), ()))
    assert assistant_turns(row) == expected


def test_a_cap_on_an_earlier_turn_still_marks_the_row() -> None:
    trajectory = factories.trajectory(turns=[factories.turn_entry(1, hit_tool_call_cap=True), factories.turn_entry(2)])
    row = row_summary(Replicate(factories.task_plan(), factories.execution(), trajectory, (factories.grade(),)))
    assert row.status is FinalStatus.SUCCESS
    assert row.tool_calls_exhausted is True
    assert row.max_turns_exhausted is False


def test_an_empty_launch_options_object_reaches_the_row_as_an_empty_dict() -> None:
    execution = factories.execution(harness=HarnessInfo(kind="codex", applied=Applied(launch_options={})))
    assert row_summary(Replicate(factories.task_plan(), execution, None, ())).sdk_options == {}


def test_the_row_and_task_json_agree_on_the_model_used_when_none_was_applied() -> None:
    """One rule, `Replicate.model_used`: the applied model, else the requested one."""
    harness = HarnessInfo(kind="opencode", requested=Requested(model="azure/gpt-5.6-luna"))
    replicate = Replicate(factories.task_plan(), factories.execution(harness=harness), None, ())
    assert row_summary(replicate).model_used == task_json_view(replicate)["model_used"] == "azure/gpt-5.6-luna"


@pytest.mark.parametrize("cost", [None, Cost()], ids=["no-cost", "no-price"])
def test_a_usage_that_nothing_priced_makes_the_row_a_floor(cost: Cost | None) -> None:
    spent = _judged(cost).model_copy(update={"usage": Usage(output=1)})
    grade = factories.grade(criteria=[spent])
    row = row_summary(Replicate(factories.task_plan(), factories.execution(cost=_PRICED), None, (grade,)))
    assert (row.judge_cost_usd, row.cost_complete) == (None, False)


def test_the_cost_of_a_diagnostic_check_is_booked() -> None:
    grade = factories.grade(criteria=[], diagnostics=[_judged(_FLOOR)])
    row = row_summary(Replicate(factories.task_plan(), factories.execution(cost=_PRICED), None, (grade,)))
    assert (row.judge_cost_usd, row.cost_complete) == (0.5, False)
