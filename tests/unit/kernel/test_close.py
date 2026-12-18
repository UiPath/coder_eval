"""``kernel/close.py``: the final reply, the residual, and which step owns a call."""

from __future__ import annotations

import pytest

from coder_eval.kernel.close import final_reply, owner_index, reconciliation, with_generation_ms
from coder_eval.schema.records import steps as build
from coder_eval.schema.records.atif import Step
from coder_eval.schema.records.common import Usage
from coder_eval.schema.records.extension import AgentStepExtension, Block, extension_of


def _agent(*blocks: tuple[Block, str | None], thread: str | None = None) -> Step:
    return build.agent_step(turn=1, attempt=1, thread_id=thread, blocks=blocks)


def _text(text: str, sequence: int = 0) -> tuple[Block, str | None]:
    return Block(kind="text", sequence=sequence), text


def _tool(call_id: str, sequence: int = 1) -> tuple[Block, str | None]:
    return Block(kind="tool_use", sequence=sequence, tool_use_id=call_id), None


class TestReconciliation:
    def test_agreeing_totals_book_nothing(self) -> None:
        assert reconciliation(Usage(uncached_input=10, output=4), [Usage(uncached_input=10, output=4)]) is None

    def test_an_under_reported_bucket_is_booked(self) -> None:
        residual = reconciliation(Usage(uncached_input=100, output=4), [Usage(uncached_input=10, output=4)])
        assert residual is not None
        assert residual.uncached_input == 90
        assert "billed but never surfaced" in residual.note

    def test_an_over_reported_bucket_gets_the_residual_note(self) -> None:
        residual = reconciliation(Usage(uncached_input=10, output=4), [Usage(uncached_input=100, output=4)])
        assert residual is not None
        assert residual.uncached_input == -90
        assert "over-reports" in residual.note

    def test_every_bucket_is_computed_on_its_own(self) -> None:
        residual = reconciliation(
            Usage(uncached_input=100, output=10, cache_creation=5, cache_read=7),
            [Usage(uncached_input=40, output=10, cache_creation=5, cache_read=2)],
        )
        assert residual is not None
        assert (residual.uncached_input, residual.output, residual.cache_creation, residual.cache_read) == (60, 0, 0, 5)

    def test_a_bucket_the_total_never_reported_books_nothing(self) -> None:
        assert reconciliation(Usage(output=4), [Usage(output=4, cache_read=99)]) is None

    def test_a_total_with_no_deltas_books_the_whole_total(self) -> None:
        residual = reconciliation(Usage(uncached_input=50, output=9), [])
        assert residual is not None
        assert (residual.uncached_input, residual.output) == (50, 9)

    def test_deltas_across_threads_all_count(self) -> None:
        """A sub-agent's tokens were billed, so they reduce the residual like any other."""
        residual = reconciliation(Usage(uncached_input=30), [Usage(uncached_input=10), Usage(uncached_input=20)])
        assert residual is None


class TestFinalReply:
    def test_the_text_after_the_last_tool_call(self) -> None:
        assert final_reply([_agent(_text("before"), _tool("c1"), _text("after", 2))]) == "after"

    def test_all_the_text_when_no_tool_was_called(self) -> None:
        assert final_reply([_agent(_text("only this"))]) == "only this"

    def test_none_when_the_message_ends_on_a_tool(self) -> None:
        assert final_reply([_agent(_text("before"), _tool("c1"))]) is None

    def test_none_when_there_is_no_agent_step(self) -> None:
        assert final_reply([build.user_step(turn=1, attempt=1, message="go")]) is None

    def test_the_last_main_thread_step_decides(self) -> None:
        assert final_reply([_agent(_text("first")), _agent(_text("second"))]) == "second"

    def test_a_sub_agent_step_is_not_the_final_reply(self) -> None:
        steps = [_agent(_text("the answer")), _agent(_text("a child said this"), thread="t1")]
        assert final_reply(steps) == "the answer"

    def test_several_text_blocks_after_the_tool_join(self) -> None:
        step = _agent(_text("before"), _tool("c1"), _text("one ", 2), _text("two", 3))
        assert final_reply([step]) == "one two"


class TestOwnerIndex:
    def test_the_step_whose_blocks_name_the_call(self) -> None:
        steps = [_agent(_text("first")), _agent(_text("second"), _tool("c1"))]
        assert owner_index(steps, "c1") == 1

    def test_none_when_no_step_names_it(self) -> None:
        assert owner_index([_agent(_text("nothing here"))], "c1") is None

    def test_the_first_step_that_names_it_wins(self) -> None:
        steps = [_agent(_tool("c1", 0)), _agent(_tool("c1", 0))]
        assert owner_index(steps, "c1") == 0

    def test_the_index_counts_every_agent_step_including_a_nested_one(self) -> None:
        """The migration indexes the same way, so one index names one step for both producers."""
        steps = [_agent(_text("a")), _agent(_text("child"), thread="t1"), _agent(_tool("c1"))]
        assert owner_index(steps, "c1") == 2


class TestWithGenerationMs:
    def test_it_writes_the_value_and_keeps_the_rest(self) -> None:
        step = build.agent_step(turn=1, attempt=1, message_id="m1", blocks=[_text("a")])
        updated = with_generation_ms(step, 42.0)
        extension = extension_of(updated.extra, AgentStepExtension)
        assert extension is not None
        assert extension.generation_ms == pytest.approx(42.0)
        assert extension.message_id == "m1"

    def test_none_is_written_as_the_absence(self) -> None:
        step = with_generation_ms(build.agent_step(turn=1, attempt=1, generation_ms=10.0), None)
        extension = extension_of(step.extra, AgentStepExtension)
        assert extension is not None
        assert extension.generation_ms is None

    def test_a_step_with_no_extension_passes_through(self) -> None:
        step = Step(step_id=1, source="agent", message="bare")
        assert with_generation_ms(step, 5.0) is step


def test_a_reduced_step_satisfies_atifs_same_step_rule() -> None:
    """Every ``source_call_id`` must name a ``tool_call_id`` on the same step."""
    from coder_eval.schema.records.atif import AtifAgent, Trajectory

    step = build.attach(
        _agent(_text("a"), _tool("c1")),
        [build.tool_call(call_id="c1", canonical="Bash", native="Bash", arguments={})],
        [build.observation_result(call_id="c1", content="ok", status="success")],
    )
    trajectory = Trajectory(agent=AtifAgent(name="pi", version="1"), steps=[step])
    assert trajectory.steps[0].observation is not None
