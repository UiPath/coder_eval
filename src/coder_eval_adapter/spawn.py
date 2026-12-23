"""What the host and the adapter process share to start and end a program on either OS.

Windows has no process groups: a group kill there is ``taskkill /T /F`` of the live tree
(ADR 0027#windows-interrupt-kills-tree). A Windows program is found on the child's PATH, and a
batch file takes only arguments ``cmd.exe`` cannot act on (ADR 0027#windows-program-found-on);
`windows_environ` gives a Windows child ``SYSTEMROOT``.
"""

from __future__ import annotations

import os
import shutil
from collections.abc import Mapping, Sequence
from pathlib import PureWindowsPath


POSIX = os.name == "posix"
"""Whether this host has process groups; read at call time, so a test can stub the other arm."""

LINE_LIMIT_BYTES = 64 * 1024 * 1024
"""The longest stdout or stderr line that a reader of a spawned program accepts, 64 MiB.

asyncio's default is 64 KiB, and one harness stream event that carries a whole file exceeds it;
0.12.7 tore a container down that way before it could write its record.
"""

TASKKILL_TIMEOUT_SECONDS = 10
"""How long a ``taskkill`` may take before its caller kills it and waits for it again, for at most this time."""

TREE_EXIT_SECONDS = 0.25
"""How long a leader may take to exit after a ``taskkill`` of its tree exited non-zero.

A launcher ``.exe`` exits by itself once its child is killed, before ``taskkill`` reaches it, so
the wait only covers the event loop's sight of that exit: a few polls of the exit code. A leader that
still lives is the caller's to kill next, and a longer wait only delays that kill."""


def taskkill_argv(pid: int) -> list[str]:
    """``taskkill /T /F`` of ``pid``'s tree, by absolute path, so no PATH or working-directory
    lookup picks another program."""
    system_root = os.environ.get("SYSTEMROOT", r"C:\Windows")
    return [str(PureWindowsPath(system_root, "System32", "taskkill.exe")), "/T", "/F", "/PID", str(pid)]


BATCH_SUFFIXES = (".bat", ".cmd")
CMD_METACHARACTERS = frozenset('&|<>^%!"\r\n')
"""What ``cmd.exe`` acts on inside an argument that `subprocess.list2cmdline` writes into a command line."""


def windows_argv(argv: Sequence[str], path: str | None) -> list[str]:
    """``argv`` with its program found on ``path`` (PATHEXT applies); unchanged when not found.

    ``path`` ``None`` searches this process's own PATH; PATHEXT is always this process's. On Windows
    `shutil.which` looks in this process's working directory before ``path``.
    `CreateProcess` searches the parent's PATH and appends only ``.exe``. A batch file runs under
    ``cmd.exe``, which parses its arguments again (BatBadBut, CVE-2024-27980). A program is a batch
    file by its name with trailing dots and spaces removed, as Windows removes them, and also when
    it is not found, because `CreateProcess` then searches places of its own.

    Raises:
        OSError: the program is a batch file and an argument holds a cmd.exe metacharacter or a
            line break; argument 0 is the program's path as found.
    """
    found = shutil.which(argv[0], path=path)
    program = found or argv[0]
    if program.rstrip(". ").lower().endswith(BATCH_SUFFIXES):
        for index, argument in enumerate([program, *argv[1:]]):
            if CMD_METACHARACTERS.intersection(argument):
                raise OSError(
                    f"{program} is a batch file, and argument {index} holds a cmd.exe metacharacter;"
                    + " install the program's native .exe"
                )
    return list(argv) if found is None else [found, *argv[1:]]


def windows_environ(env: Mapping[str, str]) -> dict[str, str]:
    """``env`` with ``SYSTEMROOT`` added from this process when ``env`` holds none in any letter case.

    Without it a Windows child cannot load its system modules (asyncio's ``_overlapped``, winsock).
    The value is an OS location, not a credential. A caller uses it on its Windows arm only.
    """
    system_root = os.environ.get("SYSTEMROOT")
    if system_root is None or any(name.upper() == "SYSTEMROOT" for name in env):
        return dict(env)
    return {**env, "SYSTEMROOT": system_root}
