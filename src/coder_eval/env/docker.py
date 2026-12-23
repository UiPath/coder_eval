"""`DockerEnvironment`: one container per replicate, reached through `docker exec`.

The container runs its bounded `sleep` under `--init`, so pid 1 is a real reaper and the only
processes in the table are the ones the run started. Every command goes through a wrapper that
reports its in-container pid and that pid's start ticks before it `exec`s; an interrupt or a kill
names the command's in-container process group, never the container. The framework's own reads
run on the read-only busybox layer, not on tools the agent could have replaced.

Rationale: docs/adr/0010-the-environments.md#agent-code-gets-user
"""

from __future__ import annotations

import asyncio
import logging
import posixpath
import signal as signal_module
import tempfile
import uuid
from collections.abc import Mapping, Sequence
from pathlib import Path, PurePosixPath
from typing import Literal

from coder_eval.env import docker_files, docker_proc
from coder_eval.env.command_retry import retry_command
from coder_eval.env.docker_args import (
    ADAPTER_MODULE_MOUNT,
    ADAPTER_PACKAGE_MOUNT,
    ExtraMount,
    agent_user_flags,
    config_names,
    exec_argv,
    extra_mounts,
    run_argv,
    sweep_script,
    wrapped,
)
from coder_eval.env.docker_files import capture_tree
from coder_eval.env.docker_image import (
    ensure_grader_volume,
    ensure_handed_over,
    ensure_image,
    image_user,
    is_root_user,
    resolve_image,
    resolve_working_dir,
)
from coder_eval.env.docker_owner import LIVE_CONTAINERS, UNREMOVED, this_process
from coder_eval.env.docker_proc import (
    DOCKER,
    DOCKER_START_TIMEOUT_SECONDS,
    DOCKER_TIMEOUT_SECONDS,
    SIGNAL_TIMEOUT_SECONDS,
    Grader,
    await_ready,
    env_file,
    late_start_deadline,
    read_main_pid,
    repeatable,
    require_disk_limit_enforced,
    run_grader,
    run_refusal,
    start_slot,
)
from coder_eval.env.host import collect, remove_tree, spawn
from coder_eval.env.protocol import (
    DEVNULL,
    AdapterRuntime,
    AgentFiles,
    BuildError,
    CommandResult,
    EnvCapabilities,
    EnvError,
    EnvSpec,
    Process,
    SweepReport,
    interrupt_then_reap,
    refuse_path_overlay,
    remove_after_failure,
    require_ok,
    why_failed,
)
from coder_eval.kernel.retry import TIMED_OUT_RETRY
from coder_eval.kernel.timing import Clock, WallClock
from coder_eval.schema.inputs.container_paths import (
    CONTAINER_KIT_PYTHON,
    CONTAINER_KIT_SITE_PACKAGES,
    CONTAINER_SCRATCH_DIR,
    CONTAINER_SKILLS_DIR,
    CONTAINER_WORK_DIR,
)
from coder_eval.schema.inputs.enums import PreservationMode
from coder_eval.schema.records.common import FailureBoundary


logger = logging.getLogger(__name__)

SWEEP_SETTLE_SECONDS = 0.5
_CLIENT_NAMES = frozenset({"PATH", "PATHEXT", "HOME", "HOMEDRIVE", "HOMEPATH"})
_CLIENT_PREFIXES = ("DOCKER_", "BUILDX_")


class DockerEnvironment:
    """The agent's files on a bind mount and its processes inside a container of its own."""

    def __init__(self, spec: EnvSpec, *, clock: Clock | None = None, image: str | None = None) -> None:
        self._spec = spec
        self._clock = clock or WallClock()
        self._pinned_image = image
        self.container = _container_name(spec)
        self._digest: str | None = None
        self._workdir: str | None = None
        self._main_pid: int | None = None
        self._spared: tuple[int, str] | None = None
        self._captured = False
        self._capture_error: str | None = None
        self._committed_image: str | None = None
        self._host_scratch: Path | None = None
        self._extra_mounts: tuple[ExtraMount, ...] = ()

    @property
    def spec(self) -> EnvSpec:
        return self._spec

    @property
    def capabilities(self) -> EnvCapabilities:
        return EnvCapabilities(isolation="container", user=str(self._user))

    @property
    def _user(self) -> Literal["root"] | int:
        return self._spec.sandbox.docker.user

    @property
    def image_digest(self) -> str | None:
        return self._digest

    @property
    def workspace_root(self) -> PurePosixPath:
        return PurePosixPath(self._workdir or CONTAINER_WORK_DIR)

    @property
    def scratch_root(self) -> PurePosixPath:
        return PurePosixPath(CONTAINER_SCRATCH_DIR)

    @property
    def skill_trees_root(self) -> PurePosixPath | None:
        return PurePosixPath(CONTAINER_SKILLS_DIR) if self._spec.skill_trees is not None else None

    @property
    def adapter_runtime(self) -> AdapterRuntime:
        """The image kit's interpreter over the two read-only adapter mounts."""
        if self._spec.adapter is None:
            raise EnvError("the environment has no adapter files: its spec carries none")
        return AdapterRuntime(
            python=CONTAINER_KIT_PYTHON,
            site_packages=CONTAINER_KIT_SITE_PACKAGES,
            launcher=f"{ADAPTER_PACKAGE_MOUNT}/run.py",
            module=ADAPTER_MODULE_MOUNT,
        )

    @property
    def host_workspace(self) -> Path | None:
        """The bind-mount source, or ``None`` until a `working_dir` container has been captured.

        Under `working_dir` mode nothing is mounted: the agent works where the image says, and
        the tree reaches the host only when `stop()` copies it out.
        """
        if self._workdir is not None and not self._captured:
            return None
        return self._spec.workspace

    async def start(self) -> None:
        """Build or find the image, start the container, and make it answer.

        Anything that fails after `docker run` removes the container on the way out: a half-started
        environment must not be left for the atexit net to find.
        """
        async with start_slot():
            grader_volume = await ensure_grader_volume(self._docker)
        image = self._pinned_image or await resolve_image(self._spec, docker=self._docker)
        self._digest = await ensure_image(image, docker=self._docker)
        await self._refuse_a_non_root_image_user(image)
        self._workdir = await resolve_working_dir(self._spec, image=image, docker=self._docker)
        run_image = await self._handed_over_image(image, grader_volume) or image
        if self._workdir is None:
            await asyncio.to_thread(lambda: self._spec.workspace.mkdir(parents=True, exist_ok=True))
        self._extra_mounts = extra_mounts(self._spec)

        def run_now() -> list[str]:
            return run_argv(
                self._spec,
                container=self.container,
                image=run_image,
                grader_volume=grader_volume,
                container_owner=this_process(),
                mounts=self._extra_mounts,
                workdir=self._workdir,
            )

        async def run_once() -> CommandResult:
            UNREMOVED.add(self.container)
            return await self._docker(*run_now()[1:], env=self._run_env(), timeout_seconds=DOCKER_START_TIMEOUT_SECONDS)

        async with start_slot():
            started = await retry_command(
                run_once,
                policy=TIMED_OUT_RETRY,
                what=f"docker run {self.container}",
                retryable=lambda result: result.exit_code is None,
                before_retry=self._abandon_name,
            )
            if started.exit_code != 0:
                await self._removed_by_name(timed_out=started.exit_code is None)
                raise run_refusal(self.container, started, self._spec.sandbox.limits.max_disk_mb)
            LIVE_CONTAINERS.add(self.container)
            UNREMOVED.discard(self.container)
            try:
                await await_ready(self._grader, self.container)
                await docker_files.make_dir(self._root_grader, CONTAINER_SCRATCH_DIR, roots=True)
                self._main_pid = await read_main_pid(self._grader)
                await require_disk_limit_enforced(self._grader, self._spec.sandbox.limits.max_disk_mb)
            except BaseException:
                await self.stop()
                raise

    async def _removed_by_name(self, *, timed_out: bool) -> None:
        """``rm -f`` of the container by NAME, not through the live set: `docker run -d` can create a
        container and still exit non-zero. The name leaves `UNREMOVED` only when ``rm -f`` removed it
        and the run did not time out: the daemon can still create a ``timed_out`` run's container
        after the removal."""
        removed = await self._docker("rm", "-f", self.container, timeout_seconds=DOCKER_START_TIMEOUT_SECONDS)
        if not timed_out and removed.exit_code == 0:
            UNREMOVED.discard(self.container)

    async def _abandon_name(self) -> None:
        """Free the next run from the name that a timed-out run may still take: remove it by name,
        leave it to the exit net, and take a new one."""
        await self._removed_by_name(timed_out=True)
        self.container = _container_name(self._spec)

    async def _refuse_a_non_root_image_user(self, image: str) -> None:
        """A uid agent needs the image's own ``USER`` to be root: the framework's ``exec`` runs as it.

        Raises:
            BuildError: on the TASK boundary, naming the image, its ``USER`` and the fix.
        """
        if self._user == "root":
            return
        user = await image_user(image, docker=self._docker)
        if not is_root_user(user):
            raise BuildError(
                f"{image} sets USER {user!r}. A uid agent (sandbox.docker.user: {self._user}) needs a root image "
                + "USER, because the framework runs its commands as the image USER. Set sandbox.docker.user: root, "
                + "or use an image whose USER is root",
                boundary=FailureBoundary.TASK,
            )

    async def _handed_over_image(self, image: str, grader_volume: str) -> str | None:
        """The committed image with the uid's HOME that a uid runs; the record keeps the base id.

        A pinned base image (an agent judge's, a detached grade's) gets it too. A restored commit
        is run as it is: its HOME is the agent's already, and `stop()` removes it, so a cached copy
        of it would outlive it.
        """
        if self._committed_image is not None or self._user == "root" or self._digest is None:
            return None
        return await ensure_handed_over(
            image, self._digest, self._user, docker=self._docker, grader_volume=grader_volume
        )

    async def stop(self) -> None:
        """Clear the spare, capture a `working_dir` tree, remove the container and the image it was
        restored from, and drop the env files. Honours `preservation`. Idempotent.

        A restored environment removes only its container and its committed image: the workspace,
        its ownership and its `working_dir` capture belong to the source. The container
        is removed even when the capture is cancelled or the give-back raises, and the committed image
        or the `none` workspace is removed even when the container removal raises; the exception
        still propagates. A failed `rm` or `rmi` is a warning, not an error, and a container that
        `rm` did not remove stays for a second `stop()` and the exit net.
        """
        self._spared = None
        committed = self._committed_image
        restored = committed is not None
        try:
            if not restored and self._workdir is not None and not self._captured and self.container in LIVE_CONTAINERS:
                try:
                    await self._capture_working_dir()
                except (EnvError, OSError) as exc:
                    # Kept, not swallowed: under `working_dir` this copy IS the artifact capture, and
                    # `preserve` otherwise reports "no host-side workspace" with no trace of why.
                    self._capture_error = str(exc)
        finally:
            await self._remove_all(committed)

    async def _remove_all(self, committed: str | None) -> None:
        """Remove the host scratch, the container (after the give-back) and the image or workspace."""
        if self._host_scratch is not None:
            remove_tree(self._host_scratch)
            self._host_scratch = None
        try:
            if self.container in LIVE_CONTAINERS:
                try:
                    if committed is None:
                        await self.give_back()
                finally:
                    await self._remove_container()
        finally:
            if committed is not None:
                removed_image = await self._docker("rmi", "-f", committed, timeout_seconds=DOCKER_TIMEOUT_SECONDS)
                if removed_image.exit_code != 0:
                    logger.warning("could not remove image %s: %s", committed, why_failed(removed_image))
            elif self._spec.preservation is PreservationMode.NONE:
                await asyncio.to_thread(remove_tree, self._spec.workspace)

    async def _remove_container(self) -> None:
        removed = await self._docker("rm", "-f", self.container, timeout_seconds=DOCKER_TIMEOUT_SECONDS)
        if removed.exit_code == 0:
            LIVE_CONTAINERS.discard(self.container)
        else:
            logger.warning(
                "could not remove container %s: %s; it stays for the exit net", self.container, why_failed(removed)
            )

    def _scratch_dir(self) -> Path:
        """The host directory for env files, made on first use and removed by `stop()`."""
        if self._host_scratch is None:
            self._host_scratch = Path(tempfile.mkdtemp(prefix="coder_eval_docker_"))
        return self._host_scratch

    @property
    def capture_error(self) -> str | None:
        """Why a `working_dir` capture failed, when one did."""
        return self._capture_error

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
        try:
            result = await collect(
                self.exec_stream(
                    cmd, cwd=cwd, env=env, path_prepend=path_prepend, stdin=stdin, as_agent=as_agent, hold=False
                ),
                cmd,
                clock=self._clock,
                timeout_seconds=timeout_seconds,
                on_timeout=lambda handle: interrupt_then_reap(self, handle, interrupt_seconds=1, reap_seconds=0),
                raise_unstarted=raise_unstarted,
            )
        except EnvError:
            if as_agent:
                require_ok(await self._kill_the_agent(), f"kill the agent's processes in {self.container}")
            raise
        if as_agent:
            require_ok(await self._kill_the_agent(), f"kill the agent's processes in {self.container}")
        return result

    async def exec_stream(
        self,
        cmd: str | Sequence[str],
        *,
        cwd: str | None = None,
        env: Mapping[str, str] | None = None,
        path_prepend: Sequence[str] = (),
        stdin: int = DEVNULL,
        as_agent: bool = False,
        hold: bool = True,
    ) -> Process:
        """Spawn through the wrapper, so the command's in-container pid is known before it runs.

        The env-file holds the task secrets (`EnvSpec.secrets`) and ``env`` over them.
        ``hold`` keeps the overlay file until `stop()`, which a streamed command needs because
        `docker exec` reads it when the command starts. `exec` waits for the command itself, so
        it drops the file as soon as that returns.
        """
        overlay = {**self._spec.secrets, **(env or {})}
        refuse_path_overlay(overlay)
        with env_file(overlay, self._scratch_dir(), keep=hold) as flags:
            user_flags = agent_user_flags(self._user) if as_agent else []
            workdir = cwd or str(self.workspace_root)
            argv = [
                DOCKER,
                *exec_argv(self.container, cwd=workdir, user_flags=user_flags, env_flags=flags),
                *wrapped(cmd, path_prepend, deadline=late_start_deadline(DOCKER_START_TIMEOUT_SECONDS)),
            ]
            proc = await spawn(argv, cwd=None, env=self._client_env(), stdin=stdin)
            handle = Process(proc=proc)
            # INSIDE the block, and load-bearing: the `docker` client reads `--env-file` while it
            # starts the command, and the handshake is the first moment the command is known to
            # be running. Removing the file at spawn instead races the read, and the overlay
            # vanishes with a "no such file or directory" that names the framework, not the task.
            await self._handshake(handle, cmd)
        return handle

    async def interrupt(self, proc: Process) -> None:
        await self._signal_group(proc, signal_module.SIGINT)

    async def kill(self, proc: Process) -> None:
        await self._signal_group(proc, signal_module.SIGKILL)  # pyright: ignore[reportAttributeAccessIssue] — the docker driver needs a POSIX host (ADR 0010#docker-needs-a-posix)

    async def _signal_group(self, proc: Process, sig: signal_module.Signals) -> None:
        """Signal the command's group inside the container, never the container itself.

        Signalling an exited process does nothing rather than raising.
        """
        if proc.inner_pid is None:
            if proc.returncode is not None:
                return
            raise EnvError("no in-container pid; refusing to signal the container itself")
        await docker_proc.signal_container_group(self._grader, proc.inner_pid, sig)

    async def is_alive(self, proc: Process) -> bool:
        """Whether the process *inside* the container is running — not the client that waits on it."""
        if proc.inner_pid is None:
            return proc.returncode is None
        listed = await self._grader(
            f"ps -o pid=,stat= -A | awk '$1=={proc.inner_pid}{{print $2}}'", timeout_seconds=SIGNAL_TIMEOUT_SECONDS
        )
        state = listed.stdout.strip()
        return bool(state) and not state.startswith("Z")

    async def hand_over(self, build: AgentFiles) -> None:
        """Give a uid agent its workspace, HOME and recorder log; nothing for root."""
        if self._user != "root":
            mounts = [mount.destination for mount in self._extra_mounts]
            await docker_proc.hand_over(self._root_grader, self._kill_the_agent, self._user, build, mounts=mounts)

    async def give_back(self) -> None:
        """The bind-mounted workspace back to the host user, the agent's processes killed first.

        A `working_dir` copy is the host user's already, and a stopped container gives nothing back.
        """
        if self._workdir is None and self.container in LIVE_CONTAINERS:
            await docker_proc.give_back(self._root_grader, self._kill_the_agent, str(self.workspace_root))

    async def _root_grader(self, script: str, *, timeout_seconds: float = DOCKER_TIMEOUT_SECONDS) -> CommandResult:
        return await self._grader(script, user=("-u", "0"), timeout_seconds=timeout_seconds)

    async def _kill_the_agent(self) -> CommandResult:
        return await repeatable(
            self._agent_grader, sweep_script(self._main_pid, self._spared), what=f"kill the agent in {self.container}"
        )

    async def _agent_grader(self, script: str, *, timeout_seconds: float = DOCKER_TIMEOUT_SECONDS) -> CommandResult:
        return await self._grader(script, user=agent_user_flags(self._user), timeout_seconds=timeout_seconds)

    async def healthy(self) -> bool | None:
        """Whether the container is still running; ``None`` when the client gave no answer in time."""
        state = await self._docker(
            "inspect", "-f", "{{.State.Running}}", self.container, timeout_seconds=SIGNAL_TIMEOUT_SECONDS
        )
        if state.error is not None:
            return None
        return state.exit_code == 0 and state.stdout.strip() == "true"

    async def sweep(self) -> SweepReport:
        """Kill everything in the container but pid 1, the container's own sleeper, the sweeper and
        the spared process while it is still that process.

        "Children of pid 1" is not the rule: a `setsid` escapee reparents to pid 1 later, so a
        sweep keyed on parentage spares exactly the process that escaped.
        """
        result = require_ok(
            await repeatable(self._grader, sweep_script(self._main_pid, self._spared), what=f"sweep {self.container}"),
            f"sweep {self.container}",
        )
        killed = tuple(sorted(int(pid) for pid in result.stdout.split() if pid.isdigit()))
        if killed:
            await asyncio.sleep(SWEEP_SETTLE_SECONDS)
        return SweepReport(killed)

    def spare(self, proc: Process | None) -> None:
        """Spare ``proc`` by its in-container pid and start ticks, or clear the spare.

        Raises:
            EnvError: ``proc`` has no in-container pid or no start ticks (a client that ended before
                its pid line).
        """
        if proc is None:
            self._spared = None
            return
        if proc.inner_pid is None or proc.start_ticks is None:
            raise EnvError("cannot spare a process without an in-container pid and its start ticks")
        self._spared = (proc.inner_pid, proc.start_ticks)

    async def upload(self, local: Path, remote: str, *, mode: int | None = None, as_agent: bool = False) -> None:
        """A uid run makes an upload with a ``mode``, or any upload under scratch, root's, and writes
        one ``as_agent`` as the agent, through a root-owned copy in scratch, so a link the agent
        planted redirects nothing."""
        uid = self._user != "root"
        if as_agent and uid:
            staged = f"{self.scratch_root}/handoff/{uuid.uuid4().hex}"
            try:
                await self.upload(local, staged, mode=0o644)
                await docker_files.hand_off(self._agent_grader, staged, remote)
            except BaseException:
                await remove_after_failure(self, staged)
                raise
            await self.remove(staged)
            return
        owner = self._root_grader if uid and (mode is not None or self._in_scratch(remote)) else None
        await docker_files.upload(self._file_grader(remote), owner, self._copy, local, remote, self.container, mode)

    async def download(self, remote: str, local: Path) -> None:
        return await docker_files.download(self._grader, self._copy, remote, local, self.container)

    async def read(self, path: str) -> bytes:
        return await docker_files.read(self._grader, path)

    async def walk(self, root: str) -> list[str]:
        return await docker_files.walk(self._grader, root)

    async def exists(self, path: str) -> bool:
        return await docker_files.exists(self._grader, path)

    async def realpath(self, path: str) -> str:
        return await docker_files.realpath(self._grader, path)

    async def remove(self, path: str) -> None:
        await docker_files.remove(self._file_grader(path), path)

    def _file_grader(self, path: str) -> Grader:
        """The root grader for a path under scratch, else the image ``USER``'s: framework material
        under scratch is root's; a root ``rm -rf`` elsewhere could follow an
        agent's link."""
        return self._root_grader if self._in_scratch(path) else self._grader

    def _in_scratch(self, path: str) -> bool:
        return PurePosixPath(posixpath.normpath(path)).is_relative_to(self.scratch_root)

    async def _copy(self, source: str, destination: str) -> CommandResult:
        return await self._docker("cp", source, destination, timeout_seconds=DOCKER_TIMEOUT_SECONDS)

    async def diff(self) -> list[str] | None:
        """What the agent changed outside its workspace, with the framework's own paths masked."""
        result = await self._docker("diff", self.container, timeout_seconds=DOCKER_TIMEOUT_SECONDS)
        return docker_files.changed_paths(result, [mount.destination for mount in self._extra_mounts])

    async def restored(self) -> DockerEnvironment:
        """`docker commit`, and a new environment over the committed image with the same workspace.

        A commit does not hold the bind-mounted workspace, so this environment must outlive the
        new one; the new one's `stop()` leaves the workspace to it and removes the image.
        """
        result = require_ok(
            await self._docker("commit", self.container, timeout_seconds=DOCKER_TIMEOUT_SECONDS),
            f"commit {self.container}",
        )
        image = result.stdout.strip()
        restored = DockerEnvironment(self._spec, clock=self._clock, image=image)
        restored._committed_image = image
        return restored

    async def _handshake(self, handle: Process, cmd: str | Sequence[str]) -> None:
        await docker_proc.handshake(handle, cmd, timeout_seconds=DOCKER_START_TIMEOUT_SECONDS)

    async def _capture_working_dir(self) -> None:
        """Copy the image's own working directory out through the capture filter.

        The tree is extracted through `capture_member`, so a credential store or a harness's own
        HOME folder (`EnvSpec.capture_ignore`) baked into the image's HOME is never written to the
        run directory, not even by a capture that fails. It
        lands in a sibling ``<workspace>.partial`` and is renamed onto the workspace only when
        complete; a failed capture removes the partial tree, so the workspace never holds half a
        capture and a detached grade refuses rather than scoring it.

        Raises:
            EnvError: the capture failed.
        """
        workspace = self._spec.workspace
        partial = workspace.with_name(f"{workspace.name}{PARTIAL_CAPTURE_SUFFIX}")
        await asyncio.to_thread(remove_tree, partial)
        try:
            await capture_tree(
                self.container,
                str(self.workspace_root),
                partial,
                env=self._client_env(),
                timeout_seconds=DOCKER_TIMEOUT_SECONDS,
                extra_ignore=self._spec.capture_ignore,
            )
            await asyncio.to_thread(_publish_capture, partial, workspace)
        except BaseException:
            await asyncio.to_thread(remove_tree, partial)
            raise
        self._captured = True

    async def _grader(
        self, script: str, *, user: Sequence[str] = (), timeout_seconds: float = DOCKER_TIMEOUT_SECONDS
    ) -> CommandResult:
        """Run a shell script on the read-only busybox layer, whatever the agent did to the image.

        PATH is the grader directory and nothing else. Running the grader *shell* is not enough:
        the tools it then resolves — `cat`, `find`, `ps` — would come from the image's PATH, and
        an agent with root replaces those. Narrowing PATH is what makes the grader layer's guarantee real
        rather than nominal, and it is why nothing the framework reads with may be an image tool.
        A script that the daemon starts after its client gave up does nothing (`run_grader`).
        """
        return await run_grader(self._docker, self.container, script, user=user, timeout_seconds=timeout_seconds)

    async def _docker(
        self,
        *args: str,
        env: Mapping[str, str] | None = None,
        timeout_seconds: float = DOCKER_TIMEOUT_SECONDS,
        stdin: int = DEVNULL,
    ) -> CommandResult:
        """One `docker` client invocation on the host, with the client's own environment."""
        client = {**self._client_env(), **(env or {})}
        return await docker_proc.run_docker([DOCKER, *args], env=client, timeout_seconds=timeout_seconds, stdin=stdin)

    def _client_env(self) -> dict[str, str]:
        return client_environ(self._spec.environ)

    def _run_env(self) -> dict[str, str]:
        """The client environment plus the values `--env NAME` forwards by name, no credential among them.

        Name-only forwarding copies the value from the *client's* environment, so a passthrough
        name the client does not hold forwards nothing. Putting the value here rather than in the
        argv is the whole point: it never reaches a command line anything might log.
        """
        names = config_names(self._spec.sandbox.docker, self._spec.environ)
        return {**self._client_env(), **{name: self._spec.environ[name] for name in names}}


def _container_name(spec: EnvSpec) -> str:
    return f"coder-eval-{spec.safe_task_id.lower()}-{uuid.uuid4().hex[:12]}"


def client_environ(environ: Mapping[str, str]) -> dict[str, str]:
    """What the `docker` CLI itself needs of ``environ``: its own configuration and its builder
    selection, never the task's overlay or credentials.
    """
    return {
        name: value for name, value in environ.items() if name in _CLIENT_NAMES or name.startswith(_CLIENT_PREFIXES)
    }


PARTIAL_CAPTURE_SUFFIX = ".partial"
"""The suffix of the sibling a `working_dir` capture is extracted into before it is complete."""


def _publish_capture(partial: Path, workspace: Path) -> None:
    """Rename a complete capture onto ``workspace``. Under `working_dir` only a capture fills the
    workspace, so an earlier capture there is replaced whole."""
    if not partial.exists():
        partial.mkdir(parents=True)
    remove_tree(workspace)
    partial.replace(workspace)
