"""Every argv and shell script the docker driver builds, and the rules that decide them.

Pure: no daemon, no clock, no filesystem beyond the existence check an extra mount needs. That
is what makes the argv shape testable, and the argv shape is where a value leaks if it leaks —
a passthrough variable is forwarded by *name*, so its value never reaches a command line this
project might log. `env/docker.py` holds the container's lifecycle and calls these.
"""

from __future__ import annotations

import os
import posixpath
import shlex
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from fnmatch import fnmatchcase
from pathlib import Path
from typing import Literal

from coder_eval.env.paths import DRIVE_PREFIX, GLOB_METACHARACTERS
from coder_eval.env.protocol import DOCKER_HOST_ALIAS, BuildError, EnvSpec, container_url
from coder_eval.schema.inputs.container_paths import (
    CONTAINER_ADAPTER_DIR,
    CONTAINER_GRADER_DIR,
    CONTAINER_HOME,
    CONTAINER_SKILLS_DIR,
    CONTAINER_WORK_DIR,
    is_reserved_container_path,
    vendor_mount_point,
)
from coder_eval.schema.inputs.credentials import credential_free_environ, is_credential_name
from coder_eval.schema.inputs.env_expand import expand_env_vars
from coder_eval.schema.inputs.sandbox import DockerDriverConfig
from coder_eval.schema.records.common import FailureBoundary


PID_MARK = "CODER_EVAL_PID"
"""What the wrapper writes on stderr before it `exec`s: the mark, the pid, the start ticks."""

GRADER_SH = f"{CONTAINER_GRADER_DIR}/sh"
"""The read-only busybox shell every wrapper runs, whatever the agent did to the image."""

VANISHED = "No such file or directory"
"""The busybox and musl text of ENOENT: the one error text a hand-over part ignores."""

_REWRITTEN_BY_VALUE = "LITELLM_BASE_URL"
"""The one variable forwarded with a value: the host rewrote its loopback, so the name alone
would forward an address the container cannot reach. A URL, not a credential."""

NEVER_FORWARDED = frozenset({"HOME"})
"""HOME is ``/root`` in the container. Forwarding the host's would point every tool
at a directory that is not there, so no driver and no export forwards it, even when listed."""


ADAPTER_PACKAGE_MOUNT = f"{CONTAINER_ADAPTER_DIR}/coder_eval_adapter"
"""Where the host's `coder_eval_adapter` directory is mounted read-only."""

ADAPTER_MODULE_MOUNT = f"{CONTAINER_ADAPTER_DIR}/adapter.py"
"""Where the plugin's `adapter.py` is mounted read-only."""


CONTAINER_PATHSEP = ":"
"""The container is POSIX whatever the host is: a Windows host's ``;`` would break its PATH."""

KEEPALIVE_MARGIN_SECONDS = 7200
"""How long a container lives after the task's timeout, for the work that timeout does not hold.

The bound starts when the container starts, and the first turn starts `run_limits.task_timeout`.
So the margin holds the whole build and `pre_run` before the deadline (with their retries), and
a retry sleep, the grade and `post_run` after it. No limit covers their sum. With the default
600-second timeout the bound is 7800 seconds, which is large for a usual task, but not a
guarantee.
"""

KEEPALIVE_CEILING_SECONDS = 43200
"""How long a container outlives a host that died, when the task sets no timeout."""

OWNER_HOST_LABEL = "org.coder-eval.owner-host"
"""The label naming the host and pid namespace whose process started a replicate container; a sweep lists by it."""

OWNER_PID_LABEL = "org.coder-eval.owner-pid"
"""The label naming that process's pid; a sweep removes the container only when the pid is dead."""


@dataclass(frozen=True)
class ContainerOwner:
    """The host and the process that started a container.

    ``host`` is the host name, plus the pid namespace where the platform names one: the scope in
    which ``pid`` means a process.
    """

    host: str
    pid: int

    def labels(self) -> list[str]:
        """The ``docker run`` flags that name this owner on the container."""
        return ["--label", f"{OWNER_HOST_LABEL}={self.host}", "--label", f"{OWNER_PID_LABEL}={self.pid}"]


LATE_START_MARK = "coder-eval: the command started after its deadline"
"""The stderr line of a grader script or a wrapper that its deadline guard stopped before it ran."""


def late_start_guard(deadline: int, *, date: str = "date") -> str:
    """The shell statement that, at or after ``deadline`` (epoch seconds by ``date``), writes
    `LATE_START_MARK` on stderr and exits 124 (ADR 0010#late-grader-start-does-nothing).

    ``date`` is the grader layer's, which the agent cannot replace, and without ``CAP_SYS_TIME`` the
    agent cannot set the clock that it reads."""
    return f'[ "$({date} +%s)" -lt {deadline} ] || {{ echo {shlex.quote(LATE_START_MARK)} >&2; exit 124; }}'


def grader_exec_argv(container: str, script: str, *, user: Sequence[str] = (), deadline: int) -> tuple[str, ...]:
    """The ``docker exec`` argv that runs ``script`` on the grader shell with PATH narrowed to the
    grader directory, so no tool it resolves can come from the image (``user`` is ``-u <id>``).

    The `late_start_guard` comes before ``script``, so a script that starts at or after
    ``deadline`` does not run.
    """
    guard = late_start_guard(deadline)
    return ("exec", *user, container, GRADER_SH, "-c", f"PATH={CONTAINER_GRADER_DIR}; export PATH; {guard}; {script}")


def is_env_pattern(entry: str) -> bool:
    """Whether a passthrough entry is an fnmatch pattern over names (it holds ``*``, ``?`` or ``[``)."""
    return any(char in entry for char in GLOB_METACHARACTERS)


def forwarded_names(docker: DockerDriverConfig, environ: Mapping[str, str]) -> list[str]:
    """Which names of ``environ`` pass the passthrough filter of ``docker``, sorted.

    The union of ``env_passthrough`` and ``env_passthrough_extra``, kept to the names actually
    present in ``environ``. An entry holding ``*``, ``?`` or ``[`` is a pattern over those names,
    which is what makes ``ANTHROPIC_*`` express a family rather than a list. Not what the
    container's config gets: that is `config_names`.
    """
    declared = set(docker.env_passthrough) | set(docker.env_passthrough_extra)
    found: set[str] = set()
    for entry in declared:
        if is_env_pattern(entry):
            found.update(name for name in environ if fnmatchcase(name, entry))
        elif entry in environ:
            found.add(entry)
    return sorted(found - NEVER_FORWARDED)


def config_names(docker: DockerDriverConfig, environ: Mapping[str, str]) -> list[str]:
    """The forwarded names that `docker run` sets on the container's own config, sorted: every one
    but a credential-named one, which reaches a container only through a launch or an exec's
    env-file (ADR 0009#no-credential-value-reaches)."""
    return [name for name in forwarded_names(docker, environ) if not is_credential_name(name)]


@dataclass(frozen=True, slots=True)
class ExtraMount:
    """One `extra_mounts` entry, expanded and checked by `validate_extra_mount`, its only maker:
    `run_argv` trusts an `ExtraMount` as checked."""

    source: str
    destination: str
    mode: Literal["ro", "rw"]

    @property
    def volume(self) -> str:
        """The ``docker run -v`` value."""
        return f"{self.source}:{self.destination}:{self.mode}"


def validate_extra_mount(mount: str, *, environ: Mapping[str, str]) -> ExtraMount:
    """One ``src:dst[:ro|rw]`` entry, expanded and checked, or a refusal naming what is wrong.

    The source expands against the host; the destination against the container, where ``~``
    and ``$HOME`` are `CONTAINER_HOME` and a ``~name`` is refused.
    Expansion reads a credential-free view of ``environ``, never ``environ`` itself: the spec's
    mapping is the whole host environment — it has to be, since each forwarded value and each
    task secret is read from it — so a task writing ``$ANTHROPIC_API_KEY:/data`` would otherwise mount a path
    named after a secret. Every message names ``mount``, the string the author wrote, and never
    the expansion.

    Raises:
        ValueError: the entry is malformed, the source is absent, or the destination names a
            user's home or shadows a framework-owned path.
    """
    head, body = (mount[:2], mount[2:]) if DRIVE_PREFIX.match(mount) else ("", mount)
    parts = body.split(":")
    if len(parts) < 2 or len(parts) > 3:
        raise ValueError(f"Invalid extra_mounts entry {mount!r}: expected `src:dst[:ro|rw]`.")
    source, raw_destination = head + parts[0], parts[1]
    mode = parts[2] if len(parts) == 3 else "ro"
    if not source:
        raise ValueError(f"Invalid extra_mounts entry {mount!r}: empty source path.")
    if not raw_destination:
        raise ValueError(f"Invalid extra_mounts entry {mount!r}: empty destination path.")
    expandable = credential_free_environ(environ)
    expanded_source = expand_env_vars(_expanduser(source), expandable).value
    in_container = {**expandable, "HOME": CONTAINER_HOME}
    destination = _clean(expand_env_vars(_container_expanduser(mount, raw_destination), in_container).value)
    if ":" in destination or ":" in expanded_source[len(head) :]:
        raise ValueError(f"Invalid extra_mounts entry {mount!r}: expansion introduced a ':' into a path.")
    if not destination.startswith("/"):
        detail = f"{raw_destination!r}" if destination == raw_destination else f"{raw_destination!r} (expanded)"
        raise ValueError(f"Invalid extra_mounts entry {mount!r}: destination must be an absolute path, got {detail}.")
    if mode not in ("ro", "rw"):
        raise ValueError(f"Invalid extra_mounts entry {mount!r}: mode must be 'ro' or 'rw'.")
    if not Path(expanded_source).exists():
        raise ValueError(f"Invalid extra_mounts entry {mount!r}: source path does not exist on host.")
    if is_reserved_container_path(destination):
        raise ValueError(
            f"Invalid extra_mounts entry {mount!r}: destination {destination!r} shadows a framework-owned mount."
        )
    return ExtraMount(source=expanded_source, destination=destination, mode=mode)


def _expanduser(path: str) -> str:
    """``~`` expanded, with a path that does not start with one left exactly as written.

    `Path.expanduser` normalises separators and drops a trailing slash, which would change a
    mount specification the author wrote deliberately.
    """
    return str(Path(path).expanduser()) if path.startswith("~") else path


def _clean(destination: str) -> str:
    """``destination`` as docker cleans it before it mounts: no ``.``, ``..``, repeated or trailing
    ``/``. `posixpath.normpath` keeps a leading ``//``, which docker does not."""
    if not destination.startswith("/"):
        return destination
    return "/" + posixpath.normpath(destination).lstrip("/")


def _container_expanduser(mount: str, path: str) -> str:
    """``~`` and ``~/x`` as `CONTAINER_HOME`, and any other path exactly as written.

    Raises:
        ValueError: ``path`` names a user's home (``~name``), which the framework cannot know.
    """
    if not path.startswith("~"):
        return path
    if path[1:2] not in ("", "/"):
        raise ValueError(
            f"Invalid extra_mounts entry {mount!r}: a destination cannot start with a named user's home (`~name`)."
        )
    return CONTAINER_HOME + path[1:]


def keepalive_seconds(spec: EnvSpec) -> int:
    """How long the container's own ``sleep`` runs: the task's timeout plus the margin, else the ceiling."""
    timeout = spec.task_timeout_seconds
    return KEEPALIVE_CEILING_SECONDS if timeout is None else timeout + KEEPALIVE_MARGIN_SECONDS


def run_argv(
    spec: EnvSpec,
    *,
    container: str,
    image: str,
    grader_volume: str,
    container_owner: ContainerOwner,
    mounts: Sequence[ExtraMount],
    workdir: str | None = None,
) -> list[str]:
    """The whole ``docker run`` command line for one replicate, labelled with ``container_owner``.

    ``mounts`` are the task's `extra_mounts`, already checked by `extra_mounts`.

    ``--init`` gives the container a real pid 1 that reaps orphans, which is what makes the sweep
    able to spare a known set rather than guess. ``--entrypoint sleep … <bound>`` replaces
    whatever the image would have run: the container is a place to `docker exec` into, and a task
    Dockerfile that sets its own CMD must not change that. It is a bound, so a container whose
    host died stops by itself.
    """
    docker = spec.sandbox.docker
    limits = spec.sandbox.limits
    argv = ["docker", "run", "-d", "--rm", "--init", "--name", container]
    argv += container_owner.labels()
    argv += ["--network", docker.network]
    if limits.max_memory_mb is not None:
        argv += ["--memory", f"{limits.max_memory_mb}m"]
    if limits.max_cpus is not None:
        argv += ["--cpus", str(limits.max_cpus)]
    if limits.max_pids is not None:
        argv += ["--pids-limit", str(limits.max_pids)]
    if limits.max_disk_mb is not None:
        argv += ["--storage-opt", f"size={limits.max_disk_mb}m"]
    argv += _forwarded(spec)
    argv += _mounts(spec, grader_volume=grader_volume, workdir=workdir, extras=mounts)
    if workdir is not None:
        argv += ["-w", workdir]
    argv += ["--entrypoint", "sleep", image, str(keepalive_seconds(spec))]
    return argv


def _forwarded(spec: EnvSpec) -> list[str]:
    """``--env NAME`` per `config_names` name, the one rewritten URL that carries a value, and the
    host alias on every bridge network, whatever is forwarded.

    A host-networked container shares the host's loopback, so the URL is reachable as written and
    the alias is not added: ``--add-host`` and ``--network host`` are a conflict docker refuses.
    """
    argv: list[str] = []
    network = spec.sandbox.docker.network
    names = config_names(spec.sandbox.docker, spec.environ)
    for name in names:
        if name == _REWRITTEN_BY_VALUE:
            continue
        argv += ["--env", name]
    if _REWRITTEN_BY_VALUE in names and network != "none":
        written = spec.environ[_REWRITTEN_BY_VALUE]
        value = container_url(written, network)
        argv += ["--env", _REWRITTEN_BY_VALUE if value == written else f"{_REWRITTEN_BY_VALUE}={value}"]
    if network == "bridge":
        argv += ["--add-host", f"{DOCKER_HOST_ALIAS}:host-gateway"]
    return argv


def _mounts(spec: EnvSpec, *, grader_volume: str, workdir: str | None, extras: Sequence[ExtraMount]) -> list[str]:
    """The bind mounts: the workspace, the read-only grader layer, the run's read-only skill trees,
    the adapter's two read-only files, the harness's read-only vendor dir, and the task's own extras.

    Under `working_dir` mode there is no workspace mount at all — the agent works in the image's
    own directory and `stop()` copies it out, so a bind mount would hide what the image baked in.
    The workspace is made absolute, because docker reads a relative source as a volume name.
    """
    argv: list[str] = []
    if workdir is None:
        argv += ["-v", f"{spec.workspace.absolute()}:{CONTAINER_WORK_DIR}"]
    argv += ["-v", f"{grader_volume}:{CONTAINER_GRADER_DIR}:ro"]
    if spec.skill_trees is not None:
        argv += ["-v", f"{spec.skill_trees.absolute()}:{CONTAINER_SKILLS_DIR}:ro"]
    if (adapter := spec.adapter) is not None:
        argv += ["-v", f"{adapter.package_dir.absolute()}:{ADAPTER_PACKAGE_MOUNT}:ro"]
        argv += ["-v", f"{adapter.module_file.absolute()}:{ADAPTER_MODULE_MOUNT}:ro"]
    if (vendor := vendor_mount(spec)) is not None:
        argv += ["-v", vendor]
    for mount in extras:
        argv += ["-v", mount.volume]
    return argv


def vendor_mount(spec: EnvSpec) -> str | None:
    """The read-only ``-v`` value of the spec's vendor dir (ADR 0028#vendor-dir-read-only), or ``None``.

    The refusal compares real paths, so neither ``..`` nor a symlink gets HOME past it; the mount
    keeps the dir's own name, which Node resolves a sibling package through.

    Raises:
        BuildError: on the TASK boundary, when the vendor dir is ``/`` or holds the host HOME, which
            the agent could then read.
    """
    if spec.vendor_dir is None:
        return None
    source = Path(os.path.normpath(spec.vendor_dir.absolute()))
    real, home = Path(os.path.realpath(source)), Path(os.path.realpath(Path.home()))
    if real == home or real in home.parents:
        raise BuildError(
            f"the vendor dir {source} holds the host HOME, and the agent can read the mount",
            boundary=FailureBoundary.TASK,
        )
    return f"{source}:{vendor_mount_point(source)}:ro"


def extra_mounts(spec: EnvSpec) -> tuple[ExtraMount, ...]:
    """Every entry of the spec, checked once, in order. `DockerEnvironment.start()` keeps the result.

    Raises:
        ValueError: an entry is refused, as `validate_extra_mount` refuses it.
    """
    return tuple(validate_extra_mount(mount, environ=spec.environ) for mount in spec.sandbox.docker.extra_mounts)


def _started_at(pid: int, ticks: str) -> str:
    """The shell test that ``pid`` still has the start ticks ``ticks`` (`/proc/<pid>/stat` field 22)."""
    started = f'"$(cut -d\\  -f22 /proc/{pid}/stat 2>/dev/null)"'
    return f"[ {started} = {shlex.quote(ticks)} ]"


SWEEP_PASSES = 5
"""How many times the sweep lists the processes again: a pass that killed something can have let a
forking process start another."""


def sweep_script(main_pid: int | None, spared: tuple[int, str] | None = None) -> str:
    """Kill every process in the container but the ones that were never the agent's.

    The spare set is pid 1, the container's own sleeper, and the sweeping shell itself. "Children
    of pid 1" is not the rule: a `setsid` escapee reparents to pid 1 later, so a sweep keyed on
    parentage would spare exactly the process that escaped. ``spared`` (a pid and its start ticks)
    joins the set only while the pid still has those ticks, so a recycled pid is killed. It lists
    again until a pass kills nothing new, at most `SWEEP_PASSES` passes; a last pass that still
    kills prints the pids on stderr and exits 1. A pid killed in an earlier pass and still listed
    (a zombie not yet reaped) is not counted again. Stdout is every pid it killed.
    """
    spare = " ".join(str(pid) for pid in (1, main_pid) if pid is not None)
    kept = "" if spared is None else f'{_started_at(*spared)} && spare="$spare {spared[0]}"; '
    return (
        f'spare="{spare} $$"; {kept}killed=""; pass=0; '
        "while :; do "
        'pids=$(ps -o pid= -A) || exit 1; new=""; '
        "for p in $pids; do "
        'case " $spare $killed " in *" $p "*) continue;; esac; '
        'kill -9 "$p" 2>/dev/null && new="$new $p"; '
        "done; "
        '[ -z "$new" ] && break; '
        'killed="$killed$new"; pass=$((pass + 1)); '
        f'if [ "$pass" -ge {SWEEP_PASSES} ]; then echo "still killing after {SWEEP_PASSES} passes:$new" >&2; '
        "echo $killed; exit 1; fi; "
        "done; echo $killed"
    )


def agent_user_flags(user: Literal["root"] | int) -> list[str]:
    """The ``docker exec`` flags that run a command as the agent: none for root, ``uid:uid`` for a
    uid, because a bare uid gets gid 0, root's group."""
    return [] if user == "root" else ["--user", f"{user}:{user}"]


def chown_script(owner: str, roots: Sequence[str], files: Sequence[str] = (), *, skip: Sequence[str] = ()) -> str:
    """Give ``owner`` every directory, symlink and singly-linked file under each root, then each
    file that is a regular file. A link is chowned itself, never its target; no mount is crossed;
    a regular file with more than one hard link is skipped. The caller makes sure no process of
    the new owner runs meanwhile, or it could swap a directory for a link during the walk.

    Each path in ``skip`` (a bind mount under a root) is left out with everything below it, and
    an entry that already has ``owner`` is skipped. An entry that disappears while the walk runs
    (ENOENT) is skipped: it has no owner to give. A root that is not a directory fails the script
    before any walk.

    Raises:
        ValueError: a root or a file is ``/``, however it is spelled.
    """
    if any(not posixpath.normpath(path).strip("/") for path in (*roots, *files)):
        raise ValueError("refusing to chown /")
    user, group = owner.split(":", 1)
    pruned = "".join(f"-path {shlex.quote(path)} -prune -o " for path in skip)
    unowned = f"! \\( -user {user} -group {group} \\) "
    kinds = "\\( -type d -o -type l -o -type f -links 1 \\)"
    trees = [f"find {shlex.quote(root)} -xdev {pruned}{unowned}{kinds} -exec chown -h {owner} {{}} +" for root in roots]
    singles = [
        f"if [ -f {shlex.quote(f)} ] && [ ! -L {shlex.quote(f)} ]; then chown {owner} {shlex.quote(f)}; fi"
        for f in files
    ]
    checks = [
        f"[ -d {shlex.quote(root)} ] || {{ echo {shlex.quote(f'{root}: not a directory')} >&2; exit 1; }}"
        for root in roots
    ]
    return "; ".join([*checks, *(_ignoring_vanished(part) for part in [*trees, *singles])]) + "; true"


def _ignoring_vanished(command: str) -> str:
    """``command`` as a script part that fails the whole script only for a real error.

    The command's stderr is kept. The part exits the script with 1 when the command failed and a
    stderr line does not hold the ENOENT text, or when it failed with no stderr at all (the empty
    line does not match, so ``grep -v`` prints it and exits 0). Only the other lines reach stderr.
    """
    report = f"printf '%s\\n' \"$e\" | grep -v {shlex.quote(VANISHED)} >&2 && exit 1"
    return f"e=$({command} 2>&1 >/dev/null) || {{ {report}; }}"


def exec_argv(container: str, *, cwd: str, user_flags: Sequence[str], env_flags: Sequence[str]) -> list[str]:
    """The ``docker exec`` tokens after the binary, up to the container name."""
    return ["exec", "-i", *user_flags, "-w", cwd, *env_flags, container]


def wrapper_argv(path_prepend: Sequence[str], *, deadline: int) -> list[str]:
    """The grader shell and the PATH prepend, ending where the command's own argv begins.

    The `late_start_guard` comes first and reads the grader layer's ``date``: a wrapper that the
    daemon starts at or after ``deadline`` runs nothing (ADR 0010#late-grader-start-does-nothing).

    An empty prepend leaves PATH as it is: an empty PATH entry is the current directory, which is
    the agent's workspace.

    The handshake is written before the `exec`, so the pid on stderr is the pid the command will
    have — the wrapper's own, which the `exec` keeps.
    """
    guard = late_start_guard(deadline, date=f"{CONTAINER_GRADER_DIR}/date")
    handshake = f'echo "{PID_MARK} $$ $({CONTAINER_GRADER_DIR}/cut -d\\  -f22 /proc/$$/stat)" >&2; '
    script = f'{guard}; if [ -n "$1" ]; then PATH="$1:$PATH"; export PATH; fi; shift; {handshake}exec "$@"'
    return [GRADER_SH, "-c", script, "sh", CONTAINER_PATHSEP.join(path_prepend)]


def wrapped(cmd: str | Sequence[str], path_prepend: Sequence[str], *, deadline: int) -> list[str]:
    """The wrapper, and then the command itself."""
    argv = [GRADER_SH, "-c", cmd] if isinstance(cmd, str) else list(cmd)
    return [*wrapper_argv(path_prepend, deadline=deadline), *argv]
