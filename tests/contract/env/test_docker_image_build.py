"""A task image built through `DockerEnvironment.start`, with a BuildKit secret, against the daemon.

The argv unit tests cannot run BuildKit. This proves the whole client path: the secret variable
reaches the `docker build` client, and one the host does not set gives no secret. It also proves
that two builds of equal inputs give one image id (ADR 0028#task-image-has-no-attestation), and that
the sweep removes a handed-over image whose base is gone and keeps one whose base is held
(ADR 0028#uid-runs-handed-over-image). The sweep reads the whole daemon, so it also removes the
host's other handed-over images whose base is gone, as a run does.
"""

from __future__ import annotations

import logging
import os
import subprocess
import uuid
from pathlib import Path

import pytest

from coder_eval.env.docker import DockerEnvironment
from coder_eval.env.docker_image import (
    GRADER_IMAGE,
    HANDED_OVER_LABEL,
    HANDED_OVER_REPO,
    build_inputs_digest,
    ensure_image,
    image_digest,
    remove_orphaned_handed_over,
    resolve_image,
    task_image_name,
)
from coder_eval.env.protocol import EnvSpec, ImageBuildError
from coder_eval.schema.inputs.enums import PreservationMode
from coder_eval.schema.inputs.sandbox import DockerBuildConfig, DockerDriverConfig, SandboxConfig
from tests.contract.env.conftest import docker_is_usable
from tests.factories import env_spec


pytestmark = pytest.mark.docker

PROBE_VARIABLE = "CODER_EVAL_BUILD_SECRET_PROBE"
SECRET_VALUE = "build-s3cret-value"  # noqa: S105 — a fake value, the build proves it arrived
DOCKERFILE = f"""FROM {GRADER_IMAGE}
RUN --mount=type=secret,id=probe,env=PROBE test -n "$PROBE" && echo "${{#PROBE}}" > /secret-length
"""


@pytest.fixture(autouse=True)
def _needs_docker() -> None:
    if (why := docker_is_usable()) is not None:
        pytest.skip(why)


def _spec(
    tmp_path: Path,
    environ: dict[str, str],
    *,
    dockerfile: str = DOCKERFILE,
    build: DockerBuildConfig | None = None,
    task: str = "build-secret",
) -> EnvSpec:
    """The secret build with ``--no-cache`` unless ``build`` names another."""
    context = tmp_path / "environment"
    context.mkdir()
    (context / "Dockerfile").write_text(dockerfile, encoding="utf-8")
    build = build or DockerBuildConfig(secrets=[f"id=probe,env={PROBE_VARIABLE}"], extra_args=["--no-cache"])
    docker = DockerDriverConfig(dockerfile_path=str(context / "Dockerfile"), build=build, user="root")
    return env_spec(
        tmp_path,
        preservation=PreservationMode.MOVE_ON_WRITE,
        sandbox=SandboxConfig(driver="docker", docker=docker),
        task_id=f"contract/{task}-{uuid.uuid4().hex[:8]}",
        environ=environ,
    )


def _built_tag(spec: EnvSpec) -> str:
    dockerfile = Path(spec.sandbox.docker.dockerfile_path or "")
    return task_image_name(spec.task_id, inputs_digest=build_inputs_digest(spec, dockerfile.read_bytes()))


def _remove_image(spec: EnvSpec) -> None:
    _docker_cli("rmi", "-f", _built_tag(spec))


def _docker_cli(*args: str, stdin: str | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["docker", *args],  # noqa: S607 — the docker client on PATH
        input=stdin,
        stdin=None if stdin is not None else subprocess.DEVNULL,
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )


async def test_an_env_secret_reaches_the_build_and_not_the_container(tmp_path: Path) -> None:
    spec = _spec(tmp_path, {**os.environ, PROBE_VARIABLE: SECRET_VALUE})
    environment = DockerEnvironment(spec)
    try:
        await environment.start()
        seen = await environment.exec(["cat", "/secret-length"])
        leaked = await environment.exec(["sh", "-c", f'printf %s "${PROBE_VARIABLE}"'])
    finally:
        await environment.stop()
        _remove_image(spec)
    assert seen.stdout.strip() == str(len(SECRET_VALUE)), seen.stderr
    assert leaked.stdout == ""


async def test_a_secret_the_host_does_not_set_fails_the_build_and_names_it(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    environ = {name: value for name, value in os.environ.items() if name != PROBE_VARIABLE}
    spec = _spec(tmp_path, environ)
    environment = DockerEnvironment(spec)
    try:
        with caplog.at_level(logging.WARNING, logger="coder_eval.env.docker_image"), pytest.raises(ImageBuildError):
            await environment.start()
    finally:
        await environment.stop()
        _remove_image(spec)
    assert any(PROBE_VARIABLE in record.getMessage() for record in caplog.records)


async def test_two_builds_of_equal_inputs_give_one_image_id(tmp_path: Path) -> None:
    spec = _spec(
        tmp_path,
        dict(os.environ),
        dockerfile=f"FROM {GRADER_IMAGE}\nRUN echo x > /x\n",
        build=DockerBuildConfig(),
        task="build-twice",
    )
    client = DockerEnvironment(spec)._docker  # pyright: ignore[reportPrivateUsage]
    try:
        first = await image_digest(await resolve_image(spec, docker=client), docker=client)
        second = await image_digest(await resolve_image(spec, docker=client), docker=client)
    finally:
        _remove_image(spec)
    assert first is not None
    assert first == second


async def test_the_sweep_removes_a_tag_whose_base_is_gone_and_keeps_one_whose_base_is_held(tmp_path: Path) -> None:
    spec = _spec(tmp_path, dict(os.environ), build=DockerBuildConfig(), task="sweep")
    client = DockerEnvironment(spec)._docker  # pyright: ignore[reportPrivateUsage]
    held_base = await ensure_image(GRADER_IMAGE, docker=client)
    assert held_base is not None
    hexes = uuid.uuid4().hex[:8]
    orphan, held = f"{HANDED_OVER_REPO}:orphan{hexes}-1000", f"{HANDED_OVER_REPO}:held{hexes}-1000"
    try:
        for tag, base in ((orphan, "sha256:" + "0" * 64), (held, held_base)):
            built = _docker_cli(
                "build", "-q", "--label", f"{HANDED_OVER_LABEL}={base}", "-t", tag, "-", stdin=f"FROM {GRADER_IMAGE}\n"
            )
            assert built.returncode == 0, built.stderr
        await remove_orphaned_handed_over(docker=client)
        assert _docker_cli("image", "inspect", orphan).returncode != 0
        assert _docker_cli("image", "inspect", held).returncode == 0
    finally:
        _docker_cli("rmi", "-f", orphan, held)
