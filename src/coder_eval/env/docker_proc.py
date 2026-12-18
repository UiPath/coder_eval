"""The `docker` client on the host, and the scripts the driver runs through it in a container.

The resolved `docker` binary and the client call, the overlay file a `docker exec` reads, the start
checks (ready, main pid, disk limit), and the scripts of a running container: the spawn handshake,
the group signal, the hand-over and the give-back. Those take the driver's own callables
(`Docker`, `Grader`, `Sweep`) rather than the driver, so the split is a seam and not a circular
import.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import posixpath
import shlex
import shutil
import signal
import sys
import tempfile
import weakref
from collections.abc import Awaitable, Callable, Generator, Mapping, Sequence
from pathlib import Path, PurePosixPath
from typing import Protocol

from coder_eval.env.docker_args import (
    PID_MARK,
    chown_script,
)
from coder_eval.env.host import collect, spawn
from coder_eval.env.protocol import (
    AgentFiles,
    BuildError,
    EnvError,
    HandOverError,
    Process,
    command_text,
    require_ok,
    why_failed,
)
from coder_eval.env.recorder import recorder_log_path
from coder_eval.kernel.errors import cut_head
from coder_eval.schema.inputs.container_paths import CONTAINER_FRAMEWORK_DIR
from coder_eval.schema.records.execution import CommandResult


logger = logging.getLogger(__name__)

DOCKER = shutil.which("docker") or "docker"
"""Resolved once: a partial path is what lets a stray `docker` on PATH be the one that runs."""

DOCKER_TIMEOUT_SECONDS = 60
DOCKER_START_TIMEOUT_SECONDS = 180
"""`docker run -d` and the removal of a failed start: a busy daemon answers a start slowly
(ADR 0010#container-starts-are-bounded)."""
MAX_CONCURRENT_STARTS = 4
"""How many containers of one process go from `docker run -d` to ready at once."""
SIGNAL_TIMEOUT_SECONDS = 10
HAND_OVER_TIMEOUT_SECONDS = 600
"""A chown as uid 0 over a whole workspace and HOME: 5.8 s for 50,000 files on a laptop host,
so a large `node_modules` over a Docker Desktop bind mount has room."""
START_ATTEMPTS = 50
START_POLL_SECONDS = 0.2
STORAGE_OPT = "--storage-opt"
"""The `docker run` option a disk limit travels in, named in a refusal of it."""


class Docker(Protocol):
    """One `docker` client call on the host, with its arguments, an optional environment and an
    optional timeout."""

    def __call__(
        self, *args: str, env: Mapping[str, str] | None = None, timeout_seconds: float = ...
    ) -> Awaitable[CommandResult]: ...


class Grader(Protocol):
    """Run one script on the grader layer, with `PATH` pinned to it and an optional timeout."""

    def __call__(self, script: str, /, *, timeout_seconds: float = ...) -> Awaitable[CommandResult]: ...


type Sweep = Callable[[], Awaitable[CommandResult]]
"""Kill every process the agent's user still owns, on the grader layer."""


@contextlib.contextmanager
def env_file(env: Mapping[str, str] | None, directory: Path, *, keep: bool) -> Generator[list[str]]:
    """``--env-file <0600 host file>`` for an overlay, so no value ever reaches an argv.

    ``keep`` leaves the file for the environment's scratch directory to take at `stop()`. A
    streamed command needs that: the caller holds its handle long after this block has exited.
    """
    if not env:
        yield []
        return
    path = write_env_file(env, directory)
    try:
        yield ["--env-file", str(path)]
    finally:
        if not keep:
            path.unlink(missing_ok=True)


def write_env_file(env: Mapping[str, str], directory: Path) -> Path:
    """A 0600 file of ``NAME=value`` lines.

    Raises:
        EnvError: a value holds a newline, which ``--env-file`` cannot carry. An environment
            limitation rather than a caller mistake, so `exec` reports it as a failed command
            unless the caller asks for the raise (``raise_unstarted``).
    """
    directory.mkdir(parents=True, exist_ok=True)
    handle, name = tempfile.mkstemp(prefix="coder-eval-env-", suffix=".env", dir=directory)
    with os.fdopen(handle, "w", encoding="utf-8") as stream:
        for key, value in env.items():
            if "\n" in value:
                Path(name).unlink(missing_ok=True)
                raise EnvError(f"newline in the value of {key}; --env-file cannot carry it")
            stream.write(f"{key}={value}\n")
    return Path(name)


async def first_line(handle: Process, timeout_seconds: float) -> str | None:
    try:
        raw = await asyncio.wait_for(handle.stderr.readline(), timeout_seconds)
    except TimeoutError:
        return None
    return raw.decode(errors="replace").strip()


async def kill_client(handle: Process) -> None:
    """End the host-side `docker exec` client when there is no in-container pid to signal."""
    with contextlib.suppress(ProcessLookupError, OSError):
        handle.proc.kill()
    with contextlib.suppress(TimeoutError):
        await asyncio.wait_for(handle.wait(), SIGNAL_TIMEOUT_SECONDS)


_START_SLOTS: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Semaphore] = weakref.WeakKeyDictionary()


def start_slot() -> asyncio.Semaphore:
    """The running loop's bound on container starts (ADR 0010#container-starts-are-bounded).

    One per loop, because a semaphore that has made a task wait belongs to that task's loop.
    """
    loop = asyncio.get_running_loop()
    slot = _START_SLOTS.get(loop)
    if slot is None:
        slot = _START_SLOTS[loop] = asyncio.Semaphore(MAX_CONCURRENT_STARTS)
    return slot


async def await_ready(grader: Grader, container: str) -> None:
    """Poll the container until it answers `docker exec`, or say it never did."""
    for _ in range(START_ATTEMPTS):
        if (await grader("true", timeout_seconds=10)).exit_code == 0:
            return
        await asyncio.sleep(START_POLL_SECONDS)
    raise BuildError(f"{container} never answered docker exec")


async def read_main_pid(grader: Grader) -> int | None:
    """The container's own bounded `sleep`, read while it is still pid 1's only child."""
    result = await grader("cat /proc/1/task/1/children")
    pids = [int(pid) for pid in result.stdout.split() if pid.isdigit()]
    return pids[0] if len(pids) == 1 else None


async def require_disk_limit_enforced(grader: Grader, limit: int | None) -> None:
    """Refuse a `max_disk_mb` this daemon accepted and ignored.

    Docker Desktop takes `--storage-opt size=` without applying it, so acceptance proves nothing
    and only the filesystem's own reported size does (POSIX `df -P`, one line per filesystem).
    Enforced or refused, never ignored: a size the probe cannot read is refused too.
    """
    if limit is None:
        return
    result = await grader("df -Pm / | awk 'NR==2 {print $2}'")
    blocks = result.stdout.strip()
    if result.exit_code != 0 or not blocks.isdigit():
        raise BuildError(
            f"max_disk_mb={limit} could not be verified: `df -Pm /` answered {blocks!r} ({why_failed(result)})"
        )
    if int(blocks) > limit:
        raise _disk_limit_not_enforced(limit, f"the root filesystem reports {blocks} MB")


def run_refusal(container: str, started: CommandResult, limit: int | None) -> BuildError:
    """Why `docker run` failed; a daemon that refused `--storage-opt` is named as the disk limit it cannot enforce.

    A Linux daemon on overlay2 over anything but xfs with ``pquota`` refuses the option at run,
    where Docker Desktop accepts it and ignores it (`require_disk_limit_enforced`).
    """
    why = why_failed(started)
    if limit is not None and STORAGE_OPT in started.stderr:
        return _disk_limit_not_enforced(limit, f"it refused {STORAGE_OPT}: {why}")
    return BuildError(f"docker run failed for {container}: {why}")


def _disk_limit_not_enforced(limit: int, evidence: str) -> BuildError:
    return BuildError(
        f"max_disk_mb={limit} is not enforced by this docker daemon ({evidence}); unset it, "
        + f"or run on a host whose storage driver supports {STORAGE_OPT}"
    )


async def run_docker(
    argv: Sequence[str], *, env: Mapping[str, str], timeout_seconds: float, stdin: int
) -> CommandResult:
    """One `docker` client invocation on the host, always with an explicit stdin (R06). A client
    that cannot start or does not finish in time is a result, never an exception."""
    return await collect(
        _client(argv, env=env, stdin=stdin), argv, clock=None, timeout_seconds=timeout_seconds, on_timeout=_kill
    )


async def _client(argv: Sequence[str], *, env: Mapping[str, str], stdin: int) -> Process:
    return Process(await spawn(list(argv), cwd=None, env=dict(env), stdin=stdin))


async def _kill(client: Process) -> None:
    with contextlib.suppress(ProcessLookupError, OSError):
        client.proc.kill()


async def hand_over(
    root_grader: Grader, kill_the_agent: Sweep, user: int, build: AgentFiles, *, mounts: Sequence[str] = ()
) -> None:
    """Kill every process of ``user`` the run started but the spared one, then chown the workspace,
    the whole HOME and the recorder log to it as uid 0 on the grader layer. ``kill_the_agent`` is the
    sweep run as the uid: it can signal only the uid's own processes, never the container's
    sleeper, which runs as the image's root ``USER``. A root that holds the
    framework's own directory is refused: it would give the agent the recorder and the toolchain.
    ``mounts`` (the task's `extra_mounts` destinations) are the host's, left out of the walk.

    Raises:
        HandOverError: the chown failed, or a path to hand over is ``/`` (boundary sandbox).
    """
    roots = [str(build.root), *([build.home] if build.home else [])]
    log = recorder_log_path(build.scratch)
    try:
        script = chown_script(f"{user}:{user}", roots, [log], skip=mounts)
    except ValueError as exc:
        raise HandOverError(f"could not hand {roots} over to uid {user}: {exc}") from exc
    framework = PurePosixPath(CONTAINER_FRAMEWORK_DIR)
    if held := [root for root in roots if framework.is_relative_to(posixpath.normpath(root))]:
        raise HandOverError(f"could not hand {held} over to uid {user}: it holds {CONTAINER_FRAMEWORK_DIR}")
    require_ok(await kill_the_agent(), f"stop uid {user} before the hand-over", error=HandOverError)
    require_ok(
        await root_grader(script, timeout_seconds=HAND_OVER_TIMEOUT_SECONDS),
        f"hand {roots} over to uid {user}",
        error=HandOverError,
    )


async def give_back(root_grader: Grader, kill_the_agent: Sweep, workspace: str) -> None:
    """Kill every process of the agent's user, then return the bind-mounted workspace to the host
    user, so the host can move, read and remove it. A Windows host has no uid and nothing to give
    back; a failure is logged only."""
    if sys.platform == "win32":
        return
    owner = f"{os.getuid()}:{os.getgid()}"
    await kill_the_agent()
    result = await root_grader(chown_script(owner, [workspace]), timeout_seconds=HAND_OVER_TIMEOUT_SECONDS)
    if result.exit_code != 0:
        logger.warning("could not give %s back to %s: %s", workspace, owner, why_failed(result))


async def handshake(handle: Process, cmd: str | Sequence[str], grader: Grader, *, timeout_seconds: float) -> None:
    """Read the wrapper's pid line, or fall back to `pgrep`, or accept that it already exited.

    Raises:
        EnvError: no pid came back and the command is still running.
    """
    line = await first_line(handle, timeout_seconds)
    if line is not None and line.startswith(PID_MARK):
        fields = line.split()
        handle.inner_pid = int(fields[1]) if len(fields) > 1 and fields[1].isdigit() else None
        handle.start_ticks = fields[2] if len(fields) > 2 else None
    if handle.inner_pid is None:
        handle.inner_pid = await pgrep(grader, cmd)
    if handle.inner_pid is None and handle.returncode is None:
        await kill_client(handle)
        raise EnvError(f"no {PID_MARK} line from docker exec: {cut_head(command_text(cmd), 120)!r}")


async def pgrep(grader: Grader, cmd: str | Sequence[str]) -> int | None:
    """The fallback when a wrapper swallowed its stderr: find the command by its own text."""
    needle = command_text(cmd).split()[:2]
    if not needle:
        return None
    found = await grader(f"pgrep -f {shlex.quote(' '.join(needle))} | head -1")
    pid = found.stdout.strip()
    return int(pid) if pid.isdigit() else None


async def signal_container_group(grader: Grader, pid: int, sig: signal.Signals) -> None:
    """Signal the in-container process group that ``pid`` leads, while any member is left.

    No start-ticks check: a group outlives its leader, so a backgrounded child is still in it after
    the leader has gone, and gating on the leader's `/proc` entry would spare exactly that child.
    """
    name = sig.name.removeprefix("SIG")
    await grader(
        f"kill -0 -{pid} 2>/dev/null && kill -{name} -{pid}",
        timeout_seconds=SIGNAL_TIMEOUT_SECONDS,
    )
