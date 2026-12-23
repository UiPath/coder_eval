"""The pure views over a trajectory: the ten command statistics, the counts and the buckets."""

from __future__ import annotations

from typing import get_args

import pytest

from coder_eval.schema.inputs.task import TaskDefinition
from coder_eval.schema.records.atif import ContentPart, Trajectory
from coder_eval.schema.records.common import AttemptOutcome, Outcome, Timing
from coder_eval.schema.records.extension import SimulatorInfo
from coder_eval.schema.records.replicate import Replicate
from coder_eval.schema.records.views import (
    DialogTurn,
    agent_steps,
    agent_wall_ms,
    answered_entries,
    assistant_turn_count,
    bucket_sums,
    cap_flags,
    compute_commands_efficiency,
    crashed,
    expected_tool_calls_overage,
    has_final_reply,
    hit_tool_call_cap,
    message_text,
    recorded_run_limit,
    statistics_of,
    sum_measured,
    tool_calls,
    total_assistant_turns,
    total_turns,
    turn_entries,
    turn_prompts,
    turn_text,
    user_turns,
    visible_turn_count,
)
from tests import factories


def pairs(trajectory: Trajectory) -> list[tuple[str, str]]:
    """The dialog's ``(prompt, reply)`` pairs, without the turn identity."""
    return [(turn.prompt, turn.reply) for turn in user_turns(trajectory)]


def _busy_trajectory():
    steps = [
        factories.user_step(1, 1),
        factories.tool_step(2, 1, tool="Read", call_id="t1", duration_ms=5.0),
        factories.tool_step(3, 1, tool="Bash", call_id="t2", duration_ms=50.0, status="error", result="boom"),
        factories.tool_step(4, 1, tool="Read", call_id="t3", duration_ms=None, status="unknown", result=None),
        factories.agent_step(5, 1, message="all done"),
    ]
    return factories.trajectory(steps)


def test_command_statistics_reproduce_the_ten_fields() -> None:
    stats = statistics_of([tool_calls(_busy_trajectory())])
    assert stats.total_commands == 3
    assert stats.commands_by_tool == {"Read": 2, "Bash": 1}
    assert stats.total_command_time_ms == 55.0
    assert stats.avg_command_time_ms == 27.5
    assert [entry.tool for entry in stats.slowest_commands] == ["Bash", "Read"]
    assert (stats.successful_commands, stats.failed_commands, stats.unknown_commands) == (1, 1, 1)
    assert stats.success_rate == 50.0
    assert stats.most_common_sequence == "Read → Bash → Read"


def test_command_statistics_of_an_empty_trajectory_invent_nothing() -> None:
    stats = statistics_of([tool_calls(factories.trajectory())])
    assert stats.total_commands == 0
    assert stats.avg_command_time_ms is None
    assert stats.most_common_sequence is None
    assert stats.slowest_commands == []
    assert stats.success_rate is None


def test_an_unknown_only_trajectory_has_no_success_rate() -> None:
    """No call reported a status, so the rate is unmeasured, not 0 % (arch#records)."""
    steps = [factories.user_step(1, 1), factories.tool_step(2, 1, call_id="t1", status=None)]
    stats = statistics_of([tool_calls(factories.trajectory(steps))])
    assert stats.unknown_commands == 1
    assert stats.success_rate is None


def test_the_statistics_of_no_calls_count_zero() -> None:
    assert statistics_of([]).total_commands == 0
    assert statistics_of([[]]).total_commands == 0


def test_command_statistics_are_the_statistics_of_the_trajectorys_calls() -> None:
    trajectory = _busy_trajectory()
    replicate = Replicate(factories.task_plan(), factories.execution(), trajectory, ())
    assert replicate.command_statistics == statistics_of([tool_calls(trajectory)])


def test_a_pooled_sequence_does_not_run_across_two_replicates() -> None:
    first = [factories.user_step(1, 1), factories.tool_step(2, 1, tool="Read", call_id="a1")]
    first.append(factories.tool_step(3, 1, tool="Bash", call_id="a2"))
    second = [factories.user_step(1, 1), factories.tool_step(2, 1, tool="Write", call_id="b1")]
    pool = [tool_calls(factories.trajectory(first)), tool_calls(factories.trajectory(second))]
    stats = statistics_of(pool)
    assert stats.total_commands == 3
    assert stats.most_common_sequence is None


def test_a_sequence_needs_three_calls() -> None:
    steps = [factories.user_step(1, 1), factories.tool_step(2, 1, call_id="t1")]
    assert statistics_of([tool_calls(factories.trajectory(steps))]).most_common_sequence is None


def test_result_tokens_is_a_quarter_of_the_result_length() -> None:
    steps = [factories.user_step(1, 1), factories.tool_step(2, 1, call_id="t1", result="abcde")]
    assert tool_calls(factories.trajectory(steps))[0].result_tokens == 2


def test_result_tokens_of_an_empty_result_is_zero() -> None:
    steps = [factories.user_step(1, 1), factories.tool_step(2, 1, call_id="t1", result=None)]
    assert tool_calls(factories.trajectory(steps))[0].result_tokens == 0


def test_a_tool_call_carries_its_observation_and_both_extensions() -> None:
    call = tool_calls(_busy_trajectory())[1]
    assert (call.tool_name, call.tool_id, call.result_status) == ("Bash", "t2", "error")
    assert call.duration_ms == 50.0
    assert call.parameters == {"command": "ls"}
    assert call.timestamp == factories.T0


def test_assistant_turn_index_is_the_harness_s_own_report() -> None:
    steps = [
        factories.user_step(1, 1),
        factories.tool_step(2, 1, call_id="t1", assistant_turn_index=3),
        factories.tool_step(3, 1, call_id="t2"),
    ]
    trajectory = factories.trajectory(steps)
    assert [call.assistant_turn_index for call in tool_calls(trajectory)] == [3, None]


def test_tool_calls_can_be_filtered_to_one_turn() -> None:
    steps = [
        factories.user_step(1, 1),
        factories.tool_step(2, 1, call_id="t1"),
        factories.user_step(3, 2),
        factories.tool_step(4, 2, call_id="t2"),
    ]
    trajectory = factories.trajectory(steps, turns=[factories.turn_entry(1), factories.turn_entry(2)])
    assert [call.tool_id for call in tool_calls(trajectory, 2)] == ["t2"]


def test_visible_turns_count_tool_calls_plus_one_final_reply() -> None:
    assert visible_turn_count(tool_calls(_busy_trajectory()), turn_entries(_busy_trajectory())) == 4


def test_a_blank_final_reply_is_not_a_reply() -> None:
    trajectory = factories.trajectory(turns=[factories.turn_entry(final_reply="   ")])
    assert has_final_reply(turn_entries(trajectory)) is False
    assert visible_turn_count(tool_calls(trajectory), turn_entries(trajectory)) == 0


@pytest.mark.parametrize("outcome", get_args(AttemptOutcome))
def test_crashed_covers_crash_and_timeout_only(outcome: Outcome) -> None:
    assert crashed(factories.turn_entry(outcome=outcome)) is (outcome in {Outcome.CRASHED, Outcome.TIMEOUT})


def test_counts_over_the_turns() -> None:
    trajectory = _busy_trajectory()
    assert total_turns(turn_entries(trajectory)) == 2
    assert assistant_turn_count(trajectory, 1) == 2
    assert total_assistant_turns(turn_entries(trajectory)) == 2


def test_the_assistant_count_is_the_harness_s_own_number_not_the_step_count() -> None:
    steps = [factories.user_step(1, 1), *[factories.agent_step(n, 1) for n in range(2, 8)]]
    trajectory = factories.trajectory(steps, turns=[factories.turn_entry(1, assistant_turns=1)])
    assert len(agent_steps(trajectory, 1)) == 6
    assert assistant_turn_count(trajectory, 1) == 1


def test_a_harness_that_counted_nothing_reports_none_rather_than_zero() -> None:
    trajectory = factories.trajectory(turns=[factories.turn_entry(1, assistant_turns=None)])
    assert assistant_turn_count(trajectory, 1) is None
    assert total_assistant_turns(turn_entries(trajectory)) is None


def test_bucket_sums_sum_the_stored_buckets() -> None:
    trajectory = factories.trajectory(turns=[factories.turn_entry(1), factories.turn_entry(2)])
    assert bucket_sums(turn_entries(trajectory)) == Timing(
        head_ms=200.0, generation_ms=400.0, tool_ms=100.0, tail_ms=20.0
    )


def test_an_unmeasured_bucket_stays_none() -> None:
    entry = factories.turn_entry(timing=Timing(head_ms=1.0))
    buckets = bucket_sums(turn_entries(factories.trajectory(turns=[entry])))
    assert buckets == Timing(head_ms=1.0)


def test_agent_wall_ms_sums_the_turns_that_were_timed() -> None:
    turns = [
        factories.turn_entry(1),
        factories.turn_entry(2, duration_ms=None),
        factories.turn_entry(3, duration_ms=0.0),
    ]
    assert agent_wall_ms(turns) == 400.0


def test_agent_wall_ms_is_unmeasured_when_no_turn_was_timed() -> None:
    assert agent_wall_ms([factories.turn_entry(1, duration_ms=None)]) is None
    assert agent_wall_ms([]) is None


def test_a_measured_zero_is_not_unmeasured() -> None:
    assert sum_measured([0.0, None]) == 0.0
    assert sum_measured([None, None]) is None


def test_commands_efficiency_matches_the_baseline_formula() -> None:
    assert compute_commands_efficiency(3, 5) == 1.0
    assert compute_commands_efficiency(10, 5) == 0.5
    assert compute_commands_efficiency(0, 5) == 0.0


def test_commands_efficiency_refuses_a_target_below_one() -> None:
    with pytest.raises(ValueError, match="expected must be >= 1"):
        compute_commands_efficiency(1, 0)


def test_an_overage_is_none_without_a_target() -> None:
    assert expected_tool_calls_overage(factories.task_plan(), 4) is None


def test_a_recorded_run_limit_is_read_through_its_accessor() -> None:
    task = TaskDefinition(
        task_id="smoke",
        description="d",
        initial_prompt="go",
        run_limits={"expected_tool_calls": 4, "expected_turns": 2},
        success_criteria=[{"type": "file_exists", "description": "c", "path": "out.txt"}],
    )
    task_plan = factories.task_plan(task=task, load_error=None)
    assert recorded_run_limit(task_plan, lambda limits: limits.expected_tool_calls) == 4
    assert recorded_run_limit(task_plan, lambda limits: limits.expected_turns) == 2
    assert recorded_run_limit(task_plan, lambda limits: limits.max_tool_calls) is None


def test_a_plan_entry_without_a_task_records_no_run_limit() -> None:
    assert recorded_run_limit(factories.task_plan(), lambda limits: limits.expected_turns) is None


def test_views_over_a_foreign_atif_document_are_empty() -> None:
    trajectory = factories.trajectory()
    bare = trajectory.model_copy(update={"extra": None})
    assert has_final_reply(turn_entries(bare)) is False
    assert total_turns(turn_entries(bare)) == 0
    assert bucket_sums(turn_entries(bare)) == Timing()


def test_a_tied_sequence_is_broken_by_first_appearance() -> None:
    names = ["Read", "Bash", "Read", "Write", "Read", "Bash", "Read"]
    steps = [factories.user_step(1, 1)]
    steps += [factories.tool_step(index + 2, 1, tool=tool, call_id=f"t{index}") for index, tool in enumerate(names)]
    assert statistics_of([tool_calls(factories.trajectory(steps))]).most_common_sequence == "Read → Bash → Read"


def test_a_sequence_does_not_run_across_two_attempts() -> None:
    steps = [
        factories.user_step(1, 1),
        factories.tool_step(2, 1, tool="Read", call_id="a1"),
        factories.tool_step(3, 1, tool="Bash", call_id="a2"),
        factories.user_step(4, 1, attempt=2),
        factories.tool_step(5, 1, tool="Write", call_id="b1", attempt=2),
    ]
    trajectory = factories.trajectory(
        steps, turns=[factories.turn_entry(1, attempt=1), factories.turn_entry(1, attempt=2)]
    )
    assert statistics_of([tool_calls(trajectory)]).most_common_sequence is None


def test_a_permission_denied_call_is_a_failure_not_an_unknown() -> None:
    steps = [
        factories.user_step(1, 1),
        factories.tool_step(2, 1, call_id="t1", status="success"),
        factories.tool_step(3, 1, call_id="t2", status="permission_denied"),
    ]
    stats = statistics_of([tool_calls(factories.trajectory(steps))])
    assert (stats.successful_commands, stats.failed_commands, stats.unknown_commands) == (1, 1, 0)
    assert stats.success_rate == 50.0


def test_the_statistics_key_on_the_canonical_tool_name() -> None:
    steps = [factories.user_step(1, 1), factories.tool_step(2, 1, tool="bash", canonical="Bash", call_id="t1")]
    calls = tool_calls(factories.trajectory(steps))
    assert calls[0].tool_name == "Bash"
    assert calls[0].native_name == "bash"
    assert statistics_of([tool_calls(factories.trajectory(steps))]).commands_by_tool == {"Bash": 1}


def test_a_call_the_decoder_did_not_canonicalise_keeps_its_own_name() -> None:
    steps = [factories.user_step(1, 1), factories.tool_step(2, 1, tool="Bash", canonical=None, call_id="t1")]
    assert tool_calls(factories.trajectory(steps))[0].tool_name == "Bash"


def test_a_non_finite_bucket_does_not_poison_the_sum() -> None:
    assert sum_measured([float("nan"), 1.0]) == 1.0
    assert sum_measured([float("inf"), 1.0]) == 1.0
    assert sum_measured([float("nan")]) is None


def test_a_multimodal_tool_result_keeps_its_text() -> None:
    steps = [factories.user_step(1, 1), factories.tool_step(2, 1, call_id="t1", result=["part one", "part two"])]
    call = tool_calls(factories.trajectory(steps))[0]
    assert call.result_summary == "part one\npart two"
    assert call.result_tokens == 5


def test_a_cap_on_any_attempt_is_remembered() -> None:
    trajectory = factories.trajectory(
        turns=[
            factories.turn_entry(1, hit_tool_call_cap=True, stop_reason="end_turn"),
            factories.turn_entry(2, stop_reason="end_turn"),
        ]
    )
    assert hit_tool_call_cap(turn_entries(trajectory)) is True


def test_the_cap_flag_does_not_overwrite_the_harness_s_own_stop_reason() -> None:
    """Two facts, two slots: a turn can hit the cap AND report why the model stopped."""
    entry = factories.turn_entry(1, hit_tool_call_cap=True, stop_reason="end_turn")
    trajectory = factories.trajectory(turns=[entry])
    assert hit_tool_call_cap(turn_entries(trajectory)) is True
    assert turn_entries(trajectory)[0].stop_reason == "end_turn"


def test_a_run_that_never_hit_the_tool_call_cap_says_so() -> None:
    assert hit_tool_call_cap(turn_entries(factories.trajectory())) is False


@pytest.mark.parametrize(
    ("outcome", "expected"),
    [
        (Outcome.TOOL_CALL_CAP, {"tool_calls_exhausted": True, "max_turns_exhausted": False}),
        (Outcome.MODEL_TURN_CAP, {"tool_calls_exhausted": False, "max_turns_exhausted": True}),
        (Outcome.COMPLETED, {"tool_calls_exhausted": False, "max_turns_exhausted": False}),
    ],
)
def test_cap_flags_names_the_cap_that_fired(outcome: Outcome, expected: dict[str, bool]) -> None:
    assert cap_flags(factories.execution(outcome=outcome), ()) == expected


def test_an_attempt_that_hit_the_tool_call_cap_is_sticky() -> None:
    trajectory = factories.trajectory(turns=[factories.turn_entry(1, hit_tool_call_cap=True)])
    flags = cap_flags(factories.execution(outcome=Outcome.COMPLETED), turn_entries(trajectory))
    assert flags == {"tool_calls_exhausted": True, "max_turns_exhausted": False}


def test_a_tool_call_carries_the_thread_its_step_belonged_to() -> None:
    steps = [
        factories.tool_step(1, 1, call_id="main"),
        factories.tool_step(2, 1, call_id="sub"),
    ]
    steps[1] = steps[1].model_copy(
        update={"extra": _with_thread(steps[1], "sub-1")},
    )
    calls = tool_calls(factories.trajectory(steps))
    assert [call.thread_id for call in calls] == [None, "sub-1"]


def test_tool_calls_keep_a_sub_agents_work() -> None:
    """What 0.12.7's ``turn.commands`` held: a sub-agent's calls too."""
    steps = [
        factories.tool_step(1, 1, call_id="main"),
        factories.tool_step(2, 1, call_id="sub"),
    ]
    steps[1] = steps[1].model_copy(update={"extra": _with_thread(steps[1], "sub-1")})
    assert [call.tool_id for call in tool_calls(factories.trajectory(steps))] == ["main", "sub"]


def _with_thread(step: object, thread_id: str) -> dict[str, object]:
    """The step's own extension with ``thread_id`` set, as a sub-agent's step carries it."""
    from coder_eval.schema.records.extension import AgentStepExtension, extension_of, with_extension

    extension = extension_of(step.extra, AgentStepExtension)  # type: ignore[attr-defined]
    assert extension is not None
    return with_extension(None, extension.model_copy(update={"thread_id": thread_id}))


def test_user_turns_pair_each_user_message_with_that_turns_text() -> None:
    steps = [
        factories.user_step(1, 1, message="hello"),
        factories.agent_step(2, 1, message="hi"),
        factories.user_step(3, 2, message="add a button"),
        factories.agent_step(4, 2, message="done"),
    ]
    trajectory = factories.trajectory(
        steps, turns=[factories.turn_entry(1, final_reply="hi"), factories.turn_entry(2, final_reply="done")]
    )
    assert pairs(trajectory) == [("hello", "hi"), ("add a button", "done")]


def test_a_turn_with_no_text_pairs_with_an_empty_string() -> None:
    trajectory = factories.trajectory(
        [factories.user_step(1, 1, message="hello"), factories.agent_step(2, 1, message="")],
        turns=[factories.turn_entry(1, final_reply=None)],
    )
    assert pairs(trajectory) == [("hello", "")]


def test_a_turn_with_only_streamed_text_pairs_with_that_text() -> None:
    trajectory = factories.trajectory(
        [factories.user_step(1, 1, message="hello"), factories.agent_step(2, 1, message="")],
        turns=[factories.turn_entry(1, final_reply=None, agent_output="streamed")],
    )
    assert pairs(trajectory) == [("hello", "streamed")]


def test_the_turn_text_is_every_main_thread_message_of_the_attempt_in_order() -> None:
    """A question asked before the last message is part of the answer (ADR 0031#judge-reads-whole-turn)."""
    steps = [
        factories.user_step(1, 1),
        factories.agent_step(2, 1, message="Which folder?"),
        factories.agent_step(3, 1, message="  "),
        factories.agent_step(4, 1, message="sub-agent notes", thread_id="t1"),
        factories.agent_step(5, 1, message="I used Shared."),
        factories.agent_step(6, 1, message="retried", attempt=2),
        factories.agent_step(7, 2, message="next turn"),
    ]
    entry = factories.turn_entry(1, final_reply="I used Shared.", agent_output="Which folder?I used Shared.")
    assert turn_text(factories.trajectory(steps), entry) == "Which folder?\n\nI used Shared."


@pytest.mark.parametrize(
    ("final_reply", "agent_output", "expected"),
    [("final", "streamed", "streamed"), (None, "streamed", "streamed"), ("final", None, "final"), (None, None, None)],
    ids=["streamed-text-first", "no-final", "only-final", "neither"],
)
def test_a_turn_whose_steps_carry_no_text_falls_back_to_its_entry(
    final_reply: str | None, agent_output: str | None, expected: str | None
) -> None:
    """A 0.12.7 codex turn keeps its text in ``agent_output`` only."""
    trajectory = factories.trajectory([factories.user_step(1, 1), factories.agent_step(2, 1, message="")])
    entry = factories.turn_entry(1, final_reply=final_reply, agent_output=agent_output)
    assert turn_text(trajectory, entry) == expected


def test_a_trajectory_with_no_user_step_has_no_dialog() -> None:
    assert user_turns(factories.trajectory([factories.agent_step(1, 1)])) == []


def test_a_turn_with_a_turn_input_and_a_simulated_message_is_one_pair() -> None:
    steps = [
        factories.user_step(1, 1, message="the turn input"),
        factories.user_step(2, 1, message="the simulated user", simulator=SimulatorInfo(model="sim")),
        factories.agent_step(3, 1, message="hi"),
    ]
    trajectory = factories.trajectory(steps, turns=[factories.turn_entry(1, final_reply="hi")])
    assert pairs(trajectory) == [("the turn input", "hi")]


def test_a_stop_only_attempt_is_no_dialog_turn_and_does_not_hide_the_reply() -> None:
    trajectory = factories.dialog_with_a_stop_only_attempt()
    assert user_turns(trajectory) == [
        DialogTurn(turn=1, attempt=1, prompt="hello", reply="hi", superseded=False),
        DialogTurn(turn=2, attempt=1, prompt="echo this", reply="echoed", superseded=False),
    ]
    assert [(entry.turn, entry.attempt) for entry in answered_entries(trajectory)] == [(1, 1), (2, 1)]


def test_a_retried_turn_pairs_each_attempt_with_its_own_reply() -> None:
    steps = [
        factories.user_step(1, 1, message="try"),
        factories.agent_step(2, 1, message="crashed"),
        factories.user_step(3, 1, message="try again", attempt=2),
        factories.agent_step(4, 1, message="done", attempt=2),
    ]
    turns = [factories.turn_entry(1, final_reply="crashed"), factories.turn_entry(1, attempt=2, final_reply="done")]
    trajectory = factories.trajectory(steps, turns=turns)
    assert pairs(trajectory) == [("try", "crashed"), ("try again", "done")]
    assert [(turn.turn, turn.attempt, turn.superseded) for turn in user_turns(trajectory)] == [
        (1, 1, True),
        (1, 2, False),
    ]


def test_a_retried_turn_keeps_its_number_and_marks_the_replaced_attempt() -> None:
    steps = [
        factories.user_step(1, 1, message="try"),
        factories.agent_step(2, 1, message=""),
        factories.user_step(3, 1, message="try again", attempt=2),
        factories.agent_step(4, 1, message="done", attempt=2),
        factories.user_step(5, 2, message="next"),
        factories.agent_step(6, 2, message="ok"),
    ]
    turns = [
        factories.turn_entry(1, outcome=Outcome.CRASHED, final_reply=None),
        factories.turn_entry(1, attempt=2, final_reply="done"),
        factories.turn_entry(2, final_reply="ok"),
    ]
    assert user_turns(factories.trajectory(steps, turns=turns)) == [
        DialogTurn(turn=1, attempt=1, prompt="try", reply="", superseded=True),
        DialogTurn(turn=1, attempt=2, prompt="try again", reply="done", superseded=False),
        DialogTurn(turn=2, attempt=1, prompt="next", reply="ok", superseded=False),
    ]


def test_a_retry_that_also_crashed_is_the_last_attempt_and_not_superseded() -> None:
    steps = [
        factories.user_step(1, 1, message="try"),
        factories.agent_step(2, 1),
        factories.user_step(3, 1, message="try again", attempt=2),
        factories.agent_step(4, 1, attempt=2),
        factories.user_step(5, 1, message="last try", attempt=3),
        factories.agent_step(6, 1, attempt=3),
    ]
    turns = [
        factories.turn_entry(1, attempt=attempt, outcome=Outcome.CRASHED, final_reply=None) for attempt in (1, 2, 3)
    ]
    dialog = user_turns(factories.trajectory(steps, turns=turns))
    assert [(turn.turn, turn.attempt, turn.superseded) for turn in dialog] == [
        (1, 1, True),
        (1, 2, True),
        (1, 3, False),
    ]


def test_a_stop_message_that_the_agent_answered_is_a_turn() -> None:
    steps = [
        factories.user_step(1, 1, message="hello"),
        factories.agent_step(2, 1, message="hi"),
        factories.user_step(3, 2, message="thanks", simulator=factories.STOP_REQUESTED),
        factories.agent_step(4, 2, message="bye"),
    ]
    turns = [factories.turn_entry(1, final_reply="hi"), factories.turn_entry(2, final_reply="bye")]
    trajectory = factories.trajectory(steps, turns=turns)
    assert pairs(trajectory) == [("hello", "hi"), ("thanks", "bye")]
    assert len(answered_entries(trajectory)) == 2


@pytest.mark.parametrize(
    ("content", "text"),
    [
        ("plain", "plain"),
        (
            [
                ContentPart(type="text", text="one "),
                ContentPart(type="image", source={"media_type": "image/png"}),
                ContentPart(type="text", text="two"),
            ],
            "one two",
        ),
        (None, ""),
    ],
)
def test_message_text_joins_the_text_parts(content: str | list[ContentPart] | None, text: str) -> None:
    assert message_text(content) == text


class TestTurnPrompts:
    def test_each_attempt_of_a_retried_turn_has_its_own_prompt(self) -> None:
        steps = [
            factories.user_step(1, 1, message="try"),
            factories.agent_step(2, 1),
            factories.user_step(3, 1, message="try again", attempt=2),
            factories.agent_step(4, 1, attempt=2),
        ]
        assert turn_prompts(factories.trajectory(steps)) == {(1, 1): "try", (1, 2): "try again"}

    def test_a_dialog_turn_opened_by_the_simulator_has_its_utterance(self) -> None:
        simulated = SimulatorInfo(model="sim")
        steps = [
            factories.user_step(1, 1, message="hello"),
            factories.agent_step(2, 1),
            factories.user_step(3, 2, message="now the tests", simulator=simulated),
            factories.agent_step(4, 2),
        ]
        assert turn_prompts(factories.trajectory(steps)) == {(1, 1): "hello", (2, 1): "now the tests"}

    def test_the_first_user_step_of_an_attempt_wins(self) -> None:
        steps = [factories.user_step(1, 1, message="first"), factories.user_step(2, 1, message="second")]
        assert turn_prompts(factories.trajectory(steps)) == {(1, 1): "first"}

    def test_a_stop_only_attempt_keeps_its_prompt_and_user_turns_drops_it(self) -> None:
        trajectory = factories.dialog_with_a_stop_only_attempt()
        assert turn_prompts(trajectory) == {(1, 1): "hello", (2, 1): "echo this", (2, 2): ""}
        assert pairs(trajectory) == [("hello", "hi"), ("echo this", "echoed")]
