"""A Windows tree kill whose ``taskkill`` exits non-zero after the leader exited by itself.

The spawn of ``taskkill`` is stubbed, so each case runs on every host.
"""

from __future__ import annotations

import asyncio
import logging
import sys
from collections.abc import AsyncIterator, Mapping

import pytest

from coder_eval.env import host, local
from coder_eval_adapter.spawn import TREE_EXIT_SECONDS
from tests.unit.env.test_local import _Taskkill


NO_INSTANCE = b"ERROR: Reason: There is no running instance of the task."

PIPE_HOLDER = """
import subprocess, sys, time
subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read()"], stdin=sys.stdin, stdout=sys.stdout)
print("held", flush=True)
time.sleep(30)
"""
"""A leader whose child holds its stdout until the leader's stdin closes."""


@pytest.fixture
async def leader() -> AsyncIterator[asyncio.subprocess.Process]:
    proc = await asyncio.create_subprocess_exec(
        sys.executable, "-c", "import time; time.sleep(30)", stdin=asyncio.subprocess.DEVNULL
    )
    try:
        yield proc
    finally:
        if proc.returncode is None:
            proc.kill()
        await proc.wait()


async def test_a_leader_that_exits_after_a_failed_taskkill_counts_as_killed(
    leader: asyncio.subprocess.Process, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A launcher exits by itself once ``taskkill /T`` killed its child; ``taskkill`` then fails on it."""

    async def child_killed(cmd: str | list[str], *, cwd: str | None, env: Mapping[str, str], stdin: int) -> _Taskkill:
        leader.kill()
        return _Taskkill(returncode=255, stderr=NO_INSTANCE)

    monkeypatch.setattr(host, "spawn", child_killed)
    with caplog.at_level(logging.WARNING, logger="coder_eval.env.local"):
        assert await local._taskkill(leader, {}) is True
    assert caplog.records == []


async def test_a_leader_that_outlives_a_failed_taskkill_is_not_killed(
    leader: asyncio.subprocess.Process, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    async def denied(cmd: str | list[str], *, cwd: str | None, env: Mapping[str, str], stdin: int) -> _Taskkill:
        return _Taskkill(returncode=128, stderr=b"ERROR: Access is denied.")

    monkeypatch.setattr(host, "spawn", denied)
    with caplog.at_level(logging.WARNING, logger="coder_eval.env.local"):
        assert await local._taskkill(leader, {}) is False
    assert "Access is denied" in caplog.text


async def test_a_leader_that_outlives_a_failed_taskkill_is_given_up_on_within_the_tree_exit_time(
    leader: asyncio.subprocess.Process, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The caller's kill comes next, so the failed ``taskkill`` must not spend the reap time on a live leader."""

    async def denied(cmd: str | list[str], *, cwd: str | None, env: Mapping[str, str], stdin: int) -> _Taskkill:
        return _Taskkill(returncode=128, stderr=b"ERROR: Access is denied.")

    monkeypatch.setattr(host, "spawn", denied)
    assert await asyncio.wait_for(local._taskkill(leader, {}), 4 * TREE_EXIT_SECONDS) is False


async def test_a_leader_whose_child_still_holds_its_pipe_counts_as_killed_at_its_own_exit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``Process.wait`` waits for every pipe to close; the tree kill waits only for the leader's exit."""
    leader = await asyncio.create_subprocess_exec(
        sys.executable, "-c", PIPE_HOLDER, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE
    )
    try:
        assert leader.stdout is not None
        assert (await leader.stdout.readline()).strip() == b"held"

        async def child_killed(
            cmd: str | list[str], *, cwd: str | None, env: Mapping[str, str], stdin: int
        ) -> _Taskkill:
            leader.kill()
            return _Taskkill(returncode=255, stderr=NO_INSTANCE)

        monkeypatch.setattr(host, "spawn", child_killed)
        assert await asyncio.wait_for(local._taskkill(leader, {}), TREE_EXIT_SECONDS / 2) is True
    finally:
        if leader.returncode is None:
            leader.kill()
        assert leader.stdin is not None
        leader.stdin.close()
        await leader.wait()
