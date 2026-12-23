"""Grading material under an image whose own ``USER`` is not root, against a real container.

Scratch is root's under every image ``USER`` (docs/adr/0010): the framework stages, reads and
removes its material there whatever the image runs as. A uid agent on such an image is refused at
`start()`, so the material cases run a root agent.
"""

from __future__ import annotations

import shutil
import subprocess
import uuid
from collections.abc import AsyncIterator, Callable, Iterator
from pathlib import Path

import pytest

from coder_eval.env.build import WorkspaceBuild
from coder_eval.env.docker import DockerEnvironment
from coder_eval.env.grade_env import REFERENCE_DIR_VAR, GradeMaterial, prepare_grade
from coder_eval.env.ignore import effective_ignore_patterns
from coder_eval.env.protocol import BuildError, EnvSpec
from coder_eval.schema.inputs.container_paths import CONTAINER_SCRATCH_DIR
from coder_eval.schema.inputs.sandbox import DockerDriverConfig, SandboxConfig
from coder_eval.schema.records.common import FailureBoundary
from tests.contract.env.conftest import FRAMEWORK_IMAGE, docker_is_usable


pytestmark = pytest.mark.docker

UID = 1000
DOCKERFILE = (
    f"FROM {FRAMEWORK_IMAGE}\nRUN id -u {UID} >/dev/null 2>&1 || useradd -u {UID} -m app\n"
    + f"RUN mkdir -p {CONTAINER_SCRATCH_DIR} && chown {UID} {CONTAINER_SCRATCH_DIR}\nUSER {UID}\n"
)
"""A non-root ``USER`` whose image ships scratch as its own: `start()` must make it root's anyway."""


def _docker(docker: str, *argv: str, stdin: bytes | None = None) -> str:
    done = subprocess.run(
        [docker, *argv],
        input=stdin,
        stdin=None if stdin is not None else subprocess.DEVNULL,
        capture_output=True,
        timeout=300,
        check=True,
    )
    return done.stdout.decode().strip()


@pytest.fixture(scope="module")
def nonroot_image() -> Iterator[str]:
    """A ``USER 1000`` build of the framework image, removed at the end."""
    if (why := docker_is_usable()) is not None:
        pytest.skip(why)
    docker = shutil.which("docker") or "docker"
    tag = f"coder-eval-test-nonroot-user:{uuid.uuid4().hex[:12]}"
    _docker(docker, "build", "-q", "-t", tag, "-", stdin=DOCKERFILE.encode())
    try:
        yield tag
    finally:
        subprocess.run(
            [docker, "rmi", "-f", tag],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=120,
            check=False,
        )


@pytest.fixture
async def env(nonroot_image: str, spec: Callable[..., EnvSpec]) -> AsyncIterator[DockerEnvironment]:
    sandbox = SandboxConfig(docker=DockerDriverConfig(image=nonroot_image, user="root"))
    environment = DockerEnvironment(spec(sandbox=sandbox))
    await environment.start()
    try:
        yield environment
    finally:
        await environment.stop()


async def test_a_uid_agent_on_the_image_is_refused(nonroot_image: str, spec: Callable[..., EnvSpec]) -> None:
    """The framework's exec runs as the image USER, so the separation needs root."""
    sandbox = SandboxConfig(docker=DockerDriverConfig(image=nonroot_image, user=UID))
    environment = DockerEnvironment(spec(sandbox=sandbox))
    with pytest.raises(BuildError, match=f"sets USER '{UID}'") as refused:
        await environment.start()
    assert refused.value.boundary is FailureBoundary.TASK
    await environment.stop()


async def test_scratch_is_roots(env: DockerEnvironment) -> None:
    listed = await env.exec(["ls", "-ldn", str(env.scratch_root)], timeout_seconds=30)
    assert listed.exit_code == 0, listed.stderr
    mode, _, uid, *_ = listed.stdout.split()
    assert (mode, uid) == ("drwxr-xr-x", "0")


async def test_material_uploaded_into_scratch_is_removed(env: DockerEnvironment, tmp_path: Path) -> None:
    source = tmp_path / "references"
    source.mkdir()
    (source / "answer.txt").write_text("42", encoding="utf-8")
    remote = f"{env.scratch_root}/references"
    await env.upload(source, remote, mode=0o444)
    assert await env.read(f"{remote}/answer.txt") == b"42"
    await env.remove(remote)
    assert not await env.exists(remote)


async def test_a_grade_stages_reads_and_removes_the_reference(env: DockerEnvironment, tmp_path: Path) -> None:
    reference = tmp_path / "ref"
    reference.mkdir()
    (reference / "rubric.md").write_text("be kind", encoding="utf-8")
    build = WorkspaceBuild(root=env.workspace_root, scratch=env.scratch_root, ignore=effective_ignore_patterns())
    prepared = await prepare_grade(env, build, GradeMaterial(reference_dir=reference), swept=await env.sweep())
    staged = prepared.criterion_env[REFERENCE_DIR_VAR]
    try:
        assert await env.read(f"{staged}/rubric.md") == b"be kind"
    finally:
        await prepared.close()
    assert not await env.exists(staged)
