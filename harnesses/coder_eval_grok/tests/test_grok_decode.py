"""`GrokDecoder`: one stored line in, facts out.

The line shapes, the token conventions, the tool lifecycle, the sub-agent threads and the error
kinds are the rows of ``decode_cases.yaml``. What stays here is what a row cannot say: a stream
replayed through the real reducer, which refuses what a row only lists.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest

from coder_eval.spi import GenerationEnded, HarnessLine, Outcome, Requested, counted_turn_end
from coder_eval.testing import GRANULARITY_REFUSAL, ReducerError, harness_line, parse_stream_line, replay
from coder_eval.testing.goldens import DecodeCase, assert_decode_case, decode_cases
from coder_eval_grok.decode import GrokDecoder, reports_reasoning_apart
from coder_eval_grok.harness import GrokHarness


CASES = decode_cases(Path(__file__).with_name("decode_cases.yaml"), GrokDecoder)

GOLDENS = Path(__file__).resolve().parents[3] / "tests" / "contract" / "harness" / "grok-build"

SPAWN = "call-00000000-0000-4000-8000-000000000001-0"
"""The call id of the foreground ``spawn_subagent`` call in ``f_subagent.jsonl``."""

SUBAGENT_HAND_VALUES: list[tuple[str | None, int, int]] = [
    (None, 8653, 40 + 79),
    (SPAWN, 5782, 28 + 15),
    (SPAWN, 153, 18 + 16),
    (None, 8566, 27 + 17),
]
"""Each ``usage`` line of ``f_subagent.jsonl`` in stream order, read by hand: the thread it books on,
``input_tokens``, and ``output_tokens + reasoning_tokens`` (the lines carry no ``signature``)."""

SUBAGENT_END_INPUT = 23154
"""``end.usage.input_tokens`` of ``f_subagent.jsonl``: grok's own sum of the four lines."""

USAGE = {"input_tokens": 10, "output_tokens": 5, "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0}


@pytest.mark.parametrize("case", CASES, ids=[case.id for case in CASES])
def test_a_decode_case(case: DecodeCase) -> None:
    assert_decode_case(case, GrokDecoder())


def _stream(events: list[dict[str, Any]], outcome: str = "COMPLETED") -> list[str]:
    """``events`` as grok's stdout lines inside the runner's envelope, 100 ms apart."""

    def row(tenth: int, turn: int, **fields: Any) -> str:
        return json.dumps({"t": f"2026-01-15T09:00:{tenth // 10:02d}.{tenth % 10}00000", "turn": turn, **fields})

    runner = {"attempt": 0, "src": "runner"}
    lines = [
        row(
            0,
            0,
            **runner,
            event="stream_opened",
            raw_kind="cli_line",
            harness_kind="grok-build",
            harness_version="1.0.112",
        ),
        row(0, 0, **runner, event="phase_started", phase="turns"),
        row(0, 1, attempt=1, src="runner", event="attempt_started"),
    ]
    lines += [row(n, 1, attempt=1, src="stdout", line=json.dumps(event)) for n, event in enumerate(events, start=1)]
    end = len(events) + 1
    lines += [
        row(end, 1, attempt=1, src="runner", event="attempt_ended", outcome=outcome, tool_calls=None, error=None),
        row(end, 0, **runner, event="phase_ended", phase="turns", commands=[]),
        row(end, 0, **runner, event="outcome", outcome=outcome),
    ]
    return lines


def test_the_flush_counts_main_generations_and_labels_end_turn() -> None:
    decoder = GrokDecoder()
    for event in (
        {"type": "usage", "usage": USAGE},
        {"type": "usage", "usage": USAGE},
        {"type": "end", "stopReason": "end_turn"},
    ):
        decoder.decode(harness_line(json.dumps(event)))
    [turn_end] = decoder.finish(Outcome.COMPLETED)
    assert turn_end == counted_turn_end("end_turn", 2, completed=True)


def test_finish_resets_every_buffer() -> None:
    decoder = GrokDecoder()
    decoder.decode(harness_line(json.dumps({"type": "usage", "usage": USAGE})))
    decoder.decode(harness_line(json.dumps({"type": "end", "stopReason": "end_turn", "sessionId": "s1"})))
    assert decoder.finish(Outcome.COMPLETED)
    assert decoder.finish(Outcome.COMPLETED) == []


def test_a_sub_agent_stream_replays_through_the_reducer() -> None:
    """A thread the decoder did not register, or a main delta with no count, is a `ReducerError`."""
    events: list[dict[str, Any]] = [
        {"type": "usage", "usage": {**USAGE, "input_tokens": 8653}},
        {"type": "tool_call", "toolCallId": "sp", "toolName": "spawn_subagent", "rawInput": {"background": False}},
        {"type": "tool_call", "toolCallId": "sib", "toolName": "run_terminal_command", "rawInput": {"command": "ls"}},
        {"type": "thought", "data": "sub-agent thinks"},
        {"type": "usage", "usage": {**USAGE, "input_tokens": 5782}},
        {"type": "tool_call_update", "toolCallId": "sib", "status": "completed", "content": []},
        {"type": "tool_call_update", "toolCallId": "sp", "status": "completed", "content": []},
        {"type": "text", "data": "done"},
        {"type": "usage", "usage": {**USAGE, "input_tokens": 8566}},
        {"type": "end", "stopReason": "end_turn", "sessionId": "s1"},
    ]
    trajectory = replay(_stream(events), GrokHarness())
    [entry] = (trajectory.extra or {})["coder_eval"]["turns"]
    assert entry["usage"]["uncached_input"] == 8653 + 5782 + 8566
    threads = [((step.extra or {}).get("coder_eval") or {}).get("thread_id") for step in trajectory.steps]
    assert "sp" in threads


@pytest.mark.parametrize(
    ("model", "output"),
    [(None, 155 + 38), ("grok-4.7", 155 + 38), ("us.xai.grok-4.7", 155 + 38), ("deepseek/deepseek-v4.1-flash", 155)],
)
def test_the_requested_model_sets_the_reasoning_convention_of_a_line_without_signature(
    model: str | None, output: int
) -> None:
    """The LiteLLM proxy with DeepSeek counts the reasoning inside ``output_tokens``; xAI does not
    (ADR 0024#grok-reasoning-by-signature)."""
    events: list[dict[str, Any]] = [
        {"type": "text", "data": "done"},
        {"type": "usage", "usage": {**USAGE, "output_tokens": 155, "reasoning_tokens": 38}},
        {"type": "end", "stopReason": "end_turn", "sessionId": "s1"},
    ]
    trajectory = replay(_stream(events), GrokHarness(), requested=Requested(model=model))
    [entry] = (trajectory.extra or {})["coder_eval"]["turns"]
    assert (entry["usage"]["output"], entry["usage"]["reasoning"]) == (output, 38)


@pytest.mark.parametrize(("model", "apart"), [("GROK-4.7", True), ("gpt-6-luna", False), ("deepseek.v3.2", False)])
def test_only_an_xai_model_reports_the_reasoning_apart(model: str, apart: bool) -> None:
    assert reports_reasoning_apart(model) is apart


def test_a_main_usage_line_with_no_output_count_is_refused_while_the_stream_runs() -> None:
    """A stream that breaks the observed shape crashes the attempt, never a silent 0 (R04)."""
    events: list[dict[str, Any]] = [
        {"type": "usage", "usage": {"input_tokens": 10}},
        {"type": "text", "data": "next"},
    ]
    with pytest.raises(ReducerError, match=GRANULARITY_REFUSAL):
        replay(_stream(events), GrokHarness())


def _by_thread(
    rows: Sequence[tuple[str | None, int | None, int | None]],
) -> dict[str | None, list[tuple[int | None, int | None]]]:
    grouped: dict[str | None, list[tuple[int | None, int | None]]] = {}
    for thread, uncached_input, output in rows:
        grouped.setdefault(thread, []).append((uncached_input, output))
    return grouped


def test_the_subagent_golden_matches_the_hand_values() -> None:
    """A golden regenerated from a wrong decoder still matches itself; these values come from the stream.

    The main generation that spawned the sub-agent closes when the sub-agent ends, so the
    comparison is per thread, in stream order.
    """
    stream = GOLDENS / "f_subagent.jsonl"
    decoder = GrokDecoder()
    lines = [parse_stream_line(text) for text in stream.read_text(encoding="utf-8").splitlines()]
    facts = [fact for line in lines if isinstance(line, HarnessLine) for fact in decoder.decode(line)]
    facts += decoder.finish(Outcome.COMPLETED)
    said = [
        (fact.thread, fact.usage_delta.uncached_input, fact.usage_delta.output)
        for fact in facts
        if isinstance(fact, GenerationEnded)
    ]
    assert _by_thread(said) == _by_thread(SUBAGENT_HAND_VALUES)
    assert sum(uncached_input for _, uncached_input, _ in SUBAGENT_HAND_VALUES) == SUBAGENT_END_INPUT
    [entry] = (replay(stream, GrokHarness()).extra or {})["coder_eval"]["turns"]
    assert entry["usage"]["uncached_input"] == SUBAGENT_END_INPUT
