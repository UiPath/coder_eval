"""Which image runs, and where inside it the agent works — decided without a daemon.

No case asserts a version label: there is no coder-eval in the image to version (arch#docker).
"""

from __future__ import annotations

import dataclasses
import inspect
import logging
import os
import re
from pathlib import Path
from typing import Any

import pytest

from coder_eval.env.docker_image import (
    BUILD_TIMEOUT_SECONDS,
    DEFAULT_WORKDIR,
    NO_DEFAULT_ATTESTATIONS,
    build_argv,
    build_context,
    build_inputs_digest,
    ensure_image,
    image_digest,
    resolve_image,
    resolve_working_dir,
    task_image_name,
)
from coder_eval.env.protocol import BuildError, CommandResult, EnvSpec, ImageBuildError
from coder_eval.schema.inputs.enums import PreservationMode
from coder_eval.schema.inputs.sandbox import DockerBuildConfig, DockerDriverConfig, SandboxConfig
from coder_eval.schema.records.common import FailureBoundary
from tests.factories import env_spec
from tests.fakes import FakeDocker


IMAGE = "coder-eval-agent:latest"


def _spec(tmp_path: Path, *, docker: DockerDriverConfig | None = None, task_id: str = "suite/row") -> EnvSpec:
    return env_spec(
        tmp_path,
        preservation=PreservationMode.MOVE_ON_WRITE,
        sandbox=SandboxConfig(driver="docker", docker=docker or DockerDriverConfig(image=IMAGE)),
        task_id=task_id,
    )


def _with_environ(spec: EnvSpec, environ: dict[str, str]) -> EnvSpec:
    """`EnvSpec` is frozen, so a different environment is a different spec."""
    return dataclasses.replace(spec, environ=environ)


def _dockerfile(tmp_path: Path) -> Path:
    context = tmp_path / "environment"
    context.mkdir()
    path = context / "Dockerfile"
    path.write_text("FROM coder-eval-agent:latest\n", encoding="utf-8")
    return path


class TestTaskImageName:
    def test_it_is_deterministic_and_lower_cased(self) -> None:
        """Deterministic so the daemon reuses the layers; lower-cased because a repo name must be."""
        assert (
            task_image_name("Suite/Row 1", inputs_digest="ab" * 32) == "coder-eval-task-suite_row_1-abababababab:built"
        )

    def test_the_same_inputs_always_build_to_the_same_tag(self, tmp_path: Path) -> None:
        spec = _built(tmp_path, args={"V": "1"}, secrets=["id=npm,env=NPM_TOKEN"])
        assert build_inputs_digest(spec, b"FROM x\n") == build_inputs_digest(spec, b"FROM x\n")

    @pytest.mark.parametrize(
        ("change", "dockerfile"),
        [
            ({}, b"FROM y\n"),
            ({"args": {"V": "2"}}, b"FROM x\n"),
            ({"secrets": ["id=npm,env=OTHER_TOKEN"]}, b"FROM x\n"),
            ({"extra_args": ["--target", "test"]}, b"FROM x\n"),
            ({"secrets": ["id=pip,env=NPM_TOKEN"]}, b"FROM x\n"),
        ],
        ids=["dockerfile", "build-arg", "secret-name", "extra-arg", "secret-id"],
    )
    def test_other_build_inputs_build_to_another_tag(
        self, tmp_path: Path, change: dict[str, Any], dockerfile: bytes
    ) -> None:
        base: dict[str, Any] = {"args": {"V": "1"}, "secrets": ["id=npm,env=NPM_TOKEN"]}
        assert build_inputs_digest(_built(tmp_path, **base), b"FROM x\n") != build_inputs_digest(
            _built(tmp_path, **(base | change)), dockerfile
        )

    def test_a_secret_value_does_not_change_the_tag(self, tmp_path: Path) -> None:
        spec = _built(tmp_path, secrets=["id=npm,env=NPM_TOKEN"])
        one = build_inputs_digest(_with_environ(spec, {"NPM_TOKEN": "first-value"}), b"FROM x\n")
        two = build_inputs_digest(_with_environ(spec, {"NPM_TOKEN": "other-value"}), b"FROM x\n")
        assert one == two


def test_another_build_context_builds_to_another_tag(tmp_path: Path) -> None:
    """Equal Dockerfile bytes with another context directory COPY other files."""
    one = _spec(tmp_path, docker=DockerDriverConfig(image=IMAGE, dockerfile_path=str(tmp_path / "a" / "Dockerfile")))
    two = _spec(tmp_path, docker=DockerDriverConfig(image=IMAGE, dockerfile_path=str(tmp_path / "b" / "Dockerfile")))
    assert build_inputs_digest(one, b"FROM x\n") != build_inputs_digest(two, b"FROM x\n")


@pytest.mark.skipif(os.name == "nt", reason="a symlink needs a right a normal Windows user lacks")
def test_a_linked_dockerfile_gives_the_digest_and_the_argv_the_links_own_directory(tmp_path: Path) -> None:
    """`docker build` sends the directory the link sits in, so plan's check, the tag and the build all read it."""
    target = _dockerfile(tmp_path)
    link = tmp_path / "build" / "Dockerfile"
    link.parent.mkdir()
    link.symlink_to(target)
    beside = link.parent / "Other.Dockerfile"
    linked = _spec(tmp_path, docker=DockerDriverConfig(image=IMAGE, dockerfile_path=str(link)))
    other = _spec(tmp_path, docker=DockerDriverConfig(image=IMAGE, dockerfile_path=str(beside)))
    assert build_context(str(link)) == link.parent.resolve()
    assert build_argv(linked, dockerfile=link, image="img")[-1] == str(build_context(str(link)))
    assert build_inputs_digest(linked, b"FROM x\n") == build_inputs_digest(other, b"FROM x\n")


async def test_a_dockerfile_gone_since_plan_is_the_tasks_build_error(tmp_path: Path) -> None:
    spec = _spec(
        tmp_path, docker=DockerDriverConfig(image=IMAGE, dockerfile_path=str(tmp_path / "gone" / "Dockerfile"))
    )
    with pytest.raises(ImageBuildError, match="could not read the Dockerfile") as raised:
        await resolve_image(spec, docker=FakeDocker())
    assert raised.value.boundary is FailureBoundary.TASK


def _built(tmp_path: Path, **build: Any) -> EnvSpec:
    return _spec(tmp_path, docker=DockerDriverConfig(image=IMAGE, build=DockerBuildConfig(**build)))


class TestBuildArgv:
    def test_the_context_is_the_dockerfiles_own_directory(self, tmp_path: Path) -> None:
        dockerfile = _dockerfile(tmp_path)
        argv = build_argv(_spec(tmp_path), dockerfile=dockerfile, image="img")
        assert argv[-1] == str(dockerfile.parent)
        assert argv[:6] == ["docker", "build", "-t", "img", "-f", str(dockerfile)]

    def test_build_args_become_flags(self, tmp_path: Path) -> None:
        docker = DockerDriverConfig(image=IMAGE, build=DockerBuildConfig(args={"A": "1", "B": "2"}))
        argv = build_argv(_spec(tmp_path, docker=docker), dockerfile=_dockerfile(tmp_path), image="img")
        assert "A=1" in argv
        assert "B=2" in argv
        assert argv.count("--build-arg") == 2

    def test_a_build_arg_value_is_expanded_from_the_spec_environment(self, tmp_path: Path) -> None:
        docker = DockerDriverConfig(image=IMAGE, build=DockerBuildConfig(args={"VER": "$WANTED"}))
        spec = _with_environ(_spec(tmp_path, docker=docker), {"WANTED": "3.13"})
        assert "VER=3.13" in build_argv(spec, dockerfile=_dockerfile(tmp_path), image="img")

    def test_a_credential_never_reaches_a_build_arg(self, tmp_path: Path) -> None:
        """A `--build-arg` is baked into an image layer, where it survives every later run.

        A build that genuinely needs a secret uses `build.secrets`, which BuildKit mounts for one
        step and never writes to a layer.
        """
        secret = "sk-ant-TOPSECRET"  # noqa: S105 — the fake value this test proves never escapes
        docker = DockerDriverConfig(image=IMAGE, build=DockerBuildConfig(args={"TOKEN": "$ANTHROPIC_API_KEY"}))
        spec = _with_environ(_spec(tmp_path, docker=docker), {"ANTHROPIC_API_KEY": secret})
        argv = build_argv(spec, dockerfile=_dockerfile(tmp_path), image="img")
        assert secret not in " ".join(argv)
        assert "TOKEN=$ANTHROPIC_API_KEY" in argv

    def test_an_undefined_build_arg_is_left_as_written(self, tmp_path: Path) -> None:
        docker = DockerDriverConfig(image=IMAGE, build=DockerBuildConfig(args={"VER": "$NOPE"}))
        argv = build_argv(_spec(tmp_path, docker=docker), dockerfile=_dockerfile(tmp_path), image="img")
        assert "VER=$NOPE" in argv

    def test_secrets_become_flags(self, tmp_path: Path) -> None:
        docker = DockerDriverConfig(image=IMAGE, build=DockerBuildConfig(secrets=["id=tok,env=TOK"]))
        argv = build_argv(_spec(tmp_path, docker=docker), dockerfile=_dockerfile(tmp_path), image="img")
        assert argv[argv.index("--secret") + 1] == "id=tok,env=TOK"

    def test_extra_args_come_before_the_context(self, tmp_path: Path) -> None:
        docker = DockerDriverConfig(image=IMAGE, build=DockerBuildConfig(extra_args=["--no-cache"]))
        argv = build_argv(_spec(tmp_path, docker=docker), dockerfile=_dockerfile(tmp_path), image="img")
        assert argv.index("--no-cache") == len(argv) - 2

    def test_no_customisation_is_a_bare_build(self, tmp_path: Path) -> None:
        argv = build_argv(_spec(tmp_path), dockerfile=_dockerfile(tmp_path), image="img")
        assert "--build-arg" not in argv
        assert "--secret" not in argv

    def test_building_the_argv_runs_no_process(self, tmp_path: Path) -> None:
        """Pure and synchronous: it takes no docker client, so it cannot have started one."""
        assert not inspect.iscoroutinefunction(build_argv)
        assert "docker" not in inspect.signature(build_argv).parameters
        assert build_argv(_spec(tmp_path), dockerfile=_dockerfile(tmp_path), image="img")[0] == "docker"


class TestResolveImage:
    async def test_the_configured_image_is_used_when_there_is_no_dockerfile(self, tmp_path: Path) -> None:
        docker = FakeDocker()
        assert await resolve_image(_spec(tmp_path), docker=docker) == IMAGE
        assert docker.calls == []

    async def test_a_dockerfile_builds_to_the_deterministic_tag(self, tmp_path: Path) -> None:
        dockerfile = _dockerfile(tmp_path)
        spec = _spec(tmp_path, docker=DockerDriverConfig(image=IMAGE, dockerfile_path=str(dockerfile)))
        docker = FakeDocker()
        built = await resolve_image(spec, docker=docker)
        assert built == task_image_name("suite/row", inputs_digest=build_inputs_digest(spec, dockerfile.read_bytes()))
        assert re.fullmatch(r"coder-eval-task-suite_row-[0-9a-f]{12}:built", built)
        assert docker.calls[0][0] == "build"

    async def test_a_failed_build_carries_the_whole_log(self, tmp_path: Path) -> None:
        """The daemon's last stderr line is rarely the one that explains the failure."""
        dockerfile = _dockerfile(tmp_path)
        spec = _spec(tmp_path, docker=DockerDriverConfig(image=IMAGE, dockerfile_path=str(dockerfile)))
        failed = CommandResult(command="docker build", exit_code=1, stdout="step 3/9", stderr="no such package")
        with pytest.raises(ImageBuildError) as raised:
            await resolve_image(spec, docker=FakeDocker([failed]))
        assert raised.value.boundary is FailureBoundary.TASK
        assert "no such package" in str(raised.value)
        assert raised.value.build_log == "step 3/9no such package"

    async def test_a_build_that_timed_out_names_the_timeout(self, tmp_path: Path) -> None:
        dockerfile = _dockerfile(tmp_path)
        spec = _spec(tmp_path, docker=DockerDriverConfig(image=IMAGE, dockerfile_path=str(dockerfile)))
        timed_out = CommandResult(command="docker build", error="timed out after 900s")
        with pytest.raises(ImageBuildError, match="timed out after 900s"):
            await resolve_image(spec, docker=FakeDocker([timed_out]))

    @pytest.mark.parametrize(
        ("buildkit", "expected"),
        [
            (True, {**NO_DEFAULT_ATTESTATIONS, "DOCKER_BUILDKIT": "1"}),
            (False, {**NO_DEFAULT_ATTESTATIONS, "DOCKER_BUILDKIT": "0"}),
            (None, NO_DEFAULT_ATTESTATIONS),
        ],
        ids=["on", "off", "unset"],
    )
    async def test_buildkit_is_pinned_only_when_the_task_pinned_it(
        self, tmp_path: Path, buildkit: bool | None, expected: dict[str, str]
    ) -> None:
        dockerfile = _dockerfile(tmp_path)
        docker_config = DockerDriverConfig(
            image=IMAGE, dockerfile_path=str(dockerfile), build=DockerBuildConfig(buildkit=buildkit)
        )
        docker = FakeDocker()
        await resolve_image(_spec(tmp_path, docker=docker_config), docker=docker)
        assert docker.envs[0] == expected


def _building(tmp_path: Path, environ: dict[str, str], **build: object) -> EnvSpec:
    dockerfile = _dockerfile(tmp_path)
    config = DockerDriverConfig(image=IMAGE, dockerfile_path=str(dockerfile), build=DockerBuildConfig(**build))  # type: ignore[arg-type]
    return _with_environ(_spec(tmp_path, docker=config), environ)


SECRET_VALUE = "npm-s3cret-value"  # noqa: S105 — the fake value these tests prove never escapes


class TestTheBuildClientEnvironment:
    """The build client gets the variables its secrets name, and nothing else of the task."""

    async def test_an_env_secret_reaches_the_build_client(self, tmp_path: Path) -> None:
        environ = {"NPM_TOKEN": SECRET_VALUE, "ANTHROPIC_API_KEY": "sk-ant-other", "PLAIN": "x"}
        docker = FakeDocker()
        await resolve_image(_building(tmp_path, environ, secrets=["id=tok,env=NPM_TOKEN"]), docker=docker)
        assert docker.envs[0] == {**NO_DEFAULT_ATTESTATIONS, "NPM_TOKEN": SECRET_VALUE}

    async def test_a_missing_secret_variable_warns_and_is_not_invented(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        docker = FakeDocker()
        with caplog.at_level(logging.WARNING, logger="coder_eval.env.docker_image"):
            await resolve_image(_building(tmp_path, {}, secrets=["id=tok,env=NPM_TOKEN"]), docker=docker)
        assert docker.envs[0] == NO_DEFAULT_ATTESTATIONS
        warnings = [record for record in caplog.records if record.levelno == logging.WARNING]
        assert len(warnings) == 1
        assert "NPM_TOKEN" in warnings[0].getMessage()

    async def test_a_set_secret_variable_does_not_warn(self, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        with caplog.at_level(logging.WARNING, logger="coder_eval.env.docker_image"):
            spec = _building(tmp_path, {"NPM_TOKEN": SECRET_VALUE}, secrets=["id=tok,env=NPM_TOKEN"])
            await resolve_image(spec, docker=FakeDocker())
        assert not caplog.records

    @pytest.mark.parametrize("extra_args", [["--ssh", "default"], ["--ssh=default"]], ids=["separate", "joined"])
    async def test_ssh_forwarding_reaches_the_agent_socket(self, tmp_path: Path, extra_args: list[str]) -> None:
        environ = {"SSH_AUTH_SOCK": "/private/agent.sock"}
        docker = FakeDocker()
        await resolve_image(_building(tmp_path, environ, extra_args=extra_args), docker=docker)
        assert docker.envs[0] == {**NO_DEFAULT_ATTESTATIONS, "SSH_AUTH_SOCK": "/private/agent.sock"}

    async def test_a_host_value_does_not_turn_the_default_attestation_back_on(self, tmp_path: Path) -> None:
        docker = FakeDocker()
        await resolve_image(_building(tmp_path, {"BUILDX_NO_DEFAULT_ATTESTATIONS": "0"}), docker=docker)
        assert docker.envs[0] == NO_DEFAULT_ATTESTATIONS

    async def test_no_ssh_flag_passes_no_agent_socket(self, tmp_path: Path) -> None:
        docker = FakeDocker()
        await resolve_image(_building(tmp_path, {"SSH_AUTH_SOCK": "/private/agent.sock"}), docker=docker)
        assert docker.envs[0] == NO_DEFAULT_ATTESTATIONS

    @pytest.mark.parametrize(
        ("buildkit", "pinned"), [(None, {}), (True, {"DOCKER_BUILDKIT": "1"})], ids=["unpinned", "pinned"]
    )
    async def test_an_unpinned_buildkit_still_passes_the_secrets(
        self, tmp_path: Path, buildkit: bool | None, pinned: dict[str, str]
    ) -> None:
        spec = _building(tmp_path, {"NPM_TOKEN": SECRET_VALUE}, secrets=["id=tok,env=NPM_TOKEN"], buildkit=buildkit)
        docker = FakeDocker()
        await resolve_image(spec, docker=docker)
        assert docker.envs[0] == {**NO_DEFAULT_ATTESTATIONS, **pinned, "NPM_TOKEN": SECRET_VALUE}

    async def test_a_variable_two_secrets_name_is_forwarded_once(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        spec = _building(tmp_path, {}, secrets=["id=a,env=NPM_TOKEN", "id=b,env=NPM_TOKEN"])
        docker = FakeDocker()
        with caplog.at_level(logging.WARNING):
            await resolve_image(spec, docker=docker)
        assert caplog.text.count("NPM_TOKEN") == 1

    async def test_the_secret_value_is_on_no_argv_and_in_no_log(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """The spec goes on the command line as written; the value goes only in the build call's environment."""
        spec = _building(
            tmp_path, {"NPM_TOKEN": SECRET_VALUE}, secrets=["id=tok,env=NPM_TOKEN", "id=m,env=MISSING"], args={"V": "1"}
        )
        docker = FakeDocker()
        with caplog.at_level(logging.DEBUG):
            await resolve_image(spec, docker=docker)
        assert all(SECRET_VALUE not in " ".join(call) for call in docker.calls)
        assert "id=tok,env=NPM_TOKEN" in docker.calls[0]
        assert SECRET_VALUE not in caplog.text
        assert [env for env in docker.envs if env and SECRET_VALUE in env.values()] == [
            {**NO_DEFAULT_ATTESTATIONS, "NPM_TOKEN": SECRET_VALUE}
        ]


class TestImageDigest:
    async def test_it_reports_what_the_daemon_says(self) -> None:
        answer = CommandResult(command="docker", exit_code=0, stdout="sha256:abc\n")
        assert await image_digest(IMAGE, docker=FakeDocker([answer])) == "sha256:abc"

    async def test_a_failed_inspect_is_none_rather_than_an_error(self) -> None:
        answer = CommandResult(command="docker", exit_code=1, stderr="No such image")
        assert await image_digest(IMAGE, docker=FakeDocker([answer])) is None

    async def test_an_empty_answer_is_none(self) -> None:
        answer = CommandResult(command="docker", exit_code=0, stdout="  \n")
        assert await image_digest(IMAGE, docker=FakeDocker([answer])) is None


class TestEnsureImage:
    """`docker run` pulls a missing image too, but inside its own short timeout (arch#docker)."""

    async def test_a_local_image_is_not_pulled_and_its_id_is_returned(self) -> None:
        docker = FakeDocker([CommandResult(command="docker", exit_code=0, stdout="sha256:abc\n")])
        assert await ensure_image(IMAGE, docker=docker) == "sha256:abc"
        assert [call[:2] for call in docker.calls] == [("image", "inspect")]

    async def test_an_absent_image_is_pulled_with_the_build_timeout(self) -> None:
        absent = CommandResult(command="docker", exit_code=1, stderr="Error response from daemon: No such image: x")
        pulled = CommandResult(command="docker", exit_code=0)
        inspected = CommandResult(command="docker", exit_code=0, stdout="sha256:pulled\n")
        docker = FakeDocker([absent, pulled, inspected])
        assert await ensure_image(IMAGE, docker=docker) == "sha256:pulled"
        assert docker.calls[1] == ("pull", IMAGE)
        assert docker.timeouts[1] == BUILD_TIMEOUT_SECONDS

    @pytest.mark.parametrize(
        ("inspected", "reason"),
        [
            (CommandResult(command="docker", error="timed out after 30s"), "timed out after 30s"),
            (CommandResult(command="docker", error="docker: not found"), "docker: not found"),
            (
                CommandResult(command="docker", exit_code=1, stderr="Cannot connect to the Docker daemon\n"),
                "exit 1: Cannot connect to the Docker daemon",
            ),
        ],
        ids=["timed-out", "not-started", "daemon-unreachable"],
    )
    async def test_an_inspect_that_did_not_answer_is_not_a_pull(self, inspected: CommandResult, reason: str) -> None:
        """A slow daemon must not turn a local image into a "pull access denied" error."""
        docker = FakeDocker([inspected])
        with pytest.raises(BuildError) as raised:
            await ensure_image(IMAGE, docker=docker)
        assert str(raised.value) == f"could not inspect {IMAGE}: {reason}"
        assert [call[:2] for call in docker.calls] == [("image", "inspect")]

    @pytest.mark.parametrize(
        ("pulled", "reason"),
        [
            (
                CommandResult(
                    command="docker",
                    exit_code=1,
                    stderr="Error response from daemon: pull access denied\nSee 'docker pull --help'.\n",
                ),
                "exit 1: Error response from daemon: pull access denied\nSee 'docker pull --help'.",
            ),
            (CommandResult(command="docker", error="timed out after 1800s"), "timed out after 1800s"),
        ],
        ids=["refused", "timed-out"],
    )
    async def test_a_failed_pull_names_the_image_and_the_whole_reason(
        self, pulled: CommandResult, reason: str, slept: list[float]
    ) -> None:
        """The daemon's reason is on an earlier stderr line than the last one."""
        missing = CommandResult(command="docker", exit_code=1, stderr="No such image")
        docker = FakeDocker([missing, pulled, pulled, pulled])
        with pytest.raises(BuildError) as raised:
            await ensure_image(IMAGE, docker=docker)
        assert str(raised.value) == f"could not pull {IMAGE}: {reason}"
        assert [call[0] for call in docker.calls] == ["image", "pull", "pull", "pull"]
        assert len(slept) == 2

    async def test_a_transient_pull_failure_is_retried(self, slept: list[float]) -> None:
        """A registry that fails once is asked again, and the inspect is not."""
        absent = CommandResult(command="docker", exit_code=1, stderr="Error response from daemon: No such image: x")
        unavailable = CommandResult(command="docker", exit_code=1, stderr="503 Service Unavailable")
        pulled = CommandResult(command="docker", exit_code=0)
        inspected = CommandResult(command="docker", exit_code=0, stdout="sha256:pulled\n")
        docker = FakeDocker([absent, unavailable, pulled, inspected])
        assert await ensure_image(IMAGE, docker=docker) == "sha256:pulled"
        assert [call[0] for call in docker.calls] == ["image", "pull", "pull", "image"]
        assert docker.timeouts[1:3] == [BUILD_TIMEOUT_SECONDS] * 2
        assert len(slept) == 1


class TestResolveWorkingDir:
    async def test_the_feature_is_off_by_default(self, tmp_path: Path) -> None:
        docker = FakeDocker()
        assert await resolve_working_dir(_spec(tmp_path), image=IMAGE, docker=docker) is None
        assert docker.calls == []

    async def test_a_concrete_path_passes_through(self, tmp_path: Path) -> None:
        spec = _spec(tmp_path, docker=DockerDriverConfig(image=IMAGE, working_dir="/app"))
        assert await resolve_working_dir(spec, image=IMAGE, docker=FakeDocker()) == "/app"

    async def test_auto_uses_the_images_own_workdir(self, tmp_path: Path) -> None:
        spec = _spec(tmp_path, docker=DockerDriverConfig(image=IMAGE, working_dir="auto"))
        answer = CommandResult(command="docker", exit_code=0, stdout="/srv/app\n")
        assert await resolve_working_dir(spec, image=IMAGE, docker=FakeDocker([answer])) == "/srv/app"

    @pytest.mark.parametrize("workdir", ["", "/"], ids=["empty", "root"])
    async def test_auto_falls_back_when_the_image_says_nothing_useful(self, tmp_path: Path, workdir: str) -> None:
        spec = _spec(tmp_path, docker=DockerDriverConfig(image=IMAGE, working_dir="auto"))
        answer = CommandResult(command="docker", exit_code=0, stdout=f"{workdir}\n")
        assert await resolve_working_dir(spec, image=IMAGE, docker=FakeDocker([answer])) == DEFAULT_WORKDIR

    async def test_auto_falls_back_when_the_inspect_fails(self, tmp_path: Path) -> None:
        """A WORKDIR detection failure must not end a run."""
        spec = _spec(tmp_path, docker=DockerDriverConfig(image=IMAGE, working_dir="auto"))
        answer = CommandResult(command="docker", exit_code=1, stderr="No such image")
        assert await resolve_working_dir(spec, image=IMAGE, docker=FakeDocker([answer])) == DEFAULT_WORKDIR

    async def test_an_auto_detected_reserved_path_is_refused(self, tmp_path: Path) -> None:
        """A concrete path was validated by the model; an inspected one never was."""
        spec = _spec(tmp_path, docker=DockerDriverConfig(image=IMAGE, working_dir="auto"))
        answer = CommandResult(command="docker", exit_code=0, stdout="/work\n")
        with pytest.raises(BuildError, match="framework-reserved") as refused:
            await resolve_working_dir(spec, image=IMAGE, docker=FakeDocker([answer]))
        assert refused.value.boundary is FailureBoundary.TASK
        assert "sandbox.docker.working_dir" in str(refused.value)
