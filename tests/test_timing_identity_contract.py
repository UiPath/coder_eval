"""The four-bucket identity, to the millisecond, on every harness.

    head + Σ generation + UNION(tool) + tail == the turn's own span

Pins: the identity closes ms-exact on every built-in harness. Each case drives
the harness's own REDUCER with a hand-moved clock and reduces its output through
a real ``EventCollector``, so every asserted number is computed by the harness.

HAZARD: a case must script every clock its reducer reads — an injected
``TurnClock`` (pi, antigravity, claude-code, delegate), a ``datetime`` subclass on the
module (opencode), ``time.monotonic`` on top of the injected clock
(claude-code), or SDK epoch-ms stamps (codex). A real clock left in makes the
case pass by accident.

Rationale: .claude/notes/timing.md § Why the ms-exact identity contract exists
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from coder_eval.models import (
    AgentKind,
    AssistantMessage,
    CommandTelemetry,
    TokenUsage,
    TranscriptMessage,
    TurnRecord,
    parse_agent_config,
)
from coder_eval.streaming.callbacks import CompositeStreamCallback
from coder_eval.streaming.collector import EventCollector
from coder_eval.streaming.events import (
    AgentEndEvent,
    AgentEndStatus,
    AgentStartEvent,
    ToolEndEvent,
    ToolEndStatus,
)
from coder_eval.timing import main_thread_tool_spans, union_ms


# The two CLI harnesses (opencode, codex) report their stamps as epoch
# milliseconds and convert them with the real ``datetime.fromtimestamp``. So
# the shared origin is DERIVED from an epoch value rather than written as a
# wall time: that is what puts a scripted ``now()`` read and a converted CLI
# stamp on ONE timeline, without patching the conversion itself.
EPOCH_MS = 1_800_000_000_000
BASE = datetime.fromtimestamp(EPOCH_MS / 1000.0)


def at(ms: float) -> datetime:
    return BASE + timedelta(milliseconds=ms)


@dataclass(frozen=True)
class Turn:
    """What one harness case produces: a scripted span plus what it recorded.

    ``started_ms`` / ``ended_ms`` are the turn's own bounds — where the
    ``AgentStartEvent`` and ``AgentEndEvent`` land. Everything else came out of
    the reducer.
    """

    started_ms: float
    ended_ms: float
    messages: list[TranscriptMessage]
    commands: list[CommandTelemetry]


def _record(turn: Turn) -> TurnRecord:
    """Reduce a scripted turn through the production collector seam.

    Deliberately the real ``EventCollector`` rather than a direct
    ``decompose_turn`` call: the head and the tail are only as correct as the
    arguments that seam builds for them, and those (the main-thread generation
    filter, the command span set) are half of what this file is asserting.
    """
    collector = EventCollector()
    collector.on_event(AgentStartEvent(task_id="t", prompt="go", iteration=1, timestamp=at(turn.started_ms)))
    for command in turn.commands:
        collector.on_event(ToolEndEvent(task_id="t", turn_id="turn", tool=command, status=ToolEndStatus.OK))
    collector.on_event(
        AgentEndEvent(
            task_id="t",
            status=AgentEndStatus.COMPLETED,
            iteration=1,
            user_input="go",
            messages=turn.messages,
            usage=TokenUsage(),
            duration_seconds=(turn.ended_ms - turn.started_ms) / 1000.0,
            timestamp=at(turn.ended_ms),
        )
    )
    return collector.build_turn_record()


def assert_identity_closes(turn: Turn) -> None:
    """head + Σ generation + UNION(tool) + tail == the scripted span, EXACTLY.

    ``pytest.approx`` rather than an order-of-magnitude bound: every input is
    scripted, so the only slack is float representation. A bound wide enough to
    absorb a real defect is the sensor this module exists to replace.

    MAIN THREAD ONLY on both sides, and both through production's own helpers:
    a sub-agent's generations bubble into the same stream, and the spawning
    Agent call's own interval already spans them and their tools.
    """
    record = _record(turn)
    span_ms = turn.ended_ms - turn.started_ms

    generation_ms = sum(
        m.generation_duration_ms or 0.0
        for m in record.messages
        if isinstance(m, AssistantMessage) and m.parent_tool_use_id is None
    )
    # The PRODUCTION selector, not a re-derivation of it. Unioning every command
    # would assert a different identity than the collector computes: production,
    # the golden sensor, the live residual gate and the HTML report all exclude
    # a sub-agent's own tools (the spawning Agent call's interval already spans
    # them). No case here has a child command yet, so a local copy stayed green
    # while quietly testing something else — and the first sub-agent case added
    # would have reported a false regression.
    tool_ms = union_ms(main_thread_tool_spans(record.messages, record.commands))
    assert record.harness_startup_ms is not None, "a turn that generated has a measured head"
    assert record.harness_teardown_ms is not None, "a turn that generated has a measured tail"
    # The STORED bucket must equal the one just computed independently. Without
    # this the ms-exact sensor would cover three of the four buckets and read
    # the fourth from a re-derivation, leaving the published field unchecked on
    # every harness — which is how a stored value and its consumers drift.
    # `None` only when no bounded span exists, in which case the union is 0.0.
    stored_tool_ms = record.tool_union_ms if record.tool_union_ms is not None else 0.0
    assert stored_tool_ms == pytest.approx(tool_ms), (
        f"TurnRecord.tool_union_ms is {record.tool_union_ms}, but this turn's main-thread "
        f"command spans union to {tool_ms:.4f} ms. The collector writes the field from the same "
        "span set it measures the head and the tail against, so a disagreement means the stored "
        "value and the selection rule have come apart."
    )
    bucket_sum = record.harness_startup_ms + generation_ms + tool_ms + record.harness_teardown_ms

    assert bucket_sum == pytest.approx(span_ms), (
        f"the four buckets sum to {bucket_sum:.4f} ms against a {span_ms:.4f} ms turn "
        f"(off by {bucket_sum - span_ms:+.4f} ms): head={record.harness_startup_ms:.4f}, "
        f"generation={generation_ms:.4f}, tool_union={tool_ms:.4f}, tail={record.harness_teardown_ms:.4f}. "
        "They tile the turn, so a sum UNDER it means some interval is booked nowhere — the "
        "defect class the golden corpus cannot see — and a sum OVER it means one is booked twice."
    )


# --------------------------------------------------------------------------
# pi — an injected TurnClock
# --------------------------------------------------------------------------


class _InjectedClock:
    """A ``TurnClock`` stand-in the test moves by hand, in ms from ``BASE``.

    Injected rather than monkeypatched: pi and antigravity derive every wall
    stamp from their per-turn clock, so patching the module's ``datetime``
    would not reach them and the case would quietly measure the real
    clock and pass by accident.
    """

    def __init__(self, at_ms: float = 0.0) -> None:
        self.at_ms = at_ms

    def now(self) -> datetime:
        return at(self.at_ms)


def _pi_turn(*, untile: bool = False) -> Turn:
    """Two tiled windows around a tool, with a real head and a real tail.

    The tool closes INSIDE the first window rather than across the boundary —
    that case is pinned by ``tests/test_pi_agent.py``. What this adds is the
    two ends: pi's first window opens at its first ``turn_start``, so the CLI
    boot before it is head, and the turn runs on past the last ``turn_end``.

    ``untile`` reproduces the defect pi actually shipped with — each window
    measured from its OWN ``turn_start`` instead of from the previous flush —
    so that the sensor can be shown to catch it. See
    ``test_the_sensor_sees_a_window_that_stops_tiling``.
    """
    from coder_eval.agents.pi_agent import _PiTurnState

    payload = {"message": {"role": "assistant", "usage": {"input": 10, "output": 5}, "stopReason": "stop"}}
    clock = _InjectedClock()
    state = _PiTurnState(task_id="t", iteration=1, user_input="go", model="m", clock=clock)
    commands: list[CommandTelemetry] = []
    state.bind(lambda e: commands.append(e.tool) if isinstance(e, ToolEndEvent) else None)

    clock.at_ms = 500  # CLI boot: head
    state.on_turn_start()
    clock.at_ms = 700
    state.on_tool_execution_start({"toolCallId": "c1", "toolName": "bash", "args": {}})
    clock.at_ms = 1200
    state.on_tool_execution_end({"toolCallId": "c1", "result": "ok"})
    clock.at_ms = 2000
    state.on_turn_end(payload)
    clock.at_ms = 2600  # the inter-turn gap, which window 2 tiles back over
    state.on_turn_start()
    if untile:
        state.gen_mark = None
    clock.at_ms = 3000
    state.on_turn_end(payload)

    return Turn(
        started_ms=0.0,
        ended_ms=3500.0,  # process teardown after the last turn: tail
        messages=list(state.messages),
        commands=commands,
    )


# --------------------------------------------------------------------------
# grok-build — an injected TurnClock
# --------------------------------------------------------------------------


def _grok_build_turn() -> Turn:
    """Two main windows around a shell call and a sub-agent call, with a head and a tail.

    grok's first window opens at the first generation event after spawn, so the CLI
    boot before it is head. The sub-agent generation inside the spawn call is
    tagged, so it stays out of the main tiling; the spawn call's span covers it.
    """
    from coder_eval.agents.grok_build_agent import _GrokTurnState

    usage = {"type": "usage", "usage": {"input_tokens": 10, "output_tokens": 5}}
    clock = _InjectedClock()
    state = _GrokTurnState(
        task_id="t",
        iteration=1,
        user_input="go",
        model="m",
        reasoning_in_output=False,
        clock=clock,  # type: ignore[arg-type]
    )
    commands: list[CommandTelemetry] = []
    state.bind(lambda e: commands.append(e.tool) if isinstance(e, ToolEndEvent) else None)

    def done(call_id: str) -> dict[str, Any]:
        return {"type": "tool_call_update", "toolCallId": call_id, "status": "completed", "content": []}

    clock.at_ms = 500  # CLI boot: head
    state.dispatch({"type": "text", "data": "Running it."})
    clock.at_ms = 1000
    state.dispatch(usage)
    clock.at_ms = 1100
    state.dispatch({"type": "tool_call", "toolCallId": "c1", "toolName": "run_terminal_command", "rawInput": {}})
    clock.at_ms = 1600
    state.dispatch(done("c1"))
    clock.at_ms = 1700
    state.dispatch({"type": "tool_call", "toolCallId": "s1", "toolName": "spawn_subagent", "rawInput": {}})
    clock.at_ms = 1800
    state.dispatch({"type": "text", "data": "child"})
    clock.at_ms = 2000
    state.dispatch(usage)
    clock.at_ms = 2200
    state.dispatch(done("s1"))
    clock.at_ms = 2600
    state.dispatch({"type": "text", "data": "Done."})
    clock.at_ms = 3000
    state.dispatch(usage)

    return Turn(started_ms=0.0, ended_ms=3500.0, messages=list(state.messages), commands=commands)


# --------------------------------------------------------------------------
# opencode — a datetime subclass on the module
# --------------------------------------------------------------------------


class _SteppedDatetime(datetime):
    """A clock the test moves by hand, in ms from ``BASE``.

    Subclasses ``datetime`` rather than stubbing it, because the reducer also
    calls ``datetime.fromtimestamp`` through the same module global to convert
    the CLI's epoch stamps, and that must keep resolving to the real
    implementation — the CLI's stamps and the reducer's own ``now()`` reads
    have to land on ONE timeline for the arithmetic to mean anything.
    """

    at_ms = 0.0

    @staticmethod
    def now(tz: Any = None) -> datetime:  # type: ignore[override]
        return at(_SteppedDatetime.at_ms)


def _delegate_turn() -> Turn:
    """One tiled window covering the whole turn (the delegate agent builds no
    per-round-trip segments — see ``.claude/notes/agents.md`` § Delegate agent),
    with a real head (dispatch before ``_TurnState`` is constructed) and tail
    (published after the last flush). The clock is injected, as for pi and
    antigravity: the agent stamps everything off its ``TurnClock``."""
    from coder_eval.agents.delegate_agent import DelegateAgent, _TurnState
    from coder_eval.models import DelegateAgentConfig

    agent = DelegateAgent(DelegateAgentConfig(type=AgentKind.DELEGATE), task_id="t")
    commands: list[CommandTelemetry] = []
    messages: list[TranscriptMessage] = []

    def emit(e: Any) -> None:
        if isinstance(e, ToolEndEvent):
            commands.append(e.tool)
        elif isinstance(e, AgentEndEvent):
            messages.extend(e.messages)

    clock = _InjectedClock(at_ms=500)  # dispatch before the turn state exists: head
    state = _TurnState(iteration=1, user_input="go", model="m", clock=clock)

    clock.at_ms = 700
    agent._handle_tool_call({"type": "tool_call", "toolId": "c1", "toolName": "bash", "toolArgs": {}}, state, emit)
    clock.at_ms = 1200
    agent._handle_tool_result(
        {"type": "tool_result", "toolId": "c1", "toolResult": {"content": "ok"}, "toolStatus": "completed"}, state, emit
    )
    clock.at_ms = 1800
    agent._handle_event({"type": "message", "content": "done", "isStepStart": True}, state, emit)

    clock.at_ms = 2000  # last flush: the single window closes here
    agent._finalize_turn(state, AgentEndStatus.COMPLETED, emit)

    return Turn(started_ms=0.0, ended_ms=2200.0, messages=messages, commands=commands)


def _opencode_turn(monkeypatch: pytest.MonkeyPatch) -> Turn:
    """The same two-window shape, driven through OpenCode's step stream."""
    from coder_eval.agents import opencode_agent as opencode_module
    from coder_eval.agents.opencode_agent import _OpenCodeTurnState

    monkeypatch.setattr(opencode_module, "datetime", _SteppedDatetime)
    state = _OpenCodeTurnState(task_id="t", iteration=1, user_input="go", model="m")
    commands: list[CommandTelemetry] = []
    state.bind(lambda e: commands.append(e.tool) if isinstance(e, ToolEndEvent) else None)
    finish = {"reason": "stop", "tokens": {"input": 10, "output": 5}}

    _SteppedDatetime.at_ms = 500  # Node boot: head
    state.on_step_start({"messageID": "m1"})
    _SteppedDatetime.at_ms = 1200
    state.on_tool_use(
        {
            "callID": "c1",
            "tool": "bash",
            "state": {"status": "completed", "time": {"start": EPOCH_MS + 700, "end": EPOCH_MS + 1200}},
        }
    )
    _SteppedDatetime.at_ms = 2000
    state.on_step_finish(finish)
    _SteppedDatetime.at_ms = 2600
    state.on_step_start({"messageID": "m2"})
    _SteppedDatetime.at_ms = 3000
    state.on_step_finish(finish)

    return Turn(started_ms=0.0, ended_ms=3500.0, messages=list(state.messages), commands=commands)


# --------------------------------------------------------------------------
# antigravity — an injected TurnClock, at the reducer
# --------------------------------------------------------------------------


def _antigravity_turn() -> Turn:
    """One interleaved window per generation, with a tool inside the first.

    Driven at ``_AntigravityTurnState`` rather than through ``communicate()``:
    the fake conversation yields with no delay, so an end-to-end run cannot
    distinguish a window that opened at the turn's start from one that opened
    later. The state's own ``_gen_mark_wall`` is stamped at construction, so
    constructing it AFTER the scripted agent start is what gives this harness a
    measurable head at all.
    """
    from coder_eval.agents.antigravity_agent import AntigravityAgent, _AntigravityTurnState
    from tests._fixtures.golden_streams.antigravity_fixtures import _step, _tc, _usage, _UsageMeter

    agent = AntigravityAgent(parse_agent_config(type=AgentKind.ANTIGRAVITY, model="gemini-3.5-flash"))
    collector = EventCollector()
    clock = _InjectedClock(at_ms=500)  # dispatch before the first Step: head
    meter = _UsageMeter()
    state = _AntigravityTurnState(
        agent=agent,
        emit=CompositeStreamCallback([collector]),
        task_id="t",
        turn_id="turn",
        collector=collector,
        user_input="go",
        iteration=1,
        model="gemini-3.5-flash",
        turn_start_time=0.0,
        clock=clock,
        cumulative_usage=meter.read,
    )

    clock.at_ms = 700
    state.process_step(
        _step(
            "TOOL_CALL",
            "ACTIVE",
            target="TARGET_ENVIRONMENT",
            tool_calls=[_tc("run_command", "c1", {"command_line": "ls"})],
        )
    )
    clock.at_ms = 1200
    state.process_step(
        _step(
            "TOOL_CALL",
            "DONE",
            target="TARGET_ENVIRONMENT",
            tool_calls=[_tc("run_command", "c1", {"command_line": "ls", "exit_code": 0})],
        )
    )
    clock.at_ms = 2000
    state.process_step(meter.feed(_step("THINKING", "DONE", thinking="plan", usage=_usage(100, 0, 5, 5))))
    clock.at_ms = 3000
    state.process_step(
        meter.feed(_step("TEXT_RESPONSE", "DONE", content="done", complete=True, usage=_usage(200, 0, 10, 0)))
    )

    return Turn(started_ms=0.0, ended_ms=3500.0, messages=list(state.messages), commands=list(state.commands))


# --------------------------------------------------------------------------
# codex — scripted SDK epoch-millisecond stamps
# --------------------------------------------------------------------------


def _codex_turn() -> Turn:
    """Two tiled windows, the first SPLIT across two sub-messages.

    Codex is the only harness that cuts one window into several messages
    (thinking and action, apportioned by output-token share), and they share
    one pair of bounds. The identity has to close over the GROUP, so this case
    drives that split deliberately rather than the simpler one-message shape.

    Its stamps are the SDK's own epoch milliseconds, unreachable from any host
    clock, so ``_flush_message`` is driven with them set by hand — the idiom
    ``tests/test_codex_agent.py::TestFlushMessageWindowBounds`` already uses.
    """
    from coder_eval.agents.codex_agent import CodexAgent, _CodexTurnState, _ms_to_dt
    from coder_eval.models import ContentBlock

    agent = CodexAgent(parse_agent_config(type=AgentKind.CODEX, model="gpt-5.5"))
    collector = EventCollector()
    state = _CodexTurnState(
        agent,
        emit=CompositeStreamCallback([collector]),
        task_id="t",
        turn_id="turn",
        collector=collector,
        commands=[],
        messages=[],
        user_input="go",
        iteration=1,
        turn_start_time=0.0,
    )
    command = CommandTelemetry(
        tool_name="bash",
        tool_id="c1",
        timestamp=_ms_to_dt(EPOCH_MS + 700),
        execution_started_at=_ms_to_dt(EPOCH_MS + 700),
        execution_completed_at=_ms_to_dt(EPOCH_MS + 1200),
        duration_ms=500.0,
        result_status="success",
    )
    state.commands.append(command)

    # Window 1 — no mark yet, so it opens at its own first item (+500): the CLI
    # boot before that is head. Thinking + text, so the flush cuts two
    # sub-messages sharing the window.
    state.open_blocks = [
        ContentBlock(block_type="thinking", sequence=0, thinking="plan"),
        ContentBlock(block_type="text", sequence=0, text="answer"),
    ]
    state.open_start_ms = EPOCH_MS + 500
    state.open_end_ms = EPOCH_MS + 2000
    state._flush_message(
        SimpleNamespace(input_tokens=500, cached_input_tokens=0, output_tokens=100, reasoning_output_tokens=80)
    )

    # Window 2 — tiles back from the mark (+2000), covering the gap before its
    # own first item at +2600.
    state.open_blocks = [ContentBlock(block_type="text", sequence=0, text="more")]
    state.open_start_ms = EPOCH_MS + 2600
    state.open_end_ms = EPOCH_MS + 3000
    state._flush_message(SimpleNamespace(input_tokens=10, cached_input_tokens=0, output_tokens=5))

    return Turn(started_ms=0.0, ended_ms=3500.0, messages=list(state.messages), commands=[command])


# --------------------------------------------------------------------------
# claude-code — an injected TurnClock, plus the monotonic global
# --------------------------------------------------------------------------


def _claude_turn(monkeypatch: pytest.MonkeyPatch) -> Turn:
    """A tool call between two emissions, with a real head and a real tail.

    Pins: the first `message_start` re-seeds the window, so the CLI spawn before
    it is head. The result lands the instant the tool ends, so this cannot tell
    a tiled window from one reset at the result; see
    `test_a_slow_tool_result_round_trip_is_not_lost`.

    HAZARD: the clock is INJECTED and `time.monotonic` is patched off the same
    counter; leave either real and the reducer straddles two clocks.

    Rationale: .claude/notes/timing.md § Why a coincident tool result cannot catch an un-tiled window
    """
    from coder_eval.agents import claude_code_agent as claude_module
    from coder_eval.agents.claude_code_agent import ClaudeCodeAgent, _ClaudeTurnState
    from coder_eval.streaming.events import AgentEndStatus as _AgentEndStatus
    from tests._fixtures.golden_streams.claude_fixtures import AssistantMessage as SdkAssistantMessage
    from tests._fixtures.golden_streams.claude_fixtures import ToolUseBlock, UserMessage, message_start

    clock = _InjectedClock()

    def _monotonic() -> float:
        return clock.at_ms / 1000.0

    monkeypatch.setattr(claude_module, "time", SimpleNamespace(monotonic=_monotonic))

    agent = ClaudeCodeAgent(parse_agent_config(type=AgentKind.CLAUDE_CODE, permission_mode="acceptEdits"))
    collector = EventCollector()
    commands: list[CommandTelemetry] = []

    clock.at_ms = 500  # the turn state is built here; the head runs past it
    state = _ClaudeTurnState(
        agent,
        emit=CompositeStreamCallback(
            [
                collector,
                SimpleNamespace(on_event=lambda e: commands.append(e.tool) if isinstance(e, ToolEndEvent) else None),
            ]
        ),
        collector=collector,
        task_id="t",
        user_input="go",
        iteration=1,
        max_turns=None,
        log=agent._log,
        turn_start_time=_monotonic(),
        deadline=None,
        clock=clock,
    )

    # The stream really does put `message_start` before the emission it
    # announces — the recorded corpus shows it and the SDK guarantees it — and
    # the FIRST one is what re-seeds the window, so an ordering this case got
    # wrong would silently stop exercising the re-seed at all.
    clock.at_ms = 800
    state.on_stream_event(message_start("m1"))
    clock.at_ms = 1000
    state.on_assistant_message(
        SdkAssistantMessage(
            [ToolUseBlock("c1", "Bash", {"command": "ls"})],
            usage={"input_tokens": 10, "output_tokens": 5},
            message_id="m1",
        )
    )
    clock.at_ms = 1800  # the tool ran for the whole gap
    state.on_user_message(UserMessage("c1", False, "ok"))
    clock.at_ms = 2000
    state.on_stream_event(message_start("m2"))  # does NOT re-seed: once per turn
    clock.at_ms = 2500
    state.on_assistant_message(SdkAssistantMessage([], usage={"input_tokens": 10, "output_tokens": 5}, message_id="m2"))
    state.finalize(_AgentEndStatus.COMPLETED)

    return Turn(started_ms=0.0, ended_ms=3000.0, messages=list(state.sdk_messages), commands=commands)


def _claude_slow_result_turn(monkeypatch: pytest.MonkeyPatch) -> Turn:
    """A FAST tool followed by a SLOW result round trip.

    Pins: the window after a tool result tiles from the previous emission and
    does not open when the result lands. The tool runs for 20 ms and its result
    takes 2000 ms to come back, the shape traced off
    `tasks/dataset_example.yaml`; the identity closing is the assertion.

    Rationale: .claude/notes/timing.md § Why a coincident tool result cannot catch an un-tiled window
    """
    from coder_eval.agents import claude_code_agent as claude_module
    from coder_eval.agents.claude_code_agent import ClaudeCodeAgent, _ClaudeTurnState
    from coder_eval.streaming.events import AgentEndStatus as _AgentEndStatus
    from tests._fixtures.golden_streams.claude_fixtures import AssistantMessage as SdkAssistantMessage
    from tests._fixtures.golden_streams.claude_fixtures import ToolUseBlock, UserMessage, message_start

    clock = _InjectedClock()

    def _monotonic() -> float:
        return clock.at_ms / 1000.0

    monkeypatch.setattr(claude_module, "time", SimpleNamespace(monotonic=_monotonic))

    agent = ClaudeCodeAgent(parse_agent_config(type=AgentKind.CLAUDE_CODE, permission_mode="acceptEdits"))
    collector = EventCollector()
    commands: list[CommandTelemetry] = []

    clock.at_ms = 200
    state = _ClaudeTurnState(
        agent,
        emit=CompositeStreamCallback(
            [
                collector,
                SimpleNamespace(on_event=lambda e: commands.append(e.tool) if isinstance(e, ToolEndEvent) else None),
            ]
        ),
        collector=collector,
        task_id="t",
        user_input="go",
        iteration=1,
        max_turns=None,
        log=agent._log,
        turn_start_time=_monotonic(),
        deadline=None,
        clock=clock,
    )

    clock.at_ms = 500
    state.on_stream_event(message_start("m1"))
    clock.at_ms = 980
    state.on_assistant_message(
        SdkAssistantMessage(
            [ToolUseBlock("c1", "Write", {"file_path": "out.txt"})],
            usage={"input_tokens": 10, "output_tokens": 5},
            message_id="m1",
        )
    )
    # The tool itself is 20 ms. What follows is the shape a live turn actually has,
    # traced off `tasks/dataset_example.yaml`: the SDK delivers TWO user messages, the
    # second ~2 s after the first. The old code reset the mark on each, so the next
    # window opened at the LAST one and that 2 s vanished. One user message is not
    # enough to catch it — with a single message the discarded interval and the tool's
    # own span are the SAME milliseconds, so the identity closes either way.
    # Rationale: .claude/notes/timing.md § subtract_tool_time
    clock.at_ms = 1000
    state.on_user_message(UserMessage("c1", False, "written"))
    clock.at_ms = 3000
    # The second one carries NO tool-result block, which is what the live
    # stream does — the traced turn kept its 21.5 ms Write span across it. A
    # duplicate RESULT would instead re-resolve the call and stretch the tool
    # span over the very interval this case exists to expose, which is a third
    # way to write a test that cannot fail.
    state.on_user_message(SimpleNamespace(content=[], tool_use_result=None))
    state.on_stream_event(message_start("m2"))
    clock.at_ms = 3400
    state.on_assistant_message(SdkAssistantMessage([], usage={"input_tokens": 10, "output_tokens": 5}, message_id="m2"))
    state.finalize(_AgentEndStatus.COMPLETED)

    return Turn(started_ms=0.0, ended_ms=3800.0, messages=list(state.sdk_messages), commands=commands)


# --------------------------------------------------------------------------
# The contract
# --------------------------------------------------------------------------


def test_pi_buckets_tile_the_turn():
    assert_identity_closes(_pi_turn())


def test_grok_build_buckets_tile_the_turn():
    assert_identity_closes(_grok_build_turn())


def test_opencode_buckets_tile_the_turn(monkeypatch: pytest.MonkeyPatch):
    assert_identity_closes(_opencode_turn(monkeypatch))


def test_delegate_buckets_tile_the_turn():
    assert_identity_closes(_delegate_turn())


def test_antigravity_buckets_tile_the_turn():
    assert_identity_closes(_antigravity_turn())


def test_codex_buckets_tile_the_turn():
    assert_identity_closes(_codex_turn())


def test_claude_code_buckets_tile_the_turn(monkeypatch: pytest.MonkeyPatch):
    assert_identity_closes(_claude_turn(monkeypatch))


def test_a_slow_tool_result_round_trip_is_not_lost(monkeypatch: pytest.MonkeyPatch):
    """The discriminating case: a fast tool whose result takes 2 s to come back.

    Reverting the fix (re-adding `last_event_wall = self.clock.now()` to
    `on_user_message`) fails THIS and leaves every other case in the file
    green, which is exactly what happened in production.
    """
    assert_identity_closes(_claude_slow_result_turn(monkeypatch))


def test_every_built_in_harness_has_a_case():
    """A sensor that silently covers four of five is worse than one naming the gap.

    Derived from ``AgentKind`` rather than from a hand-written list, so a sixth
    built-in harness fails here instead of shipping unmeasured. A harness whose
    reducer genuinely cannot be driven without a live process belongs in an
    exemption set carrying its reason — not in a weaker end-to-end assertion.

    From the ENUM and not from ``AgentRegistry``, which is open: a third-party
    plugin agent registers there too, and an out-of-tree harness is not this
    repo's to cover (``coder_eval_uipath``'s delegate-sdk is the live example).
    """
    covered = {name for name in globals() if name.startswith("test_") and name.endswith("_buckets_tile_the_turn")}
    # NONE is the agentless task double — no reducer, no generation window at
    # all; UNKNOWN is a load-failure placeholder that never runs.
    built_in = set(AgentKind) - {AgentKind.NONE, AgentKind.UNKNOWN}
    missing = {kind for kind in built_in if f"test_{kind.value.replace('-', '_')}_buckets_tile_the_turn" not in covered}
    assert not missing, f"no ms-exact identity case for {sorted(m.value for m in missing)}"


def test_the_sensor_sees_a_window_that_stops_tiling():
    """The gating mutation check, as a committed test rather than an attestation.

    Pins: a pi window seeded from its own turn start, not from the previous
    flush's close, fails ``assert_identity_closes`` and loses exactly the 600 ms
    scripted between one ``turn_end`` and the next ``turn_start``.

    Assert the MAGNITUDE as well as the failure: "it raised" alone would also
    pass if the mutation broke the case in some unrelated way.

    Rationale: .claude/notes/timing.md § Why the ms-exact identity contract exists
    """
    healthy = _pi_turn()
    mutated = _pi_turn(untile=True)

    def _generation_ms(turn: Turn) -> float:
        return sum(m.generation_duration_ms or 0.0 for m in turn.messages if isinstance(m, AssistantMessage))

    assert _generation_ms(healthy) - _generation_ms(mutated) == pytest.approx(600.0)
    with pytest.raises(AssertionError, match="booked nowhere"):
        assert_identity_closes(mutated)
