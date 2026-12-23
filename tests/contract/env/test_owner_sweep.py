"""The owner sweep removes only a dead owner's container, against a real daemon (ADR 0010)."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import uuid
from collections.abc import Callable, Iterator

import pytest

from coder_eval.env.docker import DockerEnvironment
from coder_eval.env.docker_args import OWNER_HOST_LABEL, OWNER_PID_LABEL
from coder_eval.env.docker_owner import remove_orphaned_containers, this_process
from coder_eval.env.protocol import EnvSpec
from tests.contract.env.conftest import FRAMEWORK_IMAGE, build_environment, docker_is_usable


pytestmark = pytest.mark.docker


@pytest.fixture
def docker() -> str:
    if (why := docker_is_usable()) is not None:
        pytest.skip(why)
    return shutil.which("docker") or "docker"


@pytest.fixture
def live_pid() -> Iterator[int]:
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(300)"], stdin=subprocess.DEVNULL)
    try:
        yield child.pid
    finally:
        child.kill()
        child.wait()


def _dead_pid() -> int:
    finished = subprocess.Popen([sys.executable, "-c", ""], stdin=subprocess.DEVNULL)
    finished.wait()
    return finished.pid


def _docker(docker: str, *argv: str) -> str:
    done = subprocess.run([docker, *argv], stdin=subprocess.DEVNULL, capture_output=True, timeout=60, check=True)
    return done.stdout.decode().strip()


def _running(docker: str, container: str) -> bool:
    listed = _docker(docker, "ps", "-q", "--no-trunc", "--filter", f"id={container}")
    return listed == container


def test_only_the_dead_owners_container_is_removed(docker: str, live_pid: int) -> None:
    host = this_process().host
    dead = _dead_pid()
    owners = {
        "live": [f"{OWNER_HOST_LABEL}={host}", f"{OWNER_PID_LABEL}={live_pid}"],
        "dead": [f"{OWNER_HOST_LABEL}={host}", f"{OWNER_PID_LABEL}={dead}"],
        "another-host": [f"{OWNER_HOST_LABEL}=another-host.invalid", f"{OWNER_PID_LABEL}={dead}"],
        "unlabelled": [],
    }
    prefix = f"coder-eval-sweeptest-{uuid.uuid4().hex[:12]}"
    started: dict[str, str] = {}
    try:
        for n, (case, labels) in enumerate(owners.items()):
            flags = [flag for label in labels for flag in ("--label", label)]
            started[case] = _docker(
                docker,
                "run",
                "-d",
                "--rm",
                "--name",
                f"{prefix}-{n}",
                *flags,
                "--entrypoint",
                "sleep",
                FRAMEWORK_IMAGE,
                "300",
            )
        removed = remove_orphaned_containers(docker)
        assert [case for case, container in started.items() if container[:12] in removed] == ["dead"]
        assert [case for case, container in started.items() if _running(docker, container)] == [
            "live",
            "another-host",
            "unlabelled",
        ]
    finally:
        subprocess.run(
            [docker, "rm", "-f", *(f"{prefix}-{n}" for n in range(len(owners)))],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=60,
            check=False,
        )


async def test_a_started_environment_names_this_process(docker: str, spec: Callable[..., EnvSpec]) -> None:
    environment = build_environment("docker", spec())
    assert isinstance(environment, DockerEnvironment)
    await environment.start()
    try:
        label = _docker(
            docker, "inspect", "--format", f'{{{{index .Config.Labels "{OWNER_PID_LABEL}"}}}}', environment.container
        )
        assert label == str(os.getpid())
    finally:
        await environment.stop()
