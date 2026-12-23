"""`grade_environment_for_artifacts`: a detached grade of a docker row runs in a container of the
recorded image, and a digest that is not the executed one is refused.
"""

from __future__ import annotations

import asyncio
import uuid
from pathlib import Path

import pytest

from coder_eval.env.docker_proc import DOCKER
from coder_eval.env.protocol import EnvError, EnvSpec
from coder_eval.env.steps import adopted_build
from coder_eval.pipeline.environments import GradeRefusedError, grade_environment_for_artifacts
from coder_eval.schema.inputs.container_paths import CONTAINER_HOME
from coder_eval.schema.inputs.enums import PreservationMode
from coder_eval.schema.inputs.sandbox import DockerDriverConfig, SandboxConfig
from tests.contract.env.conftest import FRAMEWORK_IMAGE, docker_is_usable


pytestmark = pytest.mark.docker


@pytest.fixture(autouse=True)
def _docker() -> None:
    if (why := docker_is_usable()) is not None:
        pytest.skip(why)


def _artifacts_spec(artifacts: Path, image: str, *, task_id: str = "evaluate/stored") -> EnvSpec:
    """A spec over a stored `artifacts/` directory, graded in place.

    `DIRECT_WRITE`, because the directory IS the preserved workspace; a run that already
    finished has nothing left to protect from the agent.
    """
    return EnvSpec(
        workspace=artifacts,
        preservation=PreservationMode.DIRECT_WRITE,
        sandbox=SandboxConfig(driver="docker", docker=DockerDriverConfig(image=image)),
        task_id=task_id,
        capture_ignore=frozenset(),
        environ={},
    )


class TestAnArtifactsEnvironment:
    """`evaluate <run_dir>` and `run --resume`: a container of the RECORDED image."""

    async def test_it_grades_over_a_stored_artifacts_directory(self, tmp_path: Path) -> None:
        artifacts = tmp_path / "artifacts"
        artifacts.mkdir()
        (artifacts / "left_by_the_agent.txt").write_text("what the run preserved", encoding="utf-8")
        env = await grade_environment_for_artifacts(
            _artifacts_spec(artifacts, FRAMEWORK_IMAGE),
            image=FRAMEWORK_IMAGE,
            recorded_digest=None,
        )
        try:
            assert await env.walk(str(env.workspace_root)) == ["left_by_the_agent.txt"]
        finally:
            await env.stop()

    async def test_a_uid_grade_command_writes_the_runs_home_and_no_other_home_path_changes(
        self, tmp_path: Path
    ) -> None:
        """The recorded image's handed-over copy: `/root` is the uid's, so its hand-over copies nothing up."""
        artifacts = tmp_path / "artifacts"
        artifacts.mkdir()
        env = await grade_environment_for_artifacts(
            _artifacts_spec(artifacts, FRAMEWORK_IMAGE), image=FRAMEWORK_IMAGE, recorded_digest=None
        )
        try:
            build = await adopted_build(env)
            await env.hand_over(build)
            assert build.home is not None
            wrote = await env.exec(
                'id -u && echo "$HOME" && echo cached > "$HOME/grade-cache"', env={"HOME": build.home}, as_agent=True
            )
            assert (wrote.exit_code, wrote.stdout.split()) == (0, ["1000", CONTAINER_HOME])
            changed = [path for path in await env.diff() or [] if path.startswith(f"{CONTAINER_HOME}/")]
            assert changed == [f"{CONTAINER_HOME}/grade-cache"]
        finally:
            await env.give_back()
            await env.stop()

    async def test_a_digest_that_is_not_the_executed_one_is_refused_and_nothing_stays_running(
        self, tmp_path: Path
    ) -> None:
        """A refusal must not leave the container it started behind."""
        artifacts = tmp_path / "artifacts"
        artifacts.mkdir()
        spec = _artifacts_spec(artifacts, FRAMEWORK_IMAGE, task_id=f"refused-{uuid.uuid4().hex[:12]}")
        with pytest.raises(GradeRefusedError, match="sha256:not-the-executed-image"):
            await grade_environment_for_artifacts(
                spec,
                image=FRAMEWORK_IMAGE,
                recorded_digest="sha256:not-the-executed-image",
            )
        running = await asyncio.create_subprocess_exec(
            DOCKER,
            "ps",
            "-q",
            "--filter",
            f"name=^coder-eval-{spec.safe_task_id.lower()}-",
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        listed, _ = await running.communicate()
        assert listed.decode().split() == [], "the refused grade left a container running"

    async def test_an_image_that_is_not_there_fails_the_start(self, tmp_path: Path) -> None:
        artifacts = tmp_path / "artifacts"
        artifacts.mkdir()
        with pytest.raises(EnvError):
            await grade_environment_for_artifacts(
                _artifacts_spec(artifacts, "coder-eval-no-such-image:never-built"),
                image="coder-eval-no-such-image:never-built",
                recorded_digest=None,
            )
