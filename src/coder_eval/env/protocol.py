"""The `Environment` protocol and the values its two drivers exchange (arch#environment-protocol).

One protocol over a host directory and a container, so every layer above it states policy once.
Every method that touches a process or a file is `async`, every timeout parameter is
`timeout_seconds`, and every spawn passes `stdin=` explicitly (R06).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
import shlex
import shutil
import tempfile
from collections.abc import Generator, Mapping, Sequence
from dataclasses import dataclass, field, fields
from pathlib import Path, PurePosixPath
from typing import Protocol, runtime_checkable
from urllib.parse import urlsplit, urlunsplit

from coder_eval.kernel.errors import truncate_log
from coder_eval.schema.inputs.credentials import is_credential_name
from coder_eval.schema.inputs.enums import PreservationMode
from coder_eval.schema.inputs.sandbox import SandboxConfig
from coder_eval.schema.records.common import FailureBoundary
from coder_eval.schema.records.execution import CommandResult, Isolation
from coder_eval.schema.settings import REDACTED


logger = logging.getLogger(__name__)


PIPE = asyncio.subprocess.PIPE
DEVNULL = asyncio.subprocess.DEVNULL

EXIT_POLL_SECONDS = 0.05
"""How often `Process.exited` looks at the leader's exit code."""

_CONTAINER_NAME_INVALID = re.compile(r"[^a-zA-Z0-9_.-]")


def sanitize_task_id(task_id: str) -> str:
    """The task id with everything docker rejects in a name collapsed to ``_``.

    A dataset row's id is ``suite_id/row_id``, and ``/`` is invalid in a container name, an
    image tag and a `mkdtemp` prefix alike — so one spelling serves all three.
    """
    return _CONTAINER_NAME_INVALID.sub("_", task_id)


def command_text(cmd: str | Sequence[str]) -> str:
    """How a command is written on a :class:`CommandResult`: the shell string, or a joined argv."""
    return cmd if isinstance(cmd, str) else shlex.join(cmd)


WHY_FAILED_MAX_CHARS = 400
"""How much of a failed command's stderr its reason keeps: the head and the tail, where most tools
print the real error."""


def why_failed(result: CommandResult) -> str:
    """Why a command did not succeed, without repeating the command: its error, else its exit code
    and the head and the tail of its stderr, cut at separators."""
    if result.error is not None:
        return result.error
    stderr = result.stderr.strip()
    return (
        f"exit {result.exit_code}: {truncate_log(stderr, limit=WHY_FAILED_MAX_CHARS)}"
        if stderr
        else f"exit {result.exit_code}"
    )


def refuse_path_overlay(env: Mapping[str, str] | None) -> None:
    """Reject an environment overlay that carries ``PATH``.

    An overlay replaces, so a `PATH` in it discards the environment's own — which, under docker,
    nobody on the host knows. Prepending is what `path_prepend` is for.

    Raises:
        ValueError: ``env`` contains ``PATH``.
    """
    if env is not None and "PATH" in env:
        raise ValueError(
            "PATH in an environment overlay would replace the environment's own PATH, which the "
            + "host cannot reconstruct under docker. Pass the directories as `path_prepend`."
        )


DOCKER_HOST_ALIAS = "host.docker.internal"
LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})


def rewrite_loopback(url: str) -> str | None:
    """``url`` with a loopback host replaced by the docker host alias, or ``None`` if it is not one.

    A bridge-network container cannot reach the host's loopback, so a proxy the operator runs on
    ``localhost`` is unreachable by its own address from inside.
    """
    parts = urlsplit(url)
    if parts.hostname not in LOOPBACK_HOSTS:
        return None
    netloc = DOCKER_HOST_ALIAS if parts.port is None else f"{DOCKER_HOST_ALIAS}:{parts.port}"
    return urlunsplit((parts.scheme, netloc, parts.path, parts.query, parts.fragment))


def container_url(url: str, network: str) -> str:
    """The URL a container on ``network`` uses for the host's ``url``.

    A host-networked container shares the host's loopback, so the URL stays as written. On any
    other network a loopback host becomes the docker host alias; a remote URL stays.
    """
    return url if network == "host" else (rewrite_loopback(url) or url)


@dataclass(frozen=True, slots=True)
class EnvCapabilities:
    """What this driver can do, asked rather than inferred from its class."""

    isolation: Isolation
    user: str

    @property
    def grader_layer(self) -> bool:
        """A container image carries the grader toolset; the host does not."""
        return self.isolation == "container"


@dataclass(frozen=True, slots=True)
class AdapterFiles:
    """The host's `coder_eval_adapter` directory and one plugin's `adapter.py`."""

    package_dir: Path
    module_file: Path


@dataclass(frozen=True, slots=True)
class AdapterRuntime:
    """How an adapter runs here: the interpreter, its SDK directory, and the paths of
    `coder_eval_adapter/run.py` and of the plugin's `adapter.py` as this environment sees them."""

    python: str
    site_packages: str
    launcher: str
    module: str


@dataclass(frozen=True, slots=True)
class EnvSpec:
    """Everything an environment needs to start, in one frozen declaration.

    ``sandbox`` is the resolved block, so the limits, the network, the passthrough names, the
    mounts, the working directory and `grade_isolation` are read from one place.
    ``environ`` is the host mapping the agent's environment starts from
    and a passthrough name is looked up in, credentials included; under docker a credential-named
    name of it never reaches the container's own config (ADR 0009#no-credential-value-reaches).
    `PlanOptions.environ`, which a task path expands from, is the credential-free one. A
    detached grade of a run someone else produced is handed the credential-free mapping.
    ``secrets`` are the task secrets each exec gets; never on the container's own config.
    ``task_timeout_seconds`` is the task's ``run_limits.task_timeout``, which bounds how long a
    docker container keeps itself alive. ``skill_trees`` is the run's host directory of
    read-only skill trees; a docker environment mounts it at ``CONTAINER_SKILLS_DIR``.
    ``adapter`` is the session adapter's two host files; docker mounts them read-only.
    ``vendor_dir`` is the harness's vendor install; docker mounts it read-only at `vendor_mount_point`.
    ``capture_ignore`` is the names a `working_dir` capture drops besides `WORKSPACE_CAPTURE_IGNORE`:
    the private HOME folders and files that the registered harnesses' contracts name.
    """

    workspace: Path
    preservation: PreservationMode
    sandbox: SandboxConfig
    task_id: str
    capture_ignore: frozenset[str]
    environ: Mapping[str, str] = field(default_factory=dict)
    task_timeout_seconds: int | None = None
    skill_trees: Path | None = None
    adapter: AdapterFiles | None = None
    vendor_dir: Path | None = None
    secrets: Mapping[str, str] = field(default_factory=dict)

    def __repr__(self) -> str:
        """Every field, with each credential-named ``environ`` value and every ``secrets`` value replaced by `REDACTED`.

        ``environ`` is the FULL host mapping, so it holds whatever key the run was given, and a
        pytest run with ``--showlocals`` prints every frame's locals: an unrelated failing
        assertion in a frame that holds an `EnvSpec` printed the key verbatim.
        """
        masked = {
            "environ": {name: REDACTED if is_credential_name(name) else value for name, value in self.environ.items()},
            "secrets": dict.fromkeys(self.secrets, REDACTED),
        }
        shown = ((item.name, masked.get(item.name, getattr(self, item.name))) for item in fields(self))
        return f"{type(self).__name__}({', '.join(f'{name}={value!r}' for name, value in shown)})"

    @property
    def safe_task_id(self) -> str:
        """The task id in a form a container name, an image tag and a directory prefix accept."""
        return sanitize_task_id(self.task_id)


@dataclass(slots=True)
class Process:
    """The host-side handle of one spawned command, whichever driver spawned it.

    Under docker ``proc`` is the ``docker exec`` client and ``inner_pid`` the pid inside the
    container — the only pid a signal may name. ``start_ticks`` is that pid's start time as
    ``/proc/<pid>/stat`` field 22, which is what tells a live process from a recycled pid.
    """

    proc: asyncio.subprocess.Process
    inner_pid: int | None = None
    start_ticks: str | None = None

    @property
    def pid(self) -> int:
        return self.proc.pid

    @property
    def stdout(self) -> asyncio.StreamReader:
        if self.proc.stdout is None:
            raise EnvError("the process was spawned without a stdout pipe")
        return self.proc.stdout

    @property
    def stderr(self) -> asyncio.StreamReader:
        if self.proc.stderr is None:
            raise EnvError("the process was spawned without a stderr pipe")
        return self.proc.stderr

    @property
    def stdin(self) -> asyncio.StreamWriter | None:
        return self.proc.stdin

    @property
    def returncode(self) -> int | None:
        return self.proc.returncode

    async def wait(self) -> int:
        return await self.proc.wait()

    async def exited(self) -> int:
        """The leader's exit code as soon as it exits, even while a child still holds its pipes."""
        waiter = asyncio.ensure_future(self.proc.wait())
        try:
            while (code := self.proc.returncode) is None:
                if waiter.done():
                    return waiter.result()
                await asyncio.wait({waiter}, timeout=EXIT_POLL_SECONDS)
            return code
        finally:
            waiter.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await waiter


@dataclass(frozen=True, slots=True)
class SweepReport:
    """What a sweep killed: nothing the agent started may outlive the reap."""

    pids: tuple[int, ...] = ()

    @property
    def count(self) -> int:
        return len(self.pids)


SPAWN_FAILED = "could not start"
"""How a command that could not be started begins its error: coder-eval's own text, not a tool's."""


class EnvError(RuntimeError):
    """Anything the environment could not do. Carries the driver's own message."""


class BuildError(EnvError):
    """A workspace build that could not finish, with whatever ran before it stopped.

    ``boundary`` is whose fault it was: the sandbox unless the raise site knows the task is wrong.
    """

    def __init__(
        self,
        message: str,
        results: Sequence[CommandResult] = (),
        *,
        boundary: FailureBoundary = FailureBoundary.SANDBOX,
    ) -> None:
        super().__init__(message)
        self.results: tuple[CommandResult, ...] = tuple(results)
        self.boundary = boundary


class HandOverError(BuildError):
    """The environment could not give the agent's files to the agent's user.

    Its own type because it can happen between the turns of a dialog, where the pipeline ends the
    agent phase on it rather than treating it as a grader that failed.
    """


class ImageBuildError(BuildError):
    """A ``docker build`` that failed, with the build log the daemon produced."""

    def __init__(
        self, message: str, *, build_log: str = "", boundary: FailureBoundary = FailureBoundary.SANDBOX
    ) -> None:
        super().__init__(message, boundary=boundary)
        self.build_log = build_log


def require_ok(result: CommandResult, what: str, *, error: type[EnvError] = EnvError) -> CommandResult:
    """``result`` when its exit code is 0; else raise ``error`` naming ``what`` and `why_failed`."""
    if result.exit_code != 0:
        raise error(f"could not {what}: {why_failed(result)}")
    return result


class AgentFiles(Protocol):
    """What a uid agent must own: the workspace, its HOME, and the scratch directory the recorder
    log sits under. `env.build.WorkspaceBuild` is one; the protocol keeps this module below it."""

    @property
    def root(self) -> PurePosixPath: ...

    @property
    def scratch(self) -> PurePosixPath: ...

    @property
    def home(self) -> str | None: ...


@runtime_checkable
class Environment(Protocol):
    """Where processes run and files live, for one replicate (arch#environment-protocol).

    Implementations are `LocalEnvironment` (a directory on the host) and `DockerEnvironment` (a
    container). `glob` is deliberately absent: `env/paths.py` resolves a pattern over `walk()`,
    so both drivers share one matching semantics.
    """

    @property
    def spec(self) -> EnvSpec:
        """What this environment was started from."""
        ...

    @property
    def capabilities(self) -> EnvCapabilities:
        """What this driver can do."""
        ...

    @property
    def workspace_root(self) -> PurePosixPath:
        """The workspace, as the environment sees it."""
        ...

    @property
    def scratch_root(self) -> PurePosixPath:
        """The environment's own directory, outside the workspace and never the agent's."""
        ...

    @property
    def skill_trees_root(self) -> PurePosixPath | None:
        """Where the run's skill trees are visible in this environment, or ``None`` when the spec
        carries none."""
        ...

    @property
    def adapter_runtime(self) -> AdapterRuntime:
        """How the spec's adapter runs in this environment.

        Raises:
            EnvError: the spec carries no adapter files.
        """
        ...

    @property
    def host_workspace(self) -> Path | None:
        """The agent's files as a path on *this* filesystem, when they are on it at all.

        The same directory as `workspace_root` under a local driver, the bind-mount source under
        docker, and ``None`` while a `working_dir` container holds files nothing has copied out
        yet. Under a `working_dir` container, `stop()` is what copies the files out, and this is
        readable after `stop()`. `preserve` moves this, never `workspace_root`, which under docker
        names a path that does not exist on the host.
        """
        ...

    @property
    def capture_error(self) -> str | None:
        """Why `stop()` could not copy a `working_dir` workspace out, when it could not; else ``None``."""
        ...

    @property
    def image_digest(self) -> str | None:
        """The image the environment runs, when there is one."""
        ...

    async def start(self) -> None:
        """Create the workspace and the scratch directory, and make the environment answer."""
        ...

    async def stop(self) -> None:
        """Release everything this environment created, except its own workspace when
        ``spec.preservation`` is not ``NONE``. Idempotent."""
        ...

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
        """Run one command to completion.

        A command always has a result: a timeout is ``exit_code=None`` with ``error`` set, and
        so is a command that could not be spawned, unless ``raise_unstarted`` asks for its
        `EnvError` (a grade command: an environment fault is not a verdict). A ``str`` runs
        through a shell; a sequence is an argv. ``as_agent`` runs it as the agent's user
        (`EnvCapabilities.user`); the framework's own commands leave it False. With ``as_agent``,
        the command leaves no process behind. On docker, when it returns, every agent-user
        process is killed, not only the ones it started; only the spared session adapter is left.
        So do not run it while another agent process must stay alive. On tempdir, its process
        group is killed, POSIX only.

        Raises:
            ValueError: ``env`` carries ``PATH``.
            EnvError: the processes of an ``as_agent`` command could not be killed, or, with
                ``raise_unstarted``, the command could not start (its spawn or its env file failed,
                or under docker its pid never came back while it ran). Such a docker command can have
                run in part, and a later grade of the row runs it again.
        """
        ...

    async def exec_stream(
        self,
        cmd: str | Sequence[str],
        *,
        cwd: str | None = None,
        env: Mapping[str, str] | None = None,
        path_prepend: Sequence[str] = (),
        stdin: int = DEVNULL,
        as_agent: bool = False,
    ) -> Process:
        """Spawn one command and return its handle before it finishes. ``as_agent`` runs it as the
        agent's user (`EnvCapabilities.user`); the framework's own commands leave it False. It
        returns or raises within the environment's own start bound, and a cancel ends what it
        spawned.

        Raises:
            ValueError: ``env`` carries ``PATH``.
            EnvError: the command could not be spawned, or its pid never came back.
        """
        ...

    async def interrupt(self, proc: Process) -> None:
        """Ask ``proc``'s process group to stop: SIGINT on POSIX. Windows has no group signal, so
        there the live tree is killed (ADR 0027#windows-interrupt-kills-tree), and an exited leader
        is left alone, because its pid can name a stranger.

        Raises:
            EnvError: the process has no in-container pid, so the only thing a signal could name
                is the container itself.
        """
        ...

    async def kill(self, proc: Process) -> None:
        """Kill ``proc``'s process group: SIGKILL on POSIX, ``taskkill /T /F`` of the live tree on
        Windows. A POSIX group is killed even when its leader exited, because a child may still
        hold it.

        Raises:
            EnvError: as `interrupt`.
        """
        ...

    async def is_alive(self, proc: Process) -> bool:
        """Whether the process is still running — the real one, not a client that waits on it."""
        ...

    async def hand_over(self, build: AgentFiles) -> None:
        """Make the agent the owner of what it must write: the workspace, HOME and the recorder
        log. Called before the first turn, after every between-turn grade, before a detached grade
        and before an agent judge's turn.

        Raises:
            HandOverError: the environment could not hand them over (boundary sandbox).
        """
        ...

    async def healthy(self) -> bool | None:
        """Whether the environment itself still runs; ``None`` when that could not be learned in
        time. The pipeline asks after a crash, so a dead container is the sandbox's failure, not
        the harness's, and after a grade, which only a known stop discards. Never raises."""
        ...

    async def sweep(self) -> SweepReport:
        """Kill everything this environment started that the reap did not, and say what died.

        Raises:
            EnvError: the sweep did not run; no SweepReport stands for it.
        """
        ...

    def spare(self, proc: Process | None) -> None:
        """Name the one process that every sweep and the hand-over's kill leave alive while it is
        still that process; ``None`` clears it. `stop()` clears it first, so it dies there.

        Raises:
            EnvError: the driver cannot name ``proc`` by its identity: a local environment did
                not spawn it, or a docker one has no pid or no start ticks for it.
        """
        ...

    async def upload(self, local: Path, remote: str, *, mode: int | None = None, as_agent: bool = False) -> None:
        """Copy a host file or directory in. A directory's *contents* land in ``remote``.

        ``mode`` is a POSIX permission number such as ``0o644``. It is applied to the copied files;
        under docker the copied directories then get ``0o755``, and the local driver leaves them as
        they are. ``None`` applies no mode.

        ``as_agent`` writes it as the agent's user, for a file that lands where the agent already
        owns the path: a link the agent planted then redirects nothing it could not write itself.

        Raises:
            EnvError: the copy, or a step of it, failed.
        """
        ...

    async def download(self, remote: str, local: Path) -> None:
        """Copy a file or directory out to the host."""
        ...

    async def read(self, path: str) -> bytes:
        """One file's bytes, following links.

        Raises:
            FileNotFoundError: no such file, or the path is a FIFO, a socket or a device, whose
                read can block.
            IsADirectoryError: the path is a directory.
        """
        ...

    async def exists(self, path: str) -> bool:
        """Whether the path is there at all, following links."""
        ...

    async def walk(self, root: str) -> list[str]:
        """Every file and symlink under ``root``, as sorted paths relative to it."""
        ...

    async def realpath(self, path: str) -> str:
        """``path`` with every link resolved, as the environment sees it.

        Raises:
            FileNotFoundError: nothing resolved the path. A caller that checks containment reads
                that as "not inside".
        """
        ...

    async def remove(self, path: str) -> None:
        """Remove a file or a tree. A path that is not there is not an error.

        Raises:
            EnvError: the path is still there afterwards.
        """
        ...

    async def give_back(self) -> None:
        """Make the host user the owner of the workspace, so `preserve` can move and read it
        (ADR 0010#preserve-gives-workspace-back). Never raises.

        It ends the agent's processes first. A driver whose agent is the host user gives nothing back. Idempotent.
        """
        ...

    async def diff(self) -> list[str] | None:
        """What changed outside the workspace, or ``None`` when the driver cannot tell."""
        ...

    async def restored(self) -> Environment:
        """A new, unstarted environment from a capture of this one, for `grade_isolation: fresh`.

        It shares this environment's workspace, so this one must outlive it. The caller starts
        and stops it.

        Raises:
            EnvError: the capture failed, or the driver has no isolated copy to give.
        """
        ...


@contextlib.contextmanager
def staging_dir(prefix: str) -> Generator[Path]:
    """A fresh host directory to build a tree in for `stage_tree`, removed if the build raises.

    A build that returns hands the directory to `stage_tree`, which drops it either way.
    """
    staged = Path(tempfile.mkdtemp(prefix=prefix))
    try:
        yield staged
    except BaseException:
        shutil.rmtree(staged, ignore_errors=True)
        raise


async def stage_tree(env: Environment, staged: Path, remote: str, *, replace: bool, mode: int | None = None) -> None:
    """Put a materialised host tree at ``remote``, and drop the host copy either way.

    ``replace`` is the decision this exists to make visible. An upload MERGES, so a step that
    does not replace leaves whatever an earlier tree put there standing beside its own: a skill
    the plan does not offer, a shim for a tool nobody declared, a previous run's log. Three
    steps got that wrong the same way, which is why it is an argument rather than a convention.

    Merging is right only where the target is somebody else's directory that we add to -- the
    image's own `/root`, say.
    """
    try:
        if replace:
            await env.remove(remote)
        await env.upload(staged, remote, mode=mode)
    finally:
        await asyncio.to_thread(shutil.rmtree, staged, ignore_errors=True)


async def remove_after_failure(env: Environment, path: str) -> None:
    """Remove ``path``, logging a removal that failed. For an exception path only: the error in
    flight is the one to report.
    """
    try:
        await env.remove(path)
    except EnvError as exc:
        logger.warning("could not remove %s after a failure: %s", path, exc)


async def stage_config_files(env: Environment, config_files: Sequence[tuple[str, bytes]]) -> None:
    """Put each native settings file a launch carries where the harness asked for it, or a file the
    final grade writes into the workspace.

    The bytes travel through one host temp file per config file, dropped either way:
    `Environment` copies a path in, and a harness has no other way through the boundary. It is
    written as the agent: it lands after the hand-over, in paths the agent owns.
    """
    for remote, payload in config_files:
        staged = Path(tempfile.mkdtemp(prefix="coder_eval_launch_"))
        try:
            with tempfile.NamedTemporaryFile(dir=staged, delete=False) as handle:
                handle.write(payload)
                local = Path(handle.name)
            await env.upload(local, remote, as_agent=True)
        finally:
            await asyncio.to_thread(shutil.rmtree, staged, ignore_errors=True)


async def interrupt_then_reap(
    env: Environment, proc: Process, *, interrupt_seconds: float = 5, reap_seconds: float = 5
) -> int | None:
    """The one reap sequence, shared by both drivers (arch#environment-protocol).

    Interrupt the group and wait; then kill it whether or not the interrupt worked, and wait
    again. The kill is not a fallback: a ``&`` child ignores SIGINT and outlives its
    leader, so the group is still there after a clean interrupt. The two budgets are separate:
    a harness that handles SIGINT needs time to flush. Every await is bounded, and liveness is
    asked of the driver — under docker the host-side client is not the process. Returns the exit
    code, or ``None`` when it never arrived.
    """
    if await env.is_alive(proc):
        await env.interrupt(proc)
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(proc.wait(), interrupt_seconds)
    await env.kill(proc)
    if proc.returncode is None:
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(proc.wait(), reap_seconds)
    return proc.returncode
