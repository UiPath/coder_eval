"""`TurnRunner` with a fake CLI that writes a followed file: what the runner stores, decodes and stops on.

The fake child is a Python script and every environment path is ``/``-joined, so these run on
the Windows job too. A child that writes a followed line waits `FOLLOW_PAUSE_SECONDS` where a
case needs a 0.5 s poll to read between two writes.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Sequence
from pathlib import Path

import pytest

from coder_eval.env.local import LocalEnvironment
from coder_eval.harness.attempt import RunnerBudgets, TurnAttempt
from coder_eval.harness.follow import Follower, FollowSink
from coder_eval.harness.launch import FollowedFile
from coder_eval.harness.runner import TurnRunner
from coder_eval.schema.inputs.limits import RunLimits
from coder_eval.schema.records.common import ErrorCategory, Outcome
from coder_eval.schema.records.stream import (
    AttemptEnded,
    FollowedFileRewritten,
    FollowedFileSilent,
    HarnessLine,
    RunnerLine,
    StallDetected,
)
from coder_eval.testing import assert_followed
from tests.unit.harness.conftest import CountingFollower, install_fake, runner_events, runner_for, spec_for
from tests.unit.harness.fake_harness import FOLLOWED_STREAM, FOLLOWED_USAGE, FollowingHarness, PatientFollowingHarness


BUDGETS = RunnerBudgets(turn_timeout_s=10.0, interrupt_seconds=0.5, reap_seconds=0.5)
"""A turn deadline, so a case whose follower reads nothing ends in a TIMEOUT and not a hang."""


async def _drive(
    env: LocalEnvironment,
    fake_dir: Path,
    scenario: str,
    *,
    harness: FollowingHarness | None = None,
    limits: RunLimits | None = None,
    turns: int = 1,
) -> tuple[TurnRunner, list[HarnessLine | RunnerLine], list[AttemptEnded]]:
    """Install one scenario's child, run ``turns`` turns of one replicate, and hand back what they produced."""
    install_fake(fake_dir, scenario)
    lines: list[HarnessLine | RunnerLine] = []
    runner = runner_for(
        harness or FollowingHarness(), env, fake_dir, lines=lines, budgets=BUDGETS, limits=limits, retries=False
    )
    await runner.open()
    ended = [(await runner.run_turn(spec_for(env, fake_dir))).line for _ in range(turns)]
    return runner, lines, ended


def _followed(lines: Sequence[HarnessLine | RunnerLine]) -> list[HarnessLine]:
    return [line for line in lines if isinstance(line, HarnessLine) and line.src == "follow"]


def _record(**event: object) -> str:
    return json.dumps(event)


async def test_a_followed_record_is_stored_with_its_stream_and_decoded(env: LocalEnvironment, fake_dir: Path) -> None:
    runner, lines, [ended] = await _drive(env, fake_dir, "follow_usage")
    assert ended.outcome is Outcome.COMPLETED
    assert_followed(lines, FOLLOWED_STREAM, [_record(ev="gen_end", id="m1", usage=FOLLOWED_USAGE)])
    assert {line.stream for line in _followed(lines)} == {FOLLOWED_STREAM}
    usage = runner.reducer.snapshot().final_metrics
    assert usage is not None
    assert (usage.total_prompt_tokens, usage.total_completion_tokens) == (70, 30)


async def test_a_torn_line_is_one_stored_line(env: LocalEnvironment, fake_dir: Path) -> None:
    _, lines, [ended] = await _drive(env, fake_dir, "follow_torn")
    assert ended.outcome is Outcome.COMPLETED
    expected = [_record(ev="noise", n="torn"), _record(ev="gen_start"), _record(ev="gen_end", id="m1")]
    assert_followed(lines, FOLLOWED_STREAM, expected)


async def test_a_last_line_with_no_newline_is_stored_before_the_attempt_ends(
    env: LocalEnvironment, fake_dir: Path
) -> None:
    _, lines, [ended] = await _drive(env, fake_dir, "follow_partial_at_exit")
    assert ended.outcome is Outcome.COMPLETED
    assert_followed(lines, FOLLOWED_STREAM, [_record(ev="gen_start"), _record(ev="gen_end", id="m1")])
    last = max(index for index, line in enumerate(lines) if isinstance(line, HarnessLine) and line.src == "follow")
    assert last < next(index for index, line in enumerate(lines) if isinstance(line, AttemptEnded))


async def test_a_rewritten_file_gives_one_event_and_its_appends_still_go_on(
    env: LocalEnvironment, fake_dir: Path
) -> None:
    _, lines, [ended] = await _drive(env, fake_dir, "follow_rewrite")
    assert ended.outcome is Outcome.COMPLETED
    assert [line.stream for line in lines if isinstance(line, FollowedFileRewritten)] == [FOLLOWED_STREAM]
    assert_followed(
        lines, FOLLOWED_STREAM, [_record(ev="noise", n=1), _record(ev="noise", n=2), _record(ev="gen_end", id="m1")]
    )


async def test_a_second_match_is_followed_and_each_line_is_stored_once(env: LocalEnvironment, fake_dir: Path) -> None:
    _, lines, [ended] = await _drive(env, fake_dir, "follow_second_file")
    assert ended.outcome is Outcome.COMPLETED
    expected = [_record(ev="noise", n="a1"), _record(ev="noise", n="b1"), _record(ev="gen_end", id="m1")]
    assert sorted(line.line for line in _followed(lines)) == sorted(expected)
    assert {line.stream for line in _followed(lines)} == {FOLLOWED_STREAM}


async def test_a_second_turn_stores_only_its_own_lines(env: LocalEnvironment, fake_dir: Path) -> None:
    _, lines, ended = await _drive(env, fake_dir, "follow_each_turn", turns=2)
    assert [line.outcome for line in ended] == [Outcome.COMPLETED, Outcome.COMPLETED]
    by_turn = [(line.turn, line.line) for line in _followed(lines)]
    assert by_turn == [(1, _record(ev="gen_end", id="m1")), (2, _record(ev="gen_end", id="m2"))]


async def test_followed_lines_keep_the_stall_watchdog_quiet(env: LocalEnvironment, fake_dir: Path) -> None:
    """Stdout says nothing for 4 s while a generation is open, under a 3 s stall budget."""
    assert PatientFollowingHarness.contract.stall_seconds == 3
    _, lines, [ended] = await _drive(env, fake_dir, "follow_quiet", harness=PatientFollowingHarness())
    assert ended.outcome is Outcome.COMPLETED
    assert not [line for line in lines if isinstance(line, StallDetected)]


def _silent(lines: Sequence[HarnessLine | RunnerLine]) -> list[str]:
    return [line.stream for line in lines if isinstance(line, FollowedFileSilent)]


async def test_a_followed_file_that_stored_nothing_in_a_generation_gives_one_event(
    env: LocalEnvironment, fake_dir: Path
) -> None:
    _, lines, [ended] = await _drive(env, fake_dir, "follow_silent")
    assert ended.outcome is Outcome.COMPLETED
    assert _followed(lines) == []
    assert _silent(lines) == [FOLLOWED_STREAM]


async def test_a_followed_file_that_stored_lines_gives_no_silent_event(env: LocalEnvironment, fake_dir: Path) -> None:
    _, lines, [ended] = await _drive(env, fake_dir, "follow_rewrite")
    assert ended.outcome is Outcome.COMPLETED
    assert _silent(lines) == []


async def test_an_attempt_that_opened_no_generation_gives_no_silent_event(
    env: LocalEnvironment, fake_dir: Path
) -> None:
    _, lines, [ended] = await _drive(env, fake_dir, "follow_silent_no_generation")
    assert ended.outcome is Outcome.COMPLETED
    assert _followed(lines) == []
    assert _silent(lines) == []


async def test_an_attempt_the_runner_killed_gives_no_silent_event(env: LocalEnvironment, fake_dir: Path) -> None:
    """The stall watchdog kills it; a killed attempt's journal can still be behind."""
    _, lines, [ended] = await _drive(env, fake_dir, "follow_silent_hang")
    assert ended.outcome is Outcome.CRASHED
    assert [line for line in lines if isinstance(line, StallDetected)]
    assert _silent(lines) == []


class _GenerationSeen(list[HarnessLine | RunnerLine]):
    """The collected lines, and an event set when the child's ``gen_start`` line is stored."""

    def __init__(self) -> None:
        super().__init__()
        self.generation_open = asyncio.Event()

    def append(self, line: HarnessLine | RunnerLine) -> None:
        super().append(line)
        if isinstance(line, HarnessLine) and line.src == "stdout" and '"gen_start"' in line.line:
            self.generation_open.set()


async def test_an_attempt_cancelled_from_outside_gives_no_silent_event(env: LocalEnvironment, fake_dir: Path) -> None:
    """The shutdown reaps the child of a cancelled attempt, so its journal can still be behind."""
    install_fake(fake_dir, "follow_silent_hang")
    lines = _GenerationSeen()
    runner = runner_for(FollowingHarness(), env, fake_dir, lines=lines, budgets=BUDGETS, retries=False)
    await runner.open()
    turn = asyncio.create_task(runner.run_turn(spec_for(env, fake_dir)))
    await asyncio.wait_for(lines.generation_open.wait(), 10)
    turn.cancel()
    with pytest.raises(asyncio.CancelledError):
        await turn
    assert not [line for line in lines if isinstance(line, StallDetected)], "the cancel, not the watchdog, ended it"
    assert runner_events(lines).count("reap_done") == 1
    assert _silent(lines) == []


async def test_followed_usage_counts_toward_the_token_budget(env: LocalEnvironment, fake_dir: Path) -> None:
    _, lines, [ended] = await _drive(env, fake_dir, "follow_budget", limits=RunLimits(max_output_tokens=10))
    assert ended.outcome is Outcome.TOKEN_BUDGET
    assert "budget_latched" in runner_events(lines)


class _FinalReadOnly(Follower):
    """A follower whose poll never reads, so only the final read after the reap sees a record."""

    async def poll(self, follow: tuple[FollowedFile, ...], sink: FollowSink) -> None:
        del follow, sink
        await asyncio.Event().wait()


async def test_the_shutdown_awaits_a_kill_that_the_final_read_asks_for(
    env: LocalEnvironment, fake_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Read as the shutdown returns: a kill task that nothing awaited has not run yet."""
    real = TurnAttempt._shutdown
    kill_done: list[bool] = []

    async def shutdown(self: TurnAttempt) -> None:
        await real(self)
        kill_done.append(self._kill_task is not None and self._kill_task.done())

    monkeypatch.setattr(TurnAttempt, "_shutdown", shutdown)
    install_fake(fake_dir, "follow_error_at_exit")
    lines: list[HarnessLine | RunnerLine] = []
    runner = runner_for(FollowingHarness(), env, fake_dir, lines=lines, budgets=BUDGETS, retries=False)
    runner._follower = _FinalReadOnly(env, runner._writer)
    await runner.open()
    attempted = await runner.run_turn(spec_for(env, fake_dir))
    assert attempted.line.outcome is Outcome.CRASHED
    assert attempted.line.error == "the followed file says no"
    assert kill_done == [True]
    assert asyncio.all_tasks() == {asyncio.current_task()}
    assert len(_followed(lines)) == 1


async def test_a_launch_that_never_spawned_reads_no_followed_file(env: LocalEnvironment, fake_dir: Path) -> None:
    lines: list[HarnessLine | RunnerLine] = []
    runner = runner_for(FollowingHarness(launch_raises=True), env, fake_dir, lines=lines, retries=False)
    stand_in = CountingFollower(env, runner._writer)
    runner._follower = stand_in
    await runner.open()
    attempted = await runner.run_turn(spec_for(env, fake_dir))
    assert attempted.error_kind is ErrorCategory.AGENT_CONFIG_ERROR
    assert _followed(lines) == []
    assert not [line for line in lines if isinstance(line, FollowedFileRewritten)]
    assert (stand_in.polls, stand_in.reads) == (0, 0)


async def test_a_spawn_that_failed_reads_no_followed_file(env: LocalEnvironment, fake_dir: Path) -> None:
    """No fake is installed, so the spawn of its executable fails before a process exists."""
    lines: list[HarnessLine | RunnerLine] = []
    runner = runner_for(FollowingHarness(), env, fake_dir, lines=lines, retries=False)
    stand_in = CountingFollower(env, runner._writer)
    runner._follower = stand_in
    await runner.open()
    attempted = await runner.run_turn(spec_for(env, fake_dir))
    assert attempted.line.outcome is Outcome.CRASHED
    assert (stand_in.polls, stand_in.reads) == (0, 0)
