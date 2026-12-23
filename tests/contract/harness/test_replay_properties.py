"""What a stream golden cannot say: the relations a replay must keep, and the folds no stream reaches.

``test_stream_goldens.py`` pins each recorded stream's facts and trajectory. A golden that is
regenerated would accept a broken relation, so the relations are asserted here: generation windows
that tile a turn, the token buckets a kind reports, the outcome a runner-ended stream folds to, and
a replay that decodes as a launched harness did. The Claude cases fold what no
recorded stream carries: a tool answered before its own message settled, an older CLI's usage-less
stream, and a decoder that stopped reading one bucket.
"""

from __future__ import annotations

import itertools
import json
from collections.abc import Callable
from datetime import timedelta
from pathlib import Path
from typing import Any, Literal

import pytest

from coder_eval.harness.base import Harness
from coder_eval.harness.registry import registry
from coder_eval.kernel.reducer import ReducerError
from coder_eval.schema.inputs.agent_config import parse_agent_config
from coder_eval.schema.records import views
from coder_eval.schema.records.atif import Trajectory
from coder_eval.schema.records.common import Outcome, Usage
from coder_eval.schema.records.extension import Requested, agent_extension
from coder_eval.schema.records.stream import HarnessLine, parse_stream_line
from coder_eval.testing import STAMP, assert_buckets, assert_identities, assert_turn_outcomes, replay
from coder_eval.testing.conformance import conformance_spec
from coder_eval_claude import lines
from coder_eval_claude.config import ClaudeCodeAgentConfig
from coder_eval_claude.harness import ClaudeHarness


STREAMS = Path(__file__).parent
MODEL = "mock-model"
HOME = "/home/agent"

TILING = {
    "pi": "c_multi_turn_tiling",
    "opencode": "c_multi_step_tiling",
    "codex": "live_smoke",
    "antigravity": "e_multi_generation",
    "grok-build": "c_multi_generation_tiling",
    "freehand": "b_tool_calls_resolved",
}
"""The stream per kind whose generations must abut.

Codex's is its recorded live turn: every converted codex stream has one measured main-thread
generation, and one window has nothing to abut."""

TILING_WINDOWS = {"pi": 2, "opencode": 2, "codex": 4, "antigravity": 3, "grok-build": 2, "freehand": 4}
"""How many measured main-thread generations the tiling stream of each kind has."""

TILING_INSTANT = {"antigravity": 1}
"""Per kind, how many LEADING windows of its tiling stream open and close on one stored line.

Under `TURN_CLOCK` the runner stamps each line once, and ``e_multi_generation``'s first generation
is a single DONE step that both opens and closes it, so the window is measured and zero long."""

DIFFERENTIAL = {
    "pi": "b_tool_call_resolved",
    "opencode": "b_tool_call_resolved",
    "codex": "b_command_execution",
    "antigravity": "b_tool_call_resolved",
    "grok-build": "b_tool_call_resolved",
    "freehand": "b_tool_calls_resolved",
}
"""The stream per kind the launched-versus-fresh comparison replays."""

BUCKETS: dict[tuple[str, str], dict[str, Literal["reported", "absent"]]] = {
    ("antigravity", "b_tool_call_resolved"): {
        "uncached_input": "reported",
        "output": "reported",
        "cache_read": "reported",
        "cache_creation": "absent",
    },
    ("codex", "b_command_execution"): {
        "uncached_input": "reported",
        "output": "reported",
        "cache_read": "reported",
        "cache_creation": "reported",
    },
    ("claude-code", "b_tool_use_result"): {
        "uncached_input": "reported",
        "output": "reported",
        "cache_creation": "reported",
        "cache_read": "reported",
    },
    ("grok-build", "b_tool_call_resolved"): {
        "uncached_input": "reported",
        "output": "reported",
        "cache_read": "reported",
        "cache_creation": "reported",
    },
    ("freehand", "b_tool_calls_resolved"): {
        "uncached_input": "reported",
        "output": "reported",
        "cache_read": "reported",
        "cache_creation": "reported",
        "reasoning": "absent",
    },
}
"""Per (kind, stream), which token buckets every main-thread step must report."""


def _replay(kind: str, stream: str, harness: Harness | None = None) -> Trajectory:
    return replay(
        STREAMS / kind / f"{stream}.jsonl",
        harness if harness is not None else registry()[kind](),
        requested=Requested(model=MODEL),
        prompt="do it",
    )


@pytest.mark.parametrize("kind", sorted(TILING))
def test_the_tiling_stream_leaves_no_wall_clock_in_no_bucket(kind: str) -> None:
    """Each window opens where the one before it closed, so the model time between two generations
    lands inside a window rather than in no bucket at all."""
    windows = [
        (extension.started_at, extension.completed_at)
        for step in _replay(kind, TILING[kind]).steps
        if (extension := agent_extension(step)) is not None
        and extension.thread_id is None
        and extension.generation_ms is not None
    ]
    assert len(windows) == TILING_WINDOWS[kind], "the stream is what its row says it is"
    for earlier, later in itertools.pairwise(windows):
        assert earlier[1] == later[0], "each window opens where the one before it closed"
    instant = TILING_INSTANT.get(kind, 0)
    assert all(opened == closed for opened, closed in windows[:instant]), "an instant window is exactly zero"
    assert all(opened < closed for opened, closed in windows[instant:]), "and time moves forward through every other"


@pytest.mark.parametrize(("kind", "stream"), sorted(BUCKETS), ids=[f"{k}/{s}" for k, s in sorted(BUCKETS)])
def test_every_token_bucket_a_kind_reports_is_reported_on_every_step(kind: str, stream: str) -> None:
    """A decoder that stops reading a bucket moves the step and the turn total together, so no
    identity sees it; naming the buckets does."""
    assert_buckets(_replay(kind, stream), BUCKETS[(kind, stream)])


RUNNER_EVENTS = {
    ("claude-code", "h1_timeout_process_error"): Outcome.TIMEOUT,
    ("claude-code", "h2_process_error_crash"): Outcome.CRASHED,
    ("claude-code", "i_in_loop_deadline_break"): Outcome.TIMEOUT,
    ("codex", "h_no_turn_completed_crash"): Outcome.CRASHED,
    ("grok-build", "d_orphaned_tool"): Outcome.TIMEOUT,
    ("freehand", "e_stopped_in_tool"): Outcome.TIMEOUT,
}
"""The streams whose subject is how the RUNNER ended the turn, and the outcome each folds to."""


@pytest.mark.parametrize(("kind", "stream"), sorted(RUNNER_EVENTS), ids=[f"{k}/{s}" for k, s in sorted(RUNNER_EVENTS)])
def test_a_runner_event_stream_replays_to_its_outcome(kind: str, stream: str) -> None:
    trajectory = _replay(kind, stream)
    assert_turn_outcomes(trajectory, [RUNNER_EVENTS[(kind, stream)]])
    assert_identities(trajectory)


def test_a_model_that_burned_nothing_does_not_split_a_turn() -> None:
    """``codex/f_collab_fallback`` names a second model that burned no tokens."""
    extension = views.trajectory_extension(_replay("codex", "f_collab_fallback"))
    assert extension is not None
    assert [entry.by_model for entry in extension.turns] == [None] * len(extension.turns)


def _launched(kind: str) -> Harness:
    """A harness that has been through `launch`, as a live run's harness has."""
    built = registry()[kind]()
    built.launch(
        conformance_spec(
            parse_agent_config(type=kind, model="a-model-no-stream-names", system_prompt="be terse"),
            workspace_cwd="/workspace",
            home=HOME,
            prompt="do it",
            session="a-session-no-stream-names",
            skill_roots=(f"{HOME}/plugins/skills",),
        )
    )
    return built


@pytest.mark.parametrize("kind", sorted(DIFFERENTIAL))
def test_a_replay_reproduces_what_a_launched_harness_decoded(kind: str) -> None:
    """The stored bytes are the whole input, field for field (arch#turn-runner)."""
    stream = DIFFERENTIAL[kind]
    live = _replay(kind, stream, harness=_launched(kind)).model_dump()
    fresh = _replay(kind, stream).model_dump()
    assert live == fresh


CLAUDE_STREAMS = STREAMS / "claude-code"


def _replay_texts(texts: list[str], harness: ClaudeHarness) -> Trajectory:
    return replay(texts, harness, requested=Requested(model=MODEL))


def _claude_texts(stream: str) -> list[str]:
    return (CLAUDE_STREAMS / f"{stream}.jsonl").read_text(encoding="utf-8").splitlines()


def _launched_claude() -> ClaudeHarness:
    """A launched Claude harness under ``replace``, the regime a judge sub-agent asks for."""
    harness = ClaudeHarness()
    harness.launch(
        conformance_spec(
            ClaudeCodeAgentConfig(type="claude-code", system_prompt="be terse", system_prompt_mode="replace"),
            workspace_cwd="/workspace/claude",
            prompt="do the thing",
        )
    )
    return harness


def _with_an_init_line(stream: str) -> list[str]:
    """The stream with the ``system/init`` line a real CLI opens every turn with; `Applied` is read from it."""
    texts = _claude_texts(stream)
    where = next(index for index, text in enumerate(texts) if '"attempt_started"' in text)
    payload = {"type": "system", "subtype": "init", "session_id": "mock-session", "model": MODEL, "skills": ["run"]}
    stored = {"t": json.loads(texts[where])["t"], "turn": 1, "attempt": 1, "src": "stdout", "line": json.dumps(payload)}
    return [*texts[: where + 1], json.dumps(stored), *texts[where + 1 :]]


@pytest.mark.parametrize("stream", ["a_single_text_turn", "c_multi_emission_delta"])
def test_a_claude_replay_reproduces_what_a_launched_harness_decoded(stream: str) -> None:
    """No value a `launch` resolved may reach the decoder, the system-prompt regime included."""
    texts = _with_an_init_line(stream)
    live = _replay_texts(texts, _launched_claude()).model_dump()
    fresh = _replay_texts(texts, ClaudeHarness()).model_dump()
    assert live["extra"]["coder_eval"]["applied"]["model"] == MODEL, "the init line must reach `Applied`"
    assert live == fresh


def test_the_deadline_break_still_records_what_the_model_emitted() -> None:
    """The turn timed out with a generation buffered, and `finish` is what flushes it."""
    trajectory = _replay_texts(_claude_texts("i_in_loop_deadline_break"), ClaudeHarness())
    assert [step.source for step in trajectory.steps] == ["user", "agent"]


def _blind_to(bucket: str) -> Callable[[object], Usage]:
    """`lines.snapshot` as a decoder that has stopped reading one bucket would write it."""
    real = lines.snapshot
    return lambda usage: real(usage).model_copy(update={bucket: None})


def test_a_decoder_that_stopped_reading_output_is_caught(monkeypatch: pytest.MonkeyPatch) -> None:
    """A bucket a usage object OMITS stays unmeasured, so the fold refuses it rather than book a zero."""
    monkeypatch.setattr(lines, "snapshot", _blind_to("output"))
    with pytest.raises(ReducerError, match="output=None"):
        _replay_texts(_claude_texts("b_tool_use_result"), ClaudeHarness())


ORDERED_MESSAGE = "msg_ordered"
ORDERED_CALL = "toolu_ordered"


def _at(milliseconds: int) -> str:
    return (STAMP + timedelta(milliseconds=milliseconds)).isoformat()


def _runner_line(milliseconds: int, turn: int, attempt: int, **fields: Any) -> str:
    return json.dumps({"t": _at(milliseconds), "turn": turn, "attempt": attempt, "src": "runner", **fields})


def _stdout_line(milliseconds: int, payload: dict[str, Any]) -> str:
    return json.dumps({"t": _at(milliseconds), "turn": 1, "attempt": 1, "src": "stdout", "line": json.dumps(payload)})


def _a_tool_answered_before_its_message_settled() -> list[str]:
    """One turn as a fast in-process tool writes it: ``assistant``, ``user``, then ``message_delta``."""
    usage = {"input_tokens": 12, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 3, "output_tokens": 4}
    blocks = [
        {"type": "text", "text": "Let me look."},
        {"type": "tool_use", "id": ORDERED_CALL, "name": "Bash", "input": {"command": "ls"}},
    ]
    message = {"id": ORDERED_MESSAGE, "model": MODEL, "content": blocks, "stop_reason": None, "usage": usage}
    totals = {"inputTokens": 12, "outputTokens": 40, "cacheCreationInputTokens": 0, "cacheReadInputTokens": 3}
    start = {"type": "message_start", "message": {"id": ORDERED_MESSAGE, "model": MODEL}}
    return [
        _runner_line(
            0, 0, 0, event="stream_opened", raw_kind="cli_line", harness_kind=ClaudeHarness.kind, harness_version=None
        ),
        _runner_line(0, 0, 0, event="phase_started", phase="turns"),
        _runner_line(10, 1, 1, event="attempt_started"),
        _stdout_line(20, {"type": "stream_event", "event": start, "parent_tool_use_id": None}),
        _stdout_line(30, {"type": "assistant", "message": message, "parent_tool_use_id": None}),
        _stdout_line(
            40,
            {
                "type": "user",
                "message": {"content": [{"type": "tool_result", "tool_use_id": ORDERED_CALL, "content": "a.txt"}]},
                "parent_tool_use_id": None,
            },
        ),
        _stdout_line(
            50,
            {
                "type": "stream_event",
                "event": {"type": "message_delta", "usage": {"output_tokens": 40}},
                "parent_tool_use_id": None,
            },
        ),
        _stdout_line(
            60,
            {
                "type": "result",
                "subtype": "success",
                "is_error": False,
                "num_turns": 1,
                "session_id": "mock-session",
                "modelUsage": {MODEL: totals},
                "result": "done",
            },
        ),
        _runner_line(70, 1, 1, event="attempt_ended", outcome=Outcome.COMPLETED),
        _runner_line(70, 0, 0, event="phase_ended", phase="turns", commands=[]),
    ]


def _fact_order(texts: list[str]) -> list[str]:
    """The fact types a fresh decoder produces from these stored lines, in order."""
    harness = ClaudeHarness()
    return [
        type(fact).__name__
        for line in (parse_stream_line(text) for text in texts)
        if isinstance(line, HarnessLine)
        for fact in harness.decode(line)
    ]


def test_a_tool_answered_before_its_own_message_settles_still_folds() -> None:
    """A `ToolEnded` that precedes its own `GenerationEnded` is an ordering the reducer must take."""
    texts = _a_tool_answered_before_its_message_settled()
    order = _fact_order(texts)
    assert order.index("ToolEnded") < order.index("GenerationEnded"), "this case exists for that order"
    trajectory = _replay_texts(texts, ClaudeHarness())
    assert_turn_outcomes(trajectory, [Outcome.COMPLETED])
    assert_identities(trajectory)
    (step,) = [one for one in trajectory.steps if one.source == "agent"]
    assert [call.tool_call_id for call in step.tool_calls or []] == [ORDERED_CALL]
    assert step.observation is not None
    assert [result.source_call_id for result in step.observation.results] == [ORDERED_CALL]


def _without_the_assistant_usage(stream: str) -> list[str]:
    """The same stream as an older CLI wrote it: no ``usage`` object on the `assistant` line."""
    out: list[str] = []
    for text in _claude_texts(stream):
        stored = json.loads(text)
        inner = json.loads(stored["line"]) if stored.get("src") == "stdout" else None
        if inner is not None and inner.get("type") == "assistant":
            inner["message"].pop("usage", None)
            stored["line"] = json.dumps(inner)
            text = json.dumps(stored)
        out.append(text)
    return out


def test_an_older_clis_stream_still_folds_and_the_bucket_assertion_is_what_fails() -> None:
    """A weak delta costs one step's cache counts, never the whole turn: `assert_buckets` senses it."""
    trajectory = _replay_texts(_without_the_assistant_usage("a_single_text_turn"), ClaudeHarness())
    assert_turn_outcomes(trajectory, [Outcome.COMPLETED])
    with pytest.raises(AssertionError, match="reports no cache_read"):
        assert_buckets(trajectory, {"cache_read": "reported"})
