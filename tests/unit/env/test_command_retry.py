"""`retry_command`: how many times a build command runs, how long it waits, and what it logs.

Every case scripts the command results and makes the wait instant (the `slept` fixture), so the
suite proves the count, the delays and the cleanup order without a network or a real sleep.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Sequence

import pytest

from coder_eval.env.command_retry import retry_command
from coder_eval.kernel.retry import CLONE_RETRY, INSTALL_RETRY, backoff_delay_s
from coder_eval.schema.records.execution import CommandResult


OK = CommandResult(command="x", exit_code=0)
FAILED = CommandResult(command="x", exit_code=1, stderr="could not resolve host")
TIMED_OUT = CommandResult(command="x", error="timed out after 60s")


class Script:
    """A command that answers from a list and records each call in a shared log."""

    def __init__(self, answers: Sequence[CommandResult], log: list[str] | None = None) -> None:
        self._answers = list(answers)
        self.log = log if log is not None else []

    async def __call__(self) -> CommandResult:
        self.log.append("run")
        return self._answers.pop(0)


def _no_jitter() -> float:
    return 0.0


async def test_a_success_on_the_first_call_makes_no_sleep(slept: list[float]) -> None:
    run = Script([OK])
    assert await retry_command(run, policy=INSTALL_RETRY, what="uv pip install six") == OK
    assert (run.log, slept) == (["run"], [])


async def test_fail_fail_succeed_returns_the_success_after_two_backoff_sleeps(slept: list[float]) -> None:
    run = Script([FAILED, FAILED, OK])
    result = await retry_command(run, policy=CLONE_RETRY, what="git clone", jitter=_no_jitter)
    assert result == OK
    assert slept == [backoff_delay_s(CLONE_RETRY, made, jitter_fraction=0.0) for made in (0, 1)]


async def test_a_command_that_always_fails_returns_the_last_failure_after_every_retry(slept: list[float]) -> None:
    last = CommandResult(command="x", exit_code=2, stderr="the last one")
    run = Script([FAILED, FAILED, last])
    assert await retry_command(run, policy=INSTALL_RETRY, what="docker pull x", jitter=_no_jitter) == last
    assert len(run.log) == INSTALL_RETRY.max_retries + 1
    assert slept == [5.0, 10.0]


async def test_a_result_that_is_not_retryable_stops_at_once(slept: list[float]) -> None:
    run = Script([FAILED])
    result = await retry_command(run, policy=CLONE_RETRY, what="bun add x", retryable=lambda _: False)
    assert result == FAILED
    assert (run.log, slept) == (["run"], [])


async def test_before_retry_is_awaited_once_per_retry_before_each_sleep(slept: list[float]) -> None:
    log: list[str] = []
    run = Script([FAILED, FAILED, OK], log)

    async def cleaned() -> None:
        log.append(f"clean after {len(slept)} sleeps")

    await retry_command(run, policy=CLONE_RETRY, what="git clone", before_retry=cleaned, jitter=_no_jitter)
    assert log == ["run", "clean after 0 sleeps", "run", "clean after 1 sleeps", "run"]


async def test_a_timeout_is_retried(slept: list[float]) -> None:
    """A timeout has no exit code, and ``None != 0``."""
    run = Script([TIMED_OUT, OK])
    assert await retry_command(run, policy=INSTALL_RETRY, what="uv pip install six", jitter=_no_jitter) == OK
    assert slept == [5.0]


async def test_the_jitter_the_caller_drew_is_added(slept: list[float]) -> None:
    run = Script([FAILED, OK])
    await retry_command(run, policy=INSTALL_RETRY, what="uv pip install six", jitter=lambda: 0.5)
    assert slept == [backoff_delay_s(INSTALL_RETRY, 0, jitter_fraction=0.5)]
    assert slept[0] > 5.0


async def test_a_cancel_during_the_backoff_propagates_and_runs_nothing_more(monkeypatch: pytest.MonkeyPatch) -> None:
    async def cancelled(delay: float, *args: object, **kwargs: object) -> None:
        raise asyncio.CancelledError

    monkeypatch.setattr(asyncio, "sleep", cancelled)
    command = Script([FAILED, OK])
    with pytest.raises(asyncio.CancelledError):
        await retry_command(command, policy=INSTALL_RETRY, what="x", jitter=_no_jitter)
    assert command.log == ["run"]


async def test_one_warning_is_logged_per_retry(slept: list[float], caplog: pytest.LogCaptureFixture) -> None:
    run = Script([FAILED, TIMED_OUT, OK])
    with caplog.at_level(logging.WARNING, logger="coder_eval.env.command_retry"):
        await retry_command(run, policy=CLONE_RETRY, what="git clone 'u'", jitter=_no_jitter)
    messages = [record.getMessage() for record in caplog.records]
    assert messages == [
        "git clone 'u' failed (exit 1: could not resolve host); retry 1 of 3 in 10.0s",
        "git clone 'u' failed (timed out after 60s); retry 2 of 3 in 20.0s",
    ]
    assert all(record.levelno == logging.WARNING for record in caplog.records)
