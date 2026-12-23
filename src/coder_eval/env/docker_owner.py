"""Who owns a container: this process names itself on each container, and removes a dead owner's.

A replicate container names its owner in two labels. `LIVE_CONTAINERS` is what this
process started and has not removed yet; the interpreter-exit net removes it. A host that got
SIGKILL ran neither `stop()` nor that net, so its containers live until their keepalive bound; the
next docker run removes them here first.
"""

from __future__ import annotations

import atexit
import logging
import os
import socket
import subprocess
from pathlib import Path

from coder_eval.env.docker_args import OWNER_HOST_LABEL, OWNER_PID_LABEL, ContainerOwner
from coder_eval.env.docker_proc import DOCKER


logger = logging.getLogger(__name__)

PROBE_TIMEOUT_SECONDS = 30
PID_NAMESPACE_LINK = Path("/proc/self/ns/pid")

LIVE_CONTAINERS: set[str] = set()

UNREMOVED: set[str] = set()
"""Containers that only the exit net removes, and that `stop()` captures nothing from. A start puts
its name here before its `docker run -d` and moves it to `LIVE_CONTAINERS` when the run succeeds,
so a cancel in flight leaves the name here. The name of a failed run leaves only when its `rm -f`
removed it and the run did not time out: the daemon can still create a timed-out run's container
after the removal. A hand-over prepare container whose `rm -f` failed is here too."""


def this_process() -> ContainerOwner:
    """The owner a container started now names: read at each start, so a forked child names itself.

    The host is the host name, followed by ``/`` and the pid namespace where the platform has a
    `PID_NAMESPACE_LINK` (Linux), so a sweep reads a pid only in the namespace that gave it.
    """
    host = socket.gethostname()
    if PID_NAMESPACE_LINK.is_symlink():
        host = f"{host}/{PID_NAMESPACE_LINK.readlink()}"
    return ContainerOwner(host=host, pid=os.getpid())


def _remove_at_exit() -> None:
    """Interpreter-exit net: no container this process started or created outlives it.

    One ``docker rm`` that hangs or cannot start is logged and the next container is still removed.
    """
    for name in [*LIVE_CONTAINERS, *UNREMOVED]:
        try:
            subprocess.run(  # noqa: S603 — an absolute path from shutil.which, a fixed argv, no shell
                [DOCKER, "rm", "-f", name],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=PROBE_TIMEOUT_SECONDS,
                check=False,
            )
        except (subprocess.TimeoutExpired, OSError) as exc:
            logger.warning("could not remove container %s at exit: %s", name, exc)
    LIVE_CONTAINERS.clear()
    UNREMOVED.clear()


atexit.register(_remove_at_exit)


def probe(*argv: str) -> subprocess.CompletedProcess[bytes]:
    """One docker probe. A daemon that does not answer counts as absent, never as an error.

    A client that cannot be spawned, or that has not answered in `PROBE_TIMEOUT_SECONDS`, gives
    exit 1 with no stdout. A busy daemon is a normal state on a laptop, and neither a run start
    nor a pytest session start may fail on one.
    """
    try:
        return subprocess.run(  # noqa: S603 — a fixed argv, no shell
            argv, stdin=subprocess.DEVNULL, capture_output=True, timeout=PROBE_TIMEOUT_SECONDS, check=False
        )
    except subprocess.TimeoutExpired:
        logger.info("%s did not answer in %d s", argv[0], PROBE_TIMEOUT_SECONDS)
    except OSError:
        logger.info("%s could not be started", argv[0])
    return subprocess.CompletedProcess(list(argv), returncode=1, stdout=b"", stderr=b"docker did not answer")


def remove_orphaned_containers(docker: str) -> list[str]:
    """Remove this host's labelled containers whose owner process is dead; return the removed ids.

    A container without the labels, of another host, or whose owner label is not a pid is kept.
    A daemon that does not answer, or a failed `ps` or `rm`, removes nothing and returns ``[]``.
    """
    listed = probe(
        docker,
        "ps",
        "-a",
        "--filter",
        f"label={OWNER_HOST_LABEL}={this_process().host}",
        "--format",
        f'{{{{.ID}}}} {{{{.Label "{OWNER_PID_LABEL}"}}}}',
    )
    if listed.returncode != 0:
        return []
    orphaned = [
        container
        for container, _, pid in (line.partition(" ") for line in listed.stdout.decode().splitlines())
        if not _owner_is_alive(pid)
    ]
    if not orphaned:
        return []
    removed = probe(docker, "rm", "-f", *orphaned)
    if removed.returncode != 0:
        logger.warning(
            "could not remove %d container(s) whose owner process is gone: %s: %s",
            len(orphaned),
            " ".join(orphaned),
            removed.stderr.decode(errors="replace").strip(),
        )
        return []
    logger.info("removed %d container(s) whose owner process is gone: %s", len(orphaned), " ".join(orphaned))
    return orphaned


def _owner_is_alive(label: str) -> bool:
    """Whether ``label`` names a live process; a value that is not a positive pid counts as alive, so it is kept."""
    try:
        pid = int(label)
    except ValueError:
        return True
    if pid <= 0:
        return True
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except (PermissionError, OverflowError):
        return True
    return True
