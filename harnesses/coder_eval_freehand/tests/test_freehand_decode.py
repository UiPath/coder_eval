"""`FreehandDecoder`: one stored line in, facts out, and the session totals across turns.

The line shapes, the tool status rule, the error kinds and the token buckets of one turn are the rows
of ``decode_cases.yaml``. What stays here is what a row cannot say: a decoder that lives through
several turns of one replicate, which books each turn's share of the session totals, a stream
replayed through the real reducer, and the merges of stdout and the journal that a follower can store.
"""

from __future__ import annotations

import json
import random
from collections import deque
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest

from coder_eval.spi import (
    AttemptOutcome,
    Block,
    Fact,
    FactBlock,
    GenerationEnded,
    HarnessLine,
    Outcome,
    Usage,
    UsageTotal,
    counted_turn_end,
)
from coder_eval.testing import harness_line, parse_stream_line, replay
from coder_eval.testing.goldens import DecodeCase, assert_decode_case, decode_cases
from coder_eval_freehand.decode import FreehandDecoder
from coder_eval_freehand.harness import FreehandHarness


CASES = decode_cases(Path(__file__).with_name("decode_cases.yaml"), FreehandDecoder)

STREAMS = Path(__file__).resolve().parents[3] / "tests" / "contract" / "harness" / "freehand"

MERGED = ("b_tool_calls_resolved", "c_resumed_turn", "d_cached_turn", "g_reasoning_on_gateway", "j_openai_tool_turn")
"""The goldens whose journal has a record for each generation and each call; c resumes its session in a
second attempt."""

MERGED_CASES = (
    "a failed call writes no record",
    "a compaction record is summed",
    "a call with no end record as the last call",
    "a record whose turn is more than one ahead",
)
"""The starts of the decode-case ids whose holds wait for a record of a later call: a failed call, a
compaction record, a call with no end record and a record that the agent appended."""

MERGES = 200

SESSION = "20261218-202307-69a3c3"
OTHER = "20261218-202350-74397e"


@pytest.mark.parametrize("case", CASES, ids=[case.id for case in CASES])
def test_a_decode_case(case: DecodeCase) -> None:
    assert_decode_case(case, FreehandDecoder())


def _session(session: str, *, resumed: bool) -> dict[str, Any]:
    return {"type": "session", "schema": 1, "id": session, "version": "0.1.5", "resumed": resumed}


def _result(session: str, input_tokens: int, output_tokens: int, status: str = "done") -> dict[str, Any]:
    usage = {"input_tokens": input_tokens, "cached_tokens": 0, "cache_write_tokens": 0, "output_tokens": output_tokens}
    return {"type": "result", "status": status, "summary": "s", "session": session, "model": "m", "usage": usage}


T1: list[dict[str, Any]] = [
    _session(SESSION, resumed=False),
    {"type": "model_call", "turn": 1},
    {"type": "text", "delta": "ran it"},
    _result(SESSION, 6903, 390),
]
"""Spike t1.jsonl, condensed: a new session whose totals after its first turn are 6903/390."""

T2: list[dict[str, Any]] = [
    _session(SESSION, resumed=True),
    {"type": "model_call", "turn": 5},
    {"type": "text", "delta": "3"},
    _result(SESSION, 9038, 395, status="replied"),
]
"""Spike t2.jsonl: the same session resumed; its totals hold t1, so the turn's share is 2135/5."""

LOST: list[dict[str, Any]] = [
    _session(SESSION, resumed=True),
    {"type": "model_call", "turn": 5},
    {"type": "tool_start", "name": "bash", "args": {"command": "sleep 47"}},
]
"""A resumed attempt that the runner stopped in its command: it writes no result."""


def _resumed(session: str) -> list[dict[str, Any]]:
    """A later resumed turn of ``session``, whose totals are 9100/400."""
    return [_session(session, resumed=True), {"type": "model_call", "turn": 9}, _result(session, 9100, 400)]


def _record(turn: int, input_tokens: int, output_tokens: int, **fields: str) -> HarnessLine:
    """One journal ``model_call`` record with no cache, as the runner stores it."""
    usage = {"input_tokens": input_tokens, "cached_tokens": 0, "cache_write_tokens": 0, "output_tokens": output_tokens}
    record = {"turn": turn, "kind": "model_call", **usage, **fields}
    return harness_line(json.dumps(record), src="follow", stream="journal")


def _lost(decoder: FreehandDecoder, records: Sequence[HarnessLine]) -> list[Fact]:
    """`LOST` with ``records`` after it, stopped at its deadline."""
    lines = [*(harness_line(json.dumps(event)) for event in LOST), *records]
    return [fact for line in lines for fact in decoder.decode(line)] + decoder.finish(Outcome.TIMEOUT)


def _turn(decoder: FreehandDecoder, events: Sequence[dict[str, Any]], outcome: AttemptOutcome) -> list[Fact]:
    facts = [fact for event in events for fact in decoder.decode(harness_line(json.dumps(event)))]
    return facts + decoder.finish(outcome)


def _booked(facts: Sequence[Fact]) -> list[Usage]:
    return [fact.usage for fact in facts if isinstance(fact, UsageTotal)]


def _counts(uncached_input: int | None, output: int | None) -> Usage:
    return Usage(uncached_input=uncached_input, output=output, cache_read=0, cache_creation=0)


class TestTheTurnDifference:
    def test_a_resumed_turn_books_its_share_of_the_session_totals(self) -> None:
        decoder = FreehandDecoder()
        assert _booked(_turn(decoder, T1, Outcome.COMPLETED)) == [_counts(6903, 390)]
        assert _booked(_turn(decoder, T2, Outcome.COMPLETED)) == [_counts(9038 - 6903, 395 - 390)]

    def test_a_resumed_session_this_decoder_did_not_see_start_books_no_count(self) -> None:
        assert _booked(_turn(FreehandDecoder(), T2, Outcome.COMPLETED)) == [Usage()]

    def test_an_unseen_session_is_the_baseline_of_its_next_turn(self) -> None:
        decoder = FreehandDecoder()
        assert _booked(_turn(decoder, T2, Outcome.COMPLETED)) == [Usage()]
        assert _booked(_turn(decoder, _resumed(SESSION), Outcome.COMPLETED)) == [_counts(9100 - 9038, 400 - 395)]

    def test_a_new_session_starts_at_zero(self) -> None:
        decoder = FreehandDecoder()
        _turn(decoder, T1, Outcome.COMPLETED)
        fresh = [_session(OTHER, resumed=False), {"type": "model_call", "turn": 1}, _result(OTHER, 1377, 54)]
        assert _booked(_turn(decoder, fresh, Outcome.COMPLETED)) == [_counts(1377, 54)]

    def test_a_resumed_turn_of_another_session_books_no_count(self) -> None:
        decoder = FreehandDecoder()
        _turn(decoder, T1, Outcome.COMPLETED)
        other = [_session(OTHER, resumed=True), {"type": "model_call", "turn": 2}, _result(OTHER, 9038, 395)]
        assert _booked(_turn(decoder, other, Outcome.COMPLETED)) == [Usage()]

    def test_another_session_is_the_baseline_of_its_next_turn(self) -> None:
        decoder = FreehandDecoder()
        _turn(decoder, T1, Outcome.COMPLETED)
        other = [_session(OTHER, resumed=True), {"type": "model_call", "turn": 2}, _result(OTHER, 9038, 395)]
        assert _booked(_turn(decoder, other, Outcome.COMPLETED)) == [Usage()]
        assert _booked(_turn(decoder, _resumed(OTHER), Outcome.COMPLETED)) == [_counts(9100 - 9038, 400 - 395)]

    def test_an_attempt_with_no_result_keeps_the_baseline_for_the_next_result(self) -> None:
        """The next result of the session books the lost attempt's tokens too: its totals hold them."""
        decoder = FreehandDecoder()
        _turn(decoder, T1, Outcome.COMPLETED)
        assert _booked(_turn(decoder, LOST, Outcome.TIMEOUT)) == []
        assert _booked(_turn(decoder, T2, Outcome.COMPLETED)) == [_counts(9038 - 6903, 395 - 390)]

    def test_an_attempt_with_no_result_moves_the_baseline_by_what_its_generations_booked(self) -> None:
        """The next result's session totals hold the lost attempt's tokens, and its generations booked them
        from the journal already, so the next turn books only the rest."""
        decoder = FreehandDecoder()
        _turn(decoder, T1, Outcome.COMPLETED)
        lines = [*(harness_line(json.dumps(event)) for event in LOST), _record(5, 100, 3)]
        stopped = [fact for line in lines for fact in decoder.decode(line)] + decoder.finish(Outcome.TIMEOUT)
        assert [fact.usage_delta for fact in stopped if isinstance(fact, GenerationEnded)] == [_counts(100, 3)]
        assert _booked(_turn(decoder, T2, Outcome.COMPLETED)) == [_counts(9038 - 6903 - 100, 395 - 390 - 3)]

    def test_the_baseline_moves_by_the_compaction_tokens_that_the_lost_generation_booked(self) -> None:
        decoder = FreehandDecoder()
        _turn(decoder, T1, Outcome.COMPLETED)
        stopped = _lost(decoder, [_record(5, 50, 2, purpose="compaction"), _record(5, 100, 3)])
        assert [fact.usage_delta for fact in stopped if isinstance(fact, GenerationEnded)] == [_counts(150, 5)]
        assert _booked(_turn(decoder, T2, Outcome.COMPLETED)) == [_counts(9038 - 6903 - 150, 395 - 390 - 5)]

    def test_a_bucket_with_no_baseline_stays_unmeasured_after_a_lost_attempt(self) -> None:
        decoder = FreehandDecoder()
        no_output = {"input_tokens": 6903, "cached_tokens": 0, "cache_write_tokens": 0}
        _turn(decoder, [*T1[:-1], {**T1[-1], "usage": no_output}], Outcome.COMPLETED)
        _lost(decoder, [_record(5, 100, 3)])
        assert _booked(_turn(decoder, T2, Outcome.COMPLETED)) == [_counts(9038 - 6903 - 100, None)]

    def test_a_new_session_stopped_before_its_result_still_has_its_zero_baseline(self) -> None:
        decoder = FreehandDecoder()
        stopped = [_session(OTHER, resumed=False), {"type": "model_call", "turn": 1}]
        assert _booked(_turn(decoder, stopped, Outcome.TIMEOUT)) == []
        resumed = [_session(OTHER, resumed=True), {"type": "model_call", "turn": 2}, _result(OTHER, 100, 10)]
        assert _booked(_turn(decoder, resumed, Outcome.COMPLETED)) == [_counts(100, 10)]

    def test_a_count_below_the_baseline_is_unmeasured_never_clipped(self) -> None:
        decoder = FreehandDecoder()
        _turn(decoder, T1, Outcome.COMPLETED)
        shrunk = [_session(SESSION, resumed=True), _result(SESSION, 7000, 100)]
        assert _booked(_turn(decoder, shrunk, Outcome.COMPLETED)) == [_counts(7000 - 6903, None)]

    def test_the_turn_sums_replay_to_the_session_totals(self) -> None:
        """Replayed through the real reducer, the two turns add up to Freehand's own totals of t2."""
        lines = [*_envelope(1, T1), *_envelope(2, T2)]
        trajectory = replay([*_opened(), *lines, *_closed()], FreehandHarness())
        turns = (trajectory.extra or {})["coder_eval"]["turns"]
        assert [(turn["usage"]["uncached_input"], turn["usage"]["output"]) for turn in turns] == [
            (6903, 390),
            (2135, 5),
        ]
        assert sum(turn["usage"]["uncached_input"] for turn in turns) == 9038


def _generations(decoder: FreehandDecoder, lines: Sequence[dict[str, Any] | HarnessLine]) -> list[Usage]:
    """The usage of each generation of one completed attempt of stdout events and journal lines."""
    stored = [line if isinstance(line, HarnessLine) else harness_line(json.dumps(line)) for line in lines]
    facts = [fact for line in stored for fact in decoder.decode(line)] + decoder.finish(Outcome.COMPLETED)
    return [fact.usage_delta for fact in facts if isinstance(fact, GenerationEnded)]


FIRST: list[dict[str, Any] | HarnessLine] = [
    _session(SESSION, resumed=False),
    {"type": "model_call", "turn": 1},
    _record(1, 100, 3),
    _result(SESSION, 100, 3),
]
"""The first attempt of a session: one model call, turn 1."""


class TestTheTurnBound:
    """A record counts up to one turn past the last stdout ``model_call`` of its session, and Freehand's
    turn numbers run on across the attempts of one session."""

    def test_a_resumed_attempt_books_the_compaction_record_that_comes_before_its_model_call(self) -> None:
        """Freehand writes the compaction record of turn 2 before it prints ``model_call`` 2."""
        decoder = FreehandDecoder()
        _generations(decoder, FIRST)
        resumed = [
            _session(SESSION, resumed=True),
            _record(2, 50, 5, purpose="compaction"),
            {"type": "model_call", "turn": 2},
            _record(2, 20, 3),
            _result(SESSION, 170, 11, status="replied"),
        ]
        assert _generations(decoder, resumed) == [_counts(70, 8)]

    def test_a_resumed_attempt_of_another_session_does_not_carry_the_turn(self) -> None:
        """The record of turn 3 is two past the last stdout ``model_call`` of the unseen session, not
        one past the last one of the session before it, so it drops no generation."""
        decoder = FreehandDecoder()
        _generations(decoder, [_session(SESSION, resumed=False), {"type": "model_call", "turn": 4}])
        other = [
            _session(OTHER, resumed=True),
            {"type": "model_call", "turn": 1},
            _record(3, 1, 1),
            _result(OTHER, 20, 3),
            _record(1, 20, 3),
        ]
        assert _generations(decoder, other) == [_counts(20, 3)]


class TestTheFlush:
    def test_a_done_turn_counts_its_generations_and_is_completed(self) -> None:
        decoder = FreehandDecoder()
        events = [{"type": "model_call", "turn": n} for n in range(1, 5)]
        events.append({"type": "result", "status": "done", "summary": "s"})
        assert _turn(decoder, events, Outcome.COMPLETED)[-1] == counted_turn_end("done", 4, completed=True)

    def test_a_done_turn_of_an_attempt_that_did_not_complete_is_not_labelled(self) -> None:
        events = [{"type": "model_call", "turn": 1}, {"type": "result", "status": "done", "summary": "s"}]
        assert _turn(FreehandDecoder(), events, Outcome.TIMEOUT)[-1] == counted_turn_end("done", 1, completed=False)

    def test_freehands_own_turn_limit_is_not_completed(self) -> None:
        events = [{"type": "model_call", "turn": 1}, {"type": "result", "status": "stopped_max_turns", "summary": "s"}]
        assert _turn(FreehandDecoder(), events, Outcome.COMPLETED)[-1] == counted_turn_end(
            "stopped_max_turns", 1, completed=False
        )

    def test_no_result_ends_no_turn_and_closes_the_open_generation(self) -> None:
        """A truncated stream reads as truncated; the open call stays open for the reducer to close."""
        decoder = FreehandDecoder()
        for event in LOST:
            decoder.decode(harness_line(json.dumps(event)))
        call = FactBlock(Block(kind="tool_use", sequence=0, tool_use_id="call_1"))
        assert decoder.finish(Outcome.TIMEOUT) == [GenerationEnded(blocks=(call,), usage_delta=Usage())]

    def test_finish_resets_the_turn(self) -> None:
        decoder = FreehandDecoder()
        _turn(decoder, T1, Outcome.COMPLETED)
        assert decoder.finish(Outcome.COMPLETED) == []


def _row(tenth: int, turn: int, **fields: Any) -> str:
    return json.dumps({"t": f"2026-01-15T09:00:{tenth // 10:02d}.{tenth % 10}00000", "turn": turn, **fields})


def _opened() -> list[str]:
    runner = {"attempt": 0, "src": "runner"}
    return [
        _row(
            0, 0, **runner, event="stream_opened", raw_kind="cli_line", harness_kind="freehand", harness_version="0.1.5"
        ),
        _row(0, 0, **runner, event="phase_started", phase="turns"),
    ]


def _envelope(turn: int, events: Sequence[dict[str, Any]]) -> list[str]:
    """One turn's stdout lines between its attempt lines, 100 ms apart."""
    base = (turn - 1) * 50
    lines = [_row(base, turn, attempt=1, src="runner", event="attempt_started")]
    lines += [
        _row(base + n, turn, attempt=1, src="stdout", line=json.dumps(event)) for n, event in enumerate(events, start=1)
    ]
    end = base + len(events) + 1
    lines.append(
        _row(
            end, turn, attempt=1, src="runner", event="attempt_ended", outcome="COMPLETED", tool_calls=None, error=None
        )
    )
    return lines


def _closed() -> list[str]:
    runner = {"attempt": 0, "src": "runner"}
    return [
        _row(99, 0, **runner, event="phase_ended", phase="turns", commands=[]),
        _row(99, 0, **runner, event="outcome", outcome="COMPLETED"),
    ]


def _stored(name: str) -> list[HarnessLine]:
    """The stdout and journal lines of one golden, in the order the golden stores them."""
    text = (STREAMS / f"{name}.jsonl").read_text(encoding="utf-8")
    lines = [parse_stream_line(row) for row in text.splitlines() if row.strip()]
    return [line for line in lines if isinstance(line, HarnessLine) and line.src in ("stdout", "follow")]


def _case_lines(case: DecodeCase) -> list[HarnessLine]:
    """The lines of one decode case, as the runner stores them."""
    return [
        harness_line(json.dumps(line["line"]), src="follow", stream=line["follow"])
        if isinstance(line, dict) and line.keys() == {"follow", "line"}
        else harness_line(json.dumps(line))
        for line in case.lines
    ]


MERGE_SOURCES: dict[str, list[HarnessLine]] = {
    **{name: _stored(name) for name in MERGED},
    **{case.id: _case_lines(case) for case in CASES if case.id.startswith(MERGED_CASES)},
}


def test_each_merged_case_start_names_one_decode_case() -> None:
    """A renamed case would leave the merge test with fewer cases and no failure."""
    counts = {start: sum(case.id.startswith(start) for case in CASES) for start in MERGED_CASES}
    assert counts == dict.fromkeys(MERGED_CASES, 1)


def _turn_of(line: HarnessLine) -> int | None:
    turn = json.loads(line.line).get("turn")
    return turn if type(turn) is int else None


def _attempts(lines: Sequence[HarnessLine]) -> list[list[HarnessLine]]:
    """The lines of each attempt, in the order of the attempts."""
    attempts: dict[tuple[int, int], list[HarnessLine]] = {}
    for line in lines:
        attempts.setdefault((line.turn, line.attempt), []).append(line)
    return list(attempts.values())


def _merged(lines: Sequence[HarnessLine], seed: int) -> list[HarnessLine]:
    """One random merge of the two sources of each attempt, each source in its own order.

    The session line comes first, because Freehand prints it before it starts the agent. No record of
    turn N+1 comes before the stdout ``model_call`` N of its session, in this attempt or in an earlier
    one: Freehand prints ``model_call`` N a whole model call before it writes a record of turn N+1, it
    flushes each line, the runner reads stdout as it comes and the journal on each poll, and an
    attempt's stdout is stored before the next attempt starts. A session that is not resumed starts
    at turn 0.
    """
    rng = random.Random(seed)  # noqa: S311 — a seeded merge, not a secret
    merged: list[HarnessLine] = []
    reached = 0
    for attempt in _attempts(lines):
        stdout = deque(line for line in attempt if line.src == "stdout")
        followed = deque(line for line in attempt if line.src == "follow")
        if stdout and (first := json.loads(stdout[0].line)).get("type") == "session":
            reached = reached if first.get("resumed") is True else 0
            merged.append(stdout.popleft())
        while stdout or followed:
            turn = _turn_of(followed[0]) if followed else None
            ready = bool(followed) and (not stdout or turn is None or turn <= reached + 1)
            line = followed.popleft() if ready and (not stdout or rng.random() < 0.5) else stdout.popleft()
            if line.src == "stdout" and (opened := _turn_of(line)) is not None:
                reached = max(reached, opened)
            merged.append(line)
    return merged


def _decoded(lines: Sequence[HarnessLine]) -> list[Fact]:
    """The facts of each attempt, one decoder for them all, each attempt finished."""
    decoder = FreehandDecoder()
    facts: list[Fact] = []
    for attempt in _attempts(lines):
        facts += [fact for line in attempt for fact in decoder.decode(line)] + decoder.finish(Outcome.COMPLETED)
    return facts


@pytest.mark.parametrize("name", MERGE_SOURCES)
def test_any_merge_of_stdout_and_the_journal_decodes_to_the_same_facts(name: str) -> None:
    """The stored stream does not keep the order of the writes across the two sources
    (ADR 0026#followed-file-order-not-kept), so the facts must not depend on it."""
    lines = MERGE_SOURCES[name]
    causal = _decoded(lines)
    ended = [fact for fact in causal if isinstance(fact, GenerationEnded)]
    assert ended, name
    assert all(fact.usage_delta.output is not None for fact in ended), "each generation books its journal record"
    for seed in range(MERGES):
        assert _decoded(_merged(lines, seed)) == causal, f"seed {seed}"
