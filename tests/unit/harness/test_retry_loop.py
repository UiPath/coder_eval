"""The runner's retry loop: which delay it waits, that it waits it, and what the line says.

The arithmetic itself is `kernel/retry.py`'s and is pinned there. What this asserts is that the
runner passes the jitter it drew, waits the delay the table returned, and writes the reason the
decision carried onto the next `attempt_started`.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from coder_eval.env.local import LocalEnvironment
from coder_eval.harness.attempt import RunnerBudgets
from coder_eval.harness.runner import TurnRunner
from coder_eval.kernel.retry import retry_delay_s
from coder_eval.schema.inputs.limits import RunLimits
from coder_eval.schema.records.common import AttemptOutcome, ErrorCategory, Outcome
from coder_eval.schema.records.stream import AttemptStarted, HarnessLine, RunnerLine
from tests.unit.harness.conftest import install_fake, runner_for, spec_for
from tests.unit.harness.fake_harness import FakeHarness, SpendAtFinishHarness


BUDGETS = RunnerBudgets(interrupt_seconds=0.5, reap_seconds=0.5)


async def _crash_three_times(env: LocalEnvironment, fake_dir: Path, *, jitter: float) -> list[HarnessLine | RunnerLine]:
    install_fake(fake_dir, "crash")
    lines: list[HarnessLine | RunnerLine] = []
    runner = runner_for(FakeHarness(), env, fake_dir, lines=lines, budgets=BUDGETS, jitter=lambda: jitter)
    await runner.open()
    await runner.run_turn(spec_for(env, fake_dir))
    return lines


async def test_the_delay_is_the_table_s_with_the_injected_jitter(
    env: LocalEnvironment, fake_dir: Path, slept: list[float]
) -> None:
    await _crash_three_times(env, fake_dir, jitter=0.5)
    expected = [retry_delay_s(ErrorCategory.AGENT_CRASH, made, jitter_fraction=0.5) for made in (0, 1)]
    assert slept == expected


async def test_the_sleep_is_awaited_before_the_next_attempt_starts(
    env: LocalEnvironment, fake_dir: Path, slept: list[float]
) -> None:
    lines = await _crash_three_times(env, fake_dir, jitter=0.0)
    started = [line for line in lines if isinstance(line, AttemptStarted)]
    assert [line.delay_s for line in started] == [None, *slept]


async def test_the_attempt_line_names_the_kind_that_was_retried(
    env: LocalEnvironment, fake_dir: Path, slept: list[float]
) -> None:
    lines = await _crash_three_times(env, fake_dir, jitter=0.0)
    started = [line for line in lines if isinstance(line, AttemptStarted)]
    assert started[0].reason is None
    assert all(line.reason is not None and "agent_crash" in line.reason for line in started[1:])


async def test_the_budget_ends_the_loop_after_the_table_s_retries(
    env: LocalEnvironment, fake_dir: Path, slept: list[float]
) -> None:
    lines = await _crash_three_times(env, fake_dir, jitter=0.0)
    assert len([line for line in lines if isinstance(line, AttemptStarted)]) == 3


async def _crash_with_time_left(
    env: LocalEnvironment, fake_dir: Path, monkeypatch: pytest.MonkeyPatch, left: float
) -> tuple[AttemptOutcome, list[HarnessLine | RunnerLine]]:
    """Crash under a task deadline that always leaves ``left`` seconds, whatever the clock says.

    Each attempt keeps the runner's own budgets, so no attempt deadline races the crash.
    """
    monkeypatch.setattr(TurnRunner, "_task_time_left", lambda _: left)
    monkeypatch.setattr(TurnRunner, "_budgets_now", lambda _: BUDGETS)
    install_fake(fake_dir, "crash")
    lines: list[HarnessLine | RunnerLine] = []
    runner = runner_for(FakeHarness(), env, fake_dir, lines=lines, budgets=BUDGETS)
    await runner.open()
    attempted = await runner.run_turn(spec_for(env, fake_dir))
    return attempted.line.outcome, lines


FIRST_BACKOFF = retry_delay_s(ErrorCategory.AGENT_CRASH, 0, jitter_fraction=0.0)


@pytest.mark.parametrize("left", [1.0, FIRST_BACKOFF], ids=["shorter-than-the-backoff", "exactly-the-backoff"])
async def test_a_backoff_that_reaches_the_task_deadline_is_not_slept(
    env: LocalEnvironment, fake_dir: Path, slept: list[float], monkeypatch: pytest.MonkeyPatch, left: float
) -> None:
    outcome, lines = await _crash_with_time_left(env, fake_dir, monkeypatch, left)
    assert outcome is Outcome.CRASHED
    assert slept == []
    assert len([line for line in lines if isinstance(line, AttemptStarted)]) == 1


async def test_a_backoff_the_task_deadline_leaves_room_for_is_slept(
    env: LocalEnvironment, fake_dir: Path, slept: list[float], monkeypatch: pytest.MonkeyPatch
) -> None:
    """5 s fits in the 7 s left; the next backoff, 10 s, does not."""
    outcome, lines = await _crash_with_time_left(env, fake_dir, monkeypatch, 7.0)
    assert outcome is Outcome.CRASHED
    assert slept == [FIRST_BACKOFF]
    assert len([line for line in lines if isinstance(line, AttemptStarted)]) == 2


async def _truncated(env: LocalEnvironment, fake_dir: Path, scenario: str) -> list[HarnessLine | RunnerLine]:
    """A child that exits 0 before the turn end, under a `finish` that adds no `TurnEnded`."""
    install_fake(fake_dir, scenario)
    lines: list[HarnessLine | RunnerLine] = []
    runner = runner_for(FakeHarness(finish_ends_the_turn=False), env, fake_dir, lines=lines, budgets=BUDGETS)
    await runner.open()
    attempted = await runner.run_turn(spec_for(env, fake_dir))
    assert (attempted.line.outcome, attempted.error_kind) == (Outcome.CRASHED, ErrorCategory.AGENT_CRASH)
    return lines


async def test_a_truncated_turn_with_a_tool_call_is_not_retried(
    env: LocalEnvironment, fake_dir: Path, slept: list[float]
) -> None:
    lines = await _truncated(env, fake_dir, "truncated_after_tool")
    assert slept == []
    assert len([line for line in lines if isinstance(line, AttemptStarted)]) == 1


async def test_a_truncated_turn_with_no_tool_call_is_retried(
    env: LocalEnvironment, fake_dir: Path, slept: list[float]
) -> None:
    lines = await _truncated(env, fake_dir, "truncated")
    assert len([line for line in lines if isinstance(line, AttemptStarted)]) == 3


async def _attempts_under(
    env: LocalEnvironment, fake_dir: Path, *, limits: RunLimits, retries: bool = True
) -> list[HarnessLine | RunnerLine]:
    install_fake(fake_dir, "crash")
    lines: list[HarnessLine | RunnerLine] = []
    runner = runner_for(FakeHarness(), env, fake_dir, lines=lines, budgets=BUDGETS, limits=limits, retries=retries)
    await runner.open()
    attempted = await runner.run_turn(spec_for(env, fake_dir))
    assert (attempted.line.outcome, attempted.error_kind) == (Outcome.CRASHED, ErrorCategory.AGENT_CRASH)
    return [line for line in lines if isinstance(line, AttemptStarted)]


@pytest.mark.parametrize(("cap", "attempts"), [(0, 1), (1, 2), (10, 3)])
async def test_the_task_cap_lowers_the_table_s_retries(
    env: LocalEnvironment, fake_dir: Path, slept: list[float], cap: int, attempts: int
) -> None:
    """A crash with no tool call: the cap bounds the retries, and 10 still leaves the table's 2."""
    started = await _attempts_under(env, fake_dir, limits=RunLimits(max_turn_retries=cap))
    assert len(started) == attempts
    assert len(slept) == attempts - 1


async def test_a_crash_whose_closing_facts_latched_a_budget_is_not_retried(
    env: LocalEnvironment, fake_dir: Path, slept: list[float]
) -> None:
    """The flush of the crashed child spends past the budget, so a second attempt would spend after it is gone."""
    install_fake(fake_dir, "crash")
    lines: list[HarnessLine | RunnerLine] = []
    limits = RunLimits(max_output_tokens=1, max_turn_retries=1)
    runner = runner_for(SpendAtFinishHarness(turn_end=None), env, fake_dir, lines=lines, budgets=BUDGETS, limits=limits)
    await runner.open()
    attempted = await runner.run_turn(spec_for(env, fake_dir))
    assert attempted.line.outcome is Outcome.TOKEN_BUDGET
    assert len([line for line in lines if isinstance(line, AttemptStarted)]) == 1
    assert slept == []


async def test_a_runner_without_retries_runs_once_whatever_the_cap(
    env: LocalEnvironment, fake_dir: Path, slept: list[float]
) -> None:
    started = await _attempts_under(env, fake_dir, limits=RunLimits(max_turn_retries=10), retries=False)
    assert len(started) == 1
    assert slept == []
