"""What the runner does when the environment itself fails on the way down.

A container that vanishes mid-turn makes `is_alive`, `interrupt_then_reap` or the sweep raise.
None of that may end the turn as an exception and none of it may leave the
runner waiting on a child nobody will signal: the turn finalizes, the failure is logged, and the
last-resort reap still runs.
"""

from __future__ import annotations

import logging
import time
from pathlib import Path

import pytest

from coder_eval.env.local import LocalEnvironment
from coder_eval.env.protocol import EnvError, Process, SweepReport
from coder_eval.harness.attempt import RunnerBudgets, TurnAttempt
from coder_eval.kernel.cancel import finishing
from coder_eval.schema.records.common import Outcome
from coder_eval.schema.records.stream import HarnessLine, RunnerLine
from tests.unit.harness.conftest import env_spec, events, install_fake, runner_for, spec_for
from tests.unit.harness.fake_harness import FakeHarness


BUDGETS = RunnerBudgets(1.0, 0.5, 0.5)
"""A one-second deadline and short kill budgets: the kill happens, and then it fails."""

TURN_CEILING_SECONDS = 30.0
"""What a turn whose kill failed may still take. A regression here hangs, so the bound is loose."""


class VanishingEnvironment(LocalEnvironment):
    """A local environment whose container is gone for exactly one `is_alive` call."""

    def __init__(self, spec_: object, *, fails_at: int) -> None:
        super().__init__(spec_)  # type: ignore[arg-type]
        self.fails_at = fails_at
        self.asked = 0

    async def is_alive(self, proc: Process) -> bool:
        self.asked += 1
        if self.asked == self.fails_at:
            raise EnvError("the container this process ran in is gone")
        return await super().is_alive(proc)


class UnsweepableEnvironment(LocalEnvironment):
    """A local environment whose first sweep did not run, as a vanished container's does."""

    def __init__(self, spec_: object) -> None:
        super().__init__(spec_)  # type: ignore[arg-type]
        self.swept = 0

    async def sweep(self) -> SweepReport:
        self.swept += 1
        if self.swept == 1:
            raise EnvError("could not sweep the container: No such container")
        return await super().sweep()


async def _run(environment: LocalEnvironment, fake_dir: Path, scenario: str, *, budgets: RunnerBudgets = BUDGETS):
    install_fake(fake_dir, scenario)
    lines: list[HarnessLine | RunnerLine] = []
    runner = runner_for(FakeHarness(), environment, fake_dir, lines=lines, budgets=budgets)
    await runner.open()
    attempted = await runner.run_turn(spec_for(environment, fake_dir))
    return lines, attempted


async def test_a_kill_that_raises_still_ends_the_turn_and_reaps_the_child(
    tmp_path: Path, fake_dir: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """The deadline's kill dies on a vanished container: the turn still finalizes, once."""
    environment = VanishingEnvironment(env_spec(tmp_path), fails_at=2)
    await environment.start()
    started = time.monotonic()
    try:
        with caplog.at_level(logging.ERROR, logger="coder_eval.harness.attempt"):
            lines, attempted = await _run(environment, fake_dir, "hang")
        elapsed = time.monotonic() - started
        assert attempted.line.outcome is Outcome.TIMEOUT
        assert elapsed < TURN_CEILING_SECONDS
        assert events(lines).count("interrupt_sent") == 2, "the kill tried, and the shutdown tried again"
        assert events(lines).count("reap_done") == 1, "only the reap that ended the child reports one"
        assert events(lines)[-3:] == ["reap_done", "process_exited", "attempt_ended"]
        exited = [line for line in lines if getattr(line, "event", "") == "process_exited"]
        assert [getattr(line, "deliberate", None) for line in exited] == [True]
        assert (await environment.sweep()).count == 0
        assert [record.levelname for record in caplog.records] == ["ERROR"]
    finally:
        await environment.stop()


async def test_a_shutdown_whose_environment_refuses_never_raises(
    tmp_path: Path, fake_dir: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """A clean turn whose last-resort liveness check raises is still a completed turn."""
    environment = VanishingEnvironment(env_spec(tmp_path), fails_at=1)
    await environment.start()
    try:
        with caplog.at_level(logging.ERROR, logger="coder_eval.harness.attempt"):
            lines, attempted = await _run(environment, fake_dir, "clean", budgets=RunnerBudgets(None, 0.5, 0.5))
        assert attempted.line.outcome is Outcome.COMPLETED
        assert events(lines)[-1] == "attempt_ended"
        assert [record.levelname for record in caplog.records] == ["ERROR"]
    finally:
        await environment.stop()


async def test_a_reap_whose_sweep_raises_still_writes_reap_done_and_finalizes(tmp_path: Path, fake_dir: Path) -> None:
    environment = UnsweepableEnvironment(env_spec(tmp_path))
    await environment.start()
    try:
        lines, attempted = await _run(environment, fake_dir, "hang")
        assert attempted.line.outcome is Outcome.TIMEOUT
        assert environment.swept == 1
        reaped = [line for line in lines if getattr(line, "event", "") == "reap_done"]
        assert [getattr(line, "swept_pids", None) for line in reaped] == [0]
        assert events(lines)[-3:] == ["reap_done", "process_exited", "attempt_ended"]
    finally:
        await environment.stop()


async def test_the_shutdown_runs_as_a_finished_cleanup(
    tmp_path: Path, fake_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A second Ctrl-C during the kill and the reap waits for them, as it waits for a finalize."""
    seen: list[bool] = []
    real = TurnAttempt._shutdown  # pyright: ignore[reportPrivateUsage]

    async def watched(self: TurnAttempt) -> None:
        seen.append(finishing())
        await real(self)

    monkeypatch.setattr(TurnAttempt, "_shutdown", watched)
    environment = LocalEnvironment(env_spec(tmp_path))
    await environment.start()
    try:
        _, attempted = await _run(environment, fake_dir, "clean", budgets=RunnerBudgets(None, 0.5, 0.5))
        assert attempted.line.outcome is Outcome.COMPLETED
        assert seen == [True]
    finally:
        await environment.stop()
