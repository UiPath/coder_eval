"""The differential gate over a decoder whose `finish` reads the outcome it is closed with.

`test_none_end_to_end.py` replays a `none` turn, and that decoder's `finish` yields nothing at
all, so it cannot notice a runner and a replay that disagree about which outcome `finish` is
called with. `FakeHarness.finish` labels its `TurnEnded` with that outcome, which is what makes
this gate a sensor: the stored trajectory and the one re-derived from the stored bytes must be
the same record, field for field, on a clean turn, on the empty turn the reducer downgrades, on
a turn the child cut short with exit 0 (ADR 0007), and on a turn whose tool-call cap the deadline
outranked.
"""

from __future__ import annotations

import os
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
from tests.unit.harness.fake_harness import FakeHarness


BUDGETS = RunnerBudgets(interrupt_seconds=0.5, reap_seconds=0.5)

OUTRANKED = RunnerBudgets(turn_timeout_s=0.6, interrupt_seconds=2.0, reap_seconds=2.0)
"""A deadline short enough to fire while the interrupt budget runs on a child ignoring SIGINT."""


async def _gate(
    env: LocalEnvironment,
    fake_dir: Path,
    scenario: str,
    *,
    budgets: RunnerBudgets = BUDGETS,
    limits: RunLimits | None = None,
    finish_ends_the_turn: bool = True,
) -> tuple[AttemptResult, list[HarnessLine | RunnerLine], tuple[FakeHarness, FakeHarness]]:
    """Run one scenario, assert its replay is the trajectory the run stored, and return both fakes."""
    install_fake(fake_dir, scenario)
    lines: list[HarnessLine | RunnerLine] = []
    harness = FakeHarness(finish_ends_the_turn=finish_ends_the_turn)
    runner = runner_for(harness, env, fake_dir, lines=lines, budgets=budgets, limits=limits)
    await runner.open()
    attempted = await runner.run_turn(spec_for(env, fake_dir))
    stored = runner.reducer.snapshot()
    fresh = FakeHarness(finish_ends_the_turn=finish_ends_the_turn)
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
    attempted, _, (live, replayed) = await _gate(env, fake_dir, "truncated", finish_ends_the_turn=False)
    assert attempted.closed is not None
    assert (attempted.closed.entry.outcome, attempted.closed.error) == (Outcome.CRASHED, TRUNCATED_STREAM_REASON)
    assert len(live.finish_outcomes) == len(replayed.finish_outcomes)
    assert (set(live.finish_outcomes), set(replayed.finish_outcomes)) == ({Outcome.COMPLETED}, {Outcome.CRASHED})


@pytest.mark.skipif(
    os.name == "nt",
    reason="the deadline outranks the cap only while the child ignores SIGINT; on Windows the stop is a tree"
    + " kill (ADR 0007#windows-interrupt-kills-tree)",
)
@pytest.mark.usefixtures("instant_backoff")
async def test_a_tool_call_cap_the_deadline_outranked_replays_to_the_trajectory_it_stored(
    env: LocalEnvironment, fake_dir: Path
) -> None:
    """The cap latches, the deadline outranks it, and `attempt_ended` therefore names TIMEOUT.

    The child resolves one call and then ignores SIGINT, so the deadline fires while the
    interrupt budget runs and the finalize table answers ``timeout``. ``hit_tool_call_cap`` is
    then readable only from the ``stop_requested`` line the runner wrote.
    """
    attempted, lines, _ = await _gate(
        env,
        fake_dir,
        "tool_then_ignore_sigint",
        budgets=OUTRANKED,
        limits=RunLimits(max_tool_calls=1),
    )
    assert attempted.closed is not None
    entry = attempted.closed.entry
    assert (entry.outcome, entry.hit_tool_call_cap) == (Outcome.TIMEOUT, True)
    assert attempted.line.outcome is Outcome.TIMEOUT, "the deadline outranks the latched cap on attempt_ended"
    assert "stop_requested" in [line.event for line in lines if not isinstance(line, HarnessLine)]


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
