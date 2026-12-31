"""`finished`: a cleanup that runs to its end through a cancel of its caller, and `finishing`."""

from __future__ import annotations

import asyncio
import weakref
from collections.abc import Coroutine
from typing import Any


_running: weakref.WeakSet[asyncio.Task[Any]] = weakref.WeakSet()


def finishing() -> bool:
    """Whether a `finished` work is still running, in any task of this process."""
    return any(not task.done() for task in _running)


async def finished[T](work: Coroutine[Any, Any, T]) -> T:
    """Run ``work`` to its end even when the caller is cancelled, then re-raise the cancel; else its result.

    Every cancel of the caller waits for the work (``asyncio.wait`` never cancels it); the cancel
    is then raised once. An exception the work raised is raised when no cancel came, and is the
    cancel's cause when one did. While it runs, `finishing` is true. A third Ctrl-C
    (`cli/interrupts.py`) still ends the work.
    """
    task = asyncio.ensure_future(work)
    _running.add(task)
    task.add_done_callback(_running.discard)
    cancelled = False
    while not task.done():
        try:
            await asyncio.wait({task})
        except asyncio.CancelledError:
            cancelled = True
    if cancelled and not task.cancelled():
        raise asyncio.CancelledError from task.exception()
    return task.result()
