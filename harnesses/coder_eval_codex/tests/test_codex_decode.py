"""What a turn of Codex notifications folds to, and the decoder state a decode case cannot reach.

Every case that is lines in and facts out is a row of ``decode_cases.yaml``. What stays here is
what a row cannot say: the pure ``breakdown`` mapping, a decoder that must carry the thread's
total across ``finish`` into the next turn, a second turn stored as turn 2, and a replay of the
lines a turn stored (the per-turn usage, a stopped turn's mined child, a retried error).

No case tests what is not the decoder's: the runner decides a turn crashed
(``tests/contract/harness/codex/h_no_turn_completed_crash.jsonl`` is the gate); the reducer
subtracts the thread totals, and the decoder only decides whether its cumulative ``total``
describes one turn alone; and ``kernel/pricing.py`` owns pricing.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest
import yaml

from coder_eval.spi import (
    AttemptOutcome,
    Fact,
    FirstOutputSeen,
    GenerationEnded,
    Outcome,
    RequestStarted,
    TextDelta,
    ToolEnded,
    UsageTotal,
    at_epoch_ms,
)
from coder_eval.testing import agent_extension, assert_identities, harness_line, replay
from coder_eval.testing.goldens import DecodeCase, assert_decode_case, decode_cases
from coder_eval_codex.contract import ROLLOUT_NOTIFICATION
from coder_eval_codex.decode import CodexDecoder
from coder_eval_codex.harness import CodexHarness
from coder_eval_codex.usage import breakdown


type Note = tuple[str, dict[str, Any]]

DECODE_CASES = Path(__file__).with_name("decode_cases.yaml")
CASES = decode_cases(DECODE_CASES, CodexDecoder)
STREAMS = Path(__file__).resolve().parents[3] / "tests" / "contract" / "harness" / "codex"

T0_MS = 1_800_000_000_000
"""A fixed epoch millisecond base, so every derived duration a case asserts is deterministic."""

INGEST_LAG_MS = 1
"""How long after its own stamp the runner is taken to have stored a notification."""

BRACKET_MS = 100
"""How far outside the first and last line the attempt bracket sits, as the export writes it."""


def _usage(inp: int, cached: int, output: int, reasoning: int = 0) -> dict[str, Any]:
    return {
        "input_tokens": inp,
        "cached_input_tokens": cached,
        "cache_write_input_tokens": 0,
        "output_tokens": output,
        "reasoning_output_tokens": reasoning,
    }


def _cut(inp: int, cached: int, output: int, reasoning: int = 0, total: dict[str, Any] | None = None) -> Note:
    last = _usage(inp, cached, output, reasoning)
    return ("thread/tokenUsage/updated", {"token_usage": {"last": last, "total": total or last}})


def _command(item_id: str = "cmd_1", *, exit_code: int = 0, output: str = "hi\n", **extra: Any) -> dict[str, Any]:
    return {
        "type": "commandExecution",
        "id": item_id,
        "command": "echo hi",
        "exit_code": exit_code,
        "aggregated_output": output,
        **extra,
    }


def _decoded(decoder: CodexDecoder, notes: Sequence[Note], *, turn: int = 1) -> list[Fact]:
    lines = [harness_line(json.dumps({"method": method, "params": params}), turn=turn) for method, params in notes]
    return [fact for line in lines for fact in decoder.decode(line)]


def _totals(facts: Sequence[Fact]) -> list[UsageTotal]:
    return [fact for fact in facts if isinstance(fact, UsageTotal)]


def _embedded(params: dict[str, Any]) -> int | None:
    found = params.get("started_at_ms") or params.get("completed_at_ms")
    return found if isinstance(found, int) else None


def _breakdowns(node: Any) -> list[dict[str, Any]]:
    """Every mapping that names ``cached_input_tokens``, also inside a JSON string such as ``line``."""
    if isinstance(node, str):
        text = node.strip()
        if text[:1] not in "{[":
            return []
        try:
            return _breakdowns(json.loads(text))
        except ValueError:
            return []
    if isinstance(node, dict):
        own = [node] if "cached_input_tokens" in node else []
        return own + [found for value in node.values() for found in _breakdowns(value)]
    if isinstance(node, list):
        return [found for value in node for found in _breakdowns(value)]
    return []


def _epochs(notes: Sequence[Note]) -> list[int]:
    """Each line's ingest instant in epoch milliseconds, a beat after the stamp it carries."""
    previous = next((found for _, params in notes if (found := _embedded(params)) is not None), T0_MS) - 1
    out: list[int] = []
    for _, params in notes:
        found = _embedded(params)
        previous = max(previous + 1, found if found is not None else previous + 1)
        out.append(previous + INGEST_LAG_MS)
    return out


def _stream(notes: Sequence[Note], *, outcome: AttemptOutcome = Outcome.COMPLETED) -> list[str]:
    """The lines an attempt of these notifications stored, for a replay to fold.

    Each line's ``t`` follows the stamp its own notification carries, a beat later, exactly as
    the export does: the four wall-clock buckets only tile a turn when the attempt bracket and
    the embedded stamps describe the same instants (arch#values-records).
    """
    epochs = _epochs(notes)
    stamps = [_at(found) for found in epochs]
    opened = _at(min(epochs, default=T0_MS) - BRACKET_MS).isoformat()
    closed = _at(max(epochs, default=T0_MS) + BRACKET_MS).isoformat()
    out = [
        json.dumps(
            {
                "t": opened,
                "turn": 0,
                "attempt": 0,
                "src": "runner",
                "event": "stream_opened",
                "raw_kind": "sdk_message",
                "harness_kind": "codex",
                "harness_version": "0.156.1",
                "sdk_package": "openai-codex",
                "sdk_version": "0.156.1",
            }
        ),
        json.dumps({"t": opened, "turn": 1, "attempt": 1, "src": "runner", "event": "attempt_started"}),
    ]
    out += [
        json.dumps(
            {
                "t": stamp.isoformat(),
                "turn": 1,
                "attempt": 1,
                "src": "stdout",
                "line": json.dumps({"method": method, "params": params}),
            }
        )
        for (method, params), stamp in zip(notes, stamps, strict=True)
    ]
    out.append(
        json.dumps(
            {
                "t": closed,
                "turn": 1,
                "attempt": 1,
                "src": "runner",
                "event": "attempt_ended",
                "outcome": outcome.value,
                "tool_calls": None,
                "error": None,
            }
        )
    )
    return out


def _replayed(
    notes: Sequence[Note],
    *,
    outcome: AttemptOutcome = Outcome.COMPLETED,
    harness: CodexHarness | None = None,
) -> Any:
    return replay(_stream(notes, outcome=outcome), harness if harness is not None else CodexHarness(), prompt="do it")


def _at(epoch_ms: int) -> Any:
    """One epoch millisecond value as the naive stamp a stored line carries."""
    found = at_epoch_ms(epoch_ms)
    assert found is not None
    return found


def _entry(trajectory: Any) -> Any:
    return trajectory.extra["coder_eval"]["turns"][0]


@pytest.mark.parametrize("case", CASES, ids=[case.id for case in CASES])
def test_a_decode_case(case: DecodeCase) -> None:
    assert_decode_case(case, CodexDecoder())


def test_a_command_output_that_nests_past_the_parsers_depth_is_text() -> None:
    decoder = CodexDecoder()
    item = {"type": "commandExecution", "id": "cmd_1", "command": "x", "exit_code": 0, "aggregated_output": "[" * 10000}
    decoder.decode(
        harness_line(json.dumps({"method": "item/started", "params": {"item": item, "started_at_ms": T0_MS}}))
    )
    done = {"method": "item/completed", "params": {"item": item, "completed_at_ms": T0_MS + 250}}
    [ended] = [fact for fact in decoder.decode(harness_line(json.dumps(done))) if isinstance(fact, ToolEnded)]
    assert ended.result_data is None


class TestTheBreakdown:
    """The fresh slice is ``input_tokens`` less the cached prefix and the cache write, never clipped."""

    @staticmethod
    def _of(cached: int, write: int | None) -> dict[str, Any]:
        return {
            "input_tokens": 100,
            "cached_input_tokens": cached,
            "cache_write_input_tokens": write,
            "output_tokens": 4,
            "reasoning_output_tokens": 0,
        }

    def test_a_null_cache_write_leaves_the_fresh_slice_and_the_write_unmeasured(self) -> None:
        usage = breakdown(self._of(8, None))
        assert (usage.uncached_input, usage.cache_creation) == (None, None)

    def test_cache_buckets_over_the_input_leave_the_fresh_slice_unmeasured(self) -> None:
        usage = breakdown(self._of(30, 90))
        assert (usage.uncached_input, usage.cache_creation) == (None, 90)

    def test_a_zero_cache_write_takes_nothing_from_the_input(self) -> None:
        usage = breakdown(self._of(8, 0))
        assert (usage.uncached_input, usage.cache_creation) == (92, 0)

    def test_every_stored_breakdown_names_the_cache_write(self) -> None:
        """The SDK dumps an omitted ``cache_write_input_tokens`` as ``0``, so a stored line always has the key."""
        streams = sorted(STREAMS.glob("*.jsonl"))
        found = _breakdowns(yaml.safe_load(DECODE_CASES.read_text(encoding="utf-8")))
        found += [
            hit
            for path in streams
            for line in path.read_text(encoding="utf-8").splitlines()
            for hit in _breakdowns(line)
        ]
        assert streams
        assert found
        assert [hit for hit in found if "cache_write_input_tokens" not in hit] == []


class TestTheThreadCumulativeTotal:
    """``total`` counts the whole thread, so it is the turn's own total only on the first turn."""

    def test_a_later_turn_of_the_same_thread_books_none(self) -> None:
        """Booking it again would re-book everything the thread had already spent."""
        decoder = CodexDecoder()
        _decoded(decoder, [_cut(100, 8, 40, total=_usage(100, 8, 40))])
        decoder.finish(Outcome.COMPLETED)
        assert _totals(_decoded(decoder, [_cut(50, 40, 10, total=_usage(150, 48, 50))])) == []

    def test_a_copy_at_the_start_of_the_next_turn_books_nothing(self) -> None:
        """The last billed total belongs to the thread, so a copy that opens turn 2 is still a copy."""
        decoder = CodexDecoder()
        _decoded(decoder, [_cut(100, 8, 40)])
        decoder.finish(Outcome.COMPLETED)
        assert _decoded(decoder, [_cut(100, 8, 40)], turn=2) == []

    def test_a_later_turn_after_a_sub_agent_turn_books_none_either(self) -> None:
        """A mined rollout names a child thread, which must not re-arm the parent's total.

        Re-armed, the second turn books the parent's cumulative total as its own, and every token
        the first turn spent is counted twice.
        """
        child: Note = (ROLLOUT_NOTIFICATION, {"thread_id": "thread_child", "items": [{"kind": "text", "text": "5"}]})
        opened: Note = ("turn/started", {"thread_id": "th_main", "turn": {}})
        decoder = CodexDecoder()
        _decoded(decoder, [opened, _cut(100, 8, 40, total=_usage(100, 8, 40)), child])
        decoder.finish(Outcome.COMPLETED)
        assert _totals(_decoded(decoder, [opened, _cut(50, 40, 10, total=_usage(150, 48, 50))])) == []

    def test_a_new_thread_books_its_own_total_again(self) -> None:
        decoder = CodexDecoder()
        _decoded(decoder, [("turn/started", {"thread_id": "th_1", "turn": {}}), _cut(100, 8, 40)])
        decoder.finish(Outcome.COMPLETED)
        facts = _decoded(decoder, [("turn/started", {"thread_id": "th_2", "turn": {}}), _cut(7, 0, 3)])
        assert [total.usage.output for total in _totals(facts)] == [3]


class TestPerTurnUsageFromTheCumulativeTotal:
    def test_each_turn_reports_its_own_delta(self) -> None:
        harness = CodexHarness()
        message: Note = ("item/completed", {"item": {"type": "agentMessage", "id": "m1", "text": "hi"}})
        first = _entry(_replayed([message, _cut(100, 8, 40, total=_usage(100, 8, 40)), _end()], harness=harness))
        second = _entry(_replayed([message, _cut(50, 40, 10, total=_usage(150, 48, 50)), _end()], harness=harness))
        assert (first["usage"]["uncached_input"], first["usage"]["output"]) == (92, 40)
        assert (second["usage"]["uncached_input"], second["usage"]["output"]) == (10, 10)

    def test_the_two_turns_add_up_to_the_final_cumulative_total(self) -> None:
        harness = CodexHarness()
        message: Note = ("item/completed", {"item": {"type": "agentMessage", "id": "m1", "text": "hi"}})
        first = _entry(_replayed([message, _cut(100, 8, 40, total=_usage(100, 8, 40)), _end()], harness=harness))
        second = _entry(_replayed([message, _cut(50, 40, 10, total=_usage(150, 48, 50)), _end()], harness=harness))
        summed = first["usage"]["uncached_input"] + first["usage"]["cache_read"]
        summed += second["usage"]["uncached_input"] + second["usage"]["cache_read"]
        assert summed == 150

    def test_a_turn_with_no_token_usage_at_all_is_unmeasured_and_still_folds(self) -> None:
        """Nothing billed it, so nothing is booked: a zero would read as a free turn (R04, arch#codex).

        The reducer accepts a delta that names no bucket at all under a `GENERATION` contract; what
        it refuses is half a measurement.
        """
        trajectory = _replayed([("item/started", {"item": _command(), "started_at_ms": T0_MS}), _end()])
        entry = _entry(trajectory)
        assert entry["outcome"] == "COMPLETED"
        assert all(entry["usage"].get(bucket) is None for bucket in ("uncached_input", "output", "cache_read"))
        assert_identities(trajectory)

    def test_the_turn_after_a_crash_is_not_inflated(self) -> None:
        """The crashed turn booked a total; the next one takes the steps' own sum instead."""
        harness = CodexHarness()
        message: Note = ("item/completed", {"item": {"type": "agentMessage", "id": "m1", "text": "hi"}})
        _replayed([message, _cut(100, 8, 40, total=_usage(100, 8, 40))], outcome=Outcome.CRASHED, harness=harness)
        second = _entry(_replayed([message, _cut(50, 40, 10, total=_usage(150, 48, 50)), _end()], harness=harness))
        assert second["usage"]["uncached_input"] == 10


class TestTheCollabChild:
    def test_a_stopped_turn_books_the_child_generation_mined_after_it(self) -> None:
        """Spawn, cut, interrupt, then the mined rollout: the child's output reaches the totals."""
        notes: list[Note] = [
            ("item/completed", {"item": _spawn()}),
            _cut(100, 8, 40),
            ("turn/completed", {"turn": {"id": "t", "status": "interrupted", "items": []}}),
            (
                ROLLOUT_NOTIFICATION,
                {"thread_id": "thread_child", "model": "gpt-5.5", "items": [], "tokens": _usage(50, 0, 300)},
            ),
        ]
        metrics = _replayed(notes, outcome=Outcome.TOOL_CALL_CAP).final_metrics
        assert (metrics.total_prompt_tokens, metrics.total_completion_tokens) == (150, 340)

    def test_an_empty_rollout_does_not_hide_the_childs_returned_message(self) -> None:
        """A rollout with no blocks and no traffic is nothing, so the fallback still nests the reply."""
        spawn = _spawn() | {"agents_states": {"thread_child": {"status": "completed", "message": "5050"}}}
        decoder = CodexDecoder()
        _decoded(
            decoder,
            [
                ("item/completed", {"item": spawn}),
                (ROLLOUT_NOTIFICATION, {"thread_id": "thread_child", "items": []}),
            ],
        )
        finished = decoder.finish(Outcome.COMPLETED)
        nested = [fact for fact in finished if isinstance(fact, GenerationEnded) and fact.thread is not None]
        assert [(fact.thread, [block.text for block in fact.blocks]) for fact in nested] == [("thread_child", ["5050"])]

    def test_a_v2_spawn_lists_its_child_once_with_no_model(self) -> None:
        """The started item arrives as both methods, and a notice names the child again."""
        spawn = {
            "type": "subAgentActivity",
            "id": "call_spawn",
            "kind": "started",
            "agent_thread_id": "thread_child",
            "agent_path": "/root/child",
        }
        notice = spawn | {"id": "subagent-completed-1", "kind": "completed"}
        decoder = CodexDecoder()
        _decoded(
            decoder,
            [(method, {"item": item}) for item in (spawn, notice) for method in ("item/started", "item/completed")],
        )
        assert decoder.pending_subagents == (("thread_child", None),)


class TestTheErrorNotification:
    def test_a_retried_error_then_a_completed_turn_replays_completed(self) -> None:
        notes: list[Note] = [
            ("error", {"error": {"message": "overloaded", "codex_error_info": "serverOverloaded"}, "will_retry": True}),
            ("item/completed", {"item": {"type": "agentMessage", "id": "m1", "text": "done"}}),
            _cut(10, 0, 5),
            ("turn/completed", {"turn": {"id": "t", "status": "completed", "items": []}}),
        ]
        entry = _entry(_replayed(notes))
        assert (entry["outcome"], entry.get("error")) == ("COMPLETED", None)


class TestTheReset:
    def test_a_second_turn_numbers_its_messages_from_its_own_turn(self) -> None:
        notes: list[Note] = [
            ("item/completed", {"item": {"type": "agentMessage", "id": "m1", "text": "hi"}}),
            _cut(10, 0, 5),
        ]
        later: list[Note] = [notes[0], _cut(10, 0, 5, total=_usage(20, 0, 10))]
        decoder = CodexDecoder()
        first = [fact.message_id for fact in _decoded(decoder, notes) if isinstance(fact, GenerationEnded)]
        decoder.finish(Outcome.COMPLETED)
        second = [fact.message_id for fact in _decoded(decoder, later, turn=2) if isinstance(fact, GenerationEnded)]
        assert (first, second) == (["codex-1-msg-0"], ["codex-2-msg-0"])

    def test_a_delta_of_one_turn_does_not_hide_the_next_turns_message(self) -> None:
        """Turn 1 streams a delta that no completed message follows; turn 2's message streamed nothing."""
        decoder = CodexDecoder()
        _decoded(decoder, [("item/agentMessage/delta", {"delta": "cut off"})])
        decoder.finish(Outcome.CRASHED)
        message: Note = ("item/completed", {"item": {"type": "agentMessage", "id": "m1", "text": "turn two"}})
        second = _decoded(decoder, [message], turn=2)
        assert [fact.text for fact in second if isinstance(fact, TextDelta)] == ["turn two"]


def _requests(facts: Sequence[Fact]) -> list[tuple[Any, Any]]:
    """Each main-thread generation's request start and first output, as the facts before it said them."""
    found: list[tuple[Any, Any]] = []
    started = first = None
    for fact in facts:
        match fact:
            case RequestStarted():
                started = fact.mark
            case FirstOutputSeen():
                first = fact.mark
            case GenerationEnded(thread=None):
                found.append((started, first))
                started = first = None
            case _:
                pass
    return found


class TestFirstOutputLatency:
    """Per-generation request-to-first-output latency on Codex streams."""

    def test_an_eighteen_minute_wait_and_retries_record_per_step_latency(self) -> None:
        wait_ms = 1_113_000
        req_done_ms = T0_MS + 10
        first_out_ms = req_done_ms + wait_ms
        notes: list[Note] = [
            (
                "item/started",
                {"item": {"type": "userMessage", "id": "u1"}, "started_at_ms": T0_MS},
            ),
            (
                "item/completed",
                {"item": {"type": "userMessage", "id": "u1"}, "completed_at_ms": req_done_ms},
            ),
            (
                "error",
                {"error": {"message": "overloaded", "codex_error_info": "serverOverloaded"}, "will_retry": True},
            ),
            (
                "item/started",
                {"item": {"type": "reasoning", "id": "r1"}, "started_at_ms": first_out_ms},
            ),
            (
                "item/completed",
                {"item": {"type": "reasoning", "id": "r1", "content": []}, "completed_at_ms": first_out_ms + 100},
            ),
            (
                "item/started",
                {"item": _command("cmd_1"), "started_at_ms": first_out_ms + 100},
            ),
            (
                "item/completed",
                {"item": _command("cmd_1"), "completed_at_ms": first_out_ms + 300},
            ),
            _cut(100, 0, 20, reasoning=5),
            (
                "item/started",
                {"item": {"type": "agentMessage", "id": "m1"}, "started_at_ms": first_out_ms + 700},
            ),
            (
                "item/completed",
                {
                    "item": {"type": "agentMessage", "id": "m1", "text": "done"},
                    "completed_at_ms": first_out_ms + 800,
                },
            ),
            _cut(50, 40, 10, total=_usage(150, 40, 30, 5)),
            _end(),
        ]
        trajectory = _replayed(notes)
        assert_identities(trajectory)
        extensions = [ext for step in trajectory.steps if (ext := agent_extension(step)) is not None]
        assert [ext.first_output_latency_ms for ext in extensions] == [pytest.approx(1_113_000.0), pytest.approx(400.0)]

    def test_missing_timestamps_leave_first_output_latency_none(self) -> None:
        notes: list[Note] = [
            ("item/started", {"item": {"type": "userMessage", "id": "u1"}}),
            ("item/completed", {"item": {"type": "agentMessage", "id": "m1", "text": "hi"}}),
            _cut(10, 0, 5),
            _end(),
        ]
        trajectory = _replayed(notes)
        assert_identities(trajectory)
        extensions = [ext for step in trajectory.steps if (ext := agent_extension(step)) is not None]
        assert [ext.first_output_latency_ms for ext in extensions] == [None]

    def test_started_or_completed_only_user_message_and_steered_user_message(self) -> None:
        started_only: list[Note] = [
            ("item/started", {"item": {"type": "userMessage", "id": "u1"}, "started_at_ms": T0_MS}),
            ("item/completed", {"item": {"type": "userMessage", "id": "u1"}}),
            ("item/started", {"item": {"type": "reasoning", "id": "r1"}, "started_at_ms": T0_MS + 120}),
            (
                "item/completed",
                {"item": {"type": "reasoning", "id": "r1", "content": []}, "completed_at_ms": T0_MS + 200},
            ),
            _cut(20, 0, 5, reasoning=2),
            _end(),
        ]
        completed_only: list[Note] = [
            ("item/started", {"item": {"type": "userMessage", "id": "u1"}}),
            ("item/completed", {"item": {"type": "userMessage", "id": "u1"}, "completed_at_ms": T0_MS + 30}),
            ("item/started", {"item": {"type": "reasoning", "id": "r1"}, "started_at_ms": T0_MS + 150}),
            (
                "item/completed",
                {"item": {"type": "reasoning", "id": "r1", "content": []}, "completed_at_ms": T0_MS + 220},
            ),
            ("item/started", {"item": {"type": "userMessage", "id": "u2"}, "started_at_ms": T0_MS + 250}),
            ("item/completed", {"item": {"type": "userMessage", "id": "u2"}, "completed_at_ms": T0_MS + 260}),
            _cut(20, 0, 5, reasoning=2),
            ("item/started", {"item": {"type": "agentMessage", "id": "m1"}, "started_at_ms": T0_MS + 400}),
            ("item/started", {"item": {"type": "userMessage", "id": "u3"}, "started_at_ms": T0_MS + 450}),
            ("item/completed", {"item": {"type": "userMessage", "id": "u3"}, "completed_at_ms": T0_MS + 460}),
            (
                "item/completed",
                {"item": {"type": "agentMessage", "id": "m1", "text": "ok"}, "completed_at_ms": T0_MS + 500},
            ),
            _cut(10, 0, 5, total=_usage(30, 0, 10, reasoning=2)),
            _end(),
        ]
        ext_started = [ext for step in _replayed(started_only).steps if (ext := agent_extension(step)) is not None]
        ext_completed = [ext for step in _replayed(completed_only).steps if (ext := agent_extension(step)) is not None]
        assert [ext.first_output_latency_ms for ext in ext_started] == [pytest.approx(120.0)]
        assert [ext.first_output_latency_ms for ext in ext_completed] == [pytest.approx(120.0), pytest.approx(180.0)]

    def test_empty_unbilled_cut_and_reemitted_usage_preserve_request_start(self) -> None:
        first_total = _usage(100, 0, 20)
        notes: list[Note] = [
            ("item/started", {"item": {"type": "userMessage", "id": "u1"}, "started_at_ms": T0_MS}),
            ("item/completed", {"item": {"type": "userMessage", "id": "u1"}, "completed_at_ms": T0_MS + 10}),
            ("thread/tokenUsage/updated", {"token_usage": {"last": _usage(0, 0, 0), "total": _usage(0, 0, 0)}}),
            ("item/started", {"item": {"type": "agentMessage", "id": "m1"}, "started_at_ms": T0_MS + 210}),
            (
                "item/completed",
                {"item": {"type": "agentMessage", "id": "m1", "text": "one"}, "completed_at_ms": T0_MS + 300},
            ),
            _cut(100, 0, 20, total=first_total),
            ("thread/tokenUsage/updated", {"token_usage": {"last": first_total, "total": first_total}}),
            (
                "error",
                {"error": {"message": "reconnecting", "codex_error_info": "serverOverloaded"}, "will_retry": True},
            ),
            ("item/started", {"item": {"type": "agentMessage", "id": "m2"}, "started_at_ms": T0_MS + 500}),
            (
                "item/completed",
                {"item": {"type": "agentMessage", "id": "m2", "text": "two"}, "completed_at_ms": T0_MS + 600},
            ),
            _cut(20, 0, 5, total=_usage(120, 0, 25)),
            _end(),
        ]
        extensions = [ext for step in _replayed(notes).steps if (ext := agent_extension(step)) is not None]
        assert [ext.first_output_latency_ms for ext in extensions] == [pytest.approx(200.0), pytest.approx(200.0)]

    def test_multi_turn_reset_and_delta_without_started_at_ms(self) -> None:
        decoder = CodexDecoder()
        turn1 = _decoded(
            decoder,
            [
                ("item/started", {"item": {"type": "userMessage", "id": "u1"}, "started_at_ms": T0_MS}),
                ("item/completed", {"item": {"type": "userMessage", "id": "u1"}, "completed_at_ms": T0_MS + 10}),
                ("item/started", {"item": {"type": "agentMessage", "id": "m1"}, "started_at_ms": T0_MS + 110}),
                (
                    "item/completed",
                    {"item": {"type": "agentMessage", "id": "m1", "text": "t1"}, "completed_at_ms": T0_MS + 200},
                ),
                _cut(10, 0, 5),
            ],
            turn=1,
        )
        decoder.finish(Outcome.COMPLETED)
        turn2 = _decoded(
            decoder,
            [
                ("item/agentMessage/delta", {"delta": "t2"}),
                (
                    "item/completed",
                    {"item": {"type": "agentMessage", "id": "m2", "text": "t2"}, "completed_at_ms": T0_MS + 500},
                ),
                _cut(10, 0, 5, total=_usage(20, 0, 10)),
            ],
            turn=2,
        )
        [gen1] = _requests(turn1)
        [gen2] = _requests(turn2)
        assert gen1 == (_at(T0_MS + 10), _at(T0_MS + 110))
        assert gen2 == (None, None)

    def test_unstamped_first_item_does_not_inherit_later_item_timestamp(self) -> None:
        notes: list[Note] = [
            ("item/started", {"item": {"type": "userMessage", "id": "u1"}, "started_at_ms": T0_MS}),
            ("item/completed", {"item": {"type": "userMessage", "id": "u1"}, "completed_at_ms": T0_MS + 10}),
            ("item/started", {"item": {"type": "agentMessage", "id": "m1"}}),
            ("item/completed", {"item": {"type": "agentMessage", "id": "m1", "text": "first"}}),
            ("item/started", {"item": {"type": "agentMessage", "id": "m2"}, "started_at_ms": T0_MS + 500}),
            (
                "item/completed",
                {"item": {"type": "agentMessage", "id": "m2", "text": "second"}, "completed_at_ms": T0_MS + 600},
            ),
            _cut(20, 0, 5),
            _end(),
        ]
        [gen] = _requests(_decoded(CodexDecoder(), notes))
        assert gen == (_at(T0_MS + 10), None)
        extensions = [ext for step in _replayed(notes).steps if (ext := agent_extension(step)) is not None]
        assert [ext.first_output_latency_ms for ext in extensions] == [None]

    def test_a_billed_cut_does_not_take_the_stamp_of_a_dropped_output(self) -> None:
        notes: list[Note] = [
            ("item/completed", {"item": {"type": "userMessage", "id": "u1"}, "completed_at_ms": T0_MS + 10}),
            ("item/started", {"item": {"type": "agentMessage", "id": "m1"}, "started_at_ms": T0_MS + 100}),
            (
                "item/completed",
                {"item": {"type": "agentMessage", "id": "m1", "text": ""}, "completed_at_ms": T0_MS + 150},
            ),
            ("thread/tokenUsage/updated", {"token_usage": {"last": _usage(0, 0, 0), "total": _usage(0, 0, 0)}}),
            _cut(20, 0, 5),
            _end(),
        ]
        assert _requests(_decoded(CodexDecoder(), notes)) == [(_at(T0_MS + 10), None)]

    def test_unbilled_cut_dropping_empty_output_clears_first_output(self) -> None:
        with_user: list[Note] = [
            ("item/started", {"item": {"type": "userMessage", "id": "u1"}, "started_at_ms": T0_MS}),
            ("item/completed", {"item": {"type": "userMessage", "id": "u1"}, "completed_at_ms": T0_MS + 10}),
            ("item/started", {"item": {"type": "agentMessage", "id": "m1"}, "started_at_ms": T0_MS + 100}),
            (
                "item/completed",
                {"item": {"type": "agentMessage", "id": "m1", "text": ""}, "completed_at_ms": T0_MS + 150},
            ),
            ("thread/tokenUsage/updated", {"token_usage": {"last": _usage(0, 0, 0), "total": _usage(0, 0, 0)}}),
            ("item/started", {"item": {"type": "agentMessage", "id": "m2"}, "started_at_ms": T0_MS + 310}),
            (
                "item/completed",
                {"item": {"type": "agentMessage", "id": "m2", "text": "ok"}, "completed_at_ms": T0_MS + 400},
            ),
            _cut(20, 0, 5),
            _end(),
        ]
        without_user_first: list[Note] = [
            ("item/started", {"item": {"type": "agentMessage", "id": "m1"}, "started_at_ms": T0_MS + 100}),
            (
                "item/completed",
                {"item": {"type": "agentMessage", "id": "m1", "text": ""}, "completed_at_ms": T0_MS + 150},
            ),
            ("thread/tokenUsage/updated", {"token_usage": {"last": _usage(0, 0, 0), "total": _usage(0, 0, 0)}}),
            ("item/started", {"item": {"type": "userMessage", "id": "u1"}, "started_at_ms": T0_MS + 190}),
            ("item/completed", {"item": {"type": "userMessage", "id": "u1"}, "completed_at_ms": T0_MS + 200}),
            ("item/started", {"item": {"type": "agentMessage", "id": "m2"}, "started_at_ms": T0_MS + 310}),
            (
                "item/completed",
                {"item": {"type": "agentMessage", "id": "m2", "text": "ok"}, "completed_at_ms": T0_MS + 400},
            ),
            _cut(20, 0, 5),
            _end(),
        ]
        ext_with = [ext for step in _replayed(with_user).steps if (ext := agent_extension(step)) is not None]
        ext_without = [
            ext for step in _replayed(without_user_first).steps if (ext := agent_extension(step)) is not None
        ]
        assert [ext.first_output_latency_ms for ext in ext_with] == [pytest.approx(300.0)]
        assert [ext.first_output_latency_ms for ext in ext_without] == [pytest.approx(110.0)]

    def test_user_message_between_cut_and_next_output_overrides_previous_close(self) -> None:
        notes: list[Note] = [
            ("item/started", {"item": {"type": "userMessage", "id": "u1"}, "started_at_ms": T0_MS}),
            ("item/completed", {"item": {"type": "userMessage", "id": "u1"}, "completed_at_ms": T0_MS + 10}),
            ("item/started", {"item": {"type": "agentMessage", "id": "m1"}, "started_at_ms": T0_MS + 110}),
            (
                "item/completed",
                {"item": {"type": "agentMessage", "id": "m1", "text": "one"}, "completed_at_ms": T0_MS + 200},
            ),
            _cut(20, 0, 5),
            ("item/started", {"item": {"type": "userMessage", "id": "u2"}, "started_at_ms": T0_MS + 300}),
            ("item/completed", {"item": {"type": "userMessage", "id": "u2"}, "completed_at_ms": T0_MS + 320}),
            ("item/started", {"item": {"type": "agentMessage", "id": "m2"}, "started_at_ms": T0_MS + 520}),
            (
                "item/completed",
                {"item": {"type": "agentMessage", "id": "m2", "text": "two"}, "completed_at_ms": T0_MS + 600},
            ),
            _cut(20, 0, 5, total=_usage(40, 0, 10)),
            _end(),
        ]
        extensions = [ext for step in _replayed(notes).steps if (ext := agent_extension(step)) is not None]
        assert [ext.first_output_latency_ms for ext in extensions] == [pytest.approx(100.0), pytest.approx(200.0)]

    def test_context_compaction_unbilled_preserves_and_billed_clears_request_start(self) -> None:
        unbilled: list[Note] = [
            ("item/started", {"item": {"type": "userMessage", "id": "u1"}, "started_at_ms": T0_MS}),
            ("item/completed", {"item": {"type": "userMessage", "id": "u1"}, "completed_at_ms": T0_MS + 10}),
            ("item/started", {"item": {"type": "contextCompaction", "id": "c1"}}),
            ("item/completed", {"item": {"type": "contextCompaction", "id": "c1"}}),
            ("item/started", {"item": {"type": "agentMessage", "id": "m1"}, "started_at_ms": T0_MS + 210}),
            (
                "item/completed",
                {"item": {"type": "agentMessage", "id": "m1", "text": "ok"}, "completed_at_ms": T0_MS + 300},
            ),
            _cut(20, 0, 5),
            _end(),
        ]
        billed: list[Note] = [
            ("item/started", {"item": {"type": "userMessage", "id": "u1"}, "started_at_ms": T0_MS}),
            ("item/completed", {"item": {"type": "userMessage", "id": "u1"}, "completed_at_ms": T0_MS + 10}),
            ("item/started", {"item": {"type": "contextCompaction", "id": "c1"}}),
            _cut(10, 0, 5),
            ("item/completed", {"item": {"type": "contextCompaction", "id": "c1"}}),
            ("item/started", {"item": {"type": "agentMessage", "id": "m1"}, "started_at_ms": T0_MS + 210}),
            (
                "item/completed",
                {"item": {"type": "agentMessage", "id": "m1", "text": "ok"}, "completed_at_ms": T0_MS + 300},
            ),
            _cut(20, 0, 5, total=_usage(30, 0, 10)),
            _end(),
        ]
        ext_unbilled = [ext for step in _replayed(unbilled).steps if (ext := agent_extension(step)) is not None]
        ext_billed = [ext for step in _replayed(billed).steps if (ext := agent_extension(step)) is not None]
        assert [ext.first_output_latency_ms for ext in ext_unbilled] == [pytest.approx(200.0)]
        assert [ext.first_output_latency_ms for ext in ext_billed] == [None, None]

    def test_open_tool_at_cut_leaves_next_step_latency_none(self) -> None:
        notes: list[Note] = [
            ("item/started", {"item": {"type": "userMessage", "id": "u1"}, "started_at_ms": T0_MS}),
            ("item/completed", {"item": {"type": "userMessage", "id": "u1"}, "completed_at_ms": T0_MS + 10}),
            ("item/started", {"item": _command("cmd_1"), "started_at_ms": T0_MS + 110}),
            _cut(20, 0, 5),
            ("item/completed", {"item": _command("cmd_1"), "completed_at_ms": T0_MS + 400}),
            ("item/started", {"item": {"type": "agentMessage", "id": "m1"}, "started_at_ms": T0_MS + 500}),
            (
                "item/completed",
                {"item": {"type": "agentMessage", "id": "m1", "text": "done"}, "completed_at_ms": T0_MS + 600},
            ),
            _cut(20, 0, 5, total=_usage(40, 0, 10)),
            _end(),
        ]
        _, gen2 = _requests(_decoded(CodexDecoder(), notes))
        assert gen2 == (None, _at(T0_MS + 500))
        extensions = [ext for step in _replayed(notes).steps if (ext := agent_extension(step)) is not None]
        assert [ext.first_output_latency_ms for ext in extensions] == [pytest.approx(100.0), None]

    def test_steered_user_message_with_open_tool_across_cut(self) -> None:
        before_complete: list[Note] = [
            ("item/started", {"item": _command("cmd_1"), "started_at_ms": T0_MS + 110}),
            _cut(20, 0, 5),
            ("item/started", {"item": {"type": "userMessage", "id": "u2"}, "started_at_ms": T0_MS + 200}),
            ("item/completed", {"item": {"type": "userMessage", "id": "u2"}, "completed_at_ms": T0_MS + 210}),
            ("item/completed", {"item": _command("cmd_1"), "completed_at_ms": T0_MS + 400}),
            ("item/started", {"item": {"type": "agentMessage", "id": "m2"}, "started_at_ms": T0_MS + 500}),
            (
                "item/completed",
                {"item": {"type": "agentMessage", "id": "m2", "text": "ok"}, "completed_at_ms": T0_MS + 600},
            ),
            _cut(20, 0, 5, total=_usage(40, 0, 10)),
            _end(),
        ]
        after_complete: list[Note] = [
            ("item/started", {"item": _command("cmd_1"), "started_at_ms": T0_MS + 110}),
            _cut(20, 0, 5),
            ("item/completed", {"item": _command("cmd_1"), "completed_at_ms": T0_MS + 400}),
            ("item/started", {"item": {"type": "userMessage", "id": "u2"}, "started_at_ms": T0_MS + 420}),
            ("item/completed", {"item": {"type": "userMessage", "id": "u2"}, "completed_at_ms": T0_MS + 430}),
            ("item/started", {"item": {"type": "agentMessage", "id": "m2"}, "started_at_ms": T0_MS + 500}),
            (
                "item/completed",
                {"item": {"type": "agentMessage", "id": "m2", "text": "ok"}, "completed_at_ms": T0_MS + 600},
            ),
            _cut(20, 0, 5, total=_usage(40, 0, 10)),
            _end(),
        ]
        _, gen_before = _requests(_decoded(CodexDecoder(), before_complete))
        _, gen_after = _requests(_decoded(CodexDecoder(), after_complete))
        assert gen_before == (_at(T0_MS + 210), _at(T0_MS + 500))
        assert gen_after == (_at(T0_MS + 430), _at(T0_MS + 500))

    def test_open_web_search_at_cut_does_not_leak_into_next_generation(self) -> None:
        ws_item = {"type": "webSearch", "id": "ws1", "action": {"type": "search", "query": "codex"}}
        notes: list[Note] = [
            ("item/started", {"item": {"type": "reasoning", "id": "r1"}, "started_at_ms": T0_MS + 10}),
            (
                "item/completed",
                {"item": {"type": "reasoning", "id": "r1", "content": []}, "completed_at_ms": T0_MS + 50},
            ),
            ("item/started", {"item": ws_item, "started_at_ms": T0_MS + 60}),
            _cut(20, 0, 5, reasoning=2),
            ("item/completed", {"item": ws_item, "completed_at_ms": T0_MS + 400}),
            ("item/started", {"item": {"type": "agentMessage", "id": "m2"}, "started_at_ms": T0_MS + 500}),
            (
                "item/completed",
                {"item": {"type": "agentMessage", "id": "m2", "text": "found"}, "completed_at_ms": T0_MS + 600},
            ),
            _cut(20, 0, 5, total=_usage(40, 0, 10, reasoning=2)),
            _end(),
        ]
        _, gen2 = _requests(_decoded(CodexDecoder(), notes))
        assert gen2 == (None, _at(T0_MS + 500))

    def test_metadata_item_does_not_hijack_first_output_at(self) -> None:
        notes: list[Note] = [
            ("item/started", {"item": {"type": "userMessage", "id": "u1"}, "started_at_ms": T0_MS}),
            ("item/completed", {"item": {"type": "userMessage", "id": "u1"}, "completed_at_ms": T0_MS + 10}),
            ("item/started", {"item": {"type": "hookPrompt", "id": "h1"}, "started_at_ms": T0_MS + 20}),
            ("item/completed", {"item": {"type": "hookPrompt", "id": "h1"}, "completed_at_ms": T0_MS + 25}),
            ("item/started", {"item": {"type": "agentMessage", "id": "m1"}, "started_at_ms": T0_MS + 300}),
            (
                "item/completed",
                {"item": {"type": "agentMessage", "id": "m1", "text": "ok"}, "completed_at_ms": T0_MS + 400},
            ),
            _cut(20, 0, 5),
            _end(),
        ]
        [gen] = _requests(_decoded(CodexDecoder(), notes))
        assert gen == (_at(T0_MS + 10), _at(T0_MS + 300))

    def test_user_message_edge_cases_clear_prior_close_and_ignore_second_message(self) -> None:
        unstamped_after_cut: list[Note] = [
            ("item/started", {"item": {"type": "agentMessage", "id": "m1"}, "started_at_ms": T0_MS + 100}),
            (
                "item/completed",
                {"item": {"type": "agentMessage", "id": "m1", "text": "one"}, "completed_at_ms": T0_MS + 200},
            ),
            _cut(20, 0, 5),
            ("item/started", {"item": {"type": "userMessage", "id": "u2"}}),
            ("item/started", {"item": {"type": "agentMessage", "id": "m2"}, "started_at_ms": T0_MS + 500}),
            (
                "item/completed",
                {"item": {"type": "agentMessage", "id": "m2", "text": "two"}, "completed_at_ms": T0_MS + 600},
            ),
            _cut(20, 0, 5, total=_usage(40, 0, 10)),
            _end(),
        ]
        two_messages: list[Note] = [
            ("item/started", {"item": {"type": "userMessage", "id": "u1"}, "started_at_ms": T0_MS + 10}),
            ("item/started", {"item": {"type": "userMessage", "id": "u2"}, "started_at_ms": T0_MS + 20}),
            ("item/completed", {"item": {"type": "userMessage", "id": "u2"}, "completed_at_ms": T0_MS + 25}),
            ("item/started", {"item": {"type": "agentMessage", "id": "m1"}, "started_at_ms": T0_MS + 110}),
            (
                "item/completed",
                {"item": {"type": "agentMessage", "id": "m1", "text": "one"}, "completed_at_ms": T0_MS + 200},
            ),
            _cut(20, 0, 5),
            _end(),
        ]
        _, gen2 = _requests(_decoded(CodexDecoder(), unstamped_after_cut))
        [gen_two] = _requests(_decoded(CodexDecoder(), two_messages))
        assert gen2 == (None, _at(T0_MS + 500))
        assert gen_two == (_at(T0_MS + 10), _at(T0_MS + 110))

    def test_delta_before_started_captures_item_start_without_stealing_later_tool(self) -> None:
        with_started: list[Note] = [
            ("item/agentMessage/delta", {"delta": "partial"}),
            ("item/started", {"item": {"type": "agentMessage", "id": "m1"}, "started_at_ms": T0_MS + 50}),
            (
                "item/completed",
                {"item": {"type": "agentMessage", "id": "m1", "text": "partial"}, "completed_at_ms": T0_MS + 200},
            ),
            _cut(20, 0, 5),
            _end(),
        ]
        with_tool_instead: list[Note] = [
            ("item/agentMessage/delta", {"delta": "partial"}),
            ("item/started", {"item": _command("cmd_1"), "started_at_ms": T0_MS + 500}),
            ("item/completed", {"item": _command("cmd_1"), "completed_at_ms": T0_MS + 600}),
            _cut(20, 0, 5),
            _end(),
        ]
        [gen_started] = _requests(_decoded(CodexDecoder(), with_started))
        [gen_tool] = _requests(_decoded(CodexDecoder(), with_tool_instead))
        assert gen_started[1] == _at(T0_MS + 50)
        assert gen_tool[1] is None

    def test_dangling_delta_before_cut_does_not_poison_next_generation(self) -> None:
        billed_cut: list[Note] = [
            ("item/agentMessage/delta", {"delta": "dangling"}),
            _cut(10, 0, 2),
            ("item/started", {"item": _command("cmd_1"), "started_at_ms": T0_MS + 300}),
            ("item/completed", {"item": _command("cmd_1"), "completed_at_ms": T0_MS + 400}),
            _cut(20, 0, 5, total=_usage(30, 0, 7)),
            _end(),
        ]
        unbilled_cut: list[Note] = [
            ("item/agentMessage/delta", {"delta": "dangling"}),
            ("thread/tokenUsage/updated", {"token_usage": {"last": _usage(0, 0, 0), "total": _usage(0, 0, 0)}}),
            ("item/started", {"item": _command("cmd_1"), "started_at_ms": T0_MS + 300}),
            ("item/completed", {"item": _command("cmd_1"), "completed_at_ms": T0_MS + 400}),
            _cut(20, 0, 5),
            _end(),
        ]
        _, gen_after_billed = _requests(_decoded(CodexDecoder(), billed_cut))
        [gen_after_unbilled] = _requests(_decoded(CodexDecoder(), unbilled_cut))
        assert gen_after_billed[1] == _at(T0_MS + 300)
        assert gen_after_unbilled[1] == _at(T0_MS + 300)

    @pytest.mark.parametrize(
        ("before", "expected_ms"),
        [
            pytest.param([("item/agentMessage/delta", {"delta": "hi"})], None, id="after a delta"),
            pytest.param(
                [("item/completed", {"item": {"type": "userMessage", "id": "u1"}, "completed_at_ms": T0_MS + 10})],
                T0_MS + 10,
                id="after a prompt that only completed",
            ),
            pytest.param(
                [
                    ("item/started", {"item": {"type": "userMessage", "id": "u1"}, "started_at_ms": T0_MS}),
                    ("item/completed", {"item": {"type": "userMessage", "id": "u1"}, "completed_at_ms": T0_MS + 10}),
                ],
                T0_MS + 10,
                id="after the same prompt completed",
            ),
            pytest.param(
                [
                    ("item/started", {"item": {"type": "userMessage", "id": "u1"}, "started_at_ms": T0_MS + 10}),
                    ("item/agentMessage/delta", {"delta": "dropped"}),
                    ("thread/tokenUsage/updated", {"token_usage": {"last": _usage(0, 0, 0), "total": _usage(0, 0, 0)}}),
                ],
                T0_MS + 10,
                id="after an empty unbilled cut",
            ),
        ],
    )
    def test_a_later_user_message_does_not_move_the_request(self, before: list[Note], expected_ms: int | None) -> None:
        later: list[Note] = [
            ("item/completed", {"item": {"type": "userMessage", "id": "u1"}, "completed_at_ms": T0_MS + 90}),
            ("item/started", {"item": {"type": "agentMessage", "id": "m1"}, "started_at_ms": T0_MS + 300}),
            (
                "item/completed",
                {"item": {"type": "agentMessage", "id": "m1", "text": "hi"}, "completed_at_ms": T0_MS + 400},
            ),
            _cut(20, 0, 5),
        ]
        [(started, _)] = _requests(_decoded(CodexDecoder(), [*before, *later]))
        assert started == (None if expected_ms is None else _at(expected_ms))

    def test_two_idless_user_messages_keep_first_start(self) -> None:
        notes: list[Note] = [
            ("item/started", {"item": {"type": "userMessage"}, "started_at_ms": T0_MS + 10}),
            ("item/started", {"item": {"type": "userMessage"}, "started_at_ms": T0_MS + 20}),
            ("item/completed", {"item": {"type": "userMessage"}, "completed_at_ms": T0_MS + 25}),
            ("item/started", {"item": {"type": "agentMessage", "id": "m1"}, "started_at_ms": T0_MS + 110}),
            (
                "item/completed",
                {"item": {"type": "agentMessage", "id": "m1", "text": "ok"}, "completed_at_ms": T0_MS + 200},
            ),
            _cut(20, 0, 5),
            _end(),
        ]
        [gen] = _requests(_decoded(CodexDecoder(), notes))
        assert gen == (_at(T0_MS + 10), _at(T0_MS + 110))

    def test_duplicate_tool_completed_in_next_generation_does_not_leak_start(self) -> None:
        notes: list[Note] = [
            ("item/started", {"item": _command("cmd_1"), "started_at_ms": T0_MS + 100}),
            ("item/completed", {"item": _command("cmd_1"), "completed_at_ms": T0_MS + 200}),
            _cut(20, 0, 5),
            ("item/completed", {"item": _command("cmd_1"), "completed_at_ms": T0_MS + 250}),
            ("item/started", {"item": {"type": "agentMessage", "id": "m2"}, "started_at_ms": T0_MS + 500}),
            (
                "item/completed",
                {"item": {"type": "agentMessage", "id": "m2", "text": "done"}, "completed_at_ms": T0_MS + 600},
            ),
            _cut(20, 0, 5, total=_usage(40, 0, 10)),
            _end(),
        ]
        _, gen2 = _requests(_decoded(CodexDecoder(), notes))
        assert gen2 == (_at(T0_MS + 200), _at(T0_MS + 500))


def _spawn() -> dict[str, Any]:
    return {
        "type": "collabAgentToolCall",
        "id": "call_spawn",
        "tool": "spawnAgent",
        "model": "gpt-5.5",
        "prompt": "sum 1..100",
        "status": "completed",
        "receiver_thread_ids": ["thread_child"],
        "agents_states": {},
    }


def _end() -> Note:
    return ("turn/completed", {"turn": {"id": "t", "status": "completed", "items": []}})
