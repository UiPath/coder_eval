"""Run a single task inside a fresh Docker container.

Host-side counterpart of the in-container ``coder-eval _run-task-internal``
subcommand. Responsible for: rendering the docker-run argv, bind-mounting task
inputs and an output dir, streaming container stdout to the host log, and
reading back ``task.json`` (the only artifact that crosses the boundary).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import re
import reprlib
import shutil
import subprocess
import tempfile
import uuid
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, TextIO

import yaml

from coder_eval.config import settings
from coder_eval.evaluation.judge_persistence import TASK_JSON_TRANSCRIPT_EXCLUDE
from coder_eval.isolation.egress import (
    DOCKER_HOST_ALIAS,
    EGRESS_PROXY_MODULE,
    PROXY_ENV_NAMES,
    EgressHandle,
    EgressPlan,
    egress_scope,
    enter_grading,
    forwarded_env_names,
    grading_denials,
    read_proxy_log,
    resolve_egress_targets,
    rewrite_loopback_for_container,
    task_container_egress_argv,
)
from coder_eval.isolation.errors import DockerRunError, EgressSetupError
from coder_eval.logging_config import DEFAULT_LOG_TAIL_MAX_BYTES
from coder_eval.models import (
    CONTAINER_GRADE_WORKSPACE,
    CONTAINER_INPUT_DIR,
    CONTAINER_OUTPUT_DIR,
    CONTAINER_PLUGINS_DIR,
    CONTAINER_REFERENCE_DIR,
    CONTAINER_TASK_DIR,
    CONTAINER_WORK_DIR,
    IN_CONTAINER_ENV,
    RESERVED_CONTAINER_DIRS,
    AgentKind,
    ContainerContext,
    DockerDriverConfig,
    EvaluationResult,
    FinalStatus,
    PreservationMode,
    ResourceLimits,
    SandboxConfig,
)
from coder_eval.orchestration.evaluation import resolve_host_reference_dir
from coder_eval.path_utils import (
    DOCKER_LOG_FILENAME,
    EGRESS_GRADING_ACK_FILENAME,
    EGRESS_GRADING_ACK_OK,
    EGRESS_GRADING_REQUEST_FILENAME,
    EGRESS_LOG_FILENAME,
    PRIOR_RESULT_FILENAME,
    REFERENCE_COPY_IGNORE,
    TASK_JSON_FILENAME,
    ignore_patterns_and_symlinks,
    rmtree_restrictive,
    write_text_atomic,
)
from coder_eval.streaming.callbacks import safe_emit
from coder_eval.streaming.wire import deserialize_event, has_prefix
from coder_eval.utils import get_default_docker_image_tag


if TYPE_CHECKING:
    from coder_eval.models import ResolvedTask
    from coder_eval.streaming.callbacks import StreamCallback


logger = logging.getLogger(__name__)


# Container-side paths (CONTAINER_WORK_DIR/_INPUT_DIR/_OUTPUT_DIR/_TASK_DIR,
# RESERVED_CONTAINER_DIRS) are imported above from models.container_paths and
# kept in lockstep with docker/coder_eval_entrypoint.sh.

# MUST equal the `COPY` destination in docker/Dockerfile (drift-guarded by a test).
# Rationale: .claude/notes/isolation.md § The entrypoint and the image contract
CONTAINER_ENTRYPOINT = "/usr/local/bin/coder_eval_entrypoint.sh"

# DENYLIST of top-level entries the per-task RW copy of ~/.claude skips. Matched by
# basename at every level, so anything unlisted (settings.json, .credentials.json,
# plugins/) is copied through.
# Rationale: .claude/notes/isolation.md § The lean ~/.claude copy
CLAUDE_COPY_IGNORE = (
    "projects",
    "shell-snapshots",
    "todos",
    "session-env",
    "security",
    "cache",
    "file-history",
    "backups",
    "downloads",
    "sessions",
    "telemetry",
    "history.jsonl",
    "*.lock",
    # Volatile per-session churn rewritten by the live host CLI (race-prone):
    "statsig",
    ".statusline_cache",
    "paste-cache",
    "tasks",
)

# The live host dir is rewritten while we walk it, so a file can vanish mid-copy.
# Rationale: .claude/notes/isolation.md § The lean ~/.claude copy
CLAUDE_COPY_MAX_ATTEMPTS = 3

# The runner touches this file while alive; the in-container watchdog exits if it
# goes stale. Lives in the output dir, which is bind-mounted into the container.
# Rationale: .claude/notes/isolation.md § The heartbeat watchdog is armed only inside a container
HEARTBEAT_FILENAME = ".coder_eval_host_heartbeat"
HEARTBEAT_INTERVAL_SECONDS = 2.0
HEARTBEAT_STALE_SECONDS = 20
_GRADING_REQUEST_POLL_SECONDS = 0.25
EGRESS_DENIED_IN_GRADING_KEY = "egress_denied_in_grading"

# asyncio's StreamReader caps a line at 64 KiB by default, which a single stream
# event can exceed. The same KIND of guard as Orchestrator._POST_RUN_STREAM_LIMIT,
# but deliberately far larger (64 MiB vs 256 KiB) — do not unify them downward: a
# whole-file tool input on this stream tore the container down before task.json.
# Rationale: .claude/notes/isolation.md § The stdout line limit
STDOUT_LINE_LIMIT_BYTES = 64 * 1024 * 1024  # 64 MiB

_MASK_WARNING = "Masking non-skill path %s under plugin root %s (anti-cheat: only skills stay readable)."
_MASK_STANDDOWN_WARNING = (
    "Anti-cheat mask stood down for plugin root %s: its whole tree is the declared skill surface "
    '(e.g. manifest `skills: "."`), so nothing is masked. Any eval material colocated here is READABLE '
    "to the agent — move it outside the plugin root."
)


async def _heartbeat_loop(heartbeat_path: Path) -> None:
    """Write a monotonic counter to ``heartbeat_path`` every interval until cancelled.

    Pair with the in-container watchdog in ``run_task_internal_command``:
    container exits when the counter stops advancing for longer than
    ``HEARTBEAT_STALE_SECONDS``. We write content (not just touch) because
    bind-mount mtime on macOS Docker Desktop's gRPC-FUSE / VirtioFS can
    lag by seconds; a content-encoded counter survives stalled mtime
    semantics. Falls back gracefully if writes start failing.
    """
    counter = 0
    try:
        while True:
            counter += 1
            try:
                await asyncio.to_thread(heartbeat_path.write_text, str(counter), encoding="utf-8")
            except OSError as exc:
                logger.warning("Heartbeat write failed: %s", exc)
            await asyncio.sleep(HEARTBEAT_INTERVAL_SECONDS)
    except asyncio.CancelledError:
        pass


def _network_name(network: str, egress: EgressHandle | None) -> str:
    """The ``--network`` value; ``llm_only`` without its sidecar refuses rather than falls back to bridge."""
    if network == "llm_only":
        if egress is None:
            raise DockerRunError("network: llm_only needs its egress sidecar; refusing to fall back to bridge.")
        return egress.network
    return network


def _remove_grading_handshake(output_dir: Path) -> None:
    for name in (EGRESS_GRADING_REQUEST_FILENAME, EGRESS_GRADING_ACK_FILENAME):
        (output_dir / name).unlink(missing_ok=True)


async def _serve_grading_request(output_dir: Path, egress: EgressHandle) -> None:
    """Switch the sidecar to its grading phase once the container asks, then answer in the ack file."""
    request = output_dir / EGRESS_GRADING_REQUEST_FILENAME
    while not await asyncio.to_thread(request.exists):
        await asyncio.sleep(_GRADING_REQUEST_POLL_SECONDS)
    try:
        await enter_grading(egress)
        reply = EGRESS_GRADING_ACK_OK
        logger.info("Egress sidecar %s switched to its grading phase.", egress.sidecar)
    except EgressSetupError as exc:
        logger.warning("%s", exc)
        reply = f"error: {exc}"
    # Atomic: the run dir is writable from the container, so a planted symlink is replaced, never followed.
    try:
        await asyncio.to_thread(write_text_atomic, output_dir / EGRESS_GRADING_ACK_FILENAME, reply)
    except OSError as exc:
        logger.warning("Could not answer the egress grading request in %s: %s", output_dir, exc)


async def _stop_grading_watch(watch: asyncio.Task[None], output_dir: Path) -> None:
    """Cancel the grading watcher and remove the handshake files; a failure here is only a warning."""
    watch.cancel()
    try:
        with contextlib.suppress(asyncio.CancelledError):
            await watch
    except Exception as exc:
        logger.warning("The egress grading watcher failed: %s", exc)
    try:
        await asyncio.to_thread(_remove_grading_handshake, output_dir)
    except OSError as exc:
        logger.warning("Could not remove the egress grading handshake files in %s: %s", output_dir, exc)


def _prepare_egress_dir(egress_dir: Path) -> None:
    """Stage this host's own proxy module for the sidecar's read-only bind mount.

    The host's copy, not the image's, so the code under test is the boundary that
    runs. Readable by the sidecar's uid 65534.
    """
    egress_dir.mkdir()
    shutil.copy2(Path(__file__).resolve().parents[1] / EGRESS_PROXY_MODULE, egress_dir / EGRESS_PROXY_MODULE)
    grant_container_access(egress_dir, writable=False)


def _preflight() -> None:
    """Verify ``docker`` is on PATH and the daemon is reachable.

    Cheaper than letting ``docker run`` fail mid-flight: a missing binary
    yields a clear error before we stage inputs or burn the run_dir.
    """
    if shutil.which("docker") is None:
        raise DockerRunError(
            "docker CLI not found on PATH. Install Docker Desktop or set up Docker engine before driver: docker."
        )
    try:
        subprocess.run(
            ["docker", "version", "--format", "{{.Server.Version}}"],
            check=True,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=5,
        )
    except FileNotFoundError as exc:
        # Race: PATH check passed but the binary disappeared before exec.
        raise DockerRunError("docker CLI vanished between PATH check and exec.") from exc
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
        raise DockerRunError("docker daemon is not responding. Start Docker Desktop or check `docker info`.") from exc


def _preflight_image_contract(image: str, dockerfile: Path | None) -> None:
    """Refuse, before a billed container starts, an image that cannot honor this host's contract.

    The one reader of the ``org.coder-eval.version`` label. A missing label always refuses.
    A label that differs from the host's installed version refuses unless
    ``settings.allow_image_skew`` is set, which downgrades it to a warning. A source checkout
    has no packaged version, so skew is not computable there: warn and continue. An inspect
    or daemon failure is debug-logged and left for ``docker run`` to report.

    Advisory only: ``DockerRunner._assert_contract_echoed`` is the authoritative check.

    Raises:
        DockerRunError: The label is absent, or it differs and the escape hatch is off.

    Rationale: .claude/notes/isolation.md § The image version preflight
    """
    from importlib.metadata import PackageNotFoundError, version

    try:
        result = subprocess.run(
            [
                "docker",
                "image",
                "inspect",
                "--format",
                '{{ index .Config.Labels "org.coder-eval.version" }}',
                image,
            ],
            check=True,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=10,
        )
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, FileNotFoundError) as exc:
        # Image absent locally or inspect failed: let `docker run` raise the canonical
        # error. Suppressed rather than raised because argv-logging paths reach here
        # even when the image is fine, and would then double-fail.
        logger.debug("Pre-flight image inspect failed for %s: %s", image, exc)
        return
    # `docker inspect` renders a missing label as "" (the Go template zero value); older clients print "<no value>".
    image_version = result.stdout.strip()
    if not image_version or image_version == "<no value>":
        base = get_default_docker_image_tag()
        subject = f"Image built from {dockerfile}" if dockerfile is not None else f"Image {image}"
        raise DockerRunError(
            f"{subject} is not a coder-eval runtime image (missing the org.coder-eval.version label). "
            + "The container must run the in-container orchestrator, so the image must be the framework "
            + f"image (built via `make docker-image`) or start `FROM {base}` and only add task-specific "
            + "layers on top. See docs/DOCKER_ISOLATION.md."
        )
    try:
        host_version = version("coder-eval")
    except PackageNotFoundError:
        logger.warning(
            "coder-eval has no installed package version (a source checkout?), so image %s (coder_eval %s) "
            + "cannot be checked against the host. Continuing; the contract echo still applies.",
            image,
            image_version,
        )
        return
    if image_version == host_version:
        return
    message = (
        f"Image {image} runs coder_eval {image_version} but the host runs {host_version}. Rebuild it with "
        + "`make docker-image` (then rebuild any image derived from it), or set ALLOW_IMAGE_SKEW=1 to run a "
        + "deliberately different image without the reproducibility guarantee."
    )
    if settings.allow_image_skew:
        logger.warning("%s Continuing because ALLOW_IMAGE_SKEW is set.", message)
        return
    raise DockerRunError(message)


_CONTAINER_NAME_INVALID = re.compile(r"[^a-zA-Z0-9_.-]")

# A leading Windows drive letter. Bare ``C:`` is deliberately not matched.
# Rationale: .claude/notes/isolation.md § Extra mounts and reserved destinations
_DRIVE_PREFIX = re.compile(r"^[A-Za-z]:[\\/]")


def _sanitize_container_name_component(s: str) -> str:
    """Strip characters Docker rejects in `--name` so dataset row IDs work.

    Suite/row tasks have ids like ``suite_id/row_id``; ``/`` is invalid in
    Docker names. Anything outside ``[a-zA-Z0-9_.-]`` collapses to ``_``.
    """
    return _CONTAINER_NAME_INVALID.sub("_", s)


# Single source of truth in models.container_paths; extra-mount destinations and
# WORKDIR both reject these.
_RESERVED_MOUNT_DESTS = RESERVED_CONTAINER_DIRS


def _validate_extra_mount(spec: str) -> str:
    """Sanity-check a ``-v`` mount spec and return a normalized form.

    Defends against typos that would silently expose the host fs to the
    container, and against mount specs that shadow framework-owned mounts.
    Normalizes BOTH sides by expanding ``~`` and ``$VAR`` so authors can
    write portable specs. Returns the (possibly rewritten) spec to feed
    back into argv.

    Notes:
      - Destinations are expanded too. A container path that has to match a
        host-valued var (``$SKILLS_REPO_PATH``) would otherwise have to be
        hardcoded per machine.
      - Mode is REQUIRED. Forgetting ``:ro`` is the single most common way
        to accidentally hand the container RW access to a host directory,
        so we make the author write it explicitly.
      - Destinations colliding with framework mounts (``/work``, ``/``,
        etc.) are rejected outright.
    """
    # The container side is always POSIX, so only the source can carry a drive letter.
    if _DRIVE_PREFIX.match(spec):
        head, body = spec[:2], spec[2:]
    else:
        head, body = "", spec
    parts = body.split(":")
    if len(parts) < 2 or len(parts) > 3:
        raise ValueError(f"Invalid extra_mounts entry {spec!r}: expected `src:dst[:ro|rw]`.")
    src, raw_dst = head + parts[0], parts[1]
    # Default read-only: mounting host paths RW by default is the wrong sandbox stance.
    mode = parts[2] if len(parts) == 3 else "ro"
    if not src:
        raise ValueError(f"Invalid extra_mounts entry {spec!r}: empty source path.")
    if not raw_dst:
        raise ValueError(f"Invalid extra_mounts entry {spec!r}: empty destination path.")
    # Expanded before the absolute-path check: that is the point.
    expanded_src = os.path.expandvars(os.path.expanduser(src))
    dst = os.path.expandvars(os.path.expanduser(raw_dst))
    # HAZARD: a variable expanding to a ':' would add fields to the rebuilt spec,
    # silently moving the destination or widening the mode.
    if ":" in dst or ":" in expanded_src[len(head) :]:
        raise ValueError(f"Invalid extra_mounts entry {spec!r}: expansion introduced a ':' into a path.")
    if not dst.startswith("/"):
        # expandvars leaves an unset var verbatim, so typos land here.
        detail = f"{raw_dst!r}" if dst == raw_dst else f"{raw_dst!r} (expanded to {dst!r})"
        raise ValueError(f"Invalid extra_mounts entry {spec!r}: destination must be an absolute path, got {detail}.")
    if mode not in ("ro", "rw"):
        raise ValueError(f"Invalid extra_mounts entry {spec!r}: mode must be 'ro' or 'rw'.")
    if not Path(expanded_src).exists():
        raise ValueError(f"Invalid extra_mounts entry {spec!r}: source path does not exist on host.")
    # Checked in EXPANDED form: a var could itself expand to a reserved path, and a
    # ``/work/...`` destination shadows the input/output tree.
    dst_norm = dst.rstrip("/") or "/"
    if dst_norm in _RESERVED_MOUNT_DESTS or dst_norm.startswith(CONTAINER_WORK_DIR + "/"):
        raise ValueError(
            f"Invalid extra_mounts entry {spec!r}: destination {dst_norm!r} shadows a framework-owned mount."
        )
    return f"{expanded_src}:{dst}:{mode}"


class DockerBuildError(DockerRunError):
    """Raised when ``docker build`` itself fails (the image never builds).

    A subclass of :class:`DockerRunError` so existing ``except DockerRunError``
    handlers still catch it, but distinct so the failure is recorded as
    :data:`FinalStatus.BUILD_FAILED` (an environment/setup failure) rather than
    a generic ERROR. Carries the full build log so the runner can persist it to
    ``docker.log`` -- without this, a build failure happens before ``run_dir``
    exists and the task vanishes with no log and no task.json.
    """

    def __init__(self, message: str, *, build_log: str = "") -> None:
        super().__init__(message)
        self.build_log = build_log


def _assert_workspace_not_reserved(path: str) -> None:
    """Reject a workspace dir that collides with a framework-reserved container path.

    Defense-in-depth against the same ``RESERVED_CONTAINER_DIRS`` set the
    ``SandboxConfig`` validator uses: a concrete path is already validated at the
    model layer, but an ``"auto"``-detected image WORKDIR (or a directly built
    argv) has not been -- so re-check here before it reaches ``docker run -w``.
    """
    norm = path.rstrip("/") or "/"
    if norm in RESERVED_CONTAINER_DIRS or norm.startswith(CONTAINER_WORK_DIR + "/"):
        raise DockerRunError(f"working_dir {path!r} collides with a framework-reserved container path (/, /work/*).")


def _resolve_workspace_dir(cfg_working_dir: str | None, image: str) -> str | None:
    """Resolve the concrete agent workspace path (docker WORKDIR alignment).

    ``None`` -> ``None`` (feature off). A concrete path -> re-asserted + returned.
    ``"auto"`` -> the image's WORKDIR via ``docker image inspect`` (falling back to
    ``/root`` on an empty / ``"/"`` WORKDIR or any inspect failure -- never crash
    the run over WORKDIR detection, mirroring ``_preflight_image_contract``'s inspect handling).
    """
    if cfg_working_dir is None:
        return None
    if cfg_working_dir == "auto":
        resolved = "/root"
        try:
            result = subprocess.run(
                ["docker", "image", "inspect", "--format", "{{.Config.WorkingDir}}", image],
                check=True,
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=10,
            )
            workdir = result.stdout.strip()
            if workdir and workdir != "/":
                resolved = workdir
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired, FileNotFoundError) as exc:
            logger.debug("WORKDIR inspect failed for %s; falling back to /root: %s", image, exc)
        cfg_working_dir = resolved
    _assert_workspace_not_reserved(cfg_working_dir)
    return cfg_working_dir


def _copy_claude_home(host_claude_dir: Path, claude_copy: Path) -> None:
    """Copy the host ``~/.claude`` into ``claude_copy`` with bounded retries.

    The harness itself runs inside Claude Code, so the *live* host ``~/.claude``
    is actively rewritten (small state JSON, session ephemera) while this walks
    it. Under ``--max-parallel>1`` N tasks copy it concurrently, and a file that
    vanishes or is rewritten mid-walk makes ``shutil.copytree`` raise
    ``FileNotFoundError`` / ``shutil.Error`` (both ``OSError`` subclasses). Left
    uncaught that propagates to ``run_single``'s broad ``except`` and flips an
    otherwise-passing task to ``FinalStatus.ERROR`` — scoring identical agent
    output differently by luck of timing. ``CLAUDE_COPY_IGNORE`` already drops the
    noisiest churn dirs; this retries the residual race a bounded number of times
    (clearing the partial copy between attempts) before giving up. Persistent
    failure still raises — at that point it is a real problem (e.g. perms), and
    the container could not authenticate without ``~/.claude`` anyway.
    """
    last_exc: OSError | None = None
    for attempt in range(1, CLAUDE_COPY_MAX_ATTEMPTS + 1):
        try:
            shutil.copytree(
                host_claude_dir,
                claude_copy,
                ignore=shutil.ignore_patterns(*CLAUDE_COPY_IGNORE),
                # AS symlinks, not followed: a self-referential marketplace link
                # makes a following walk recurse infinitely.
                # Rationale: .claude/notes/isolation.md § The lean ~/.claude copy
                symlinks=True,
                ignore_dangling_symlinks=True,
                dirs_exist_ok=True,
            )
            return
        except OSError as exc:  # FileNotFoundError / shutil.Error — transient under concurrent host churn
            last_exc = exc
            # Clear the partial tree so the retry (dirs_exist_ok) starts clean.
            shutil.rmtree(claude_copy, ignore_errors=True)
            logger.warning(
                "Copy of host ~/.claude failed (attempt %d/%d), retrying: %s",
                attempt,
                CLAUDE_COPY_MAX_ATTEMPTS,
                exc,
            )
    raise DockerRunError(
        f"Failed to copy host ~/.claude into the container staging dir after {CLAUDE_COPY_MAX_ATTEMPTS} "
        + f"attempts (last error: {last_exc}). The host dir may be churning faster than the copy "
        + "completes, or be unreadable."
    ) from last_exc


def grant_container_access(root: Path, *, writable: bool) -> list[tuple[Path, int]]:
    """Widen ``root`` (recursively) so the container can reach it without DAC caps.

    COUNTERPART to the ``--cap-drop DAC_OVERRIDE --cap-drop DAC_READ_SEARCH`` in
    :meth:`DockerRunner._build_argv`: the container is root but owns no
    framework-owned mount, so every access it makes is an "other" access. Semantics
    match ``chmod -R o+rwX`` (``o+rX`` when ``writable=False``). ``writable=False``
    is load-bearing, not cosmetic -- it keeps ``/work/references`` off the list of
    things the agent can overwrite.

    Returns ``(path, original_mode)`` for every entry it changed, so a caller that
    widened a tree it does not own can put it back (see :func:`restore_modes`).
    No-op on Windows.

    Rationale: .claude/notes/isolation.md § grant_container_access
    """
    widened_paths: list[tuple[Path, int]] = []
    if os.name == "nt":  # pragma: no cover - POSIX mode bits are meaningless here
        return widened_paths
    extra = 0o006 if writable else 0o004
    for path in (root, *root.rglob("*")):
        # HAZARD: chmod follows symlinks, so widening one would re-mode its target --
        # for the ~/.claude copy, an arbitrary path outside the staging tree.
        if path.is_symlink():
            continue
        try:
            mode = path.lstat().st_mode & 0o7777
        except OSError:  # pragma: no cover - raced away mid-walk; nothing to widen
            continue
        widened = mode | extra
        if path.is_dir() or mode & 0o100:
            widened |= 0o001
        if widened != mode:
            os.chmod(path, widened)
            widened_paths.append((path, mode))
    return widened_paths


def restore_modes(widened: list[tuple[Path, int]]) -> None:
    """Put back the modes :func:`grant_container_access` widened.

    Needed for exactly one mount, and the asymmetry is the point. ``input_dir``
    and ``output_dir`` are staging directories the harness created for this one
    dispatch and deletes afterwards, so widening them is scoped to their whole
    lifetime. The GRADED WORKSPACE is neither: with ``--workspace`` it is an
    arbitrary operator directory, and otherwise it is the run's preserved
    ``artifacts/`` tree that outlives the grade. Leaving those world-writable
    means any other local uid on a shared or CI host can afterwards rewrite the
    artifacts a criterion reads -- i.e. change the verdict -- or plant an
    executable in the tree.

    Best-effort and never raises: this runs in a ``finally`` beside the staging
    cleanup, and a failed restore must not mask the container's own outcome.
    """
    for path, mode in reversed(widened):
        try:
            if not path.is_symlink():
                os.chmod(path, mode)
        except OSError as exc:  # pragma: no cover - raced away or removed by the container
            logger.warning("Could not restore mode on %s: %s", path, exc)


def _quarantine_record(task_json: Path, suffix: str, label: str) -> None:
    """Move a refused container record aside, best-effort.

    Call it before raising a refusal. The run dir is bind-mounted, so a record left
    readable as ``task.json`` is read straight off disk by a later ``--resume`` or
    run-level rebuild, publishing exactly the row that was refused. The sidecar name
    is not matched by ``rglob("task.json")``.

    Never masks the caller's raise: a failed move is logged and swallowed.
    """
    sidecar = task_json.with_suffix(task_json.suffix + suffix)
    try:
        os.replace(task_json, sidecar)  # atomic; overwrites any stale prior sidecar
        logger.warning("Quarantined the refused %s record to %s", label, sidecar)
    except OSError as exc:
        logger.warning("Could not quarantine %s: %s", task_json, exc)


class DockerRunner:
    """Spawns a per-task container and reconstructs the EvaluationResult.

    One instance per task. Stateless across tasks -- batch execution just
    instantiates N runners concurrently.
    """

    def __init__(
        self,
        rt: ResolvedTask,
        preservation_mode: PreservationMode = PreservationMode.DIRECT_WRITE,
        stream_callback: StreamCallback | None = None,
        verbose: bool = False,
        grade: bool = True,
        prior_result: EvaluationResult | None = None,
        grade_workspace: Path | None = None,
    ) -> None:
        self.rt = rt
        self.preservation_mode = preservation_mode
        self.stream_callback = stream_callback
        self.verbose = verbose
        # DETACHED GRADE. Both set together or neither: `prior_result` is the
        # already-executed row the in-container Orchestrator seeds from, and
        # `grade_workspace` is the host directory that run left behind, mounted at
        # CONTAINER_GRADE_WORKSPACE and ADOPTED rather than recreated.
        # Rationale: .claude/notes/isolation.md § Grading a docker row inside a container
        self.prior_result = prior_result
        self.grade_workspace = grade_workspace
        if (prior_result is None) != (grade_workspace is None):
            raise ValueError("prior_result and grade_workspace must be passed together")
        # Forwarded via context.json: a run-level decision by the CLI, not
        # recoverable from the staged task.yaml on the other side.
        self.grade = grade
        # Set by _prepare_host_mounts: the lean RW copy of ~/.claude. None when
        # there is none to forward or CODER_EVAL_NO_CLAUDE_MOUNT is set.
        self._claude_mount_src: Path | None = None
        # A throwaway COPY of the reference, mounted read-WRITE. Both are
        # load-bearing -- see _prepare_reference_mount.
        self._reference_mount_src: Path | None = None
        # Host path the copy came from, cached by _prepare_reference_mount so the
        # argv builder doesn't re-stat it (and re-emit its warning).
        self._reference_source_dir: Path | None = None
        # A throwaway COPY of the task dir, mounted read-WRITE so the agent-turn
        # window can chmod it. None when the task has no task_file.
        self._task_dir_mount_src: Path | None = None
        # Resolved in run() (needs the built image for "auto"). Concrete WORKDIR the
        # agent runs at + copies out from; None = standard artifacts workspace.
        self._workspace_dir: str | None = None
        self._staged_context: ContainerContext | None = None

    @property
    def _docker_config(self) -> DockerDriverConfig:
        return self.rt.task.sandbox.docker

    @property
    def _limits(self) -> ResourceLimits:
        return self.rt.task.sandbox.limits

    async def run(self) -> EvaluationResult:
        """Run the task in a container and return the parsed EvaluationResult.

        The container is responsible for producing ``task.json`` in
        ``CONTAINER_OUTPUT_DIR``. This raises ``DockerRunError`` when the image is
        refused before the container starts, when the container produces no usable
        ``task.json``, or when its result does not echo the staged contract; the
        batch dispatcher converts that to an ERROR-status EvaluationResult.
        """
        _preflight()
        # Side-effecting, so it runs in a worker thread like the other docker calls.
        try:
            image = await asyncio.to_thread(self._build_image)
        except DockerBuildError as exc:
            # The build precedes run_dir/docker.log and task.json, so persist the
            # log and a BUILD_FAILED record before re-raising.
            # Rationale: .claude/notes/isolation.md § A container that produced no task.json
            await self._record_build_failure(exc)
            raise
        dockerfile = Path(self._docker_config.dockerfile_path) if self._docker_config.dockerfile_path else None
        await asyncio.to_thread(_preflight_image_contract, image, dockerfile)
        await asyncio.to_thread(self.rt.run_dir.mkdir, parents=True, exist_ok=True)

        # Docker WORKDIR alignment: config value / "auto" -> inspect / fallback /root.
        # None keeps the standard artifacts workspace.
        self._workspace_dir = await asyncio.to_thread(_resolve_workspace_dir, self._docker_config.working_dir, image)

        # Stage only the inputs. The OUTPUT dir is the host's run_dir itself,
        # bind-mounted at the same path inside the container, so paths are symmetric.
        # Sanitize task_id: dataset ids are ``suite_id/row_id`` and ``/`` breaks mkdtemp.
        safe_staging_id = _sanitize_container_name_component(self.rt.task.task_id)
        staging = Path(await asyncio.to_thread(tempfile.mkdtemp, prefix=f"coder_eval_docker_{safe_staging_id}_"))
        input_dir = staging / "input"
        await asyncio.to_thread(input_dir.mkdir)
        output_dir = self.rt.run_dir.resolve()
        # Bound BEFORE the try: the `finally` restores it, and `_stage_inputs`
        # can raise before the widening happens.
        widened_workspace: list[tuple[Path, int]] = []
        heartbeat_task: asyncio.Task[None] | None = None
        log_path = self.rt.run_dir / DOCKER_LOG_FILENAME

        try:
            egress_plan = self._resolve_egress_plan()
            await self._stage_inputs(input_dir)

            # Stable and UNIQUE so cancellation can target it: PID alone collides
            # under --max-parallel >1. Sanitized and truncated -- dataset row ids break
            # docker name validation, and a 30-char cap collided on shared prefixes.
            short_uuid = uuid.uuid4().hex[:8]
            safe_task_id = _sanitize_container_name_component(self.rt.task.task_id)[:80]
            container_name = f"coder-eval-{safe_task_id}-r{self.rt.replicate_index}-{os.getpid()}-{short_uuid}"
            # Side-effecting prep _build_argv must NOT do: argv rendering stays pure
            # so it is testable without a docker daemon. Cleaned up with `staging`.
            await asyncio.to_thread(self._prepare_host_mounts, staging)
            await asyncio.to_thread(self._prepare_reference_mount, staging)
            await asyncio.to_thread(self._prepare_task_dir_mount, staging)
            egress_dir = staging / "egress"
            if egress_plan is not None:
                try:
                    await asyncio.to_thread(_prepare_egress_dir, egress_dir)
                except OSError as exc:
                    raise EgressSetupError(f"network: llm_only could not stage the egress proxy: {exc}") from exc
            # AFTER staging, BEFORE the container starts: the DAC caps are dropped, so
            # every framework-owned mount must be reachable through its `other` bits.
            # Writable so the entry point can delete the staged task.yaml/context.json.
            # Rationale: .claude/notes/isolation.md § grant_container_access
            await asyncio.to_thread(grant_container_access, input_dir, writable=True)
            await asyncio.to_thread(grant_container_access, output_dir, writable=True)
            if self.grade_workspace is not None:
                # The one mount whose files the harness did NOT create, so the owner
                # bits cannot be assumed -- and the one that SURVIVES the dispatch,
                # which is why it is recorded and restored in the `finally` below.
                widened_workspace = await asyncio.to_thread(grant_container_access, self.grade_workspace, writable=True)
            # Primed before the egress sidecar too: it bind-mounts this one file, and a
            # missing single-file `-v` source makes Docker create a directory there.
            heartbeat_path = output_dir / HEARTBEAT_FILENAME
            await asyncio.to_thread(heartbeat_path.touch)
            heartbeat_task = asyncio.create_task(_heartbeat_loop(heartbeat_path))
            scope: contextlib.AbstractAsyncContextManager[EgressHandle | None] = (
                egress_scope(
                    container_name=container_name,
                    image=get_default_docker_image_tag(),
                    egress_dir=egress_dir,
                    heartbeat=heartbeat_path,
                    stale_seconds=HEARTBEAT_STALE_SECONDS,
                    plan=egress_plan,
                    log_path=self.rt.run_dir / EGRESS_LOG_FILENAME,
                )
                if egress_plan is not None
                else contextlib.nullcontext(None)
            )
            async with scope as egress:
                argv = self._build_argv(
                    input_dir, output_dir, container_name=container_name, image=image, egress=egress
                )
                logger.info("Running task '%s' in docker: %s", self.rt.task.task_id, " ".join(argv))
                if egress is not None:
                    try:
                        await asyncio.to_thread(_remove_grading_handshake, output_dir)
                    except OSError as exc:
                        raise EgressSetupError(
                            f"network: llm_only could not clear a stale grading request: {exc}"
                        ) from exc
                proc = await asyncio.create_subprocess_exec(
                    *argv,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.STDOUT,
                    limit=STDOUT_LINE_LIMIT_BYTES,
                )
                log_fh = await asyncio.to_thread(log_path.open, "w", encoding="utf-8")
                grading_watch = (
                    asyncio.create_task(_serve_grading_request(output_dir, egress))
                    if egress is not None and egress.plan.grading_phase
                    else None
                )
                # HAZARD: `docker run --rm` does NOT propagate a kill daemon-side, so
                # without this `finally` Ctrl-C leaves the container burning budget.
                # Rationale: .claude/notes/isolation.md § A container that produced no task.json
                try:
                    returncode = await self._stream_container_output(proc, log_fh)
                finally:
                    await asyncio.to_thread(log_fh.close)
                    # Cancelled mid-flight: kill the container AND the docker CLI subprocess, best-effort.
                    if proc.returncode is None:
                        await self._kill_container(proc, container_name)
                    if grading_watch is not None:
                        await _stop_grading_watch(grading_watch, output_dir)

                result = await self._parse_result_or_raise(output_dir, returncode, log_path)
                if egress is not None and self.grade:
                    await self._record_grading_denials(result, egress, output_dir / TASK_JSON_FILENAME)
                return result
        except EgressSetupError as exc:
            await self._write_synthetic_task_json(self.rt.run_dir / TASK_JSON_FILENAME, exc)
            raise
        finally:
            if heartbeat_task is not None:
                heartbeat_task.cancel()
                # Narrowed so a genuine KeyboardInterrupt / SystemExit from a parallel sibling still propagates.
                with contextlib.suppress(asyncio.CancelledError):
                    await heartbeat_task
            # rmtree_restrictive, not ignore_errors: `staging` holds the references
            # copy, which a container killed mid-turn leaves at mode 000.
            # Rationale: .claude/notes/isolation.md § Why the framework mounts are writable copies
            await asyncio.to_thread(rmtree_restrictive, staging)
            # The graded workspace is the caller's tree, not ours; give it back
            # the modes it had. See `restore_modes`.
            await asyncio.to_thread(restore_modes, widened_workspace)

    def _container_network(self) -> str:
        """The network this container joins: a detached grade with ``grading_network: bridge`` gets ``bridge``."""
        cfg = self._docker_config
        if self.grade_workspace is not None and cfg.network == "llm_only" and cfg.grading_network == "bridge":
            return "bridge"
        return cfg.network

    def _resolve_egress_plan(self) -> EgressPlan | None:
        """This container's ``network: llm_only`` allowlists, or None for any other network.

        ``execute`` keeps the agent's allowlist, a detached grade gets the grading one from
        the start, and a graded run switches when its grading starts.

        Raises:
            EgressSetupError: A forwarded URL, judge ``base_url`` or ``AWS_REGION`` cannot be allowlisted.
        """
        if self._container_network() != "llm_only":
            return None
        try:
            targets = tuple(resolve_egress_targets(self.rt.task, env=os.environ, settings=settings))
        except ValueError as exc:
            raise EgressSetupError(str(exc)) from exc
        cfg = self._docker_config
        if not self.grade:
            return EgressPlan(targets)
        grading_any = cfg.grading_network == "bridge"
        grading_targets = () if grading_any else tuple(t for t in cfg.grading_egress_allowlist if t not in targets)
        if self.grade_workspace is not None:
            return EgressPlan(tuple(sorted({*targets, *grading_targets})))
        return EgressPlan(targets, grading_targets, grading_any, grading_phase=True)

    async def _record_grading_denials(self, result: EvaluationResult, egress: EgressHandle, task_json: Path) -> None:
        """Record the hosts grading was refused in ``environment_info``; the row's status is kept.

        Rationale: .claude/notes/isolation.md § Why a refused grading host does not change the status
        """
        proxy_log = await read_proxy_log(egress)
        if proxy_log is None:
            logger.warning(
                "Task '%s': could not read the log of egress sidecar %s, so refused grading hosts are not recorded.",
                self.rt.task.task_id,
                egress.sidecar,
            )
            return
        denied = grading_denials(proxy_log, whole_log=self.grade_workspace is not None)
        previous = result.environment_info.pop(EGRESS_DENIED_IN_GRADING_KEY, None)
        if not denied and previous is None:
            return
        if denied:
            hosts = ", ".join(denied)
            logger.warning(
                "Task '%s': network: llm_only refused grading access to %s. If a criterion needs one, add it to "
                + "sandbox.docker.grading_egress_allowlist in the task file and grade the run again "
                + "(`coder-eval evaluate <task.yaml> <task_run_dir>`).",
                self.rt.task.task_id,
                hosts,
            )
            result.environment_info[EGRESS_DENIED_IN_GRADING_KEY] = hosts
        try:
            await asyncio.to_thread(
                write_text_atomic, task_json, result.model_dump_json(indent=2, exclude=TASK_JSON_TRANSCRIPT_EXCLUDE)
            )
        except OSError as exc:
            logger.warning("Could not record the refused grading hosts in %s: %s", task_json, exc)

    async def _stage_inputs(self, input_dir: Path) -> None:
        """Serialise the post-override TaskDefinition and the ``ContainerContext`` into the
        staging ``input_dir`` (``task.yaml`` + ``context.json``), keeping the contract on
        ``self._staged_context``. Pure I/O off the event loop.
        """
        # POST-override, not rt.source_yaml: _apply_cli_overrides has since mutated
        # rt.task in-memory and the container must see those mutations.
        # Rationale: .claude/notes/isolation.md § The container contract
        task_yaml_in = input_dir / "task.yaml"
        # noqa: CE051 — the host resolves the driver for its own container; the authored block rides in the contract.
        # Rationale: .claude/notes/orchestration.md § The host-side driver rewrite
        execution_sandbox = SandboxConfig.model_validate({**self.rt.task.sandbox.model_dump(), "driver": "tempdir"})  # noqa: CE051
        execution_task = self.rt.task.model_copy(update={"sandbox": execution_sandbox})
        # Point each mounted plugin at its container path; the host path (relative,
        # $VAR, or absolute) need not exist inside the container.
        plugin_mounts = self._plugin_mounts()
        if plugin_mounts and execution_task.agent is not None:
            plugins = [
                {**plugin, "path": plugin_mounts[i][1]} if i in plugin_mounts else plugin
                for i, plugin in enumerate(execution_task.agent.plugins or [])
            ]
            execution_task = execution_task.model_copy(
                update={"agent": execution_task.agent.model_copy(update={"plugins": plugins})}
            )

        def _dump_task_yaml() -> str:
            return yaml.safe_dump(execution_task.model_dump(mode="json"), sort_keys=False)

        task_yaml_text = await asyncio.to_thread(_dump_task_yaml)
        await asyncio.to_thread(task_yaml_in.write_text, task_yaml_text, encoding="utf-8")
        self._staged_context = ContainerContext(
            variant_id=self.rt.variant_id,
            replicate_index=self.rt.replicate_index,
            config_lineage=self.rt.config_lineage,
            preservation_mode=self.preservation_mode,
            grade=self.grade,
            regrade=self.prior_result is not None,
            source_yaml=self.rt.source_yaml,
            host_task_file=str(self.rt.task_file) if self.rt.task_file else None,
            workspace_dir=self._workspace_dir,
            authored_sandbox=self.rt.task.sandbox.model_copy(deep=True),
        )
        await asyncio.to_thread(
            (input_dir / "context.json").write_text,
            self._staged_context.model_dump_json(indent=2),
            encoding="utf-8",
        )
        if self.prior_result is not None:
            # Carried whole (the trajectory criteria read is the ORIGINAL run's) minus its echo,
            # which an image that predates the echo would otherwise hand back as its own.
            staged_prior = self.prior_result.model_copy(deep=True)
            if staged_prior.environment_info:
                staged_prior.environment_info.pop("container_contract", None)
            await asyncio.to_thread(
                (input_dir / PRIOR_RESULT_FILENAME).write_text,
                staged_prior.model_dump_json(indent=2),
                encoding="utf-8",
            )

    async def _stream_container_output(self, proc: asyncio.subprocess.Process, log_fh: TextIO) -> int:
        """Stream the container's stdout, returning its exit code.

        Wire-format lines emit to the host ``StreamCallback``; plain lines are written
        to ``docker.log``. A single over-limit line is dropped (degrade, not die) — the
        ``readline`` ``ValueError`` resyncs at the next newline. Runs as the inner-``try``
        body of ``run``; the caller owns the ``finally`` cleanup, so this helper never
        touches the heartbeat/log-fh/container teardown.
        """
        assert proc.stdout is not None
        # Explicit readline loop (not `async for`) so a single over-limit line
        # degrades to a dropped line instead of tearing the task down.
        # Rationale: .claude/notes/isolation.md § The stdout line limit
        while True:
            try:
                raw_line = await proc.stdout.readline()
            except ValueError:
                # readline() drains the offending bytes and resyncs at the next
                # newline. task.json crosses via the bind mount, not stdout.
                logger.warning(
                    "Dropped a stdout line over %d bytes from task %r's container; continuing to stream.",
                    STDOUT_LINE_LIMIT_BYTES,
                    self.rt.task.task_id,
                )
                continue
            if not raw_line:
                break
            line = raw_line.decode("utf-8", errors="replace").rstrip("\n")
            # Three-way split: wire-prefixed and parses -> the host StreamCallback
            # (canonical destination, not echoed to docker.log); prefixed but
            # unparseable -> wire bug, preserved raw so it is not lost; no prefix ->
            # plain log line.
            if has_prefix(line):
                event = deserialize_event(line)
                if event is not None:
                    safe_emit(self.stream_callback, event)
                    continue
                # fall through to log preservation
            log_fn = logger.info if self.verbose else logger.debug
            log_fn("[docker:%s] %s", self.rt.task.task_id, line)
            await asyncio.to_thread(log_fh.write, line + "\n")
            await asyncio.to_thread(log_fh.flush)
        return await proc.wait()

    async def _kill_container(self, proc: asyncio.subprocess.Process, container_name: str) -> None:
        """Best-effort teardown when cancelled mid-stream with the container still alive.

        Called from ``run``'s inner ``finally`` (after the log-fh close; the heartbeat is
        cancelled later, after the egress teardown, so a live sidecar never goes stale),
        guarded by ``if proc.returncode is None``. ``docker run --rm`` does NOT propagate
        a host-side kill to the daemon, so kill the container by name and then the docker
        CLI subprocess. No exception leaks from cleanup; suppression is narrowed to
        CancelledError so KeyboardInterrupt / SystemExit from parallel siblings propagate.
        """
        logger.warning("Cleanup: killing container %s", container_name)
        try:
            kill_result = await asyncio.to_thread(
                subprocess.run,
                ["docker", "kill", container_name],
                capture_output=True,
                check=False,
                timeout=10,
            )
            if kill_result.returncode == 0:
                logger.info("Container %s killed cleanly.", container_name)
            else:
                # Usually the container was already gone (race with --rm) or the
                # daemon refused. Surface stderr so the ambiguity is debuggable.
                logger.warning(
                    "docker kill %s returned %s; container may already be gone or daemon refused: %s",
                    container_name,
                    kill_result.returncode,
                    kill_result.stderr.decode("utf-8", errors="replace").strip(),
                )
        except subprocess.TimeoutExpired:
            # Daemon hung; container may now be orphaned daemon-side.
            # Loud so an operator notices and prunes manually.
            logger.error(
                "docker kill %s timed out after 10s; container may be orphaned. Investigate `docker ps`.",
                container_name,
            )
        except (OSError, subprocess.SubprocessError) as kill_exc:
            logger.warning("docker kill failed: %s", kill_exc)
        with contextlib.suppress(ProcessLookupError):
            proc.kill()
        # HAZARD: narrow to CancelledError -- a generic BaseException catch here
        # eats KeyboardInterrupt / SystemExit propagation from parallel tasks.
        with contextlib.suppress(asyncio.CancelledError):
            await proc.wait()

    async def _parse_result_or_raise(self, output_dir: Path, returncode: int, log_path: Path) -> EvaluationResult:
        """Read back ``task.json`` (the only artifact crossing the boundary) and parse it.

        If the container produced no ``task.json``, an unparseable one, or a result
        that fails the contract echo, persist a synthetic ERROR ``task.json`` and raise
        ``DockerRunError`` so the row stays visible and the batch dispatcher records the
        failure as an ERROR-status result.
        """
        task_json = output_dir / TASK_JSON_FILENAME
        if not await asyncio.to_thread(task_json.exists):
            # Persist a synthetic ERROR task.json so the row stays visible instead of
            # vanishing -- the batch layer's skeleton never reaches the per-task dir.
            # Rationale: .claude/notes/isolation.md § A container that produced no task.json
            error = DockerRunError(
                f"Container exited with code {returncode} without producing task.json. "
                + f"See {log_path} for container output."
            )
            await self._write_synthetic_task_json(task_json, error)
            raise error

        # output_dir IS rt.run_dir -- no copy needed.
        task_json_text = await asyncio.to_thread(task_json.read_text, encoding="utf-8")
        try:
            result = EvaluationResult.model_validate_json(task_json_text)
        except ValueError as exc:
            # Present but unparseable (schema skew from a stale image, a torn
            # write): degrade like the missing-file branch.
            raise await self._handle_malformed_task_json(task_json, log_path, exc) from exc
        try:
            self._assert_contract_echoed(result, task_json)
        except DockerRunError as refusal:
            await self._write_synthetic_task_json(task_json, refusal)
            raise
        return result

    def _assert_contract_echoed(self, result: EvaluationResult, task_json: Path) -> None:
        """Refuse a result whose container did not do what the staged contract asked.

        Compares ``environment_info["container_contract"]`` with what ``_stage_inputs``
        sent, in JSON mode on both sides. ``settings.allow_image_skew`` never reaches
        this check. ``task_json`` is quarantined to ``task.json.unhonored`` before every raise;
        the caller writes a synthetic ERROR record in its place.

        Raises:
            DockerRunError: The echo is absent, or any field differs from what was sent.

        Rationale: .claude/notes/isolation.md § The contract echo
        """
        sent = self._staged_context.model_dump(mode="json") if self._staged_context is not None else None
        echo = (result.environment_info or {}).get("container_contract")
        if sent is not None and echo == sent:
            return
        _quarantine_record(task_json, ".unhonored", "unhonored")
        if sent is None:
            raise DockerRunError("A container result was parsed for a dispatch that staged no contract.")
        if echo is None:
            raise DockerRunError(
                "The container returned a result with no container_contract echo: the runtime image predates "
                + "the host→container contract and may have ignored what it was asked to do (grade, regrade). "
                + "Rebuild with `make docker-image` or pull the image matching this host's coder-eval version."
            )
        used = echo if isinstance(echo, dict) else {}
        differing = [
            f"{key}: sent {reprlib.repr(sent.get(key))}, container used "
            + (reprlib.repr(used[key]) if key in used else "<absent>")
            for key in sorted(sent.keys() | used.keys())
            if (key in sent, sent.get(key)) != (key in used, used.get(key))
        ]
        raise DockerRunError(
            f"The container did not honor the contract it was sent ({'; '.join(differing)}). The runtime image "
            + "runs different coder-eval code than this host; rebuild or pull a matching image."
        )

    async def _handle_malformed_task_json(self, task_json: Path, log_path: Path, exc: ValueError) -> DockerRunError:
        """Degrade a present-but-malformed task.json; return the DockerRunError to raise.

        Triggered by a present-but-unparseable task.json -- most realistically a
        schema skew between a stale ``:latest`` image and the host that the
        image preflight did not catch, or a truncated/torn write. Mirrors the missing-file
        branch and the batch.py recovery paths: log naming the path, move the
        original aside to ``task.json.malformed`` (so its possibly-recoverable
        content isn't masked AND so the synthetic write lands --
        ``_write_synthetic_task_json`` never overwrites an existing file),
        persist a synthetic ERROR record (per-task dashboard visibility), and
        return the error for the caller to raise (the batch layer records the
        run-level ERROR). Best-effort throughout: a failed move is logged, never
        masking the raise.
        """
        logger.warning("Malformed task.json at %s: %s", task_json, exc)
        sidecar = task_json.with_suffix(task_json.suffix + ".malformed")

        def _move() -> None:
            os.replace(task_json, sidecar)  # atomic; overwrites any stale prior .malformed

        try:
            await asyncio.to_thread(_move)
        except OSError as move_exc:
            logger.warning("Failed to preserve malformed task.json %s: %s", task_json, move_exc)

        error = DockerRunError(f"task.json at {task_json} is malformed. See {log_path} for container output.")
        await self._write_synthetic_task_json(task_json, error)
        return error

    async def _record_build_failure(self, exc: DockerBuildError) -> None:
        """Persist a failed image build so it is visible, not a silent empty dir.

        ``_build_image`` runs before ``run_dir``, ``docker.log``, or ``task.json``
        exist, so a build failure used to leave an empty result directory with no
        status and no log. This creates ``run_dir``, writes the captured build log
        to ``docker.log`` (where every per-task consumer already looks for
        container output), and writes a synthetic ``BUILD_FAILED`` task.json.
        Best-effort: any IO failure here is logged and never masks the
        ``DockerBuildError`` the caller re-raises.
        """
        try:
            await asyncio.to_thread(self.rt.run_dir.mkdir, parents=True, exist_ok=True)
            log_path = self.rt.run_dir / DOCKER_LOG_FILENAME
            await asyncio.to_thread(log_path.write_text, exc.build_log or str(exc), encoding="utf-8")
            await self._write_synthetic_task_json(
                self.rt.run_dir / TASK_JSON_FILENAME, exc, status=FinalStatus.BUILD_FAILED
            )
        except OSError as io_exc:  # pragma: no cover - defensive
            logger.warning("Failed to record build failure for %s: %s", self.rt.task.task_id, io_exc)

    async def _write_synthetic_task_json(
        self, target: Path, error: DockerRunError, *, status: FinalStatus = FinalStatus.ERROR
    ) -> None:
        """Persist a minimal error task.json for a container that died pre-write.

        A container killed mid-task (SIGKILL, or torn down by our own
        cancellation cleanup) never reaches the in-container `finally` that
        writes task.json, so without this the task is recorded only in the
        batch layer's in-memory error skeleton and vanishes from every
        per-task consumer (dashboard, timelines). Reuses
        :func:`build_error_result` -- the documented mirror of
        ``_create_error_task_result`` -- and the Orchestrator's own
        ``model_dump_json(indent=2)`` serialization so downstream readers
        parse it unchanged.

        Atomic (tmp + os.replace), never overwrites an existing task.json
        (if the container won the race after all, the real result wins), and
        best-effort: a write failure logs a warning and never masks the
        DockerRunError the caller is about to raise.
        """
        result = build_error_result(self.rt, error, status=status)

        def _write() -> None:
            if target.exists():
                return
            # HAZARD: through `write_text_atomic` like every other writer of this
            # file. A hand-rolled `Path.write_text` FOLLOWS symlinks, and a run
            # directory is bind-mounted writable into the agent's own container.
            # Rationale: .claude/notes/isolation.md § A container that produced no task.json
            write_text_atomic(target, result.model_dump_json(indent=2))

        try:
            await asyncio.to_thread(_write)
        except OSError as exc:
            logger.warning("Failed to write synthetic task.json to %s: %s", target, exc)

    @staticmethod
    def _sensitive_source_paths() -> list[Path]:
        """Host paths whose auto-mount should emit a loud warning.

        Not a hard denylist: there are legitimate task shapes that need to
        read e.g. ``~/.aws`` (cloud-deploy validators). Warning gives the
        author visibility without breaking those tasks.
        """
        home = Path.home()
        candidates = [
            home / ".ssh",
            home / ".aws",
            home / ".gnupg",
            home / ".config" / "gh",
            home / ".kube",
            Path("/etc"),
        ]
        return [p.resolve() for p in candidates if p.exists()]

    def _prepare_host_mounts(self, staging: Path) -> None:
        """Side-effecting prep that ``_build_argv`` must not do.

        Makes a *lean copy* of the host's ``~/.claude`` into a throwaway dir
        under ``staging`` and records it on ``self._claude_mount_src``.
        ``_build_argv`` then bind-mounts that copy read-WRITE at the host's
        ``~/.claude`` path (HOME is forwarded, so the path is symmetric inside
        the container). Mounting a copy — rather than the host dir read-only —
        lets the in-container CLI write anywhere under ``~/.claude`` without
        ever mutating the host's real state.

        The copy skips heavy, container-irrelevant per-session state
        (``CLAUDE_COPY_IGNORE``) so it stays cheap even in parallel batches.

        The copy lives under ``staging``, which ``run()`` removes in its
        ``finally``, so there is no extra cleanup to track. Argv rendering must
        stay pure (it may run twice — for logging then exec), so the copy is
        made here, exactly once, rather than in ``_build_argv``.
        """
        if os.environ.get("CODER_EVAL_NO_CLAUDE_MOUNT"):
            return
        host_claude_dir = Path.home() / ".claude"
        if not host_claude_dir.is_dir():
            return
        claude_copy = staging / "claude-home"
        _copy_claude_home(host_claude_dir, claude_copy)
        # Writable: the CLI rewrites settings and state in place, and ~/.claude is
        # routinely 0700/0600 -- unreadable to the container without DAC_OVERRIDE.
        # Rationale: .claude/notes/isolation.md § grant_container_access
        grant_container_access(claude_copy, writable=True)
        self._claude_mount_src = claude_copy

    def _prepare_task_dir_mount(self, staging: Path) -> None:
        """Copy the task directory under ``staging`` for a read-WRITE mount.

        The in-container orchestrator holds this path at mode 000 for the duration
        of every agent turn, which neither a ``:ro`` mount (EROFS) nor an uncopied
        read-write mount (it would chmod the operator's real ``tasks/`` tree)
        survives. Lives under ``staging``, which ``run()`` removes in its
        ``finally``; one container per task means no cross-task interference.

        Rationale: .claude/notes/isolation.md § Why the framework mounts are writable copies
        """
        if not self.rt.task_file:
            return
        source = self.rt.task_file.parent.resolve()
        if not source.is_dir():
            return
        task_dir_copy = staging / "task_dir"
        shutil.copytree(source, task_dir_copy, ignore=ignore_patterns_and_symlinks(REFERENCE_COPY_IGNORE))
        # Read-only like the reference copy: criteria read fixtures here, nothing legitimately writes them.
        grant_container_access(task_dir_copy, writable=False)
        self._task_dir_mount_src = task_dir_copy

    def _prepare_reference_mount(self, staging: Path) -> None:
        """Copy the reference solution under ``staging`` for a read-WRITE mount.

        Both properties are load-bearing for the anti-cheat window:

        * **A copy**, so the container can chmod it without touching the user's
          checked-out ``tasks/`` tree.
        * **Writable**, because the in-container orchestrator holds this exact
          directory at mode 000 for the duration of every agent turn, and
          ``chmod`` on a ``:ro`` bind mount fails with EROFS. Mounting the real
          reference read-only instead leaves ``/work/references`` readable to the
          agent for the whole run -- which is precisely the leak
          ``tasks/anti_cheat_reference`` exists to catch.

        Lives under ``staging``, which ``run()`` removes in its ``finally``.
        """
        source = self._resolve_host_reference_dir()
        if source is None:
            return
        reference_copy = staging / "reference"
        shutil.copytree(source, reference_copy, ignore=ignore_patterns_and_symlinks(REFERENCE_COPY_IGNORE))
        # HAZARD: read-only on purpose -- withholding `o+w` keeps
        # _verify_reference_integrity from being the only thing between an agent
        # and a forged reference_comparison score.
        # Rationale: .claude/notes/isolation.md § grant_container_access
        grant_container_access(reference_copy, writable=False)
        self._reference_mount_src = reference_copy
        self._reference_source_dir = source

    def _build_image(self) -> str:
        """Resolve the image to run, building from a Dockerfile when configured.

        ``docker.dockerfile_path`` overrides ``docker.image``: the Dockerfile's
        parent directory is the build context (so relative ``COPY`` paths resolve)
        and the result is tagged deterministically per task so Docker's layer cache
        is reused. ``docker.build`` adds ``--build-arg`` / ``--secret`` / extra
        flags; BuildKit is enabled.

        Side-effecting (network + docker daemon state); call via
        ``asyncio.to_thread`` from :meth:`run`, never from :meth:`_build_argv`,
        which must stay pure.

        Rationale: .claude/notes/isolation.md § The entrypoint and the image contract

        Returns:
            The image reference to pass to ``docker run``.

        Raises:
            DockerBuildError: If ``docker build`` exits non-zero. Whether the built
                image is a coder-eval runtime is checked by ``_preflight_image_contract``.
        """
        cfg = self._docker_config
        if not cfg.dockerfile_path:
            return cfg.image
        dockerfile = Path(cfg.dockerfile_path)
        context = dockerfile.parent
        # Lowercase: image repository names must be. Deterministic tag -> Docker
        # layer cache is reused across runs of the same task.
        safe_id = _sanitize_container_name_component(self.rt.task.task_id).lower()
        image = f"coder-eval-task-{safe_id}:built"

        # Assemble the build argv from config: base flags, then task-supplied
        # --build-arg / --secret / extra flags, then the context (always last).
        build = cfg.build
        argv = ["docker", "build", "-t", image, "-f", str(dockerfile)]
        for key, value in build.args.items():
            argv += ["--build-arg", f"{key}={os.path.expandvars(value)}"]
        for spec in build.secrets:
            argv += ["--secret", spec]
        argv += build.extra_args
        argv.append(str(context))

        # BuildKit (required for `--secret`) is inherited from the invoking
        # environment by default; `build.buildkit` forces it on/off when set.
        env = os.environ.copy()
        if build.buildkit is not None:
            env["DOCKER_BUILDKIT"] = "1" if build.buildkit else "0"
        if build.secrets and env.get("DOCKER_BUILDKIT") != "1":
            logger.warning(
                "docker.build.secrets is set but BuildKit is not enabled (DOCKER_BUILDKIT=%s); "
                + "secrets require BuildKit. Set docker.build.buildkit: true or export DOCKER_BUILDKIT=1.",
                env.get("DOCKER_BUILDKIT", "<unset>"),
            )

        # Log only high-level info here.
        logger.info("Building docker image %s from %s (context %s)", image, dockerfile, context)
        try:
            subprocess.run(argv, check=True, capture_output=True, text=True, encoding="utf-8", env=env)
        except subprocess.CalledProcessError as exc:
            # Preserve the full build output (stdout+stderr) so run() can persist
            # it to docker.log; the message keeps the concise stderr tail.
            build_log = (exc.stdout or "") + (exc.stderr or "")
            raise DockerBuildError(
                f"Failed to build Docker image from {dockerfile}: {exc.stderr}", build_log=build_log
            ) from exc
        return image

    def _resolve_host_reference_dir(self) -> Path | None:
        """Host path of ``task.reference.directory``, or None when unset/missing.

        Resolution goes through the shared
        ``orchestration.evaluation.resolve_host_reference_dir`` seam so the host
        mount and the orchestrator's own resolution cannot drift, but a missing
        directory is a WARNING here rather than an error: the host-side argv
        builder must not be the thing that fails the run. The in-container
        orchestrator hard-fails on the absent ``/work/references`` mount, and
        that error names this warning's cause so the operator is not sent
        chasing a stale image.
        """
        reference = self.rt.task.reference
        candidate = resolve_host_reference_dir(self.rt.task, self.rt.task_file)
        if reference is None or candidate is None:
            return None
        if not candidate.is_dir():
            logger.warning(
                "reference.directory %r does not resolve to a directory (%s); skipping the %s mount. "
                + "The task will fail in-container with a missing-mount error.",
                reference.directory,
                candidate,
                CONTAINER_REFERENCE_DIR,
            )
            return None
        return candidate

    def _reference_mount_args(self) -> list[str]:
        """Mount args that expose the reference to the harness but not to the agent.

        See the call site in ``_build_argv`` for the full rationale. Returns an
        empty list when the task declares no reference.

        No tmpfs mask any more. The mask existed because the task dir was mounted
        symmetrically and read-only, so a reference living inside it reached the
        agent as ``$TASK_DIR/<reference dir>`` and the only way to hide it was to
        layer an empty filesystem over that one subpath. The task dir is now a
        shielded copy (:meth:`_prepare_task_dir_mount`), so the embedded
        reference is already covered by that tree's own agent-turn window --
        along with the sibling-task reference directories the single-subpath mask
        never reached.
        """
        if self._reference_mount_src is None:
            return []
        # Read-WRITE, and of a COPY: the anti-cheat window chmods this path to 000
        # every turn, which a `:ro` mount rejects with EROFS.
        return ["-v", f"{self._reference_mount_src}:{CONTAINER_REFERENCE_DIR}"]

    def _resolve_mount_path(self, raw_path: str) -> Path:
        """Resolve an auto-mount source to an absolute host path.

        A relative path resolves against the task-file dir, as CE068 resolves it, not the CWD.
        """
        expanded = Path(os.path.expandvars(os.path.expanduser(raw_path)))
        if not expanded.is_absolute() and self.rt.task_file is not None:
            expanded = self.rt.task_file.parent / expanded
        return expanded.resolve()

    def _plugin_mounts(self) -> dict[int, tuple[Path, str]]:
        """``agent.plugins`` index -> (host dir, container path) for every plugin whose path resolves to a dir.

        Shared by ``_stage_inputs`` (rewrites the staged task.yaml) and
        ``_append_auto_mounts`` (emits the binds), so the two cannot disagree.
        """
        plugins = (self.rt.task.agent.plugins if self.rt.task.agent else None) or []
        mounts: dict[int, tuple[Path, str]] = {}
        for i, plugin in enumerate(plugins):
            raw_path = plugin.get("path") if isinstance(plugin, dict) else None
            if not raw_path:
                continue
            resolved = self._resolve_mount_path(raw_path)
            if resolved.is_dir():
                mounts[i] = (resolved, f"{CONTAINER_PLUGINS_DIR}/{i}")
        return mounts

    def _append_auto_mounts(self, argv: list[str]) -> None:
        """Bind-mount the plugin, template and system-prompt paths a task references, ``:ro``.

        Plugin ``i`` goes to ``CONTAINER_PLUGINS_DIR/i`` (see ``_plugin_mounts``); the
        rest mount at their host path. A plugin root also gets every non-skill child dir
        masked with an empty tmpfs. The reference is deliberately NOT here: it has its
        own mount (``_reference_mount_args``).
        """
        # Host sources bound at their host path (dedupe), and every container dest bound.
        mounted: set[Path] = set()
        dests: set[str] = set()
        # Warned, not refused: `plugin.path` / `reference.directory` /
        # `template_sources` are user-controlled strings, and legitimate uses exist.
        # Rationale: .claude/notes/isolation.md § Extra mounts and reserved destinations
        sensitive_sources = self._sensitive_source_paths()

        # Lazy: eval_material imports agents._skills, whose package imports this module.
        from coder_eval.isolation.eval_material import mask_dirs

        # Masked container dir -> its host plugin root. Emitted only once every bind is
        # known, so a nested plugin root's bind can win over its parent's mask of the same path.
        mask_targets: dict[str, Path] = {}

        def _bind(target: Path, dest: str) -> None:
            for sensitive in sensitive_sources:
                if target == sensitive or sensitive in target.parents:
                    logger.warning(
                        "Auto-mounting sensitive host path %s into container; fix task YAML if unintended.",
                        target,
                    )
                    break
            dests.add(dest)
            argv.extend(["-v", f"{target}:{dest}:ro"])
            masks = mask_dirs(target)
            if not masks and (target / ".claude-plugin" / "plugin.json").is_file():
                logger.warning(_MASK_STANDDOWN_WARNING, target)
            for masked_dir in masks:
                mask_targets.setdefault(str(Path(dest) / masked_dir.relative_to(target)), target)

        def _auto_mount(raw_path: str | None, *, dir_only: bool = True) -> None:
            if not raw_path:
                return
            resolved = self._resolve_mount_path(raw_path)
            # File paths get mounted as the parent dir so a single -v covers
            # the file; container-side reads still resolve at the same path.
            target = resolved if (dir_only or resolved.is_dir()) else resolved.parent
            if target in mounted or not target.is_dir():
                return
            mounted.add(target)
            _bind(target, str(target))

        for host_dir, dest in self._plugin_mounts().values():
            _bind(host_dir, dest)

        from coder_eval.models import TemplateDirSource

        sandbox_cfg = self.rt.task.sandbox
        for source in (sandbox_cfg.template_sources or []) if sandbox_cfg else []:
            if isinstance(source, TemplateDirSource):
                _auto_mount(source.path)

        # Defensive: normally inlined into system_prompt by load_task / experiment
        # resolution, but a variant could inject an absolute path that survives.
        agent_cfg = self.rt.task.agent
        if agent_cfg and agent_cfg.system_prompt_file:
            _auto_mount(agent_cfg.system_prompt_file, dir_only=False)

        # A deeper --tmpfs wins over the enclosing :ro bind regardless of argv order;
        # a mask that is also a bind would be a duplicate mount point, so the bind wins.
        for masked_dir, root in sorted(mask_targets.items()):
            if masked_dir in dests:
                continue
            argv.extend(["--tmpfs", masked_dir])
            logger.warning(_MASK_WARNING, masked_dir, root)

    def _build_argv(
        self,
        input_dir: Path,
        output_dir: Path,
        *,
        container_name: str,
        image: str | None = None,
        egress: EgressHandle | None = None,
    ) -> list[str]:
        cfg = self._docker_config
        # _build_argv stays PURE -- no side effects -- so it remains testable without
        # a docker daemon. Fall back to the configured image when called directly.
        if image is None:
            image = cfg.image

        argv: list[str] = ["docker", "run", "--rm", "--name", container_name]

        # Pinned at run time, not trusted from the image: this survives a task
        # Dockerfile that sets or clears its own ENTRYPOINT/CMD.
        # Rationale: .claude/notes/isolation.md § The entrypoint and the image contract
        argv += ["--entrypoint", CONTAINER_ENTRYPOINT]

        # COUNTERPART, do not remove one without the other: dropping DAC_OVERRIDE
        # revokes root's bypass on every framework-owned mount, and
        # `grant_container_access` widens those host-side to compensate. Drop without
        # widening and every docker task dies on its first log write.
        # Rationale: .claude/notes/isolation.md § Capability drops and the anti-cheat window
        argv += [
            "--cap-drop",
            "DAC_OVERRIDE",
            "--cap-drop",
            "DAC_READ_SEARCH",
        ]

        network = self._container_network()
        argv += ["--network", _network_name(network, egress)]

        if self._limits.max_memory_mb:
            argv += ["--memory", f"{self._limits.max_memory_mb}m"]
        if self._limits.max_cpus is not None:
            argv += ["--cpus", str(self._limits.max_cpus)]
        if self._limits.max_pids is not None:
            argv += ["--pids-limit", str(self._limits.max_pids)]

        # Explicit allowlist. `--env VAR` (name-only) tells docker to copy the value
        # from our env at run time, so secrets stay out of the argv we log.
        # Rationale: .claude/notes/isolation.md § Environment forwarding
        merged_allowlist = forwarded_env_names(self.rt.task, os.environ)
        agent = self.rt.task.agent
        pinned_env = agent.container_env(os.environ) if agent is not None else {}
        for env_var in merged_allowlist:
            # LITELLM_BASE_URL / LITELLM_COST_LOG are forwarded below with a value
            # rewrite (host alias / absolute mount path), and the agent's container_env with an explicit value.
            if env_var in ("LITELLM_BASE_URL", "LITELLM_COST_LOG") or env_var in pinned_env:
                continue
            # Under llm_only a forwarded host proxy setting must never shadow the sidecar's.
            if egress is not None and env_var in PROXY_ENV_NAMES:
                continue
            if env_var in os.environ:
                argv += ["--env", env_var]

        # A bridge-network container cannot reach the host's loopback, so rewrite it
        # to the docker host alias and publish that alias. Only a URL, so an
        # explicit `--env VAR=value` is safe in the logged argv -- unlike the token.
        litellm_base_url = os.environ.get("LITELLM_BASE_URL")
        if litellm_base_url and "LITELLM_BASE_URL" in merged_allowlist and network != "none":
            rewritten = rewrite_loopback_for_container(litellm_base_url)
            if rewritten is not None:
                argv += ["--env", f"LITELLM_BASE_URL={rewritten}"]
                # Under llm_only only the sidecar dials the host, so it carries the alias.
                if egress is None:
                    argv += ["--add-host", f"{DOCKER_HOST_ALIAS}:host-gateway"]
            else:
                argv += ["--env", "LITELLM_BASE_URL"]

        # The proxy's per-call cost log: written on the HOST, READ by the
        # in-container cost join, so bind-mount its dir at the SAME host path
        # read-only and forward the resolved ABSOLUTE path.
        litellm_cost_log = os.environ.get("LITELLM_COST_LOG")
        if litellm_cost_log and "LITELLM_COST_LOG" in merged_allowlist and network != "none":
            abs_log = Path(litellm_cost_log).expanduser().resolve()
            if abs_log.parent.is_dir():
                argv += ["-v", f"{abs_log.parent}:{abs_log.parent}:ro", "--env", f"LITELLM_COST_LOG={abs_log}"]

        # Tells in-container agents the harness already provides OS-level isolation;
        # Codex reads it to fall back to its full-access sandbox.
        argv += ["--env", f"{IN_CONTAINER_ENV}=1"]

        # An explicit value (empty when unset) overrides an ENV a task Dockerfile bakes in.
        for name, value in pinned_env.items():
            argv += ["--env", f"{name}={value}"]

        # The invariant is "container silent, host emits once": the host re-emits
        # CoderEval.Task.End after parsing the result. Explicit value, not
        # name-only, so it overrides any inherited or baked-in value.
        # Rationale: .claude/notes/isolation.md § Environment forwarding
        argv += ["--env", "TELEMETRY_ENABLED=false"]
        if egress is not None:
            argv += task_container_egress_argv()

        # Read-WRITE: the entry point deletes the staged task.yaml and context.json
        # after load, and `rm` fails with EROFS on a `:ro` bind mount.
        argv += ["-v", f"{input_dir.resolve()}:{CONTAINER_INPUT_DIR}"]
        # The host run_dir at the container's standard output location, so the
        # in-container Orchestrator writes straight to the host filesystem.
        argv += ["-v", f"{output_dir}:{CONTAINER_OUTPUT_DIR}"]
        # A COPY at a fixed container path, read-WRITE: see _prepare_task_dir_mount.
        if self._task_dir_mount_src is not None:
            argv += ["-v", f"{self._task_dir_mount_src}:{CONTAINER_TASK_DIR}"]

        # DETACHED GRADE: the already-executed workspace, read-WRITE and NOT a copy
        # -- criteria legitimately mutate what they grade, and _setup_template's
        # filtering would drop node_modules / dist / .venv from a copy.
        # Rationale: .claude/notes/isolation.md § Why the framework mounts are writable copies
        if self.grade_workspace is not None:
            argv += ["-v", f"{self.grade_workspace.resolve()}:{CONTAINER_GRADE_WORKSPACE}"]

        # ANTI-CHEAT: the reference normally lives INSIDE the task dir, and a
        # writable COPY is mounted at /work/references for the window to chmod.
        # There is NO tmpfs mask -- the task dir is itself a shielded copy now
        # (see _reference_mount_args), so the embedded original is covered by the
        # same window rather than hidden by a layered filesystem.
        # Rationale: .claude/notes/isolation.md § Why the framework mounts are writable copies
        argv += self._reference_mount_args()
        # A throwaway lean COPY of ~/.claude, read-WRITE at the host's own path
        # (HOME is forwarded, so the path is symmetric), so the container never
        # mutates the host's real one.
        # Rationale: .claude/notes/isolation.md § The lean ~/.claude copy
        if self._claude_mount_src is not None:
            host_claude_dir = Path.home() / ".claude"
            argv += ["-v", f"{self._claude_mount_src}:{host_claude_dir}"]

        self._append_auto_mounts(argv)

        # HAZARD: task.reference.directory is deliberately NOT auto-mounted at its
        # host path. That would bind the REAL tree in beside the shielded copy, so
        # the mode-000 window would leave it readable through $TASK_DIR.
        for mount in cfg.extra_mounts:
            normalized = _validate_extra_mount(mount)
            argv += ["-v", normalized]

        # Docker WORKDIR alignment: `-w` only. NO bind mount targets it -- capture
        # is a copy-out (see Orchestrator._cleanup), so baked inputs and HOME
        # survive.
        if self._workspace_dir is not None:
            _assert_workspace_not_reserved(self._workspace_dir)
            argv += ["-w", self._workspace_dir]

        argv += [image]
        # Pass the container-side output path (the input/output are bound at
        # container-side defaults, so we just use those).
        if self.verbose:
            argv += ["-v"]
        argv += ["--output", str(CONTAINER_OUTPUT_DIR)]
        if self._task_dir_mount_src is not None:
            # The container-side path: it only ever seeds TASK_DIR and is never
            # re-read, which is why the mount no longer has to be symmetric.
            argv += ["--task-dir", CONTAINER_TASK_DIR]
        return argv


def build_error_result(
    rt: ResolvedTask, exc: BaseException, *, status: FinalStatus = FinalStatus.ERROR
) -> EvaluationResult:
    """Synthesize an error-status EvaluationResult for a Docker-runner failure.

    Mirrors the shape produced by ``_create_error_task_result`` in
    ``orchestration.batch`` so downstream reporting code doesn't have to
    special-case Docker failures. ``status`` lets the caller distinguish a
    failed image build (:data:`FinalStatus.BUILD_FAILED`) from a generic ERROR;
    for a build failure the full build log is carried into ``error_log_tail``.
    """
    build_log = getattr(exc, "build_log", "") or ""
    description = (
        "Docker image build failed"
        if status == FinalStatus.BUILD_FAILED
        else f"Docker run failed: {type(exc).__name__}"
    )
    return EvaluationResult(
        task_id=rt.task.task_id,
        task_description=description,
        variant_id=rt.variant_id,
        agent_type=AgentKind.UNKNOWN,
        started_at=datetime.now(),
        final_status=status,
        error_message=str(exc),
        # Match the orchestrator's task.log tail ceiling; docker.log keeps the
        # full unbounded build output regardless.
        error_log_tail=build_log[-DEFAULT_LOG_TAIL_MAX_BYTES:] if build_log else None,
        iteration_count=0,
        environment_info={},
    )
