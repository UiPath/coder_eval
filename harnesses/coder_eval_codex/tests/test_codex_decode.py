"""What a turn of Codex notifications folds to, and the decoder state a decode case cannot reach.

Every case that is lines in and facts out is a row of ``decode_cases.yaml``. What stays here is
what a row cannot say: the pure ``fresh_input`` helper, a decoder that must carry the thread's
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

from coder_eval.spi import AttemptOutcome, Fact, GenerationEnded, Outcome, UsageTotal, at_epoch_ms
from coder_eval.testing import assert_identities, harness_line, replay
from coder_eval.testing.goldens import DecodeCase, assert_decode_case, decode_cases
from coder_eval_codex.contract import ROLLOUT_NOTIFICATION
from coder_eval_codex.decode import CodexDecoder
from coder_eval_codex.harness import CodexHarness
from coder_eval_codex.usage import fresh_input


type Note = tuple[str, dict[str, Any]]

CASES = decode_cases(Path(__file__).with_name("decode_cases.yaml"), CodexDecoder)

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


class TestFreshInputTokens:
    @pytest.mark.parametrize(("raw", "cached", "expected"), [(100, 0, 100), (100, 100, 0), (100, 30, 70)])
    def test_the_fresh_slice_is_the_prompt_minus_its_cached_prefix(self, raw: int, cached: int, expected: int) -> None:
        assert fresh_input(raw, cached) == expected

    def test_it_is_never_negative(self) -> None:
        assert fresh_input(30, 100) == 0

    def test_an_unmeasured_bucket_leaves_it_unmeasured(self) -> None:
        assert fresh_input(None, 8) is None
        assert fresh_input(100, None) is None


class TestTheThreadCumulativeTotal:
    """``total`` counts the whole thread, so it is the turn's own total only on the first turn."""

    def test_a_later_turn_of_the_same_thread_books_none(self) -> None:
        """Booking it again would re-book everything the thread had already spent."""
        decoder = CodexDecoder()
        _decoded(decoder, [_cut(100, 8, 40, total=_usage(100, 8, 40))])
        decoder.finish(Outcome.COMPLETED)
        assert _totals(_decoded(decoder, [_cut(50, 40, 10, total=_usage(150, 48, 50))])) == []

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
        decoder = CodexDecoder()
        first = [fact.message_id for fact in _decoded(decoder, notes) if isinstance(fact, GenerationEnded)]
        decoder.finish(Outcome.COMPLETED)
        second = [fact.message_id for fact in _decoded(decoder, notes, turn=2) if isinstance(fact, GenerationEnded)]
        assert (first, second) == (["codex-1-msg-0"], ["codex-2-msg-0"])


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
