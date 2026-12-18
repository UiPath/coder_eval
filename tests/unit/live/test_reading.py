"""How a live case measures a kill and what its failure message carries, on runner lines built inline."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import cast

import pytest

from coder_eval.schema.records.common import Outcome
from coder_eval.schema.records.stream import (
    AttemptEnded,
    DeadlineExpired,
    HarnessLine,
    RunnerLine,
    StopRequested,
    StreamOpened,
)
from tests.live.harness import reading
from tests.live.harness.conftest import LiveSession


T0 = datetime(2026, 1, 1, tzinfo=UTC)


def _at(seconds: float) -> datetime:
    return T0 + timedelta(seconds=seconds)


def _session(*lines: HarnessLine | RunnerLine) -> LiveSession:
    return cast(LiveSession, SimpleNamespace(lines=list(lines)))


def _deadline_turn(*, killed_after: float) -> LiveSession:
    """A turn whose stream opened 30 s before its deadline and ended ``killed_after`` seconds after it."""
    return _session(
        StreamOpened(t=_at(0), turn=0, attempt=0, raw_kind="cli_line", harness_kind="k"),
        DeadlineExpired(t=_at(30), turn=1, attempt=1, budget_s=30, scope="turn"),
        AttemptEnded(t=_at(30 + killed_after), turn=1, attempt=1, outcome=Outcome.TIMEOUT),
    )


def test_the_timeline_counts_each_runner_event_from_the_first_line() -> None:
    session = _session(
        HarnessLine(t=_at(0), turn=1, attempt=1, src="stdout", line="vendor"),
        StreamOpened(t=_at(2), turn=0, attempt=0, raw_kind="cli_line", harness_kind="k"),
    )

    assert reading.timeline(session) == "   2.00s stream_opened"


def test_the_kill_is_measured_from_the_event_that_asked_for_it() -> None:
    reading.assert_the_kill_ended_the_turn(_deadline_turn(killed_after=5), "deadline_expired")


def test_the_kill_is_measured_from_the_event_the_caller_names() -> None:
    session = _session(
        StreamOpened(t=_at(0), turn=0, attempt=0, raw_kind="cli_line", harness_kind="k"),
        StopRequested(t=_at(10), turn=1, attempt=1, outcome=Outcome.TOOL_CALL_CAP),
        DeadlineExpired(t=_at(30), turn=1, attempt=1, budget_s=30, scope="turn"),
        AttemptEnded(t=_at(35), turn=1, attempt=1, outcome=Outcome.TOOL_CALL_CAP),
    )

    reading.assert_the_kill_ended_the_turn(session, "deadline_expired")
    with pytest.raises(AssertionError, match="after stop_requested"):
        reading.assert_the_kill_ended_the_turn(session, "stop_requested")


def test_a_kill_past_the_slack_fails_with_the_timeline() -> None:
    session = _deadline_turn(killed_after=reading.KILL_SLACK_SECONDS + 1)

    with pytest.raises(AssertionError) as failed:
        reading.assert_the_kill_ended_the_turn(session, "deadline_expired")

    assert "deadline_expired" in str(failed.value)
    assert "attempt_ended" in str(failed.value)
