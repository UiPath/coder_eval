"""`LocalEnvironment`: a directory on the host, and subprocesses beside the framework's own.

`isolation: none`, so the agent shares the host's network, process table and filesystem outside
its workspace. What it does not share is the framework's environment mapping: the base is frozen
from `EnvSpec.environ` at `start()`, and no later call reads `os.environ` (arch#environment).
"""

from __future__ import annotations

import asyncio
import contextlib
import getpass
import logging
import os
import signal
import stat
import sys
import sysconfig
import tempfile
from collections.abc import Mapping, Sequence
from pathlib import Path, PurePosixPath

from coder_eval.env import host
from coder_eval.env.protocol import (
    DEVNULL,
    AdapterRuntime,
    AgentFiles,
    CommandResult,
    EnvCapabilities,
    EnvError,
    EnvSpec,
    Process,
    SweepReport,
    refuse_path_overlay,
)
from coder_eval.env.windows_job import ProcessJob
from coder_eval.kernel.timing import Clock, WallClock
from coder_eval.schema.inputs.enums import PreservationMode
from coder_eval_adapter.spawn import TASKKILL_TIMEOUT_SECONDS, TREE_EXIT_SECONDS, taskkill_argv


logger = logging.getLogger(__name__)

_NOT_INHERITED = frozenset({"CLAUDECODE"})
"""Host variables a local command never sees: a nested Claude refuses to start under it. `ZDOTDIR`
is inherited, so the user's shell reads the user's zsh files."""


async def _taskkill(proc: asyncio.subprocess.Process, env: Mapping[str, str]) -> bool:
    """``taskkill /T /F`` a live process's tree (ADR 0027#windows-interrupt-kills-tree); whether it
    reported success. It never raises.

    A process that has exited is left alone: its pid may already name a stranger. A ``taskkill``
    that exits non-zero still reports success when ``proc`` exits within `TREE_EXIT_SECONDS` after
    it: a launcher exits by itself once its child is killed. It then reports success also when one
    child of the tree could not be killed, because ``taskkill`` gives the same kind of result for
    both. That wait ends at the leader's exit, not at the close of the pipes a child of it may still
    hold. A ``taskkill`` that cannot start, that exits non-zero while ``proc`` lives, or that does
    not answer in time is logged. One that does not answer is killed and waited for at most
    `TASKKILL_TIMEOUT_SECONDS` again; until it has exited it stays in the interpreter-exit net.
    """
    if proc.returncode is not None:
        return False
    try:
        killer = await host.spawn(taskkill_argv(proc.pid), cwd=None, env=env, stdin=DEVNULL)
    except EnvError as exc:
        logger.warning("could not kill the tree of pid %s: %s", proc.pid, exc)
        return False
    try:
        _, err = await asyncio.wait_for(killer.communicate(), TASKKILL_TIMEOUT_SECONDS)
    except TimeoutError:
        logger.warning("taskkill of pid %s did not answer in %ss", proc.pid, TASKKILL_TIMEOUT_SECONDS)
        with contextlib.suppress(ProcessLookupError, OSError):
            killer.kill()
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(killer.wait(), TASKKILL_TIMEOUT_SECONDS)
        return False
    finally:
        if killer.returncode is not None:
            host.forget([killer])
    if killer.returncode == 0:
        return True
    with contextlib.suppress(TimeoutError):
        await asyncio.wait_for(Process(proc).exited(), TREE_EXIT_SECONDS)
    if proc.returncode is not None:
        logger.debug("taskkill of pid %s exited %s after the pid exited", proc.pid, killer.returncode)
        return True
    logger.warning(
        "taskkill of pid %s exited %s: %s", proc.pid, killer.returncode, err.decode(errors="replace").strip()
    )
    return False


class LocalEnvironment:
    """The agent's files in a directory on this host, and its processes beside ours."""

    def __init__(self, spec: EnvSpec, *, clock: Clock | None = None) -> None:
        self._spec = spec
        self._clock = clock or WallClock()
        self._base_env: dict[str, str] = {}
        self._spawned: list[asyncio.subprocess.Process] = []
        self._spared: asyncio.subprocess.Process | None = None
        self._workspace: Path | None = None
        self._scratch: Path | None = None
        self._own_workspace = False
        self._job: ProcessJob | None = None

    @property
    def spec(self) -> EnvSpec:
        return self._spec

    @property
    def capabilities(self) -> EnvCapabilities:
        return EnvCapabilities(isolation="none", user=getpass.getuser())

    @property
    def image_digest(self) -> str | None:
        return None

    @property
    def capture_error(self) -> str | None:
        """``None``: the workspace is already on this filesystem, so nothing is copied out."""
        return None

    @property
    def host_workspace(self) -> Path | None:
        """The workspace itself: this driver's files are already on this filesystem."""
        return self._workspace

    @property
    def workspace_root(self) -> PurePosixPath:
        return PurePosixPath(self._require(self._workspace, "workspace").as_posix())

    @property
    def scratch_root(self) -> PurePosixPath:
        return PurePosixPath(self._require(self._scratch, "scratch directory").as_posix())

    @property
    def skill_trees_root(self) -> PurePosixPath | None:
        trees = self._spec.skill_trees
        return PurePosixPath(trees.as_posix()) if trees is not None else None

    @property
    def adapter_runtime(self) -> AdapterRuntime:
        """This interpreter and its venv's `purelib`, over the installed files in place."""
        adapter = self._spec.adapter
        if adapter is None:
            raise EnvError("the environment has no adapter files: its spec carries none")
        return AdapterRuntime(
            python=sys.executable,
            site_packages=sysconfig.get_paths()["purelib"],
            launcher=str(adapter.package_dir / "run.py"),
            module=str(adapter.module_file),
        )

    async def start(self) -> None:
        """Create the workspace and a scratch directory beside it, and freeze the base env.

        A `DIRECT_WRITE` workspace is the caller's directory, made absolute: a command runs inside
        it, so a relative root would name a path under itself.
        """
        if self._spec.preservation is PreservationMode.DIRECT_WRITE:
            self._spec.workspace.mkdir(parents=True, exist_ok=True)
            self._workspace = self._spec.workspace.absolute()
            self._own_workspace = False
        else:
            self._workspace = Path(
                tempfile.mkdtemp(
                    prefix="coder_eval_ws_",
                    dir=Path.home() if os.name == "nt" else None,
                )
            )
            self._own_workspace = True
        self._scratch = Path(tempfile.mkdtemp(prefix="coder_eval_scratch_"))
        self._base_env = {k: v for k, v in self._spec.environ.items() if k not in _NOT_INHERITED}
        if not host.POSIX:
            self._job = _new_job()

    async def stop(self) -> None:
        """Clear the spare, sweep what is left, end and close the Windows job, drop the scratch
        directory, and remove a workspace we own.

        A `DIRECT_WRITE` workspace is the caller's directory and is never removed, whatever
        failed. Idempotent.
        """
        self._spared = None
        await self.sweep()
        self._end_job()
        if self._job is not None:
            self._job.close()
            self._job = None
        if self._scratch is not None:
            host.remove_tree(self._scratch)
            self._scratch = None
        keep = self._spec.preservation is not PreservationMode.NONE
        if self._workspace is not None and self._own_workspace and not keep:
            host.remove_tree(self._workspace)
            self._workspace = None

    async def exec(
        self,
        cmd: str | Sequence[str],
        *,
        cwd: str | None = None,
        env: Mapping[str, str] | None = None,
        path_prepend: Sequence[str] = (),
        timeout_seconds: float = 30,
        stdin: int = DEVNULL,
        as_agent: bool = False,
        raise_unstarted: bool = False,
    ) -> CommandResult:
        started: list[Process] = []

        async def start() -> Process:
            handle = await self._start(cmd, cwd=cwd, env=env, path_prepend=path_prepend, stdin=stdin)
            started.append(handle)
            return handle

        result = await host.collect(
            start(),
            cmd,
            clock=self._clock,
            timeout_seconds=timeout_seconds,
            on_timeout=lambda handle: self._kill_group(handle.proc, live_only=False),
            raise_unstarted=raise_unstarted,
        )
        if as_agent and host.POSIX and started:
            await self._kill_group(started[0].proc, live_only=False)
        return result

    async def exec_stream(
        self,
        cmd: str | Sequence[str],
        *,
        cwd: str | None = None,
        env: Mapping[str, str] | None = None,
        path_prepend: Sequence[str] = (),
        stdin: int = DEVNULL,
        as_agent: bool = False,  # noqa: ARG002 — the protocol's shape; a host directory has one user
    ) -> Process:
        return await self._start(cmd, cwd=cwd, env=env, path_prepend=path_prepend, stdin=stdin)

    async def interrupt(self, proc: Process) -> None:
        if host.POSIX:
            host.signal_group(proc.pid, signal.SIGINT)
            return
        await _taskkill(proc.proc, self._base_env)

    async def kill(self, proc: Process) -> None:
        await self._kill_group(proc.proc, live_only=False)

    async def is_alive(self, proc: Process) -> bool:
        return proc.returncode is None

    async def hand_over(self, build: AgentFiles) -> None:  # noqa: ARG002 — the protocol's shape
        """Nothing to hand over: the agent already runs as the user that built the workspace."""
        return

    async def healthy(self) -> bool:
        """A host directory has nothing that can die under the run."""
        return True

    async def sweep(self) -> SweepReport:
        """SIGKILL the process group of everything this environment started and still holds.

        Only an unreaped process is swept, and its group with it: that handle is what proves the
        pid — and therefore the group id — is still ours rather than something the host recycled
        into it. A backgrounded child that outlived its leader is not caught by this: the reap
        SIGKILLs the group while the leader still holds it, the cli arm SIGKILLs it at the
        child's exit, and the session arm at the adapter's exit. On Windows each unreaped process's tree is
        ``taskkill``ed instead, and a failed ``taskkill`` is logged. On both hosts a process leaves the
        interpreter-exit net only when it was reaped or its kill was delivered; any other process keeps
        its place in the net, and its pid is not reported. The spared process stays held and is not killed.
        """
        swept = [proc for proc in self._spawned if proc is not self._spared]
        self._spawned = [proc for proc in self._spawned if proc is self._spared]
        killed: list[int] = []
        for proc in swept:
            if await self._kill_group(proc, live_only=True):
                killed.append(proc.pid)
        host.forget([proc for proc in swept if proc.returncode is not None or proc.pid in killed])
        return SweepReport(tuple(sorted(killed)))

    def spare(self, proc: Process | None) -> None:
        """Spare ``proc`` by its handle, which proves its pid is still ours, or clear the spare.

        Raises:
            EnvError: this environment did not spawn ``proc``, or has already let it go.
        """
        if proc is None:
            self._spared = None
            return
        if proc.proc not in self._spawned:
            raise EnvError(f"cannot spare pid {proc.pid}: this environment did not spawn it, or let it go")
        self._spared = proc.proc

    async def upload(
        self,
        local: Path,
        remote: str,
        *,
        mode: int | None = None,
        as_agent: bool = False,  # noqa: ARG002 — the protocol's shape; a host directory has one user
    ) -> None:
        """Copy a host tree in. A directory's contents land *in* ``remote``, as ``docker cp`` does."""
        await asyncio.to_thread(host.copy_tree, local, Path(remote))
        if mode is not None:
            await asyncio.to_thread(_chmod_tree, Path(remote), mode)

    async def download(self, remote: str, local: Path) -> None:
        await asyncio.to_thread(host.copy_tree, Path(remote), local)

    async def read(self, path: str) -> bytes:
        return await asyncio.to_thread(_read_file, Path(path))

    async def exists(self, path: str) -> bool:
        return await asyncio.to_thread(Path(path).exists)

    async def walk(self, root: str) -> list[str]:
        return await asyncio.to_thread(_walk, Path(root))

    async def realpath(self, path: str) -> str:
        return (await asyncio.to_thread(Path(path).resolve)).as_posix()

    async def remove(self, path: str) -> None:
        await asyncio.to_thread(host.remove_tree, Path(path))
        if await asyncio.to_thread(host.still_there, Path(path)):
            raise EnvError(f"could not remove {path}")

    async def give_back(self) -> None:
        """On Windows, the job's processes are ended first, so none holds a file that the move needs
        (ADR 0027#windows-job-holds-every). On POSIX nothing: the agent is the host user."""
        self._end_job()

    async def diff(self) -> list[str] | None:
        """``None``: nothing on this host distinguishes the agent's writes from anyone else's."""
        return None

    async def restored(self) -> LocalEnvironment:
        """Never: a host directory has no isolated copy to grade in, so a host grade is `same`.

        Raises:
            EnvError: always.
        """
        raise EnvError("a local environment has no isolated copy to grade in; a host grade is 'same'")

    async def _start(
        self,
        cmd: str | Sequence[str],
        *,
        cwd: str | None,
        env: Mapping[str, str] | None,
        path_prepend: Sequence[str],
        stdin: int,
    ) -> Process:
        refuse_path_overlay(env)
        workspace = self._require(self._workspace, "workspace")
        proc = await host.spawn(
            cmd,
            cwd=cwd or workspace.as_posix(),
            env=self._merged_env(env, path_prepend),
            stdin=stdin,
        )
        if self._job is not None and not self._job.add(proc.pid):
            logger.debug("pid %s is not in the environment's job", proc.pid)
        self._forget_finished()
        self._spawned.append(proc)
        return Process(proc=proc, inner_pid=proc.pid)

    def _forget_finished(self) -> None:
        """Drop the handles of processes that have ended, here and in the interpreter-exit net.

        A finished handle cannot be swept, and holding it would grow without bound over a
        long agent phase.
        """
        done = [proc for proc in self._spawned if proc.returncode is not None]
        host.forget(done)
        self._spawned = [proc for proc in self._spawned if proc.returncode is None]

    def _end_job(self) -> None:
        """End every process in the job, unless a process is spared: the end would kill it too."""
        if self._job is None:
            return
        if self._spared is not None:
            logger.debug("the job is not ended while a process is spared")
            return
        self._job.end()

    def _merged_env(self, overlay: Mapping[str, str] | None, path_prepend: Sequence[str]) -> dict[str, str]:
        merged = {**self._base_env, **(overlay or {})}
        if path_prepend:
            tail = merged.get("PATH", "")
            merged["PATH"] = os.pathsep.join([*path_prepend, tail]) if tail else os.pathsep.join(path_prepend)
        return merged

    async def _kill_group(self, proc: asyncio.subprocess.Process, *, live_only: bool) -> bool:
        """End ``proc``'s process group; each OS has its own rule. True when a kill was delivered.

        On POSIX the whole group is SIGKILLed. A timeout and the end of an agent command kill it
        even when its leader has exited, because a child may still hold the pipes open or outlive
        the command; the sweep (``live_only``) kills only the group of a leader that has not exited,
        whose pid still proves the group is ours. On Windows ``taskkill`` kills the live tree; a
        leader that has exited is left alone, because its pid can already name a stranger.
        """
        if host.POSIX:
            return (not live_only or proc.returncode is None) and host.signal_group(proc.pid, signal.SIGKILL)  # pyright: ignore[reportAttributeAccessIssue] — `POSIX` guards it
        return await _taskkill(proc, self._base_env)

    def _require(self, value: Path | None, what: str) -> Path:
        if value is None:
            raise EnvError(f"the environment has no {what}: start() has not run, or stop() already did")
        return value


def _new_job() -> ProcessJob | None:
    """A Job Object for the environment's processes, or ``None``, with a WARNING, when the host cannot make one."""
    try:
        return ProcessJob()
    except OSError as error:
        logger.warning("no Job Object; a process that outlives its leader is not killed: %s", error)
        return None


def _chmod_tree(target: Path, mode: int) -> None:
    """Apply ``mode`` to a file, or to every file under a directory — never to the directories."""
    if not target.is_dir():
        target.chmod(mode)
        return
    for path in target.rglob("*"):
        if path.is_file() and not path.is_symlink():
            path.chmod(mode)


def _read_file(path: Path) -> bytes:
    """``path``'s bytes; a directory raises `IsADirectoryError` on every host. A FIFO, socket or
    device, even behind a link, raises `FileNotFoundError`, as on the docker driver: a read of it can
    block with no end."""
    mode = path.stat().st_mode
    if stat.S_ISDIR(mode):
        raise IsADirectoryError(path)
    if not stat.S_ISREG(mode):
        raise FileNotFoundError(path)
    return path.read_bytes()


def _walk(root: Path) -> list[str]:
    """Every file and symlink under ``root``, relative and POSIX, sorted.

    A symlink is listed and not followed, whether it points at a file, a directory or nothing:
    it is a path the agent left, and the docker side's ``find \\( -type f -o -type l \\)`` says
    the same. A dangling link therefore appears here and raises on `read`.
    """
    found: list[str] = []
    for dirpath, dirnames, filenames in os.walk(root):
        here = Path(dirpath)
        links = [name for name in dirnames if (here / name).is_symlink()]
        dirnames[:] = [name for name in dirnames if name not in links]
        for name in (*links, *filenames):
            found.append((here / name).relative_to(root).as_posix())
    return sorted(found)
