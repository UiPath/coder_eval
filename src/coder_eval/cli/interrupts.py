"""``run_async``: `asyncio.run` with the Ctrl-C rule of a run that is finishing its cleanups.

The first SIGINT cancels the main task. A later one while a `kernel.cancel.finished` work runs is
ignored once, with one line on stderr. Any other ends the process with `KeyboardInterrupt`.
"""

from __future__ import annotations

import asyncio
import functools
import signal
import threading
from collections.abc import Coroutine
from types import FrameType
from typing import Any

import typer

from coder_eval.kernel.cancel import finishing


FINISHING_NOTICE = "Ctrl-C: finishing the cleanup; press Ctrl-C again to stop now"
"""What the ignored second Ctrl-C prints on stderr."""


def run_async[T](main: Coroutine[Any, Any, T]) -> T:
    """Run ``main`` to its end on a new event loop, under the Ctrl-C rule; off the main thread, or
    when SIGINT is not Python's default handler (ignored, or someone else's), as `asyncio.run` does.

    The previous SIGINT handler is back when this returns.

    Raises:
        KeyboardInterrupt: a Ctrl-C that the rule does not absorb, or a main task that the first
            Ctrl-C cancelled and that ended cancelled (as `asyncio.run` raises it).
    """
    if threading.current_thread() is not threading.main_thread() or (
        signal.getsignal(signal.SIGINT) is not signal.default_int_handler
    ):
        return asyncio.run(main)
    with asyncio.Runner() as runner:
        loop = runner.get_loop()
        running: list[asyncio.Task[Any]] = []
        count = 0
        ignored = False

        async def tracked() -> T:
            task = asyncio.current_task()
            if task is not None:
                running.append(task)
            return await main

        def on_sigint(_signum: int, _frame: FrameType | None) -> None:
            nonlocal count, ignored
            count += 1
            if count == 1 and running and not running[0].done():
                loop.call_soon_threadsafe(running[0].cancel)
                return
            if finishing() and not ignored:
                ignored = True
                loop.call_soon_threadsafe(functools.partial(typer.echo, FINISHING_NOTICE, err=True))
                return
            raise KeyboardInterrupt

        previous = signal.signal(signal.SIGINT, on_sigint)
        try:
            return runner.run(tracked())
        except asyncio.CancelledError:
            if count:
                raise KeyboardInterrupt from None
            raise
        finally:
            signal.signal(signal.SIGINT, previous)
