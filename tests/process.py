"""Process liveness for tests that prove a child is gone.

A killed child stays in the process table as a zombie until its parent (or init) reaps it, and
a zero signal (``os.kill`` with 0) still finds a zombie, so a poll on it races the reap.
"""

from __future__ import annotations

import asyncio

import psutil


def gone(pid: int) -> bool:
    """Whether ``pid`` has exited: it is not in the process table, or it is a zombie."""
    try:
        return psutil.Process(pid).status() == psutil.STATUS_ZOMBIE
    except psutil.NoSuchProcess:
        return True


async def wait_gone(pid: int, seconds: float = 5.0) -> bool:
    """Whether ``pid`` is `gone` within ``seconds``."""
    loop = asyncio.get_running_loop()
    until = loop.time() + seconds
    while loop.time() < until:
        if gone(pid):
            return True
        await asyncio.sleep(0.05)
    return gone(pid)
