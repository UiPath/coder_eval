"""The differential gate over a decoder whose `finish` reads the outcome it is closed with.

`test_none_end_to_end.py` replays a `none` turn, and that decoder's `finish` yields nothing at
all, so it cannot notice a runner and a replay that disagree about which outcome `finish` is
called with. `FakeHarness.finish` labels its `TurnEnded` with that outcome, which is what makes
this gate a sensor: the stored trajectory and the one re-derived from the stored bytes must be
the same record, field for field, on a clean turn, on the empty turn the reducer downgrades, on
a turn the child cut short with exit 0 (ADR 0007), on a turn whose tool-call cap kill outlived the
deadline, and on a turn whose closing facts crossed a budget.
"""

from __future__ import annotations

import os
from collections.abc import Callable
from pathlib import Path

import pytest

from coder_eval.env.local import LocalEnvironment
from coder_eval.harness.attempt import AttemptResult, RunnerBudgets
from coder_eval.kernel.attempt_state import TRUNCATED_STREAM_REASON
from coder_eval.schema.inputs.limits import RunLimits
from coder_eval.schema.records.common import Outcome
from coder_eval.schema.records.extension import Requested
from coder_eval.schema.records.stream import HarnessLine, RunnerLine
from coder_eval.testing import replay
from tests.unit.harness.conftest import install_fake, runner_for, spec_for
from tests.unit.harness.fake_harness import FakeHarness, SpendAtFinishHarness


BUDGETS = RunnerBudgets(interrupt_seconds=0.5, reap_seconds=0.5)

DEADLINE_DURING_THE_KILL = RunnerBudgets(turn_timeout_s=0.6, interrupt_seconds=2.0, reap_seconds=2.0)
"""A deadline short enough to fire while the interrupt budget runs on a child ignoring SIGINT."""


async def _gate(
    env: LocalEnvironment,
    fake_dir: Path,
    scenario: str,
    *,
    budgets: RunnerBudgets = BUDGETS,
    limits: RunLimits | None = None,
    make: Callable[[], FakeHarness] = FakeHarness,
) -> tuple[AttemptResult, list[HarnessLine | RunnerLine], tuple[FakeHarness, FakeHarness]]:
    """Run one scenario through a fake ``make`` builds, assert its replay through a second one is the
    trajectory the run stored, and return both fakes."""
    install_fake(fake_dir, scenario)
    lines: list[HarnessLine | RunnerLine] = []
    harness = make()
    runner = runner_for(harness, env, fake_dir, lines=lines, budgets=budgets, limits=limits)
    await runner.open()
    attempted = await runner.run_turn(spec_for(env, fake_dir))
    stored = runner.reducer.snapshot()
    fresh = make()
    rederived = replay([line.model_dump_json() for line in lines], fresh, requested=Requested(model="fake/model"))
    assert rederived.model_dump() == stored.model_dump()
    return attempted, lines, (harness, fresh)


@pytest.mark.usefixtures("instant_backoff")
async def test_a_clean_turn_replays_to_the_trajectory_it_stored(env: LocalEnvironment, fake_dir: Path) -> None:
    await _gate(env, fake_dir, "clean")


@pytest.mark.usefixtures("instant_backoff")
async def test_an_empty_turn_the_reducer_downgraded_replays_to_the_trajectory_it_stored(
    env: LocalEnvironment, fake_dir: Path
) -> None:
    """The one case where the finalize table's outcome and the recorded one differ."""
    await _gate(env, fake_dir, "empty")


@pytest.mark.usefixtures("instant_backoff")
async def test_a_turn_cut_short_by_a_clean_exit_replays_to_the_trajectory_it_stored(
    env: LocalEnvironment, fake_dir: Path
) -> None:
    """`finish` reads ``COMPLETED`` live and the recorded ``CRASHED`` on the replay, and adds nothing either way."""
    attempted, _, (live, replayed) = await _gate(
        env, fake_dir, "truncated", make=lambda: FakeHarness(finish_ends_the_turn=False)
    )
    assert attempted.closed is not None
    assert (attempted.closed.entry.outcome, attempted.closed.error) == (Outcome.CRASHED, TRUNCATED_STREAM_REASON)
    assert len(live.finish_outcomes) == len(replayed.finish_outcomes)
    assert (set(live.finish_outcomes), set(replayed.finish_outcomes)) == ({Outcome.COMPLETED}, {Outcome.CRASHED})


@pytest.mark.skipif(
    os.name == "nt",
    reason="the kill outlives the deadline only while the child ignores SIGINT; on Windows the stop is a tree"
    + " kill (ADR 0027#windows-interrupt-kills-tree)",
)
@pytest.mark.usefixtures("instant_backoff")
async def test_a_tool_call_cap_whose_kill_outlived_the_deadline_replays_to_the_trajectory_it_stored(
    env: LocalEnvironment, fake_dir: Path
) -> None:
    """The cap latches, its kill outlives the deadline, and `attempt_ended` names TOOL_CALL_CAP.

    The child resolves one call and then ignores SIGINT, so the deadline expires while the
    interrupt budget runs; the kill keeps the outcome that asked for it (ADR 0007#deadline-runner-state-not).
    """
    attempted, lines, _ = await _gate(
        env,
        fake_dir,
        "tool_then_ignore_sigint",
        budgets=DEADLINE_DURING_THE_KILL,
        limits=RunLimits(max_tool_calls=1),
    )
    assert attempted.closed is not None
    entry = attempted.closed.entry
    assert (entry.outcome, entry.hit_tool_call_cap) == (Outcome.TOOL_CALL_CAP, True)
    assert attempted.line.outcome is Outcome.TOOL_CALL_CAP
    events = [line.event for line in lines if not isinstance(line, HarnessLine)]
    assert "stop_requested" in events
    assert "deadline_expired" not in events


@pytest.mark.usefixtures("instant_backoff")
async def test_a_turn_the_closing_facts_stopped_replays_to_the_trajectory_it_stored(
    env: LocalEnvironment, fake_dir: Path
) -> None:
    """`finish` books the spend that crosses the budget, so it was told the outcome from before the
    latch; the replay reads that outcome from ``finish_outcome`` and labels the turn end the same way."""
    attempted, _, (live, replayed) = await _gate(
        env,
        fake_dir,
        "open_generation",
        limits=RunLimits(max_output_tokens=1),
        make=lambda: SpendAtFinishHarness(turn_end="labelled"),
    )
    assert attempted.line.outcome is Outcome.TOKEN_BUDGET
    assert attempted.line.finish_outcome is Outcome.COMPLETED
    assert live.finish_outcomes == replayed.finish_outcomes == [Outcome.COMPLETED]


@pytest.mark.usefixtures("instant_backoff")
@pytest.mark.parametrize(
    ("limits", "outcome"),
    [(RunLimits(max_tool_calls=1), Outcome.TOOL_CALL_CAP), (RunLimits(max_output_tokens=1), Outcome.TOKEN_BUDGET)],
    ids=["tool-call-cap", "token-budget"],
)
async def test_a_turn_the_runner_stopped_replays_to_the_trajectory_it_stored(
    env: LocalEnvironment, fake_dir: Path, limits: RunLimits, outcome: Outcome
) -> None:
    """The runner's own stop ends the attempt, so `finish` gets that stop's outcome on both sides."""
    attempted, _, (live, replayed) = await _gate(env, fake_dir, "two_tools", limits=limits)
    assert attempted.line.outcome is outcome
    assert live.finish_outcomes == replayed.finish_outcomes == [outcome]
