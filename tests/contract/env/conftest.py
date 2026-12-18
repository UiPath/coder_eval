"""The environment contract fixtures: one suite, run once per driver.

Every test under this package is written against the `Environment` protocol and nothing else,
so adding `DockerEnvironment` to `DRIVERS` runs the whole suite against it.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import shutil
import sys
from collections.abc import AsyncIterator, Callable, Mapping
from datetime import UTC, datetime
from functools import cache
from pathlib import Path
from typing import Literal

import pytest

from coder_eval.env.docker import DockerEnvironment
from coder_eval.env.docker_owner import probe, remove_orphaned_containers
from coder_eval.env.local import LocalEnvironment
from coder_eval.env.protocol import Environment, EnvSpec
from coder_eval.harness.replay import ScriptedClock
from coder_eval.kernel.timing import Clock
from coder_eval.schema.inputs.enums import PreservationMode
from coder_eval.schema.inputs.sandbox import DockerDriverConfig, SandboxConfig
from coder_eval.schema.records.execution import CommandResult
from coder_eval.testing.conformance import write_program
from tests.factories import env_spec
from tests.hermetic import hermetic_path, shell_python


DOCKER_USERS: dict[str, Literal["root"] | int] = {"docker": 1000, "docker-root": "root"}
"""Each docker parameter and the user its agent runs as: the one place a docker driver name lives."""

DRIVERS = [
    pytest.param("local", id="local"),
    *(pytest.param(name, id=name, marks=pytest.mark.docker) for name in DOCKER_USERS),
]
"""The drivers the contract suite runs over.

The docker parameters are marked, so `make test` runs the local half and `make test-docker` runs
the rest. A case that needs the container asks `env.capabilities`, never the driver name.
"""


def is_docker(driver: str) -> bool:
    """Whether the parameter is one of the docker drivers, whichever user its agent runs as."""
    return driver in DOCKER_USERS


def with_agent_user(spec: EnvSpec, user: Literal["root"] | int) -> EnvSpec:
    """``spec`` with its docker agent running as ``user``."""
    docker = spec.sandbox.docker.model_copy(update={"user": user})
    return dataclasses.replace(spec, sandbox=spec.sandbox.model_copy(update={"docker": docker}))


FRAMEWORK_IMAGE = "coder-eval-agent:latest"
"""What a docker contract case runs in. `make docker-image` builds it."""

_PLANT = (
    "import json, pathlib, sys\n"
    "for name, data in json.loads(sys.argv[1]).items():\n"
    "    path = pathlib.Path(name)\n"
    "    path.parent.mkdir(parents=True, exist_ok=True)\n"
    "    path.write_bytes(bytes.fromhex(data))\n"
)


def python_of(env: Environment) -> str:
    """The interpreter a command in ``env`` names: this one on the host, the image's ``python3`` in a container."""
    return sys.executable if env.capabilities.isolation == "none" else "python3"


def python_command(env: Environment, code: str) -> str:
    """`shell_python` with ``env``'s interpreter: a string command that ``sh`` and ``cmd.exe`` both run."""
    return shell_python(code, interpreter=python_of(env))


async def run_python(env: Environment, code: str, *args: str) -> CommandResult:
    """``code`` and ``args`` as an argv to ``env``'s interpreter, in the workspace, as a framework command.

    Raises:
        AssertionError: the command did not exit 0.
    """
    result = await env.exec([python_of(env), "-c", code, *args])
    assert result.exit_code == 0, result.error or result.stderr
    return result


async def plant(env: Environment, files: Mapping[str, str | bytes]) -> None:
    """Write each workspace-relative file, its parents made, with no shell."""
    data = {
        name: (content if isinstance(content, bytes) else content.encode()).hex() for name, content in files.items()
    }
    await run_python(env, _PLANT, json.dumps(data))


async def symlink(env: Environment, target: str, link: str, *, directory: bool = False) -> None:
    """A link at ``link`` (relative to the workspace, or absolute) to ``target``, made in ``env`` with no shell."""
    code = "import os, sys; os.symlink(sys.argv[1], sys.argv[2], target_is_directory=sys.argv[3] == 'dir')"
    await run_python(env, code, target, link, "dir" if directory else "file")


async def shim(env: Environment, path: str, says: str) -> None:
    """An executable at ``path`` that prints ``says``: a native program on the host, a ``sh`` script in a container."""
    directory, name = path.rsplit("/", 1)
    if env.capabilities.isolation == "none":
        await asyncio.to_thread(write_program, Path(directory), name, f"print({says!r})\n")
        return
    await env.exec(f"mkdir -p {directory} && printf '#!/bin/sh\\necho {says}\\n' > {path} && chmod +x {path}")


@pytest.fixture
def clock() -> ScriptedClock:
    """A clock a test moves, so a duration assertion is not a race against the host."""
    return ScriptedClock(datetime(2026, 3, 2, 12, 0, 0, tzinfo=UTC))


@pytest.fixture
def spec(tmp_path: Path) -> Callable[..., EnvSpec]:
    """Build an `EnvSpec` over ``tmp_path`` with the defaults a contract test wants."""

    def build(
        *,
        preservation: PreservationMode = PreservationMode.NONE,
        sandbox: SandboxConfig | None = None,
        environ: dict[str, str] | None = None,
        task_id: str = "contract/task",
        env_passthrough_extra: list[str] | None = None,
        skill_trees: Path | None = None,
    ) -> EnvSpec:
        return env_spec(
            tmp_path,
            preservation=preservation,
            sandbox=sandbox
            or SandboxConfig(
                docker=DockerDriverConfig(image=FRAMEWORK_IMAGE, env_passthrough_extra=env_passthrough_extra or [])
            ),
            task_id=task_id,
            environ=environ if environ is not None else {"PATH": hermetic_path(), "HOME": str(tmp_path)},
            skill_trees=skill_trees,
        )

    return build


def build_environment(driver: str, spec: EnvSpec, *, clock: Clock | None = None) -> Environment:
    """The one place a driver name becomes an environment."""
    if driver == "local":
        return LocalEnvironment(spec, clock=clock)
    if is_docker(driver):
        return DockerEnvironment(with_agent_user(spec, DOCKER_USERS[driver]), clock=clock)
    raise AssertionError(f"unknown driver {driver!r}")


@cache
def docker_is_usable() -> str | None:
    """Why a docker case cannot run here, or ``None`` when it can. Asked once per session.

    Cached deliberately: every docker case asks, and a daemon that has stopped answering costs a
    full timeout per question. Nineteen cases against a hung daemon spent ten minutes deciding to
    skip. The answer cannot change usefully inside one run — a daemon that dies mid-session takes
    the cases with it either way.
    """
    docker = shutil.which("docker")
    if docker is None:
        return "docker is not on PATH"
    if probe(docker, "image", "inspect", FRAMEWORK_IMAGE).returncode != 0:
        return f"no docker daemon, or {FRAMEWORK_IMAGE} is absent; run `make docker-image`"
    return None


def pytest_sessionstart(session: pytest.Session) -> None:
    """Remove the containers of a killed earlier test process, which live up to 2-12 h otherwise.

    Only a dead owner's are removed: a live run's container, on this host or another,
    survives another session's start. Only in the controller. Under xdist this hook runs in every
    worker, and a worker starting late swept the containers of tests already running in its
    siblings -- which surfaces as "container is not running" in a test that did nothing wrong.
    """
    if hasattr(session.config, "workerinput"):
        return
    docker = shutil.which("docker")
    if docker is None:
        return
    remove_orphaned_containers(docker)


@pytest.fixture(params=DRIVERS)
def driver(request: pytest.FixtureRequest) -> str:
    """The driver under test. Parametrising here is what runs the suite once per driver.

    A case that starts its own environment asks for this rather than `env`, and is parametrised
    the same way — so no case can quietly test one driver only.
    """
    name = str(request.param)
    if is_docker(name) and (why := docker_is_usable()) is not None:
        pytest.skip(why)
    return name


@pytest.fixture
async def env(driver: str, spec: Callable[..., EnvSpec]) -> AsyncIterator[Environment]:
    """A started environment of one driver, stopped however the test ends."""
    environment = build_environment(driver, spec())
    await environment.start()
    try:
        yield environment
    finally:
        await environment.stop()
