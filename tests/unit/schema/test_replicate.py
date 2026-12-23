"""The read model every reader takes: one `Replicate`, each fact computed once from its records."""

from __future__ import annotations

from collections.abc import Callable

import pytest

from coder_eval.kernel.errors import execution_error
from coder_eval.pipeline.legacy.compat import task_json_view
from coder_eval.schema.inputs.task import TaskDefinition
from coder_eval.schema.records.common import ErrorCategory, FailureBoundary, Outcome, Timing
from coder_eval.schema.records.execution import ExecutionError
from coder_eval.schema.records.extension import Applied, HarnessInfo, Requested
from coder_eval.schema.records.index import row_summary
from coder_eval.schema.records.replicate import Replicate, last_of
from coder_eval.schema.status import FinalStatus
from tests.factories import (
    agent_step,
    execution,
    grade,
    task_plan,
    tool_step,
    trajectory,
    turn_entry,
    user_step,
)


def _full() -> Replicate:
    steps = [
        user_step(1, 1),
        tool_step(2, 1, call_id="a"),
        tool_step(3, 1, call_id="b", attempt=2),
        user_step(4, 2),
        tool_step(5, 2, call_id="c"),
        agent_step(6, 2),
    ]
    failed, passed = grade(verdict="FAIL"), grade(verdict="PASS")
    return Replicate(task_plan(), execution(), trajectory(steps), (failed, passed))


class TestAFullReplicate:
    def test_the_last_grade_is_the_last_line(self) -> None:
        replicate = _full()
        assert replicate.last_grade is replicate.grades[-1]
        assert replicate.last_grade.verdict == "PASS"

    def test_the_status_and_category_come_from_the_last_grade(self) -> None:
        replicate = _full()
        assert (replicate.status, replicate.category) == (FinalStatus.SUCCESS, "succeeded")

    def test_the_calls_are_in_step_order(self) -> None:
        assert [call.tool_id for call in _full().calls] == ["a", "b", "c"]

    def test_calls_of_filters_by_turn_and_attempt(self) -> None:
        replicate = _full()
        assert [call.tool_id for call in replicate.calls_of(1, 1)] == ["a"]
        assert [call.tool_id for call in replicate.calls_of(1, 2)] == ["b"]
        assert [call.tool_id for call in replicate.calls_of(2, 1)] == ["c"]
        assert replicate.calls_of(3, 1) == ()

    def test_the_entries_are_the_trajectory_turns(self) -> None:
        assert [entry.turn for entry in _full().entries] == [1]

    def test_executed_returns_the_execution(self) -> None:
        replicate = _full()
        assert replicate.executed() is replicate.execution


class TestANotStartedReplicate:
    def test_every_fact_is_empty_or_ungraded(self) -> None:
        replicate = Replicate(task_plan(), None, None, ())
        assert (replicate.status, replicate.category) == (FinalStatus.NOT_GRADED, "ungraded")
        assert (replicate.last_grade, replicate.model_used, replicate.entries, replicate.calls) == (None, None, (), ())

    @pytest.mark.parametrize("project", [lambda r: r.executed(), row_summary, task_json_view])
    def test_a_projection_refuses_it(self, project: Callable[[Replicate], object]) -> None:
        with pytest.raises(ValueError, match="has no execution record"):
            project(Replicate(task_plan(), None, None, ()))


def test_a_replicate_with_no_trajectory_has_no_entries_or_calls() -> None:
    replicate = Replicate(task_plan(), execution(), None, ())
    assert (replicate.entries, replicate.calls, replicate.calls_of(1, 1)) == ((), (), ())


def test_an_infrastructure_error_is_its_own_category() -> None:
    error = ExecutionError(message="docker", boundary=FailureBoundary.SANDBOX)
    replicate = Replicate(task_plan(), execution(outcome=Outcome.CRASHED, error=error), None, ())
    assert replicate.category == "infra_error"


def test_an_api_error_row_leaves_the_rates() -> None:
    error = execution_error(outcome=Outcome.CRASHED, message="net::ERR_ABORTED", kind=ErrorCategory.AGENT_API_ERROR)
    replicate = Replicate(task_plan(), execution(outcome=Outcome.CRASHED, error=error), None, ())
    assert replicate.category == "infra_error"


@pytest.mark.parametrize(
    ("requested", "applied", "used"),
    [("haiku", "haiku-4-5", "haiku-4-5"), ("haiku", None, "haiku"), (None, None, None)],
    ids=["applied-wins", "requested-is-the-fallback", "neither"],
)
def test_the_model_used(requested: str | None, applied: str | None, used: str | None) -> None:
    harness = HarnessInfo(kind="x", requested=Requested(model=requested), applied=Applied(model=applied))
    assert Replicate(task_plan(), execution(harness=harness), None, ()).model_used == used


def _two_turns() -> Replicate:
    """Two turns, one tool call each, a final reply, a target of one command and of two tool calls."""
    steps = [user_step(1, 1), tool_step(2, 1, call_id="a"), user_step(3, 2), tool_step(4, 2, call_id="b")]
    task = TaskDefinition(
        task_id="smoke",
        description="d",
        initial_prompt="go",
        run_limits={"expected_tool_calls": 2},
        expected_commands=1,
        success_criteria=[{"type": "file_exists", "description": "c", "path": "out.txt"}],
    )
    recorded = execution()
    turns = [turn_entry(1), turn_entry(2)]
    return Replicate(task_plan(task=task, load_error=None), recorded, trajectory(steps, turns=turns), ())


class TestTheFacts:
    """Each per-replicate fact is a property, read by the row and by ``task.json``."""

    def test_the_timing_sums_the_turns(self) -> None:
        assert _two_turns().timing == Timing(head_ms=200.0, generation_ms=400.0, tool_ms=100.0, tail_ms=20.0)

    def test_the_turn_counts(self) -> None:
        replicate = _two_turns()
        assert (replicate.iteration_count, replicate.total_turns, replicate.total_assistant_turns) == (2, 4, 4)

    def test_the_final_reply_and_the_visible_turns(self) -> None:
        replicate = _two_turns()
        assert (replicate.has_final_reply, replicate.visible_turns) == (True, 3)

    def test_the_commands(self) -> None:
        replicate = _two_turns()
        assert (replicate.actual_commands, replicate.commands_efficiency) == (2, 0.5)
        statistics = replicate.command_statistics
        assert statistics is not None
        assert statistics.total_commands == 2

    def test_the_tool_call_overage(self) -> None:
        assert _two_turns().tool_calls_overage == (3, 2)

    def test_no_cap_fired(self) -> None:
        flags = _two_turns().cap_flags
        assert flags
        assert not any(flags.values())

    def test_without_a_trajectory_each_fact_is_empty(self) -> None:
        replicate = Replicate(_two_turns().task_plan, execution(), None, ())
        assert replicate.timing == Timing()
        assert (replicate.has_final_reply, replicate.visible_turns, replicate.iteration_count) == (False, 0, 0)
        assert (replicate.total_turns, replicate.total_assistant_turns) == (0, None)
        assert (replicate.actual_commands, replicate.commands_efficiency) == (None, None)
        assert (replicate.tool_calls_overage, replicate.command_statistics) == (None, None)
        assert not any(replicate.cap_flags.values())

    def test_before_it_ran_there_are_no_cap_flags(self) -> None:
        assert Replicate(task_plan(), None, None, ()).cap_flags == {}


def test_last_of_an_empty_sequence_is_none() -> None:
    assert last_of(()) is None
