"""_GrokTurnState: the Grok Build streaming-json reducer, driven by recorded CLI captures."""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from coder_eval.agents.grok_build_agent import _GrokTurnState, _tool_summary
from coder_eval.models import AssistantMessage, ReconciliationMessage, TurnRecord
from coder_eval.pricing import calculate_cost
from coder_eval.streaming.collector import EventCollector
from coder_eval.streaming.events import AgentEndStatus, TextChunkEvent, TurnStartEvent


_FIXTURES = Path(__file__).parent / "fixtures"
_BASE = datetime(2026, 12, 14, 12, 0, 0)


class _StepClock:
    """Moves 10 ms on every read, so every stamp is distinct and ordered."""

    def __init__(self) -> None:
        self.ticks = 0

    def now(self) -> datetime:
        self.ticks += 1
        return _BASE + timedelta(milliseconds=10 * self.ticks)


def _lines(name: str) -> list[dict[str, Any]]:
    text = (_FIXTURES / name).read_text(encoding="utf-8")
    return [json.loads(line) for line in text.splitlines() if line.strip()]


def _run(
    events: list[dict[str, Any]],
    *,
    status: AgentEndStatus = AgentEndStatus.COMPLETED,
    crashed: bool = False,
    crash_reason: str | None = None,
    model: str = "grok-4.7",
    reasoning_in_output: bool = False,
) -> tuple[_GrokTurnState, TurnRecord, list[Any]]:
    collector = EventCollector()
    seen: list[Any] = []

    def emit(event: Any) -> None:
        seen.append(event)
        collector.on_event(event)

    state = _GrokTurnState(
        task_id="t",
        iteration=1,
        user_input="go",
        model=model,
        reasoning_in_output=reasoning_in_output,
        clock=_StepClock(),  # type: ignore[arg-type]
    )
    state.bind(emit)
    for obj in events:
        state.dispatch(obj)
    state.finalize(status, crashed=crashed, crash_reason=crash_reason)
    return state, collector.build_turn_record(), seen


def _assistant(record: TurnRecord) -> list[AssistantMessage]:
    return [m for m in record.messages if isinstance(m, AssistantMessage)]


def _assert_reconciles(record: TurnRecord) -> None:
    usage = record.token_usage
    assert usage is not None
    sums = [0, 0, 0, 0]
    for m in record.messages:
        if isinstance(m, AssistantMessage | ReconciliationMessage):
            sums[0] += m.input_tokens
            sums[1] += m.output_tokens
            sums[2] += m.cache_creation_tokens
            sums[3] += m.cache_read_tokens
    assert sums == [
        usage.uncached_input_tokens,
        usage.output_tokens,
        usage.cache_creation_input_tokens,
        usage.cache_read_input_tokens,
    ]


def _usage(inp: int, out: int, *, cr: int = 0, reasoning: int = 0) -> dict[str, Any]:
    return {
        "type": "usage",
        "usage": {
            "input_tokens": inp,
            "output_tokens": out,
            "cache_read_input_tokens": cr,
            "cache_creation_input_tokens": 0,
            "reasoning_tokens": reasoning,
        },
    }


def _tool_call(call_id: str, name: str, raw_input: dict[str, Any]) -> dict[str, Any]:
    return {"type": "tool_call", "toolCallId": call_id, "toolName": name, "status": "pending", "rawInput": raw_input}


def _tool_done(call_id: str, text: str = "", *, raw: Any = None, status: str = "completed") -> dict[str, Any]:
    content = [{"type": "content", "content": {"type": "text", "text": text}}]
    return {"type": "tool_call_update", "toolCallId": call_id, "status": status, "content": content, "rawOutput": raw}


class TestHappyFixture:
    def test_tokens_messages_and_reconciliation(self) -> None:
        _state, record, _ = _run(_lines("grok_build_happy_stream.jsonl"))
        usage = record.token_usage
        assert usage is not None
        assert usage.uncached_input_tokens == 23832
        assert usage.cache_read_input_tokens == 12012
        assert usage.output_tokens == 186 + 186
        messages = _assistant(record)
        assert len(messages) == 3
        assert [m.reasoning_tokens for m in messages] == [133, 53, 0]
        assert [m.output_tokens for m in messages] == [95 + 133, 60 + 53, 31]
        assert all(m.parent_tool_use_id is None for m in messages)
        assert [m.message_id for m in messages] == ["turn_1-msg-0", "turn_2-msg-1", "turn_3-msg-2"]
        _assert_reconciles(record)

    def test_tool_telemetry_is_canonical(self) -> None:
        _state, record, _ = _run(_lines("grok_build_happy_stream.jsonl"))
        names = [c.tool_name for c in record.commands]
        assert names == ["Write", "Bash", "Bash"]
        write, wc, confirm = record.commands
        assert write.parameters["file_path"] == "/work/hello.txt"
        assert write.result_status == "success"
        assert wc.result_status == "error"
        assert confirm.result_status == "success"
        assert [c.assistant_turn_index for c in record.commands] == [0, 0, 1]

    def test_tools_attach_to_the_message_whose_usage_preceded_them(self) -> None:
        _state, record, _ = _run(_lines("grok_build_happy_stream.jsonl"))
        first, second, third = _assistant(record)
        assert len(first.tool_use_ids) == 2
        assert len(second.tool_use_ids) == 1
        assert third.tool_use_ids == []
        assert [b.block_type for b in first.content_blocks] == ["text", "tool_use", "tool_use"]

    def test_status_and_output(self) -> None:
        state, record, seen = _run(_lines("grok_build_happy_stream.jsonl"))
        assert state.stop_reason == "end_turn"
        assert record.max_turns_exhausted is False
        assert record.num_turns == 3
        assert record.agent_output.startswith("I'll create")
        assert sum(isinstance(e, TurnStartEvent) for e in seen) == 3


class TestSubAgentFixture:
    def test_sub_agent_generations_are_attributed(self) -> None:
        state, record, seen = _run(_lines("grok_build_subagent_stream.jsonl"))
        messages = _assistant(record)
        assert len(messages) == 4
        spawn_id = messages[0].tool_use_ids[0]
        assert [m.parent_tool_use_id for m in messages] == [None, spawn_id, spawn_id, None]
        assert record.num_turns == 2
        assert sum(isinstance(e, TurnStartEvent) for e in seen) == 2
        spawn = next(c for c in record.commands if c.tool_id == spawn_id)
        assert spawn.tool_name == "Agent"
        child_bash = next(c for c in record.commands if c.tool_name == "Bash")
        assert (spawn.assistant_turn_index, child_bash.assistant_turn_index) == (0, 1)
        assert messages[1].tool_use_ids == [child_bash.tool_id]
        assert state.spawn_open == []

    def test_totals_equal_end_usage(self) -> None:
        _state, record, _ = _run(_lines("grok_build_subagent_stream.jsonl"))
        usage = record.token_usage
        assert usage is not None
        assert usage.uncached_input_tokens == 23154
        assert usage.output_tokens == 113 + 127
        assert usage.cache_read_input_tokens == 5996
        _assert_reconciles(record)

    def test_sub_agent_text_stays_out_of_the_agent_output(self) -> None:
        _state, record, seen = _run(_lines("grok_build_subagent_stream.jsonl"))
        assert record.agent_output.startswith("The subagent reported")
        assert all("finished with exit code 0 and printed" not in e.text for e in seen if isinstance(e, TextChunkEvent))

    def test_parallel_sub_agents_are_unattributed_and_not_main_turns(self) -> None:
        events = [
            _usage(10, 1),
            _tool_call("s1", "spawn_subagent", {"prompt": "a"}),
            _tool_call("s2", "spawn_subagent", {"prompt": "b"}),
            {"type": "text", "data": "child"},
            _usage(5, 1),
            _tool_done("s1", "a"),
            _tool_done("s2", "b"),
            {"type": "text", "data": "done"},
            _usage(7, 1),
        ]
        _state, record, _ = _run(events)
        messages = _assistant(record)
        assert [m.parent_tool_use_id for m in messages] == [None, None, None]
        assert messages[1].generation_duration_ms is None
        assert record.num_turns == 2


class TestBedrockResponsesFixture:
    """A real Bedrock Responses capture: reasoning is already inside output_tokens."""

    @staticmethod
    def _run_fixture() -> tuple[_GrokTurnState, TurnRecord, list[Any]]:
        return _run(
            _lines("grok_build_bedrock_responses_stream.jsonl"), reasoning_in_output=True, model="us.xai.grok-4.7"
        )

    def test_tokens_follow_the_wire(self) -> None:
        state, record, _ = self._run_fixture()
        messages = _assistant(record)
        assert len(messages) == 7
        assert [m.output_tokens for m in messages] == [289, 421, 65, 42, 65, 65, 65]
        assert [m.reasoning_tokens for m in messages] == [220, 366, 28, 14, 19, 20, 37]
        usage = record.token_usage
        assert usage is not None
        assert usage.output_tokens == 1012
        assert usage.uncached_input_tokens == 26928
        assert usage.cache_read_input_tokens == 67733
        _assert_reconciles(record)
        assert not [m for m in record.messages if isinstance(m, ReconciliationMessage)]
        assert state.warned_token_shape is False

    def test_the_responses_stream_keeps_the_vocabulary(self) -> None:
        state, record, _ = self._run_fixture()
        assert state.unrecognized_types == set()
        assert [c.tool_name for c in record.commands] == ["Read", "Write", "Bash", "Bash", "Read", "Bash"]


class TestReasoningFold:
    def test_reasoning_inside_output_is_not_added(self) -> None:
        _state, record, _ = _run([_usage(100, 50, reasoning=30)], reasoning_in_output=True)
        [message] = _assistant(record)
        assert (message.output_tokens, message.reasoning_tokens) == (50, 30)
        assert record.token_usage is not None and record.token_usage.output_tokens == 50

    def test_reasoning_outside_output_is_added(self) -> None:
        _state, record, _ = _run([_usage(100, 50, reasoning=30)], reasoning_in_output=False)
        assert _assistant(record)[0].output_tokens == 80
        assert record.token_usage is not None and record.token_usage.output_tokens == 80

    def test_reasoning_above_output_is_added_and_warns(self, caplog: pytest.LogCaptureFixture) -> None:
        state, record, _ = _run([_usage(100, 10, reasoning=40)], reasoning_in_output=True)
        assert _assistant(record)[0].output_tokens == 50
        assert state.adding_reasoning is True
        assert state.reasoning_in_output is True
        assert "reports them apart" in caplog.text
        _assert_reconciles(record)

    def test_the_switch_keeps_later_token_shape_warnings(self, caplog: pytest.LogCaptureFixture) -> None:
        events = [_usage(10, 5, reasoning=8), {"type": "usage", "usage": {"input_tokens": "lots"}}]
        state, _record, _ = _run(events, reasoning_in_output=True)
        assert state.warned_token_shape is True
        assert "'lots' was not parseable" in caplog.text

    def test_a_turn_without_an_end_line_rebooks_reasoning_from_before_the_switch(self) -> None:
        events = [_usage(10, 50, reasoning=2), _usage(10, 5, reasoning=8), _usage(10, 40, reasoning=4)]
        _state, record, _ = _run(events, status=AgentEndStatus.CRASHED, crashed=True, reasoning_in_output=True)
        assert [m.output_tokens for m in _assistant(record)] == [50, 13, 44]
        assert record.token_usage is not None and record.token_usage.output_tokens == 109
        [residual] = [m for m in record.messages if isinstance(m, ReconciliationMessage)]
        assert residual.output_tokens == 2
        _assert_reconciles(record)

    def test_the_guard_is_sticky_for_the_turn(self, caplog: pytest.LogCaptureFixture) -> None:
        events = [
            _usage(10, 50, reasoning=2),
            _usage(10, 5, reasoning=8),
            _usage(10, 40, reasoning=4),
            {
                "type": "end",
                "stopReason": "end_turn",
                "usage": {"input_tokens": 30, "output_tokens": 95, "reasoning_tokens": 14},
            },
        ]
        _state, record, _ = _run(events, reasoning_in_output=True)
        assert [m.output_tokens for m in _assistant(record)] == [50, 13, 44]
        assert record.token_usage is not None and record.token_usage.output_tokens == 109
        [residual] = [m for m in record.messages if isinstance(m, ReconciliationMessage)]
        assert residual.output_tokens == 2
        assert caplog.text.count("unexpected token accounting") == 1
        _assert_reconciles(record)

    def test_the_switch_logs_after_an_earlier_token_warning(self, caplog: pytest.LogCaptureFixture) -> None:
        events = [{"type": "usage", "usage": {"input_tokens": "lots"}}, _usage(10, 5, reasoning=8)]
        state, record, _ = _run(events, reasoning_in_output=True)
        assert state.adding_reasoning is True
        assert "reports them apart" in caplog.text
        assert _assistant(record)[1].output_tokens == 13

    def test_an_end_line_alone_can_trip_the_switch(self) -> None:
        end = {
            "type": "end",
            "stopReason": "end_turn",
            "usage": {"input_tokens": 9, "output_tokens": 3, "reasoning_tokens": 7},
        }
        state, record, _ = _run([{"type": "text", "data": "hi"}, end], reasoning_in_output=True)
        assert state.adding_reasoning is True
        assert record.token_usage is not None and record.token_usage.output_tokens == 10

    def test_the_turn_state_requires_the_convention(self) -> None:
        with pytest.raises(TypeError, match="reasoning_in_output"):
            _GrokTurnState(task_id="t", iteration=1, user_input="go", model="m")  # type: ignore[call-arg]


class TestEdges:
    def test_tool_only_response_then_max_turns(self) -> None:
        events = [
            _usage(41, 124, cr=7606, reasoning=26),
            _tool_call("c1", "search_replace", {"file_path": "/work/a.py", "old_string": "a", "new_string": "b"}),
            _tool_done("c1", "", raw={"EditsApplied": {"tool_output_for_prompt": "edited a.py"}}),
            {"type": "max_turns_reached"},
            {
                "type": "end",
                "stopReason": "max_turn_requests",
                "usage": _usage(41, 124, cr=7606, reasoning=26)["usage"],
            },
        ]
        _state, record, _ = _run(events, status=AgentEndStatus.MAX_TURNS_EXHAUSTED)
        assert record.max_turns_exhausted is True
        assert len(_assistant(record)) == 1
        assert record.commands[0].tool_name == "Edit"
        assert record.commands[0].result_summary == "edited a.py"

    def test_max_turn_requests_alone_sets_the_flag(self) -> None:
        state, _record, _ = _run([_usage(1, 1), {"type": "end", "stopReason": "max_turn_requests"}])
        assert state.max_turns_exhausted is True

    def test_argument_renames(self) -> None:
        events = [
            _usage(1, 1),
            _tool_call("r", "read_file", {"target_file": "/work/a.py"}),
            _tool_call("l", "list_dir", {"target_directory": "/work"}),
            _tool_done("r", "x"),
            _tool_done("l", "y"),
        ]
        _state, record, _ = _run(events)
        read, ls = record.commands
        assert (read.tool_name, read.parameters) == ("Read", {"file_path": "/work/a.py"})
        assert (ls.tool_name, ls.parameters) == ("LS", {"path": "/work"})

    def test_summary_falls_back_to_output_for_prompt_and_never_dumps_bytes(self) -> None:
        raw = {"type": "Bash", "output": [104, 105], "output_for_prompt": "exit: 0\nhi\n", "exit_code": 0}
        events = [
            _usage(1, 1),
            _tool_call("b", "run_terminal_command", {"command": "echo hi"}),
            _tool_done("b", raw=raw),
        ]
        _state, record, _ = _run(events)
        assert record.commands[0].result_summary == "exit: 0\nhi\n"
        assert "104" not in (record.commands[0].result_summary or "")

    def test_failed_status_and_null_raw_output(self) -> None:
        events = [_usage(1, 1), _tool_call("b", "grep", {"pattern": "x"}), _tool_done("b", "boom", status="failed")]
        _state, record, _ = _run(events)
        assert record.commands[0].result_status == "error"
        assert record.commands[0].error_message == "boom"

    def test_progress_updates_do_not_close_a_tool(self) -> None:
        events = [
            _usage(1, 1),
            _tool_call("b", "run_terminal_command", {"command": "x"}),
            {**_tool_done("b", "partial"), "status": "in_progress"},
            {**_tool_done("b", "partial"), "status": None},
        ]
        _state, record, _ = _run(events)
        assert record.commands[0].result_status == "unknown"

    def test_duplicate_tool_call_is_ignored(self) -> None:
        events = [_usage(1, 1), _tool_call("b", "grep", {}), _tool_call("b", "grep", {}), _tool_done("b", "ok")]
        _state, record, _ = _run(events)
        assert len(record.commands) == 1
        assert _assistant(record)[0].tool_use_ids == ["b"]

    def test_tool_call_before_any_usage_joins_the_next_message(self) -> None:
        _state, record, _ = _run([_tool_call("b", "grep", {}), _tool_done("b", "ok"), _usage(1, 1)])
        assert _assistant(record)[0].tool_use_ids == ["b"]
        assert record.commands[0].assistant_turn_index == 0

    def test_update_for_an_unknown_id_is_kept(self) -> None:
        _state, record, _ = _run([_usage(1, 1), _tool_done("ghost", "x")])
        assert record.commands[0].tool_name == "unknown"

    def test_two_back_to_back_usage_lines_are_two_generations(self) -> None:
        _state, record, seen = _run([_usage(1, 1), _usage(2, 2)])
        assert len(_assistant(record)) == 2
        assert sum(isinstance(e, TurnStartEvent) for e in seen) == 2

    def test_missing_bucket_counts_zero_silently_and_bad_value_warns(self, caplog: pytest.LogCaptureFixture) -> None:
        state, record, _ = _run([{"type": "usage", "usage": {"input_tokens": 5}}])
        assert record.token_usage is not None and record.token_usage.uncached_input_tokens == 5
        assert state.warned_token_shape is False
        state, _record, _ = _run([{"type": "usage", "usage": {"input_tokens": "lots"}}])
        assert state.warned_token_shape is True

    def test_end_without_usage_uses_the_line_sum(self) -> None:
        events = [_usage(10, 2), {"type": "end", "stopReason": "cancelled", "usage_is_incomplete": True}]
        _state, record, _ = _run(events, status=AgentEndStatus.STOPPED_EARLY)
        assert record.token_usage is not None and record.token_usage.uncached_input_tokens == 10

    def test_end_usage_wins_over_the_lines_and_warns(self) -> None:
        events = [
            _usage(10, 2),
            {"type": "end", "stopReason": "end_turn", "usage": {"input_tokens": 12, "output_tokens": 2}},
        ]
        state, record, _ = _run(events)
        assert state.warned_token_shape is True
        assert record.token_usage is not None and record.token_usage.uncached_input_tokens == 12
        _assert_reconciles(record)

    def test_error_after_partial_work(self) -> None:
        events = [
            _usage(1, 1),
            _tool_call("b", "run_terminal_command", {"command": "x"}),
            {"type": "error", "message": "Internal error: Unauthorized (401)"},
        ]
        state, record, _ = _run(
            events, status=AgentEndStatus.CRASHED, crashed=True, crash_reason="Grok error: Internal error: Unauthorized"
        )
        assert state.error_message == "Internal error: Unauthorized (401)"
        assert record.crashed is True
        assert record.commands[0].result_status == "unknown"
        assert record.commands[0].execution_completed_at is None
        assert len(_assistant(record)) == 1

    def test_error_only(self) -> None:
        state, record, _ = _run(
            [{"type": "error", "message": "bad key"}],
            status=AgentEndStatus.CRASHED,
            crashed=True,
            crash_reason="Grok error: bad key",
        )
        assert state.error_message == "bad key"
        assert record.crashed is True
        assert record.result_summary is not None
        assert "bad key" in (record.result_summary.result or "")

    def test_rate_card_cost_without_stream_cost(self) -> None:
        _state, record, _ = _run([_usage(1_000, 100, cr=500, reasoning=50)])
        expected = calculate_cost("grok-4.7", 1_000, 150, 0, 500)
        assert record.token_usage is not None
        assert record.token_usage.total_cost_usd == pytest.approx(expected)
        assert expected

    def test_stream_cost_wins_when_present(self) -> None:
        events = [_usage(1_000, 100), {"type": "end", "stopReason": "end_turn", "total_cost_usd": 0.1234}]
        _state, record, _ = _run(events)
        assert record.token_usage is not None and record.token_usage.total_cost_usd == pytest.approx(0.1234)

    def test_zero_stream_cost_falls_back_to_the_rate_card(self) -> None:
        events = [_usage(1_000, 100, cr=500), {"type": "end", "stopReason": "end_turn", "total_cost_usd": 0}]
        _state, record, _ = _run(events)
        expected = calculate_cost("grok-4.7", 1_000, 100, 0, 500)
        assert expected
        assert record.token_usage is not None
        assert record.token_usage.total_cost_usd == pytest.approx(expected)

    def test_zero_stream_cost_stays_zero_for_an_unpriced_model(self) -> None:
        events = [_usage(1_000, 100), {"type": "end", "stopReason": "end_turn", "total_cost_usd": 0}]
        _state, record, _ = _run(events, model="my-unpriced-deployment")
        assert record.token_usage is not None and record.token_usage.total_cost_usd == 0.0

    def test_vocabulary_drift(self) -> None:
        state, _record, _ = _run(
            [{"type": "available_commands", "availableCommands": []}, {"type": "brand_new"}, {"no": "type"}]
        )
        assert state.content_events == 0
        assert state.unrecognized_types == {"brand_new", "<missing type>"}

    def test_housekeeping_events_are_known_but_not_content(self) -> None:
        state, _record, _ = _run([{"type": "auto_compact_started"}, {"type": "plan"}, {"type": "available_commands"}])
        assert state.content_events == 0
        assert state.unrecognized_types == set()

    def test_every_recorded_fixture_opens_with_a_housekeeping_line(self) -> None:
        for name in (
            "grok_build_happy_stream.jsonl",
            "grok_build_subagent_stream.jsonl",
            "grok_build_bedrock_responses_stream.jsonl",
        ):
            first = _lines(name)[0]
            state, _record, _ = _run([first])
            assert first["type"] == "available_commands"
            assert state.content_events == 0

    def test_a_usage_line_without_a_usage_object_counts_zero_and_warns(self) -> None:
        state, record, _ = _run([{"type": "text", "data": "hi"}, {"type": "usage"}])
        assert state.warned_token_shape is True
        assert state.line_usage.is_empty()
        assert _assistant(record)[0].output_tokens == 0

    def test_a_non_finite_token_count_warns_instead_of_raising(self) -> None:
        usage = json.loads('{"type": "usage", "usage": {"input_tokens": 1e400, "output_tokens": 2}}')
        state, _record, _ = _run([usage])
        assert state.warned_token_shape is True
        assert state.line_usage.uncached_input_tokens == 0
        assert state.line_usage.output_tokens == 2

    @pytest.mark.parametrize("obj", [{}, {"content": "x"}, {"rawOutput": {"output": [104, 105]}}, {"rawOutput": []}])
    def test_a_tool_result_with_no_text_has_no_summary(self, obj: dict[str, Any]) -> None:
        assert _tool_summary(obj) is None

    def test_the_thread_id_is_the_session_id(self) -> None:
        seen: list[Any] = []
        state = _GrokTurnState(
            task_id="t", iteration=1, user_input="go", model="grok-4.7", reasoning_in_output=False, thread_id="sid"
        )
        state.bind(seen.append)
        state.dispatch({"type": "text", "data": "hi"})
        assert {e.thread_id for e in seen} == {"sid"}

    def test_thought_opens_a_generation_without_text(self) -> None:
        _state, record, seen = _run([{"type": "thought", "data": "hmm"}, _usage(1, 1, reasoning=4)])
        assert record.agent_output == ""
        assert _assistant(record)[0].content_blocks == []
        assert sum(isinstance(e, TurnStartEvent) for e in seen) == 1

    def test_finalize_is_idempotent(self) -> None:
        state, _record, seen = _run([_usage(1, 1)])
        before = len(seen)
        state.finalize(AgentEndStatus.COMPLETED)
        assert len(seen) == before
