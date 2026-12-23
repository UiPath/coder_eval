"""Under docker no secret is on the container's own config; each exec gets the task secrets
(ADR 0009#no-credential-value-reaches, ADR 0009#sandbox-docker-env-passthrough).

The host holds a task secret, a model credential and a plain variable, all in the default
`env_passthrough`. `docker inspect` and `/proc/1/environ` must show the plain variable and no
secret value; an exec must see the task secret and not the model credential.
"""

from __future__ import annotations

import dataclasses
import json
from pathlib import Path

import pytest

from coder_eval.env.docker import DockerEnvironment
from coder_eval.schema.inputs.enums import PreservationMode
from coder_eval.schema.inputs.sandbox import DockerDriverConfig, SandboxConfig
from tests.contract.env.conftest import FRAMEWORK_IMAGE, docker_is_usable
from tests.factories import env_spec


pytestmark = pytest.mark.docker

TASK_SECRET = "uipath-fabricated-secret-0005"  # noqa: S105 — a fake value no config may hold
MODEL_KEY = "sk-ant-fabricated-key-0005"
HOST = {"UIPATH_ACCESS_TOKEN": TASK_SECRET, "ANTHROPIC_API_KEY": MODEL_KEY, "API_BACKEND": "anthropic"}


@pytest.fixture(autouse=True)
def _needs_docker() -> None:
    if (why := docker_is_usable()) is not None:
        pytest.skip(why)


async def test_no_secret_is_on_the_container_and_each_exec_gets_the_task_secret(tmp_path: Path) -> None:
    spec = env_spec(
        tmp_path,
        preservation=PreservationMode.MOVE_ON_WRITE,
        sandbox=SandboxConfig(driver="docker", docker=DockerDriverConfig(image=FRAMEWORK_IMAGE)),
        task_id="contract/secret-channel",
        environ=HOST,
    )
    environment = DockerEnvironment(dataclasses.replace(spec, secrets={"UIPATH_ACCESS_TOKEN": TASK_SECRET}))
    await environment.start()
    try:
        inspected = await environment._docker("inspect", "--format", "{{json .Config.Env}}", environment.container)
        pid_one = await environment.exec(["cat", "/proc/1/environ"], timeout_seconds=30)
        secret = await environment.exec(["printenv", "UIPATH_ACCESS_TOKEN"], timeout_seconds=30, as_agent=True)
        model = await environment.exec(["printenv", "ANTHROPIC_API_KEY"], timeout_seconds=30, as_agent=True)
    finally:
        await environment.stop()

    config_env = json.loads(inspected.stdout)
    assert "API_BACKEND=anthropic" in config_env
    assert not any(TASK_SECRET in item or MODEL_KEY in item for item in config_env), config_env
    assert pid_one.exit_code == 0, pid_one.stderr
    assert "API_BACKEND=anthropic" in pid_one.stdout
    assert TASK_SECRET not in pid_one.stdout
    assert MODEL_KEY not in pid_one.stdout
    assert (secret.exit_code, secret.stdout.strip()) == (0, TASK_SECRET)
    assert (model.exit_code, model.stdout.strip()) == (1, "")
