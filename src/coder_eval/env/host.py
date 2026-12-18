"""The host's own processes and files: one spawn shape, one completion, one group signal, one tree removal.

Every asynchronous spawn on this host (the local driver, the docker client, the judge) goes
through here, so the interpreter-exit net sees each process it started. `host_cli` is the
synchronous probe of a command-line tool on this host: a harness's CLI at plan, or `uv`.
"""

from __future__ import annotations

import asyncio
import atexit
import contextlib
import functools
import logging
import os
import shutil
import signal
import stat
import subprocess
import time
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from coder_eval.env.protocol import PIPE, SPAWN_FAILED, EnvError, Process, command_text
from coder_eval.kernel.errors import cut_head
from coder_eval.kernel.timing import Clock, elapsed_ms
from coder_eval.schema.records.execution import CommandResult
from coder_eval_adapter.spawn import (
    LINE_LIMIT_BYTES,
    POSIX,
    TASKKILL_TIMEOUT_SECONDS,
    taskkill_argv,
    windows_argv,
    windows_environ,
)


logger = logging.getLogger(__name__)

REAP_SECONDS = 5
"""How long `collect` waits for a timed-out process to exit after ``on_timeout`` killed it."""

RELEASE_TRIES = 50
"""How many times a Windows move is tried while ended processes release their files."""

RELEASE_PAUSE_SECONDS = 0.1
"""The pause between two of those tries, so the tries last about 5 s."""

_VERSION_TIMEOUT_SECONDS = 10

_CHMOD_NOFOLLOW = os.chmod in os.supports_follow_symlinks

_EXTENDED_PREFIX = "\\\\?\\"
_UNC_PREFIX = "\\\\"


_SPAWNED: set[asyncio.subprocess.Process] = set()
"""Every unreaped process this module started, for the interpreter-exit net.

Processes, not group ids: a process group id is released the moment its last member leaves, and
the leader's pid is then free for anything to take — including something that makes itself a
group leader, which recreates the id under a stranger. An unreaped child (a live one, or a
zombie asyncio has not collected) still holds its pid, so its group id is still ours to signal.
Holding the handle is the whole proof of ownership, and it is why nothing here signals a bare
integer that outlived its process. There are three exceptions, and in each the group id is still
held while a child of the leader lives in it: the group kill at a leader's observed exit, on the
`cli` and adapter arms, at most one `EXIT_POLL_SECONDS` after it; the local driver's kill of a
command that timed out, which signals the group even when its leader exited earlier; and the local
driver's kill after an agent command, which signals the group right after its leader is reaped.
When that command left nothing, the group is empty and its id is free, so a stranger takes it
only by becoming a group leader with that exact pid between the reap and the kill (accepted:
tempdir isolation is best effort).
"""


def signal_group(pgid: int, sig: signal.Signals) -> bool:
    """Signal a group we own; ``False`` when it was already gone, or was never ours to signal."""
    if not POSIX:
        return False
    try:
        os.killpg(pgid, sig)  # pyright: ignore[reportAttributeAccessIssue] — `POSIX` guards it
    except (ProcessLookupError, PermissionError):
        return False
    return True


def forget(procs: Iterable[asyncio.subprocess.Process]) -> None:
    """Drop ``procs`` from the interpreter-exit net: they were reaped or swept by their owner."""
    _SPAWNED.difference_update(procs)


def _sweep_at_exit() -> None:
    for proc in list(_SPAWNED):
        if proc.returncode is None:
            if POSIX:
                signal_group(proc.pid, signal.SIGKILL)  # pyright: ignore[reportAttributeAccessIssue] — `POSIX` guards it
            else:
                _taskkill_now(proc.pid)
    _SPAWNED.clear()


def _taskkill_now(pid: int) -> None:
    """``taskkill /T /F`` an unreaped process's tree at interpreter exit; a failure is ignored."""
    with contextlib.suppress(OSError, subprocess.SubprocessError):
        subprocess.run(  # noqa: S603 — a fixed argv; the pid is ours (its handle is unreaped)
            taskkill_argv(pid),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=TASKKILL_TIMEOUT_SECONDS,
            check=False,
        )


atexit.register(_sweep_at_exit)


async def spawn(
    cmd: str | Sequence[str], *, cwd: str | None, env: Mapping[str, str], stdin: int
) -> asyncio.subprocess.Process:
    """The one spawn shape: explicit stdin, own process group, both pipes, a large line limit.

    A ``str`` goes to the platform shell, a sequence is an argv. ``start_new_session`` is what
    makes the child's pid its process group id, so one signal reaches everything it forked. On
    Windows the program is found on ``env``'s PATH (ADR 0010#windows-program-found-on), and the
    child gets ``SYSTEMROOT`` (ADR 0010#windows-child-gets-systemroot).

    Raises:
        EnvError: the command could not be started at all.
    """
    child_env = dict(env) if POSIX else windows_environ(env)
    try:
        if isinstance(cmd, str):
            proc = await asyncio.create_subprocess_shell(
                cmd,
                stdin=stdin,
                stdout=PIPE,
                stderr=PIPE,
                cwd=cwd,
                env=child_env,
                limit=LINE_LIMIT_BYTES,
                start_new_session=POSIX,
            )
        else:
            argv = list(cmd) if POSIX else windows_argv(cmd, env.get("PATH"))
            proc = await asyncio.create_subprocess_exec(
                *argv,
                stdin=stdin,
                stdout=PIPE,
                stderr=PIPE,
                cwd=cwd,
                env=child_env,
                limit=LINE_LIMIT_BYTES,
                start_new_session=POSIX,
            )
    except OSError as exc:
        raise EnvError(f"{SPAWN_FAILED} {cut_head(command_text(cmd), 120)!r}: {exc}") from exc
    _SPAWNED.add(proc)
    return proc


async def collect(
    spawned: Awaitable[Process],
    cmd: str | Sequence[str],
    *,
    clock: Clock | None,
    timeout_seconds: float,
    on_timeout: Callable[[Process], Awaitable[object]],
    raise_unstarted: bool = False,
) -> CommandResult:
    """Await ``spawned``, read both pipes to the end, and answer with a result.

    A spawn that raised `EnvError` is a result with its message, or, with ``raise_unstarted``,
    raises it again; any other error of the spawn, and an error of ``on_timeout``, propagates. A
    cancel leaves the child in the interpreter-exit net. A process still running after
    ``timeout_seconds`` gets the driver's ``on_timeout`` kill, then up to `REAP_SECONDS` to exit.
    A process that has exited leaves the interpreter-exit net. Without a ``clock`` the result has
    no duration.
    """
    started = clock.now() if clock is not None else None

    def took() -> float | None:
        return elapsed_ms(started, clock.now()) if clock is not None and started is not None else None

    try:
        handle = await spawned
    except EnvError as exc:
        if raise_unstarted:
            raise
        return CommandResult(command=command_text(cmd), duration_ms=took(), error=str(exc))
    try:
        out, err = await asyncio.wait_for(handle.proc.communicate(), timeout_seconds)
    except TimeoutError:
        await on_timeout(handle)
        if handle.returncode is None:
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(handle.wait(), REAP_SECONDS)
        return CommandResult(command=command_text(cmd), duration_ms=took(), error=f"timed out after {timeout_seconds}s")
    finally:
        if handle.returncode is not None:
            forget([handle.proc])
    return CommandResult(
        command=command_text(cmd),
        exit_code=handle.returncode,
        stdout=out.decode(errors="replace"),
        stderr=err.decode(errors="replace"),
        duration_ms=took(),
    )


def remove_tree(target: Path, *, warn: bool = True) -> None:
    """``rm -rf``, read-only trees included. Never raises.

    A path that is not there is not an error, and a link or a file is unlinked, never followed.
    A directory goes through `shutil.rmtree`; when an entry fails, its parent directory under
    ``target`` gains ``u+rwx`` on top of its mode, and so does the entry itself when it is a
    directory that could not be opened or removed, ``target`` included; then that one step is
    tried again, once. A file that refused its unlink, ``target`` included, gains ``u+w`` first.
    On Windows a read-only file or directory cannot be deleted. No chmod follows a link. A
    path still there at the end, or one that could not be inspected, is named in a WARNING unless
    ``warn`` is false (the caller has another way to remove it and reports what stays).
    """
    try:
        mode = target.lstat().st_mode
    except (FileNotFoundError, NotADirectoryError):
        return
    except OSError:
        if warn:
            logger.warning("%s could not be removed completely", target)
        return
    if not stat.S_ISDIR(mode):
        _unlink(target)
        if warn and still_there(target):
            logger.warning("%s could not be removed completely", target)
        return
    retried: set[str] = set()

    def open_and_retry(func: Callable[..., object], path: str, _error: BaseException) -> None:
        if path in retried:
            return
        retried.add(path)
        entry = Path(path)
        if entry != target:
            open_to_owner(entry.parent)
        with contextlib.suppress(OSError):
            if func in (os.unlink, os.rmdir):
                _make_writable(entry)
                open_to_owner(entry)
                func(path)
            elif func in (os.lstat, os.open, os.scandir):
                open_to_owner(entry)
                shutil.rmtree(entry, onexc=open_and_retry)

    shutil.rmtree(target, onexc=open_and_retry)
    if warn and still_there(target):
        logger.warning("%s could not be removed completely", target)


def past_sharing[T](operation: Callable[[], T], *, tries: int, pause_seconds: float) -> T:
    """``operation()``, tried again after each `PermissionError` up to ``tries`` tries, ``pause_seconds``
    apart; the last error raises. Windows refuses an open, a replace or a rename while another process
    holds the file."""
    for _ in range(tries - 1):
        with contextlib.suppress(PermissionError):
            return operation()
        time.sleep(pause_seconds)
    return operation()


def copy_tree(source: Path, target: Path, *, ignore: Callable[[str, list[str]], Iterable[str]] | None = None) -> None:
    """Copy a file or a directory's contents, links preserved as links; ``ignore`` is `shutil.copytree`'s."""
    if source.is_dir():
        target.mkdir(parents=True, exist_ok=True)
        shutil.copytree(source, target, symlinks=True, dirs_exist_ok=True, ignore=ignore)
        return
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source, target)


def extended_length(absolute: str) -> str:
    r"""``absolute``, a Windows path, with the ``\\?\`` prefix, so a path past 260 characters works
    without the host's long-path setting.

    A UNC path ``\\server\share\x`` becomes ``\\?\UNC\server\share\x``, and a path that has the
    prefix is returned unchanged. Any other string gets the prefix, unvalidated: the caller passes an
    absolute, normalized path, because Windows does not normalize a prefixed one.
    """
    if absolute.startswith(_EXTENDED_PREFIX):
        return absolute
    if absolute.startswith(_UNC_PREFIX):
        return f"{_EXTENDED_PREFIX}UNC\\{absolute.removeprefix(_UNC_PREFIX)}"
    return _EXTENDED_PREFIX + absolute


def open_to_owner(directory: Path) -> None:
    """Add ``u+rwx`` to ``directory``'s mode; a link or a non-directory is left alone, and a failure is ignored."""
    with contextlib.suppress(OSError):
        mode = directory.lstat().st_mode
        if stat.S_ISDIR(mode):
            directory.chmod(stat.S_IMODE(mode) | stat.S_IRWXU, follow_symlinks=not _CHMOD_NOFOLLOW)


def _unlink(path: Path) -> None:
    """Unlink a file or a link; one that refuses gains ``u+w`` and is tried again, once."""
    try:
        path.unlink(missing_ok=True)
    except OSError:
        _make_writable(path)
        with contextlib.suppress(OSError):
            path.unlink(missing_ok=True)


def _make_writable(path: Path) -> None:
    """Add ``u+w`` to a file's mode when it lacks it, which on Windows clears its read-only
    attribute; a link, a directory or a failure is left alone."""
    with contextlib.suppress(OSError):
        mode = path.lstat().st_mode
        if stat.S_ISREG(mode) and not mode & stat.S_IWUSR:
            path.chmod(stat.S_IMODE(mode) | stat.S_IWUSR, follow_symlinks=not _CHMOD_NOFOLLOW)


def host_inside(path: Path, root: Path) -> bool:
    """Whether ``path``, with its links resolved, is ``root`` or under it (also resolved)."""
    return path.resolve().is_relative_to(root.resolve())


def still_there(path: Path) -> bool:
    """Whether ``path`` is still there: a dangling link and a path the host cannot inspect count."""
    try:
        path.lstat()
    except (FileNotFoundError, NotADirectoryError):
        return False
    except OSError:
        pass
    return True


@dataclass(frozen=True)
class HostCli:
    """A command-line tool as found on this machine."""

    path: str
    version: str | None


@functools.cache
def host_cli(executable: str, timeout: float = _VERSION_TIMEOUT_SECONDS) -> HostCli | None:
    """Find ``executable`` on the path and ask it for its version. Never raises.

    ``version`` is the first line of its output, or ``None`` when it exits non-zero, times out
    or cannot be started — the plan reports what it found, and the run decides what to do.
    """
    found = shutil.which(executable)
    if found is None:
        return None
    try:
        completed = subprocess.run(  # noqa: S603 — an absolute path from shutil.which, no shell
            [found, "--version"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        logger.debug("could not read a version from %s", found, exc_info=exc)
        return HostCli(path=found, version=None)
    if completed.returncode != 0:
        return HostCli(path=found, version=None)
    first = completed.stdout.strip().splitlines()
    return HostCli(path=found, version=first[0] if first else None)
