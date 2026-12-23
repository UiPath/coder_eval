"""``stream.jsonl`` lines: discriminated by ``src``, then by ``event``, frozen and closed."""

from __future__ import annotations

import json
from typing import get_args

import pytest
from pydantic import ValidationError

from coder_eval.schema.records.common import AttemptOutcome, BudgetOutcome, Outcome, StopOutcome
from coder_eval.schema.records.execution import BudgetName
from coder_eval.schema.records.stream import (
    AttemptEnded,
    AttemptStarted,
    BudgetLatched,
    FollowedFileRewritten,
    HarnessLine,
    HarnessSource,
    RunnerEvent,
    StopRequested,
    StreamOpened,
    parse_stream_line,
)


T = "2026-03-01T10:02:11.482000"
"""A stored ``t`` as an older record wrote it: naive UTC, with no ``Z`` (arch#values-records).

Spelled with no ``Z``: a trailing one makes `datetime.fromisoformat` return an AWARE value, and
a case whose own constant was aware could not sense a parsed stamp that is.
"""


def _line(**overrides: object) -> str:
    payload: dict[str, object] = {"t": T, "turn": 1, "attempt": 1, "src": "stdout", "line": "{}"}
    return json.dumps(payload | overrides)


@pytest.mark.parametrize("src", get_args(HarnessSource), ids=lambda value: value)
def test_every_harness_source_parses(src: str) -> None:
    parsed = parse_stream_line(_line(src=src, **({"stream": "journal"} if src == "follow" else {})))
    assert isinstance(parsed, HarnessLine)
    assert parsed.src == src


def _event(event: str, **payload: object) -> str:
    return json.dumps({"t": T, "turn": 1, "attempt": 2, "src": "runner", "event": event} | payload)


_EVENTS: list[tuple[str, dict[str, object]]] = [
    ("stream_opened", {"turn": 0, "attempt": 0, "raw_kind": "cli_line", "harness_kind": "pi"}),
    ("phase_started", {"phase": "turns"}),
    ("phase_ended", {"phase": "pre_run", "commands": []}),
    ("attempt_started", {"reason": "retry", "delay_s": 5.0}),
    ("process_spawned", {"pid": 4242, "owner": "runner"}),
    ("stall_detected", {"stall_seconds": 30}),
    ("stop_requested", {"outcome": "COST_BUDGET"}),
    ("deadline_expired", {"budget_s": 600.0, "scope": "turn"}),
    ("interrupt_sent", {"signal": "SIGINT"}),
    ("reap_done", {"signal": "SIGKILL", "exit_code": 137, "swept_pids": 2}),
    ("process_exited", {"exit_code": 0, "deliberate": False}),
    ("attempt_ended", {"outcome": "COMPLETED", "tool_calls": 3}),
    ("budget_latched", {"budget": "total_tokens", "actual": 120.0, "limit": 100.0}),
    (
        "early_stop_fired",
        {
            "info": {
                "reason": "criterion_passed",
                "deciding_criterion_type": "file_exists",
                "deciding_criterion_description": "the file is there",
                "sdk_turn_index": 2,
                "tool_call_index": 3,
                "elapsed_seconds": 4.5,
                "gate_threshold": 1.0,
            }
        },
    ),
    ("outcome", {"outcome": "COMPLETED", "model_turns": 2}),
    (
        "followed_file_rewritten",
        {"stream": "journal", "path": "/h/sessions/a/log/journal.jsonl", "offset": 120, "size": 40},
    ),
    ("followed_file_silent", {"stream": "journal"}),
]
"""Every event of the closed set, with a payload that exercises its own fields."""


@pytest.mark.parametrize(("event", "payload"), _EVENTS, ids=[name for name, _ in _EVENTS])
def test_every_runner_event_round_trips(event: str, payload: dict[str, object]) -> None:
    parsed = parse_stream_line(_event(event, **payload))
    assert isinstance(parsed, RunnerEvent)
    assert parsed.event == event
    assert parse_stream_line(parsed.model_dump_json()) == parsed


def test_the_closed_set_is_exactly_seventeen_events() -> None:
    """A new runner event is a deliberate change to what the stream may hold."""
    assert len(_EVENTS) == 17
    assert len({name for name, _ in _EVENTS}) == 17


def test_an_unknown_event_is_refused() -> None:
    with pytest.raises(ValidationError, match="event"):
        parse_stream_line(_event("telepathy"))


def test_a_runner_line_refuses_an_unknown_key() -> None:
    with pytest.raises(ValidationError, match="bogus"):
        parse_stream_line(_event("reap_done", signal="SIGINT", bogus=1))


@pytest.mark.parametrize("outcome", get_args(AttemptOutcome), ids=lambda value: value.value)
def test_an_attempt_ended_line_parses_every_attempt_outcome(outcome: Outcome) -> None:
    parsed = parse_stream_line(_event("attempt_ended", outcome=outcome.value))
    assert isinstance(parsed, AttemptEnded)
    assert parsed.outcome is outcome


def test_an_attempt_ended_line_keeps_the_outcome_finish_was_told() -> None:
    parsed = AttemptEnded.model_validate_json(
        _event("attempt_ended", outcome="TOKEN_BUDGET", finish_outcome="COMPLETED")
    )
    assert (parsed.outcome, parsed.finish_outcome) == (Outcome.TOKEN_BUDGET, Outcome.COMPLETED)
    assert AttemptEnded.model_validate_json(parsed.model_dump_json()) == parsed


def test_an_attempt_ended_line_with_no_finish_outcome_dumps_null() -> None:
    """A line stored before the field, or one whose `finish` was told `closing_outcome` of its `outcome`."""
    parsed = AttemptEnded.model_validate_json(_event("attempt_ended", outcome="COMPLETED"))
    assert json.loads(parsed.model_dump_json()) == {
        "t": f"{T}Z",
        "turn": 1,
        "attempt": 2,
        "src": "runner",
        "event": "attempt_ended",
        "outcome": "COMPLETED",
        "tool_calls": None,
        "error": None,
        "finish_outcome": None,
    }


@pytest.mark.parametrize("value", ["BUILD_FAILED", "ENDED_BEFORE_FIRST_TURN", "completed"])
def test_an_attempt_ended_line_refuses_a_phase_outcome_and_the_old_spelling(value: str) -> None:
    with pytest.raises(ValidationError, match="outcome"):
        parse_stream_line(_event("attempt_ended", outcome=value))


def test_a_line_of_the_old_end_event_is_refused() -> None:
    """A line of the retired `turn_ended` event is refused, not upgraded."""
    with pytest.raises(ValidationError, match="event"):
        parse_stream_line(_event("turn_ended", status="stopped", stop_reason="tool_call_cap"))


@pytest.mark.parametrize("outcome", get_args(StopOutcome), ids=lambda value: value.value)
def test_a_stop_requested_line_parses_every_stop_outcome(outcome: Outcome) -> None:
    parsed = parse_stream_line(_event("stop_requested", outcome=outcome.value))
    assert isinstance(parsed, StopRequested)
    assert parsed.outcome is outcome


def test_a_stop_requested_line_refuses_an_outcome_no_stop_makes() -> None:
    with pytest.raises(ValidationError, match="outcome"):
        parse_stream_line(_event("stop_requested", outcome="COMPLETED"))


def test_the_outcome_subsets_nest() -> None:
    budget, stop, attempt = (set(get_args(alias)) for alias in (BudgetOutcome, StopOutcome, AttemptOutcome))
    assert budget < stop < attempt < set(Outcome)
    assert set(Outcome) - attempt == {Outcome.BUILD_FAILED, Outcome.ENDED_BEFORE_FIRST_TURN, Outcome.REFUSED}


def test_an_unknown_source_is_refused() -> None:
    with pytest.raises(ValidationError, match="src"):
        parse_stream_line(_line(src="telepathy"))


def test_a_recorder_line_keeps_both_clocks() -> None:
    """Both stamps are naive UTC, so the two clocks of one line can be compared (arch#values-records)."""
    parsed = parse_stream_line(_line(src="recorder", recorded_at="2026-03-01T10:02:11.000000"))
    assert isinstance(parsed, HarnessLine)
    assert parsed.recorded_at is not None
    assert parsed.recorded_at.tzinfo is None
    assert parsed.recorded_at < parsed.t


@pytest.mark.parametrize("src", ["stdout", "stderr", "stdin", "sdk"], ids=lambda value: value)
def test_every_other_source_leaves_recorded_at_unset(src: str) -> None:
    parsed = parse_stream_line(_line(src=src))
    assert isinstance(parsed, HarnessLine)
    assert parsed.recorded_at is None


def test_a_harness_line_refuses_an_unknown_key() -> None:
    with pytest.raises(ValidationError, match="bogus"):
        parse_stream_line(_line(bogus=1))


def test_a_stream_opened_header_keeps_its_payload() -> None:
    parsed = parse_stream_line(
        _event(
            "stream_opened",
            turn=0,
            attempt=0,
            raw_kind="sdk_message",
            harness_kind="codex",
            harness_version="0.51.0",
            sdk_package="openai-codex",
            sdk_version="0.144.4",
        )
    )
    assert isinstance(parsed, StreamOpened)
    assert (parsed.raw_kind, parsed.harness_kind) == ("sdk_message", "codex")
    assert (parsed.sdk_package, parsed.sdk_version) == ("openai-codex", "0.144.4")


def test_an_sdk_stream_must_name_its_package_and_version() -> None:
    with pytest.raises(ValidationError, match="sdk_package"):
        parse_stream_line(_event("stream_opened", turn=0, attempt=0, raw_kind="sdk_message", harness_kind="codex"))


def test_a_cli_stream_that_names_a_package_is_refused() -> None:
    """A cli_line replay imports nothing, so naming a package describes a check that never runs."""
    with pytest.raises(ValidationError, match="names no SDK"):
        parse_stream_line(
            _event("stream_opened", turn=0, attempt=0, raw_kind="cli_line", harness_kind="pi", sdk_package="anything")
        )


@pytest.mark.parametrize("event", [AttemptStarted, AttemptEnded])
@pytest.mark.parametrize(("turn", "attempt"), [(0, 1), (1, 0), (0, 0)])
def test_a_line_that_belongs_to_a_turn_is_numbered_from_one(event: type, turn: int, attempt: int) -> None:
    """``0`` means "outside a turn", and neither of these lines exists outside one.

    An ``attempt=0`` on such a line reads as the first attempt as well, so the execution fold
    merged it with attempt 1 and published two rows both claiming to be attempt 1.
    """
    payload = {"t": T, "turn": turn, "attempt": attempt}
    if event is AttemptEnded:
        payload["outcome"] = Outcome.COMPLETED
    with pytest.raises(ValidationError, match="count from 1"):
        event(**payload)


def test_a_line_is_frozen() -> None:
    parsed = parse_stream_line(_line())
    with pytest.raises(ValidationError, match="frozen"):
        parsed.turn = 2


def test_a_harness_line_round_trips() -> None:
    parsed = parse_stream_line(_line(line='{"type":"assistant"}'))
    assert parse_stream_line(parsed.model_dump_json()) == parsed


def test_a_budget_latched_line_refuses_an_unknown_budget() -> None:
    """The name is a closed set now, so a producer cannot invent one."""
    with pytest.raises(ValidationError, match="budget"):
        parse_stream_line(_event("budget_latched", budget="disk", actual=120.0, limit=100.0))


@pytest.mark.parametrize("name", get_args(BudgetName), ids=lambda value: value)
def test_every_budget_name_parses_on_the_line(name: str) -> None:
    """Iterated off the alias, so the line accepts exactly the four names and no other set."""
    parsed = parse_stream_line(_event("budget_latched", budget=name, actual=120.0, limit=100.0))
    assert isinstance(parsed, BudgetLatched)
    assert parsed.budget == name


def test_a_follow_line_keeps_its_stream_name_through_a_round_trip() -> None:
    parsed = parse_stream_line(_line(src="follow", stream="journal", line='{"kind":"model_call"}'))
    assert isinstance(parsed, HarnessLine)
    assert (parsed.src, parsed.stream) == ("follow", "journal")
    assert parse_stream_line(parsed.model_dump_json()) == parsed


def test_a_line_stored_before_the_stream_field_parses_with_no_stream() -> None:
    parsed = parse_stream_line(_line())
    assert isinstance(parsed, HarnessLine)
    assert parsed.stream is None


def _refusals(text: str) -> list[tuple[str, str | int]]:
    """Each validation error of ``text`` as its type and the last part of its location."""
    with pytest.raises(ValidationError) as refused:
        parse_stream_line(text)
    return [(error["type"], error["loc"][-1]) for error in refused.value.errors()]


@pytest.mark.parametrize(
    ("overrides", "refusal"),
    [
        ({"src": "follow"}, ("value_error", "follow")),
        ({"src": "stdout", "stream": "journal"}, ("value_error", "stdout")),
        ({"src": "follow", "stream": "Journal"}, ("string_pattern_mismatch", "stream")),
        ({"src": "follow", "stream": "a-b"}, ("string_pattern_mismatch", "stream")),
        ({"src": "follow", "stream": ""}, ("string_pattern_mismatch", "stream")),
    ],
    ids=["follow-without-stream", "stdout-with-stream", "upper-case", "dash", "empty"],
)
def test_a_stream_name_is_set_exactly_on_a_follow_line_and_matches_the_pattern(
    overrides: dict[str, object], refusal: tuple[str, str]
) -> None:
    """The validator's own refusal, not an unknown key or an unknown ``src``."""
    assert _refusals(_line(**overrides)) == [refusal]


def test_a_rewritten_file_that_is_gone_has_no_size() -> None:
    parsed = parse_stream_line(
        _event("followed_file_rewritten", stream="journal", path="/h/j.jsonl", offset=7, size=None)
    )
    assert isinstance(parsed, FollowedFileRewritten)
    assert (parsed.offset, parsed.size) == (7, None)


@pytest.mark.parametrize(
    ("field", "value", "kind"),
    [
        ("offset", -1, "greater_than_equal"),
        ("size", -1, "greater_than_equal"),
        ("stream", "A", "string_pattern_mismatch"),
    ],
)
def test_a_rewritten_file_refuses_a_negative_count_or_a_bad_stream(field: str, value: object, kind: str) -> None:
    payload: dict[str, object] = {"stream": "journal", "path": "/h/j.jsonl", "offset": 0, "size": 0} | {field: value}
    assert _refusals(_event("followed_file_rewritten", **payload)) == [(kind, field)]
