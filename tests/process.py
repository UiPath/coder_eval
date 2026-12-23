"""Process liveness for tests that prove a child is gone.

A killed child stays in the process table as a zombie until its parent (or init) reaps it, and
a zero signal (``os.kill`` with 0) still finds a zombie, so a poll on it races the reap.
"""

from __future__ import annotations

import psutil


def gone(pid: int) -> bool:
    """Whether ``pid`` has exited: it is not in the process table, or it is a zombie."""
    try:
        return psutil.Process(pid).status() == psutil.STATUS_ZOMBIE
    except psutil.NoSuchProcess:
        return True
