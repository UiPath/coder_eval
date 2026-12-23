"""What every kill path shares: the hooks it reports to, the signal names it records, the sweep,
and the guard that stops the wait for a drive that a kill did not end.

The cli arm and the session arm both report through `KillHooks`, so the runner writes every line
of a kill. `reap_signal` reads which signal ended a reaped child from its exit code, and
`kill_path_sweep` counts what the environment still had to kill, logging a sweep that failed.
`until_abandoned` stops the wait `KILL_GRACE_SECONDS` after a kill that did not end the drive,
and `settle` awaits one of the runner's own tasks, whatever it did.
"""

from __future__ import annotations

import asyncio
import logging
import signal
from collections.abc import Callable, Coroutine
from typing import Any, Protocol

from coder_eval.env import host
from coder_eval.env.protocol import Environment
from coder_eval.schema.records.stream import HarnessSource


logger = logging.getLogger(__name__)

SIGINT_NAME = "SIGINT"
SIGKILL_NAME = "SIGKILL"

DRAIN_SECONDS = 2.0
"""How long one pipe's drain may finish on its own after the child is gone."""

STDERR_TAIL_LINES = 20
"""How many stderr lines a crash or an exit message carries."""

KILL_GRACE_SECONDS = 2.0
"""What a drive gets after the kill before the runner stops waiting on it."""

type Killer = Callable[[], Coroutine[Any, Any, None]]
"""The attempt's own one-per-attempt kill, which the abandon guard awaits before it gives up."""

_CONTAINER_SIGKILL = 9
"""SIGKILL of the Linux process in a container; a ``docker exec`` client reports ``128 + 9`` for
it on any host."""


def _killed_codes() -> frozenset[int]:
    """What a SIGKILLed child reports: ``128 + 9`` from the ``docker exec`` client and, on a
    POSIX host, the negative signal of a local process. A Windows child ended by
    ``TerminateProcess`` reports an exit code, from which no signal can be read."""
    container = 128 + _CONTAINER_SIGKILL
    return frozenset({container, -signal.SIGKILL}) if host.POSIX else frozenset({container})  # pyright: ignore[reportAttributeAccessIssue] — `POSIX` guards it


def reap_signal(exit_code: int | None) -> str:
    """Which signal ended the child, read from the code the reap collected.

    The interrupt budget runs first and the kill always follows it, so a child that took the
    interrupt reports its own exit and only a child that ignored it carries a kill: ``-SIGKILL``
    locally on a POSIX host, ``137`` under docker.
    """
    return SIGKILL_NAME if exit_code in _killed_codes() else SIGINT_NAME


async def kill_path_sweep(env: Environment) -> int:
    """What the environment still had to kill. A sweep that failed is logged and counts nothing."""
    try:
        return (await env.sweep()).count
    except Exception:
        logger.exception("the sweep failed on the kill path; the turn still finalizes")
        return 0


class KillHooks(Protocol):
    """What a kill path tells the attempt that owns it, so the runner writes every line."""

    def line(self, src: HarnessSource, text: str) -> None:
        """One raw line, before anything parses it (arch#rule-raw-stream-truth)."""
        ...

    def spawned(self, pid: int | None) -> None:
        """The child's in-environment pid, once it is known."""
        ...

    def interrupt_sent(self, signal: str) -> None:
        """A signal or a stop the kill sent on the way down."""
        ...

    def reap_done(self, signal: str, exit_code: int | None, swept_pids: int) -> None:
        """The child is gone: what ended it, its exit code and what the sweep still found."""
        ...


async def until_abandoned(ending: asyncio.Future[Any], *, killing: asyncio.Event, kill: Killer) -> None:
    """Await what ends the turn, unless the kill came and went without ending it.

    A kill that did not land leaves nothing the runner can signal again, and an unbounded wait
    would hold the replicate open for ever. Every drive arm passes through here: the child of a
    `cli` launch, and the turn and the `after` step of an adapter one. Only this function reads
    ``abandoned``, which is what tells its own cancel of ``ending`` apart from somebody else's.
    """
    abandoned = False

    async def abandon() -> None:
        nonlocal abandoned
        await killing.wait()
        await kill()
        await asyncio.wait([ending], timeout=KILL_GRACE_SECONDS)
        if ending.done():
            return
        abandoned = True
        logger.warning("the kill did not end what it was for: the runner stops waiting and finalizes the turn")
        ending.cancel()

    guard = asyncio.create_task(abandon())
    try:
        await ending
    except asyncio.CancelledError:
        if not abandoned:
            raise
    finally:
        guard.cancel()
        ending.cancel()
        await settle(guard)


async def settle_all(tasks: list[asyncio.Task[None]]) -> None:
    """Cancel every task the attempt started, await each, and forget them all."""
    for task in tasks:
        task.cancel()
    for task in tasks:
        await settle(task)
    tasks.clear()


async def settle(task: asyncio.Task[None]) -> None:
    """Await one of the runner's own tasks, whatever it did. Its failure never ends the turn."""
    try:
        await task
    except asyncio.CancelledError:
        if not task.cancelled():
            raise
    except Exception:
        logger.exception("a runner task failed; the turn still finalizes")
