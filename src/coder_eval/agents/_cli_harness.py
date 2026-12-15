"""Constants and helpers shared by the subprocess CLI harnesses (Pi, OpenCode, Grok Build).

``kill_descendants`` is used by Grok Build only so far.

Rationale: .claude/notes/agents.md § Reaping the CLI harnesses
"""

from __future__ import annotations

import contextlib
import functools
import logging
import os
import shutil
import signal
import subprocess
from pathlib import Path
from typing import Literal, Protocol

from coder_eval.streaming.events import ToolEndStatus


logger = logging.getLogger(__name__)

# Grace period between SIGTERM and SIGKILL when tearing down the CLI subprocess.
# Doubles as the post-EOF exit grace in _settle_turn when no turn deadline is set.
TERM_GRACE_SECONDS = 5.0

# Resolved dynamically: SIGKILL does not exist on Windows, where the process-group
# sweep is a no-op and the direct-pid kill falls back to SIGTERM.
SIGKILL: signal.Signals = getattr(signal, "SIGKILL", signal.SIGTERM)

# How long to keep draining stdout/stderr after the CLI has been reaped: a CLI may
# leave an inherited pipe open, so every post-exit read is bounded.
DRAIN_SECONDS = 2.0

# ToolEndStatus -> CommandTelemetry.result_status (the persisted tri-state).
RESULT_STATUS: dict[ToolEndStatus, Literal["success", "error", "unknown"]] = {
    ToolEndStatus.OK: "success",
    ToolEndStatus.ERROR: "error",
    ToolEndStatus.PERMISSION_DENIED: "error",
    ToolEndStatus.UNRESOLVED: "unknown",
}


class TokenShapeWarning(Protocol):
    """A ``%``-style warning sink: ``warn("count %r", value)``."""

    def __call__(self, message: str, /, *args: object) -> None:
        """Log ``message % args``."""


def coerce_token_count(value: object, warn: TokenShapeWarning) -> int:
    """Coerce one stream-supplied token count; count a non-number as 0.

    ``None`` is a legitimately absent bucket and is silent. A bool is never a token
    count (``int(True) == 1``). Any other unparseable or non-finite value is schema
    drift: ``warn`` is called with a ``%``-style message and its arguments.

    Rationale: .claude/notes/agents.md § Why token-shape drift warns instead of raising
    """
    if value is None:
        return 0
    if isinstance(value, bool) or not isinstance(value, int | float | str):
        warn("token count had unexpected type %s (%r); counted as 0", type(value).__name__, value)
        return 0
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        warn("token count %r was not parseable as an int; counted as 0", value)
        return 0


# Bounds the freeze loop in kill_descendants: each round stops the processes forked
# since the previous snapshot, so a fork bomb cannot keep it spinning.
_FREEZE_ROUNDS = 5
_PS_TIMEOUT_SECONDS = 5.0


def kill_descendants(root_pid: int) -> None:
    """SIGKILL every live descendant of ``root_pid``, and every process group they are in.

    ``root_pid`` and its own group are spared (a descendant in that group is killed by
    pid), so the caller can still give the CLI a graceful SIGTERM. The tree is frozen with
    SIGSTOP before anything is killed, so no descendant is orphaned (reparented away
    from the root) between the snapshot and the kill. Call it while the root is ALIVE:
    once the root exits, its children are reparented and no longer traceable. POSIX
    only; a no-op elsewhere. Synchronous, so it is safe from a watchdog thread and from
    a ``finally`` that a cancellation is unwinding.

    Rationale: .claude/notes/agents.md § Reaping the CLI harnesses
    """
    if os.name != "posix":
        return
    spared = {os.getpid(), root_pid, 1}
    groups: dict[int, int] = {}
    for _ in range(_FREEZE_ROUNDS):
        table = _process_table()
        if not table:
            _warn_unreadable_table()
            return
        fresh = {pid: table[pid][1] for pid in _descendants(root_pid, table) if pid not in spared | groups.keys()}
        if not fresh:
            break
        for pid in fresh:
            _signal_pid(pid, signal.SIGSTOP)
        groups.update(fresh)
    for pgid in set(groups.values()) - {os.getpgrp(), root_pid, 1}:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(pgid, SIGKILL)
    for pid in groups:
        _signal_pid(pid, SIGKILL)


@functools.cache
def _warn_unreadable_table() -> None:
    """Warn once per process: an unreadable table means tool shells can outlive the CLI."""
    logger.warning(
        "Cannot read the process table (no /proc, and `ps` is missing or failed): tool shells a CLI "
        + "harness started in their own session are not reaped and can outlive the CLI."
    )


def _signal_pid(pid: int, sig: int) -> None:
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.kill(pid, sig)


def _descendants(root_pid: int, table: dict[int, tuple[int, int]]) -> set[int]:
    children: dict[int, list[int]] = {}
    for pid, (ppid, _pgid) in table.items():
        children.setdefault(ppid, []).append(pid)
    found: set[int] = set()
    stack = [root_pid]
    while stack:
        for child in children.get(stack.pop(), ()):
            if child not in found:
                found.add(child)
                stack.append(child)
    return found


def _process_table() -> dict[int, tuple[int, int]]:
    """``pid -> (ppid, pgid)`` for every visible process: ``/proc`` on Linux, ``ps`` elsewhere."""
    proc_root = Path("/proc")
    if (proc_root / "self" / "stat").is_file():
        return _proc_table(proc_root)
    return _ps_table()


def _proc_table(proc_root: Path) -> dict[int, tuple[int, int]]:
    table: dict[int, tuple[int, int]] = {}
    for entry in proc_root.iterdir():
        if not entry.name.isdigit():
            continue
        try:
            stat = (entry / "stat").read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        # The comm field may hold spaces or parens; the fixed fields start after the LAST ')'.
        fields = stat[stat.rfind(")") + 2 :].split()
        with contextlib.suppress(IndexError, ValueError):
            table[int(entry.name)] = (int(fields[1]), int(fields[2]))
    return table


def _ps_table() -> dict[int, tuple[int, int]]:
    ps = shutil.which("ps")
    if ps is None:
        return {}
    try:
        out = subprocess.run(  # nosec B603 - fixed argv, absolute path, no shell
            [ps, "-A", "-o", "pid=,ppid=,pgid="],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=_PS_TIMEOUT_SECONDS,
            check=False,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return {}
    table: dict[int, tuple[int, int]] = {}
    for line in out.splitlines():
        parts = line.split()
        if len(parts) == 3 and all(p.isdigit() for p in parts):
            table[int(parts[0])] = (int(parts[1]), int(parts[2]))
    return table
