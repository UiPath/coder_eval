"""Early stop fires on a live Claude Code run, on both drivers.

The three `tasks/early_stop_*.yaml` fixtures on Haiku, armed the way the pipeline arms them
(`live_session` reads `armed_verdicts(task)` and the task's gate threshold). What is asserted is
the monitor's decision against each fixture's own authored expectation — `EarlyStopInfo.reason`
and `deciding_criterion_type` — never the model-variable `tool_call_index` or `elapsed_seconds`.
An agent that never does the thing a distractor watches for completes naturally, which each
fixture's description admits; the assertion is then that the run did NOT stop on the wrong
reason. Under docker the monitor is the host's over the container's stream, so the runner lines
`early_stop_fired` and `stop_requested` and a `reap_done` are what proves the stop reached it.

The pre-existing `test_claude_live.py` owns the driver skips (no image, no credential).
"""

from __future__ import annotations

from pathlib import Path

import pytest

from coder_eval.schema.records.common import Outcome
from coder_eval.schema.records.execution import EarlyStopInfo
from coder_eval.schema.records.stream import EarlyStopFired, ReapDone
from tests.live.harness.conftest import LiveSession, live_session
from tests.live.harness.reading import runner_lines


pytestmark = pytest.mark.live

LIVE_KIND = "claude-code"
"""The kind the shared `driver` fixture skips for; the early-stop fixtures all name it."""

FIXTURES = ("weighted_low_weight_absorbed", "weighted_high_weight_kills_run", "decision_budget_exceeded")


def fired(session: LiveSession) -> EarlyStopInfo | None:
    lines = runner_lines(session, "early_stop_fired")
    if not lines:
        return None
    (line,) = lines
    assert isinstance(line, EarlyStopFired)
    return line.info


def assert_the_stop_reached_the_process(session: LiveSession) -> None:
    assert runner_lines(session, "stop_requested"), "a fired stop asks the runner to end the turn"
    reaps = runner_lines(session, "reap_done")
    assert reaps, "a stopped turn reaps its child"
    assert all(isinstance(line, ReapDone) for line in reaps)


@pytest.mark.parametrize("fixture", FIXTURES)
async def test_the_monitor_decides_as_the_fixture_expects(fixture: str, driver: str, tmp_path: Path) -> None:
    async with live_session(f"early_stop_{fixture}.yaml", kind=LIVE_KIND, driver=driver, tmp_path=tmp_path) as session:
        attempted = await session.turn()
        swept = await session.env.sweep()
        info = fired(session)

    assert attempted.line.outcome not in (Outcome.CRASHED, Outcome.TIMEOUT), attempted.line.error
    assert swept.count == 0
    match fixture:
        case "weighted_low_weight_absorbed":
            if info is None:
                assert attempted.line.outcome is Outcome.COMPLETED, "no stop fired, so the run completed naturally"
            else:
                assert info.reason == "criterion_passed", info
                assert info.deciding_criterion_type == "command_executed"
                assert "ran the script" in info.deciding_criterion_description
                assert info.reason != "criterion_failed", "a low-weight distractor must never fail-stop the run"
        case "weighted_high_weight_kills_run":
            if info is not None:
                assert info.reason == "criterion_failed", info
                assert info.deciding_criterion_type == "command_executed"
            else:
                assert attempted.line.outcome is Outcome.COMPLETED
        case "decision_budget_exceeded":
            assert info is not None, "five exploratory calls come before the script, so the budget of three runs out"
            assert info.reason == "decision_budget_exceeded", info
            assert info.deciding_criterion_type == "command_executed"
            assert info.gate_threshold == 1.0
        case _:
            pytest.fail(f"no expectation for the fixture {fixture}")
    if info is not None:
        assert attempted.line.outcome is Outcome.STOPPED_EARLY
        assert_the_stop_reached_the_process(session)
