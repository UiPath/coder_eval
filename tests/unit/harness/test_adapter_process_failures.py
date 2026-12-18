"""What `AdapterProcess` does on each of its error paths: the documented outcome, never a raise or a hang.

Each case runs a real child under the base interpreter, because a Windows venv's `python.exe` is a
launcher that keeps its own copy of the child's stdin, so the child's `os.close(0)` would not close
the pipe. The child runs beside an environment whose `kill` raises `EnvError`, as a vanished
container's does, so the paths where the group cannot be signalled run too. A child that closes
its stdin says so on stdout before the case writes to it. Every case kills its child and awaits
`exited` before it returns.
"""

from __future__ import annotations

import asyncio
import json
import logging
import sys
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from typing import cast

import pytest

from coder_eval.env.protocol import EnvError, Environment, Process
from coder_eval.harness.adapter_process import AdapterError, AdapterProcess, LineSink
from coder_eval.schema.records.stream import HarnessSource
from coder_eval_adapter.base import TOOL_CALL


LOGGER = "coder_eval.harness.adapter_process"

CLOSED = "stdin closed"
"""What a child that closed its stdin prints, so a write after it meets a closed pipe."""

CLOSES_STDIN = f"import os, time\nos.close(0)\nprint({CLOSED!r}, flush=True)\ntime.sleep(30)\n"
"""A child that stays alive with its stdin closed."""

SLEEPS = "import time\ntime.sleep(30)\n"

WAIT_SECONDS = 0.1
"""The wait of a kill or a shutdown that cannot end the child: short, because nothing will end it."""

LINE_SECONDS = 10.0
"""How long a case waits for a line the child prints or a log line a task writes; a regression here
hangs, so the bound is loose."""


class KillFails:
    """An environment whose group signal always fails."""

    def __init__(self) -> None:
        self.calls = 0

    async def kill(self, proc: Process) -> None:
        del proc
        self.calls += 1
        raise EnvError("no signal")


def _ignored(src: HarnessSource, text: str) -> None:
    del src, text


@asynccontextmanager
async def _adapter(
    body: str, *, env: KillFails | None = None, idle: LineSink = _ignored
) -> AsyncGenerator[AdapterProcess]:
    child = await asyncio.create_subprocess_exec(
        getattr(sys, "_base_executable", sys.executable),
        "-c",
        body,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    process = AdapterProcess(cast(Environment, env or KillFails()), Process(child), idle)
    try:
        yield process
    finally:
        if child.returncode is None:
            child.kill()
        await _exited(process)


async def _exited(process: AdapterProcess) -> int | None:
    async with asyncio.timeout(LINE_SECONDS):
        return await process.exited


@asynccontextmanager
async def _stdin_closed(*, env: KillFails | None = None) -> AsyncGenerator[AdapterProcess]:
    """An adapter whose child closed its stdin and is still alive."""
    closed = asyncio.Event()

    def idle(src: HarnessSource, text: str) -> None:
        if (src, text) == ("stdout", CLOSED):
            closed.set()

    async with _adapter(CLOSES_STDIN, env=env, idle=idle) as process:
        async with asyncio.timeout(LINE_SECONDS):
            await closed.wait()
        yield process


class _Awaited(logging.Handler):
    """Sets ``seen`` when the logger emits ``message``."""

    def __init__(self, message: str) -> None:
        super().__init__(logging.DEBUG)
        self.message = message
        self.seen = asyncio.Event()

    def emit(self, record: logging.LogRecord) -> None:
        if record.getMessage() == self.message:
            self.seen.set()


async def test_a_send_after_the_exit_raises() -> None:
    async with _adapter("pass") as process:
        await _exited(process)
        with pytest.raises(AdapterError, match=r"^the adapter has exited, so it reads no request$"):
            await process.send({"type": "x"})


async def test_a_send_to_a_closed_stdin_raises() -> None:
    async with _stdin_closed() as process:
        with pytest.raises(AdapterError, match=r"^the adapter's stdin is closed: "):
            await process.send({"type": "x"})


async def test_a_turn_begun_on_an_exited_adapter_has_already_failed() -> None:
    async with _adapter("pass") as process:
        await _exited(process)
        ended = process.begin(turn=1, attempt=1, nonce="n", sink=_ignored, tools=())
        assert ended.done()
        assert isinstance(ended.exception(), AdapterError)


async def test_a_kill_whose_signal_fails_logs_it_and_returns(caplog: pytest.LogCaptureFixture) -> None:
    env = KillFails()
    async with _adapter(SLEEPS, env=env) as process:
        with caplog.at_level(logging.DEBUG, logger=LOGGER):
            await process.kill(WAIT_SECONDS)
        assert "the adapter's group could not be signalled; the sweep and the stop end it" in caplog.messages
        assert (env.calls, process.alive) == (1, True)


async def test_a_shutdown_that_cannot_be_written_kills_the_group(caplog: pytest.LogCaptureFixture) -> None:
    env = KillFails()
    async with _stdin_closed(env=env) as process:
        with caplog.at_level(logging.DEBUG, logger=LOGGER):
            await process.shutdown(WAIT_SECONDS)
        assert "the adapter took no shutdown line; it is killed" in caplog.messages
        assert env.calls == 1


async def test_a_line_the_sink_cannot_store_breaks_the_adapter() -> None:
    def full(src: HarnessSource, text: str) -> None:
        del src, text
        raise RuntimeError("disk full")

    async with _adapter(f"print('hello', flush=True)\n{SLEEPS}", idle=full) as process:
        with pytest.raises(AdapterError):
            async with asyncio.timeout(LINE_SECONDS):
                await process.ready
        assert process.broken == "the adapter's stdout could not be stored: disk full"


async def test_a_tool_result_the_adapter_can_no_longer_read_is_dropped(caplog: pytest.LogCaptureFixture) -> None:
    call = json.dumps({"method": TOOL_CALL, "params": {"call_id": "c1", "name": "absent", "arguments": {}}})
    body = f"import os, time\nos.close(0)\nprint({call!r}, flush=True)\ntime.sleep(30)\n"
    dropped = _Awaited("the adapter ended before the result of tool absent")
    logger = logging.getLogger(LOGGER)
    logger.addHandler(dropped)
    try:
        with caplog.at_level(logging.DEBUG, logger=LOGGER):
            async with _adapter(body) as process:
                process.begin(turn=1, attempt=1, nonce="n", sink=_ignored, tools=())
                async with asyncio.timeout(LINE_SECONDS):
                    await dropped.seen.wait()
                assert (process.alive, process.broken) == (True, None)
    finally:
        logger.removeHandler(dropped)


async def test_an_exit_whose_group_signal_fails_logs_it_and_still_ends(caplog: pytest.LogCaptureFixture) -> None:
    env = KillFails()
    with caplog.at_level(logging.DEBUG, logger=LOGGER):
        async with _adapter("pass", env=env) as process:
            assert await _exited(process) == 0
    assert "the group of the exited adapter could not be signalled; the sweep ends it" in caplog.messages
    assert env.calls == 1
