"""Which image a replicate runs, where inside it the agent works, and the two images the framework adds.

`dockerfile_path` overrides `image`: the Dockerfile's own directory is the build context, so a
relative `COPY` resolves, and the tag is deterministic per task so the daemon's layer cache is
reused across runs. No version label is asserted — there is nothing of coder-eval in the image
to version, and the CLI's own version is probed at execute start.

The grader layer is a pinned busybox on a volume, mounted read-only: an agent with root can
replace the image's `cat`, `find` or `sh`, so every read the framework makes during a grade runs
from that volume. A uid agent runs a committed copy of the image whose HOME is
already its own, made once for each (image id, uid).

Rationale: docs/adr/0028-the-docker-images-and-mounts.md#uid-runs-handed-over-image
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import uuid
from collections.abc import Sequence
from pathlib import Path

from coder_eval.env.command_retry import retry_command
from coder_eval.env.docker_args import chown_script
from coder_eval.env.docker_owner import LIVE_CONTAINERS, UNREMOVED
from coder_eval.env.docker_proc import (
    DOCKER_START_TIMEOUT_SECONDS,
    DOCKER_TIMEOUT_SECONDS,
    HAND_OVER_TIMEOUT_SECONDS,
    Docker,
    run_grader,
)
from coder_eval.env.protocol import (
    BuildError,
    CommandResult,
    EnvSpec,
    ImageBuildError,
    require_ok,
    sanitize_task_id,
    why_failed,
)
from coder_eval.kernel.retry import INSTALL_RETRY
from coder_eval.kernel.timing import elapsed_ms, utc_now
from coder_eval.schema.inputs.container_paths import CONTAINER_GRADER_DIR, CONTAINER_HOME, is_reserved_container_path
from coder_eval.schema.inputs.credentials import credential_free_environ
from coder_eval.schema.inputs.env_expand import expand_env_vars
from coder_eval.schema.inputs.sandbox import secret_env_name
from coder_eval.schema.records.common import FailureBoundary


logger = logging.getLogger(__name__)

BUILD_TIMEOUT_SECONDS = 1800
INSPECT_TIMEOUT_SECONDS = 30
DEFAULT_WORKDIR = "/root"
PREPARE_KEEPALIVE_SECONDS = 3600
_ABSENT_IMAGE = "no such image"
_UNSET_VARIABLE_WARNING = "the build secret variable %s is not set on the host; docker gives the build an empty value"

GRADER_IMAGE = "busybox:1.37.0-musl@sha256:fc6dddc4c44b1bfe37f41cae8e67d1693828e8f42a91862816d7953e2c9d3f23"
"""Pinned by digest, not by tag: the layer is the thing a grade's honesty rests on."""

GRADER_VOLUME = "coder-eval-grader-1.37.0"
"""One volume per busybox version, so an upgrade is a new volume rather than a mutation."""

HANDED_OVER_REPO = "coder-eval-handed-over"
HANDED_OVER_LABEL = "org.coder-eval.handed-over-from"
_HANDED_OVER_FROM = f'{{{{index .Config.Labels "{HANDED_OVER_LABEL}"}}}}'
_HANDOVER_LOCKS: dict[str, asyncio.Lock] = {}
_HANDED_OUT: set[str] = set()
"""Every tag `ensure_handed_over` returned or began to prepare in this process; the sweep keeps them."""

NO_DEFAULT_ATTESTATIONS = {"BUILDX_NO_DEFAULT_ATTESTATIONS": "1"}
"""The build client variable that turns off BuildKit's default attestation, which holds the build time.

The legacy builder ignores it, and a task's own `--provenance` or `--attest` in `build.extra_args`
still applies."""


def task_image_name(task_id: str, *, inputs_digest: str) -> str:
    """The tag a task's own Dockerfile builds to: the task and the first 12 hex of its build inputs.

    Lower-cased because an image repository name must be. Two variants of one task with other
    build inputs get two tags, so neither runs the other's image; equal inputs share one tag,
    which is what lets the daemon reuse the layers.
    """
    return f"coder-eval-task-{sanitize_task_id(task_id).lower()}-{inputs_digest[:12]}:built"


def build_context(dockerfile_path: str) -> Path:
    """The directory `docker build` sends: the one the Dockerfile path sits in, not a link target's."""
    return Path(dockerfile_path).parent.resolve()


def build_inputs_digest(spec: EnvSpec, dockerfile_bytes: bytes) -> str:
    """The SHA-256 of what decides a build: the Dockerfile, its context directory, the sorted
    expanded build arguments, the sorted secret specs (``id=…,env=…``: names, never values) and the
    extra arguments."""
    build = spec.sandbox.docker.build
    digest = hashlib.sha256(dockerfile_bytes)
    digest.update(f"\0context\0{build_context(spec.sandbox.docker.dockerfile_path or '')}".encode())
    for key, value in sorted(_build_args(spec).items()):
        digest.update(f"\0arg\0{key}={value}".encode())
    for secret in sorted(build.secrets):
        digest.update(f"\0secret\0{secret}".encode())
    for extra in build.extra_args:
        digest.update(f"\0extra\0{extra}".encode())
    return digest.hexdigest()


def _build_args(spec: EnvSpec) -> dict[str, str]:
    expandable = credential_free_environ(spec.environ)
    return {key: expand_env_vars(value, expandable).value for key, value in spec.sandbox.docker.build.args.items()}


def build_argv(spec: EnvSpec, *, dockerfile: Path, image: str) -> list[str]:
    """The `docker build` command line. Pure, so the shape is testable without a daemon.

    A build argument's value is expanded from a credential-free view of `spec.environ`. The
    spec's own mapping is the whole host environment, so without the filter a task could write
    ``TOKEN: "$ANTHROPIC_API_KEY"`` and bake the secret into an image layer, where it survives
    every later `docker run`. A secret that a build genuinely needs goes through
    ``build.secrets``, which BuildKit mounts for one step and never writes to a layer.
    """
    build = spec.sandbox.docker.build
    argv = ["docker", "build", "-t", image, "-f", str(dockerfile)]
    for key, value in _build_args(spec).items():
        argv += ["--build-arg", f"{key}={value}"]
    for secret in build.secrets:
        argv += ["--secret", secret]
    argv += build.extra_args
    argv.append(str(build_context(str(dockerfile))))
    return argv


def _secret_names(secrets: Sequence[str]) -> list[str]:
    """The variables the secret specs forward to the build client, in order and once each."""
    return list(dict.fromkeys(secret_env_name(spec) for spec in secrets))


async def resolve_image(spec: EnvSpec, *, docker: Docker) -> str:
    """The image to run: the configured one, or the one this task's Dockerfile just built.

    Raises:
        ImageBuildError: the build failed. Carries the whole build log, because the daemon's
            last stderr line is rarely the one that explains it.
    """
    config = spec.sandbox.docker
    if not config.dockerfile_path:
        return config.image
    dockerfile = Path(config.dockerfile_path)
    try:
        dockerfile_bytes = await asyncio.to_thread(dockerfile.read_bytes)
    except OSError as exc:
        raise ImageBuildError(
            f"could not read the Dockerfile {dockerfile}: {exc}", boundary=FailureBoundary.TASK
        ) from exc
    image = task_image_name(spec.task_id, inputs_digest=build_inputs_digest(spec, dockerfile_bytes))
    argv = build_argv(spec, dockerfile=dockerfile, image=image)
    for name in _secret_names(config.build.secrets):
        if name not in spec.environ:
            logger.warning(_UNSET_VARIABLE_WARNING, name)
    built = await docker(
        *argv[1:],
        env=_build_env(spec),
        timeout_seconds=BUILD_TIMEOUT_SECONDS,
    )
    if built.exit_code != 0:
        raise ImageBuildError(
            f"failed to build the docker image from {dockerfile}: {why_failed(built)}",
            build_log=built.stdout + built.stderr,
            boundary=FailureBoundary.TASK,
        )
    return image


def _build_env(spec: EnvSpec) -> dict[str, str]:
    """What the build client needs beyond its own configuration.

    ``DOCKER_BUILDKIT`` when the task pinned it; each variable a secret names that the host
    holds; ``SSH_AUTH_SOCK`` for ``--ssh``; and the variable that turns off the default
    attestation. The values go in this one call's environment, never in its argv. BuildKit is
    what `--secret` needs, so a task that turns it off fails in the build, with the daemon's own
    message.
    """
    build = spec.sandbox.docker.build
    names = _secret_names(build.secrets)
    if any(arg == "--ssh" or arg.startswith("--ssh=") for arg in build.extra_args):
        names.append("SSH_AUTH_SOCK")
    env = {name: spec.environ[name] for name in names if name in spec.environ}
    if build.buildkit is not None:
        env = {"DOCKER_BUILDKIT": "1" if build.buildkit else "0", **env}
    return {**NO_DEFAULT_ATTESTATIONS, **env}


async def inspect_image(image: str, template: str, *, docker: Docker) -> CommandResult:
    """``docker image inspect --format <template> <image>``: the one inspect call of an image."""
    return await docker("image", "inspect", "--format", template, image, timeout_seconds=INSPECT_TIMEOUT_SECONDS)


async def image_digest(image: str, *, docker: Docker) -> str | None:
    """The image's id, or ``None`` when the daemon cannot say."""
    inspected = await inspect_image(image, "{{.Id}}", docker=docker)
    digest = inspected.stdout.strip()
    return digest if inspected.exit_code == 0 and digest else None


async def ensure_image(image: str, *, docker: Docker) -> str | None:
    """Pull ``image`` when the daemon says it does not hold it, and return the image's id.

    The pull runs within the build's timeout. An image the daemon holds is not pulled.

    Raises:
        BuildError: the inspect did not run or failed for a reason other than an absent image,
            or the pull failed. Carries the whole stderr, because the daemon's reason is on an
            earlier line than the last one.
    """
    inspected = await inspect_image(image, "{{.Id}}", docker=docker)
    if inspected.exit_code == 0:
        return inspected.stdout.strip() or None
    if not _is_absent(inspected):
        raise BuildError(f"could not inspect {image}: {why_failed(inspected)}")
    pulled = await retry_command(
        lambda: docker("pull", image, timeout_seconds=BUILD_TIMEOUT_SECONDS),
        policy=INSTALL_RETRY,
        what=f"docker pull {image}",
    )
    require_ok(pulled, f"pull {image}", error=BuildError)
    return await image_digest(image, docker=docker)


def _is_absent(result: CommandResult) -> bool:
    """Whether a failed ``docker image inspect`` says the daemon does not hold the image."""
    return result.exit_code is not None and result.exit_code != 0 and _ABSENT_IMAGE in result.stderr.lower()


async def resolve_working_dir(spec: EnvSpec, *, image: str, docker: Docker) -> str | None:
    """Where the agent works: ``None`` when the feature is off, else a concrete container path.

    ``auto`` asks the image for its own WORKDIR and falls back to ``/root`` — on an empty or
    ``/`` WORKDIR, and on any inspect failure. A detection failure must not end a run.

    Raises:
        BuildError: on the TASK boundary, the resolved path collides with a framework-owned one. A
            concrete path was already validated by the model; an ``auto``-detected one never was.
    """
    configured = spec.sandbox.docker.working_dir
    if configured is None:
        return None
    resolved = await _inspected_workdir(image, docker=docker) if configured == "auto" else configured
    if is_reserved_container_path(resolved):
        raise BuildError(
            f"working_dir {resolved!r} collides with a framework-reserved container path "
            + "(/, /work and below, /opt/coder-eval and below). Set sandbox.docker.working_dir to a path "
            + "of the image, or leave it unset",
            boundary=FailureBoundary.TASK,
        )
    return resolved


async def image_user(image: str, *, docker: Docker) -> str:
    """The image's own ``USER`` (``{{.Config.User}}``), ``""`` when it sets none.

    Raises:
        BuildError: the inspect failed. The image is local after `ensure_image`, so a failure is the
            daemon's, and the check fails closed.
    """
    inspected = require_ok(
        await inspect_image(image, "{{.Config.User}}", docker=docker), f"inspect {image}", error=BuildError
    )
    return inspected.stdout.strip()


def is_root_user(user: str) -> bool:
    """Whether an image ``USER`` is root: unset, ``root`` or ``0``, with or without a group."""
    return user.split(":", 1)[0] in ("", "root", "0")


async def _inspected_workdir(image: str, *, docker: Docker) -> str:
    inspected = await inspect_image(image, "{{.Config.WorkingDir}}", docker=docker)
    workdir = inspected.stdout.strip()
    return workdir if inspected.exit_code == 0 and workdir and workdir != "/" else DEFAULT_WORKDIR


_GRADER_IS_COMPLETE = f'for tool in busybox $(busybox --list); do [ -x "{CONTAINER_GRADER_DIR}/$tool" ] || exit 1; done'
"""Exits 0 when the binary and the link of every applet resolve, with the volume at its runtime path."""


def populate_command() -> tuple[str, ...]:
    """Rename a copy of busybox over the live one, and replace each applet link that does not resolve.

    Run under a lock on the volume, so it does nothing when another process filled the volume
    meanwhile. `busybox --install` is not used: it links to the path the kernel gives for the
    running binary, which is ``busybox (deleted)`` after a rename, and it keeps a dangling link.
    """
    staged = f"{CONTAINER_GRADER_DIR}/.busybox.{uuid.uuid4().hex}"
    installed = f"{CONTAINER_GRADER_DIR}/busybox"
    link = f'"{CONTAINER_GRADER_DIR}/$tool"'
    links = f"for tool in $(busybox --list); do [ -x {link} ] || ln -sf {installed} {link} || exit 1; done"
    script = f"({_GRADER_IS_COMPLETE}) || {{ cp /bin/busybox {staged} && mv -f {staged} {installed} && {links}; }}"
    return ("flock", CONTAINER_GRADER_DIR, "sh", "-c", script)


async def ensure_grader_volume(docker: Docker) -> str:
    """Make sure the grader volume exists and holds a working busybox, and name it.

    Idempotent, and safe against a concurrent run: two processes creating the same volume is not
    an error, one populates at a time, and the binary is replaced by rename, so a container that
    runs the grader meanwhile is not disturbed. A volume that has lost a tool is repaired rather
    than trusted.

    Raises:
        BuildError: the volume could not be created or populated.
    """
    if not await _is_populated(docker):
        await docker("volume", "create", GRADER_VOLUME, timeout_seconds=30)
        populated = await docker(
            "run",
            "--rm",
            "-v",
            f"{GRADER_VOLUME}:{CONTAINER_GRADER_DIR}",
            GRADER_IMAGE,
            *populate_command(),
            timeout_seconds=300,
        )
        require_ok(populated, f"populate the grader volume {GRADER_VOLUME}", error=BuildError)
        if not await _is_populated(docker):
            raise BuildError(
                f"the grader volume {GRADER_VOLUME} has no complete {CONTAINER_GRADER_DIR} after populating it"
            )
    return GRADER_VOLUME


async def _is_populated(docker: Docker) -> bool:
    """Whether the volume exists and holds every tool the framework runs through it."""
    inspected = await docker("volume", "inspect", GRADER_VOLUME, timeout_seconds=30)
    if inspected.exit_code != 0:
        return False
    probe = await docker(
        "run",
        "--rm",
        "-v",
        f"{GRADER_VOLUME}:{CONTAINER_GRADER_DIR}",
        GRADER_IMAGE,
        "sh",
        "-c",
        _GRADER_IS_COMPLETE,
        timeout_seconds=DOCKER_START_TIMEOUT_SECONDS,
    )
    return probe.exit_code == 0


def handed_over_tag(image_id: str, uid: int) -> str:
    """The local tag of ``image_id`` with its HOME handed over to ``uid``."""
    return f"{HANDED_OVER_REPO}:{image_id.removeprefix('sha256:')[:12]}-{uid}"


async def ensure_handed_over(image: str, image_id: str, uid: int, *, docker: Docker, grader_volume: str) -> str | None:
    """The tag of ``image`` with its HOME already the uid's, committed once for each (image id, uid).

    An optimisation, never a gate: a daemon that refuses a step gives a warning and ``None``, and
    the replicate's own hand-over then chowns the whole HOME. The prepare container is removed in
    every path. A lock for each tag makes one prepare in this process. A prepare that fails because
    another process committed the same tag returns the tag: the lock is per process.
    """
    tag = handed_over_tag(image_id, uid)
    if await _has_image(tag, image_id, docker):
        _HANDED_OUT.add(tag)
        return tag
    async with _HANDOVER_LOCKS.setdefault(tag, asyncio.Lock()):
        if await _has_image(tag, image_id, docker):
            _HANDED_OUT.add(tag)
            return tag
        logger.info("preparing a handed-over image of %s for uid %s, once per image: about a minute", image, uid)
        started = utc_now()
        _HANDED_OUT.add(tag)
        failure = await _prepare(image_id, uid, tag, docker=docker, grader_volume=grader_volume)
        if failure is not None:
            if await _has_image(tag, image_id, docker):
                logger.info("%s was prepared by another process meanwhile; using it", tag)
                return tag
            logger.warning("could not prepare a handed-over image of %s for uid %s: %s", image, uid, failure)
            return None
        logger.info("prepared %s in %.0f ms", tag, elapsed_ms(started, utc_now()))
        await remove_orphaned_handed_over(docker=docker)
        return tag


async def remove_orphaned_handed_over(*, docker: Docker) -> None:
    """Remove each handed-over image whose base image the daemon no longer holds, except a tag this
    process handed out or is preparing. An optimisation: a failed list or removal is logged, and an
    inspect that does not say the base is gone keeps the image.

    `docker rmi` without `-f` keeps an image that a container uses.
    """
    listed = await docker(
        "image",
        "ls",
        "--filter",
        f"label={HANDED_OVER_LABEL}",
        "--format",
        "{{.Repository}}:{{.Tag}}",
        HANDED_OVER_REPO,
        timeout_seconds=INSPECT_TIMEOUT_SECONDS,
    )
    if listed.exit_code != 0:
        logger.info("could not list the handed-over images: %s", why_failed(listed))
        return
    for tag in (line.strip() for line in listed.stdout.splitlines()):
        if not tag or tag in _HANDED_OUT:
            continue
        label = await inspect_image(tag, _HANDED_OVER_FROM, docker=docker)
        base = label.stdout.strip()
        if label.exit_code != 0 or not base:
            continue
        if not _is_absent(await inspect_image(base, "{{.Id}}", docker=docker)) or tag in _HANDED_OUT:
            continue
        removed = await docker("rmi", tag, timeout_seconds=INSPECT_TIMEOUT_SECONDS)
        if removed.exit_code == 0:
            logger.info("removed %s: its base image %s is gone", tag, base)
        else:
            logger.info("kept %s: %s", tag, why_failed(removed))


async def _has_image(tag: str, image_id: str, docker: Docker) -> bool:
    """Whether ``tag`` is held and its label names ``image_id``: the tag holds only part of the id."""
    inspected = await inspect_image(tag, _HANDED_OVER_FROM, docker=docker)
    return inspected.exit_code == 0 and inspected.stdout.strip() == image_id


async def _prepare(image_id: str, uid: int, tag: str, *, docker: Docker, grader_volume: str) -> str | None:
    """Chown the HOME of a container of ``image_id`` to ``uid`` and commit it as ``tag``; why it failed, or ``None``.

    By the id, not the name: a tag can move between the digest and the prepare, and the label names the id.
    """
    name = f"coder-eval-handover-{uuid.uuid4().hex[:12]}"
    try:
        started = await docker(
            "run",
            "-d",
            "--rm",
            "--init",
            "--name",
            name,
            "-v",
            f"{grader_volume}:{CONTAINER_GRADER_DIR}:ro",
            "--entrypoint",
            "sleep",
            image_id,
            str(PREPARE_KEEPALIVE_SECONDS),
            timeout_seconds=DOCKER_TIMEOUT_SECONDS,
        )
        if started.exit_code != 0:
            return why_failed(started)
        LIVE_CONTAINERS.add(name)
        chowned = await run_grader(
            docker,
            name,
            chown_script(f"{uid}:{uid}", [CONTAINER_HOME]),
            user=("-u", "0"),
            timeout_seconds=HAND_OVER_TIMEOUT_SECONDS,
        )
        if chowned.exit_code != 0:
            return why_failed(chowned)
        committed = await docker(
            "commit",
            "--change",
            f"LABEL {HANDED_OVER_LABEL}={image_id}",
            name,
            tag,
            timeout_seconds=BUILD_TIMEOUT_SECONDS,
        )
        return None if committed.exit_code == 0 else why_failed(committed)
    finally:
        removed = await docker("rm", "-f", name, timeout_seconds=DOCKER_TIMEOUT_SECONDS)
        if removed.exit_code == 0:
            LIVE_CONTAINERS.discard(name)
        elif name not in LIVE_CONTAINERS:
            UNREMOVED.add(name)
