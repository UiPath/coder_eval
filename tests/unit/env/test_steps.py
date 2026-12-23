"""The step decisions a real environment cannot be made to demonstrate on demand.

Which argv a step reaches for, and what it does when the first tool is absent, is a choice — not
a property of this host. A recording environment makes the choice visible without needing `bun`,
`uv` or a network. What the steps actually *do* is asserted in `tests/contract/env/test_builder.py`
against a real one.
"""

from __future__ import annotations

import asyncio
import logging
import os
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path, PurePosixPath
from typing import Any, Literal

import pytest

from coder_eval.env import host
from coder_eval.env.build import WorkspaceBuild
from coder_eval.env.commands import CommandsStep
from coder_eval.env.ignore import NODE_MODULES_DIRNAME, VENV_DIRNAME, effective_ignore_patterns
from coder_eval.env.local import LocalEnvironment
from coder_eval.env.protocol import (
    SPAWN_FAILED,
    BuildError,
    CommandResult,
    EnvCapabilities,
    EnvError,
    Environment,
    EnvSpec,
    command_text,
)
from coder_eval.env.steps import (
    ImageVersionsStep,
    MockPathStep,
    NodeEnvStep,
    PythonEnvStep,
    ReinstallStep,
    TemplateStep,
    _is_missing_tool,
    adopted_build,
    declared_trees,
)
from coder_eval.env.workspace import apply_step, build_steps
from coder_eval.schema.inputs.container_paths import CONTAINER_HOME, IMAGE_VERSIONS_PATH
from coder_eval.schema.inputs.enums import PreservationMode
from coder_eval.schema.inputs.sandbox import NodeEnvConfig, PythonEnvConfig, SandboxConfig
from coder_eval.schema.inputs.task import PostRunCommand, PreRunCommand
from coder_eval.schema.inputs.templates import RepoSource
from coder_eval.schema.records.common import FailureBoundary
from coder_eval.schema.records.execution import Isolation
from tests import factories


ROOT = PurePosixPath("/work")
SCRATCH = PurePosixPath("/opt/coder-eval/scratch")

MISSING = CommandResult(command="", exit_code=127, stderr="sh: uv: command not found")
OK = CommandResult(command="", exit_code=0)
NO_NETWORK = CommandResult(command="", exit_code=1, stderr="error: no network")


class RecordingEnvironment:
    """An `Environment` that answers from a script and remembers every command it was asked for."""

    def __init__(self, answers: Sequence[CommandResult] | None = None, *, present: Sequence[str] = ()) -> None:
        self._answers = list(answers or [])
        self._present = set(present)
        self.commands: list[str] = []
        self.envs: list[Mapping[str, str] | None] = []
        self.removed: list[str] = []

    @property
    def workspace_root(self) -> PurePosixPath:
        return ROOT

    @property
    def scratch_root(self) -> PurePosixPath:
        return SCRATCH

    @property
    def skill_trees_root(self) -> PurePosixPath | None:
        return None

    async def exec(
        self,
        cmd: str | Sequence[str],
        *,
        cwd: str | None = None,
        env: Mapping[str, str] | None = None,
        path_prepend: Sequence[str] = (),
        timeout_seconds: float = 30,
        stdin: int = 0,
    ) -> CommandResult:
        text = command_text(cmd)
        self.commands.append(text)
        self.envs.append(env)
        answer = self._answers.pop(0) if self._answers else OK
        return answer.model_copy(update={"command": text})

    async def exists(self, path: str) -> bool:
        return path in self._present

    async def read(self, path: str) -> bytes:
        raise FileNotFoundError(path)

    async def upload(self, local: Path, remote: str, *, mode: int | None = None) -> None:
        return

    async def remove(self, path: str) -> None:
        self.removed.append(path)
        self._present.discard(path)


def _build() -> WorkspaceBuild:
    return WorkspaceBuild(root=ROOT, scratch=SCRATCH, ignore=effective_ignore_patterns())


def _env(env: RecordingEnvironment) -> Environment:
    return env  # type: ignore[return-value]


class TestPythonEnvStep:
    async def test_uv_is_tried_first(self) -> None:
        recorder = RecordingEnvironment(present={"/work/.venv/bin"})
        await PythonEnvStep(PythonEnvConfig()).apply(_env(recorder), _build())
        assert recorder.commands[0] == "uv venv --system-site-packages /work/.venv"

    async def test_the_stdlib_venv_is_the_fallback_when_uv_is_absent(self) -> None:
        recorder = RecordingEnvironment([MISSING, OK], present={"/work/.venv/bin"})
        build = _build()
        await PythonEnvStep(PythonEnvConfig()).apply(_env(recorder), build)
        assert recorder.commands[1] == "python3 -m venv --system-site-packages /work/.venv"
        assert build.venv_bin == "/work/.venv/bin"

    async def test_a_windows_venv_reports_its_scripts_directory(self) -> None:
        recorder = RecordingEnvironment(present=())
        build = _build()
        await PythonEnvStep(PythonEnvConfig()).apply(_env(recorder), build)
        assert build.venv_bin == "/work/.venv/Scripts"

    async def test_a_venv_that_could_not_be_created_fails_the_build(self) -> None:
        failed = CommandResult(command="", exit_code=1, stderr="no interpreter")
        recorder = RecordingEnvironment([failed, failed])
        with pytest.raises(BuildError, match="could not create the virtual environment") as raised:
            await PythonEnvStep(PythonEnvConfig()).apply(_env(recorder), _build())
        assert raised.value.boundary is FailureBoundary.SANDBOX

    async def test_packages_install_through_uv_pip(self) -> None:
        recorder = RecordingEnvironment(present={"/work/.venv/bin"})
        await PythonEnvStep(PythonEnvConfig(env_packages=["six"])).apply(_env(recorder), _build())
        assert recorder.commands[-1] == "uv pip install six"

    async def test_the_venvs_own_pip_is_the_fallback(self) -> None:
        recorder = RecordingEnvironment([OK, MISSING, OK], present={"/work/.venv/bin"})
        await PythonEnvStep(PythonEnvConfig(env_packages=["six"])).apply(_env(recorder), _build())
        assert recorder.commands[-1] == "/work/.venv/bin/pip install six"

    async def test_a_failed_install_fails_the_build(self, slept: list[float]) -> None:
        failed = CommandResult(command="", exit_code=2, stderr="no such package")
        recorder = RecordingEnvironment([OK, failed, failed, failed], present={"/work/.venv/bin"})
        with pytest.raises(BuildError, match="could not install") as raised:
            await PythonEnvStep(PythonEnvConfig(env_packages=["nope"])).apply(_env(recorder), _build())
        assert raised.value.boundary is FailureBoundary.SANDBOX
        assert recorder.commands[1:] == ["uv pip install nope"] * 3
        assert len(slept) == 2

    async def test_a_transient_install_failure_is_retried(self, slept: list[float]) -> None:
        recorder = RecordingEnvironment([OK, NO_NETWORK, OK], present={"/work/.venv/bin"})
        await PythonEnvStep(PythonEnvConfig(env_packages=["six"])).apply(_env(recorder), _build())
        assert recorder.commands[1:] == ["uv pip install six", "uv pip install six"]
        assert len(slept) == 1

    async def test_a_missing_uv_falls_back_without_a_retry(self, slept: list[float]) -> None:
        recorder = RecordingEnvironment([OK, MISSING, OK], present={"/work/.venv/bin"})
        await PythonEnvStep(PythonEnvConfig(env_packages=["six"])).apply(_env(recorder), _build())
        assert recorder.commands[1:] == ["uv pip install six", "/work/.venv/bin/pip install six"]
        assert slept == []

    async def test_a_transient_failure_of_the_pip_fallback_is_retried(self, slept: list[float]) -> None:
        recorder = RecordingEnvironment([OK, MISSING, NO_NETWORK, OK], present={"/work/.venv/bin"})
        await PythonEnvStep(PythonEnvConfig(env_packages=["six"])).apply(_env(recorder), _build())
        assert recorder.commands[2:] == ["/work/.venv/bin/pip install six"] * 2
        assert len(slept) == 1

    async def test_a_missing_uv_and_a_missing_pip_fail_without_a_retry(self, slept: list[float]) -> None:
        recorder = RecordingEnvironment([OK, MISSING, MISSING], present={"/work/.venv/bin"})
        with pytest.raises(BuildError, match="could not install"):
            await PythonEnvStep(PythonEnvConfig(env_packages=["six"])).apply(_env(recorder), _build())
        assert recorder.commands[1:] == ["uv pip install six", "/work/.venv/bin/pip install six"]
        assert slept == []


class TestNodeEnvStep:
    async def test_bun_is_tried_first(self) -> None:
        recorder = RecordingEnvironment()
        await NodeEnvStep(NodeEnvConfig(env_packages=["left-pad"])).apply(_env(recorder), _build())
        assert recorder.commands[0] == "bun add left-pad"

    async def test_npm_is_the_fallback_when_bun_is_absent(self) -> None:
        recorder = RecordingEnvironment([MISSING, OK])
        await NodeEnvStep(NodeEnvConfig(env_packages=["left-pad"])).apply(_env(recorder), _build())
        assert recorder.commands[1] == "npm install left-pad"

    async def test_a_failed_install_fails_the_build(self, slept: list[float]) -> None:
        failed = CommandResult(command="", exit_code=1, stderr="E404")
        recorder = RecordingEnvironment([failed, failed, failed])
        with pytest.raises(BuildError, match="could not install the node packages") as raised:
            await NodeEnvStep(NodeEnvConfig(env_packages=["nope"])).apply(_env(recorder), _build())
        assert raised.value.boundary is FailureBoundary.SANDBOX
        assert len(slept) == 2

    async def test_a_transient_install_failure_is_retried(self, slept: list[float]) -> None:
        recorder = RecordingEnvironment([NO_NETWORK, OK])
        await NodeEnvStep(NodeEnvConfig(env_packages=["left-pad"])).apply(_env(recorder), _build())
        assert recorder.commands == ["bun add left-pad", "bun add left-pad"]
        assert len(slept) == 1

    async def test_a_missing_bun_falls_back_without_a_retry(self, slept: list[float]) -> None:
        recorder = RecordingEnvironment([MISSING, NO_NETWORK, OK])
        await NodeEnvStep(NodeEnvConfig(env_packages=["left-pad"])).apply(_env(recorder), _build())
        assert recorder.commands == ["bun add left-pad", "npm install left-pad", "npm install left-pad"]
        assert len(slept) == 1

    async def test_a_missing_bun_and_a_missing_npm_fail_without_a_retry(self, slept: list[float]) -> None:
        recorder = RecordingEnvironment([MISSING, MISSING])
        with pytest.raises(BuildError, match="could not install the node packages"):
            await NodeEnvStep(NodeEnvConfig(env_packages=["left-pad"])).apply(_env(recorder), _build())
        assert recorder.commands == ["bun add left-pad", "npm install left-pad"]
        assert slept == []


class _OrderedEnvironment(RecordingEnvironment):
    """A recording environment that writes each removal into the same log as the commands."""

    async def remove(self, path: str) -> None:
        self.commands.append(f"remove {path}")
        await super().remove(path)


class TestARepoSource:
    async def test_a_retried_clone_removes_the_partial_repo_first(self, slept: list[float]) -> None:
        """`git clone` refuses a target that is not empty, so the partial checkout goes first."""
        recorder = _OrderedEnvironment([CommandResult(command="", exit_code=128, stderr="early EOF"), OK])
        await TemplateStep([RepoSource(url="https://example.invalid/r.git")]).apply(_env(recorder), _build())
        clone = f"git clone --config core.autocrlf=false -- https://example.invalid/r.git {ROOT}/repo"
        assert recorder.commands == [clone, f"remove {ROOT}/repo", clone]
        assert len(slept) == 1

    async def test_a_failed_removal_ends_the_clone_retries(self, slept: list[float]) -> None:
        """Every later clone could only fail with "already exists"; the removal's error is the one."""

        class Stuck(_OrderedEnvironment):
            async def remove(self, path: str) -> None:
                self.commands.append(f"remove {path}")
                raise EnvError(f"could not remove {path}")

        recorder = Stuck([CommandResult(command="", exit_code=128, stderr="early EOF"), OK])
        step = TemplateStep([RepoSource(url="https://example.invalid/r.git")])
        with pytest.raises(BuildError, match="could not remove the partial clone") as failed:
            await apply_step(_env(recorder), _build(), step)
        assert failed.value.boundary is FailureBoundary.SANDBOX, "the environment failed, not the task or a step's bug"
        clone = f"git clone --config core.autocrlf=false -- https://example.invalid/r.git {ROOT}/repo"
        assert recorder.commands == [clone, f"remove {ROOT}/repo"]
        assert slept == []


class TestTheMissingToolTest:
    """Exit 127 or a spawn that could not start; no stderr text is read."""

    def test_exit_127_is_a_missing_tool(self) -> None:
        assert _is_missing_tool(CommandResult(command="uv", exit_code=127))

    def test_a_spawn_that_could_not_start_is_a_missing_tool(self) -> None:
        assert _is_missing_tool(CommandResult(command="uv", error=f"{SPAWN_FAILED} 'uv': [Errno 2] No such file"))

    def test_a_not_found_stderr_is_not_a_missing_tool(self) -> None:
        assert not _is_missing_tool(CommandResult(command="uv", exit_code=1, stderr="error: package not found"))

    async def test_a_binary_the_host_does_not_have_is_a_missing_tool(self, tmp_path: Path) -> None:
        """The real seam: `host.spawn` writes the prefix `_is_missing_tool` reads."""
        spec = EnvSpec(
            workspace=tmp_path / "w",
            preservation=PreservationMode.NONE,
            sandbox=SandboxConfig(),
            task_id="t",
            capture_ignore=frozenset(),
            environ={"PATH": os.environ["PATH"]},
        )
        env = LocalEnvironment(spec)
        await env.start()
        try:
            assert _is_missing_tool(await env.exec(["coder-eval-no-such-binary"]))
        finally:
            await env.stop()

    def test_a_timeout_is_not_a_missing_tool(self) -> None:
        assert not _is_missing_tool(CommandResult(command="uv", error="timed out after 5s"))


type Phase = Literal["pre_run", "post_run"]
PHASES: list[Phase] = ["pre_run", "post_run"]


def _step(phase: Phase, *commands: str) -> CommandsStep:
    if phase == "pre_run":
        return CommandsStep(phase, [PreRunCommand(command=command) for command in commands])
    return CommandsStep(phase, [PostRunCommand(command=command) for command in commands])


def _results(build: WorkspaceBuild, phase: Phase) -> list[CommandResult]:
    return build.pre_run if phase == "pre_run" else build.post_run


@pytest.mark.parametrize("phase", PHASES)
class TestCommandsStep:
    def test_a_step_keeps_its_phase_and_commands(self, phase: Phase) -> None:
        step = _step(phase, "echo hi")
        assert (step.phase, [command.command for command in step.commands]) == (phase, ["echo hi"])
        assert step == _step(phase, "echo hi")
        assert step != _step(phase, "echo bye")

    async def test_the_commands_see_the_build_overlay(self, phase: Phase) -> None:
        recorder = RecordingEnvironment()
        build = _build()
        build.env_overlay["PLUGIN_TOOLS_DIR"] = "/t"
        await _step(phase, "echo hi").apply(_env(recorder), build)
        assert recorder.envs == [{"PLUGIN_TOOLS_DIR": "/t"}]

    async def test_the_step_stages_and_removes_nothing(self, phase: Phase) -> None:
        recorder = RecordingEnvironment()
        await _step(phase, "echo hi").apply(_env(recorder), _build())
        assert (recorder.commands, recorder.removed) == (["echo hi"], [])

    async def test_its_results_land_on_its_own_list(self, phase: Phase) -> None:
        build = _build()
        await _step(phase, "echo hi").apply(_env(RecordingEnvironment()), build)
        other: Phase = "post_run" if phase == "pre_run" else "pre_run"
        assert ([r.command for r in _results(build, phase)], _results(build, other)) == (["echo hi"], [])

    async def test_each_command_logs_its_exit_and_output(self, phase: Phase, caplog: pytest.LogCaptureFixture) -> None:
        recorder = RecordingEnvironment([CommandResult(command="", exit_code=0, stdout="hello out")])
        with caplog.at_level(logging.DEBUG, logger="coder_eval.env.commands"):
            await _step(phase, "echo hi").apply(_env(recorder), _build())
        (info,) = [record for record in caplog.records if record.levelno == logging.INFO]
        assert info.getMessage().startswith(f"{phase} command 'echo hi' exited 0 in ")
        (debug,) = [record for record in caplog.records if record.levelno == logging.DEBUG]
        assert debug.getMessage() == f"{phase} command 'echo hi' stdout:\nhello out"

    async def test_a_failed_step_still_logs_what_ran(self, phase: Phase, caplog: pytest.LogCaptureFixture) -> None:
        with caplog.at_level(logging.INFO, logger="coder_eval.env.commands"), pytest.raises(BuildError):
            await _step(phase, "echo hi", "echo again").apply(_env(_StopsAfterOne()), _build())
        assert [record.getMessage().split(" exited")[0] for record in caplog.records] == [f"{phase} command 'echo hi'"]

    async def test_no_commands_log_nothing(self, phase: Phase, caplog: pytest.LogCaptureFixture) -> None:
        with caplog.at_level(logging.DEBUG, logger="coder_eval.env.commands"):
            await CommandsStep(phase, []).apply(_env(RecordingEnvironment()), _build())
        assert caplog.records == []


class TestAFailingCommand:
    async def test_a_pre_run_step_aborts_and_logs_a_warning(self, caplog: pytest.LogCaptureFixture) -> None:
        recorder = RecordingEnvironment([CommandResult(command="", exit_code=3, stderr="bad")])
        build = _build()
        with caplog.at_level(logging.INFO, logger="coder_eval.env.commands"), pytest.raises(BuildError) as raised:
            await _step("pre_run", "exit 3").apply(_env(recorder), build)
        assert str(raised.value) == "pre_run command failed (exit 3: bad): 'exit 3'"
        assert [result.exit_code for result in build.pre_run] == [3]
        (warning,) = [record for record in caplog.records if record.levelno == logging.WARNING]
        assert "pre_run command 'exit 3' exited 3" in warning.getMessage()

    async def test_a_post_run_step_never_aborts_on_a_failing_command(self, caplog: pytest.LogCaptureFixture) -> None:
        failed = CommandResult(command="", exit_code=3, stderr="bad")
        recorder = RecordingEnvironment([failed, OK])
        build = _build()
        step = CommandsStep("post_run", [PostRunCommand(command="exit 3"), PostRunCommand(command="echo after")])
        with caplog.at_level(logging.INFO, logger="coder_eval.env.commands"):
            await step.apply(_env(recorder), build)
        assert recorder.commands == ["exit 3", "echo after"]
        assert [(result.command, result.exit_code) for result in build.post_run] == [("exit 3", 3), ("echo after", 0)]
        (warning,) = [record for record in caplog.records if record.levelno == logging.WARNING]
        assert "post_run command 'exit 3' exited 3" in warning.getMessage()


class _StopsAfterOne(RecordingEnvironment):
    """The first command runs; the environment stops before the second."""

    async def exec(self, cmd: str | Sequence[str], **kwargs: Any) -> CommandResult:
        if self.commands:
            raise EnvError("the environment stopped")
        return await super().exec(cmd, **kwargs)


class TestACommandThatDidNotRun:
    """A command that raises is a framework `BuildError`, and what ran is still recorded."""

    @pytest.mark.parametrize("phase", PHASES)
    async def test_the_results_are_kept(self, phase: Phase) -> None:
        build = _build()
        with pytest.raises(BuildError, match="did not run \\(the environment stopped\\): 'echo again'") as raised:
            await _step(phase, "echo hi", "echo again").apply(_env(_StopsAfterOne()), build)
        assert raised.value.boundary is FailureBoundary.FRAMEWORK
        assert [result.command for result in raised.value.results] == ["echo hi"]
        assert [result.command for result in _results(build, phase)] == ["echo hi"]


class TestAnAdoptedBuild:
    """`adopted_build`: a workspace someone else built, with the toolchain it left behind."""

    @staticmethod
    async def _adopted(tmp_path: Path) -> WorkspaceBuild:
        env = LocalEnvironment(
            EnvSpec(
                workspace=tmp_path / "work",
                preservation=PreservationMode.DIRECT_WRITE,
                sandbox=SandboxConfig(),
                task_id="adopted",
                capture_ignore=frozenset(),
                environ={},
            )
        )
        await env.start()
        try:
            return await adopted_build(env, ignore=frozenset({".git"}))
        finally:
            await env.stop()

    async def test_the_roots_are_the_environments_and_nothing_is_installed(self, tmp_path: Path) -> None:
        build = await self._adopted(tmp_path)
        assert build.root == PurePosixPath((tmp_path / "work").as_posix())
        assert (build.venv_bin, build.path_prepend, build.pre_run, build.ignore) == (None, [], [], frozenset({".git"}))

    async def test_a_local_build_has_no_home_of_its_own(self, tmp_path: Path) -> None:
        assert (await self._adopted(tmp_path)).home is None

    async def test_a_container_build_has_the_runs_home(self) -> None:
        """A detached grade's command gets `/root`, as the run's `HomeStep` gave the agent."""
        build = await adopted_build(_MockDirEnvironment("container", present=[]))
        assert build.home == CONTAINER_HOME

    async def test_a_venv_left_in_the_workspace_is_the_toolchain(self, tmp_path: Path) -> None:
        (tmp_path / "work" / ".venv" / "bin").mkdir(parents=True)
        (tmp_path / "work" / ".venv" / "bin" / "python").symlink_to(sys.executable)
        build = await self._adopted(tmp_path)
        assert build.venv_bin == f"{(tmp_path / 'work').as_posix()}/.venv/bin"

    async def test_a_venv_whose_interpreter_is_gone_is_not_adopted(self, tmp_path: Path) -> None:
        """A container's venv graded on the host links to an interpreter only the image has."""
        (tmp_path / "work" / ".venv" / "bin").mkdir(parents=True)
        (tmp_path / "work" / ".venv" / "bin" / "python").symlink_to("/opt/python/nowhere/bin/python3.13")
        build = await self._adopted(tmp_path)
        assert build.venv_bin is None


class _MockDirEnvironment(RecordingEnvironment):
    """A `RecordingEnvironment` of one isolation, where every path resolves to itself."""

    def __init__(self, isolation: Isolation, *, present: Sequence[str]) -> None:
        super().__init__(present=present)
        self.capabilities = EnvCapabilities(isolation=isolation, user="root")

    async def realpath(self, path: str) -> str:
        return path


class _UnresolvedEnvironment(_MockDirEnvironment):
    """A container whose `realpath` resolved nothing for ``refused``, as busybox does past its depth."""

    def __init__(self, refused: str) -> None:
        super().__init__("container", present=[f"{ROOT}/mocks"])
        self.refused = refused

    async def realpath(self, path: str) -> str:
        if path == self.refused:
            raise FileNotFoundError(path)
        return path


class TestMockPathStep:
    async def test_a_mock_directory_nothing_resolved_is_skipped(self) -> None:
        env = _UnresolvedEnvironment(f"{ROOT}/mocks")
        build = _build()
        await MockPathStep(["mocks"]).apply(_env(env), build)
        assert build.path_prepend == []
        assert env.commands == []

    async def test_a_workspace_root_nothing_resolved_is_an_env_error(self) -> None:
        with pytest.raises(EnvError, match=f"cannot resolve the workspace root {ROOT}"):
            await MockPathStep(["mocks"]).apply(_env(_UnresolvedEnvironment(str(ROOT))), _build())

    @pytest.mark.parametrize(
        ("isolation", "posix", "commands"),
        [("none", False, 0), ("none", True, 1), ("container", False, 1)],
        ids=["local-windows", "local-posix", "container-on-windows"],
    )
    async def test_only_a_local_windows_host_sends_no_chmod(
        self, monkeypatch: pytest.MonkeyPatch, isolation: Isolation, posix: bool, commands: int
    ) -> None:
        """NTFS has no execute bit, and the POSIX loop does not run in `cmd.exe`; a container is POSIX."""
        monkeypatch.setattr(host, "POSIX", posix)
        env = _MockDirEnvironment(isolation, present=[f"{ROOT}/mocks"])
        build = _build()
        await MockPathStep(["mocks"]).apply(_env(env), build)
        assert len(env.commands) == commands
        assert build.path_prepend == [f"{ROOT}/mocks"]

    @staticmethod
    async def _apply(tmp_path: Path, entry: str) -> WorkspaceBuild:
        env = LocalEnvironment(
            EnvSpec(
                workspace=tmp_path / "work",
                preservation=PreservationMode.DIRECT_WRITE,
                sandbox=SandboxConfig(),
                task_id="mocks",
                capture_ignore=frozenset(),
                environ={},
            )
        )
        await env.start()
        try:
            build = await adopted_build(env)
            await MockPathStep([entry]).apply(env, build)
        finally:
            await env.stop()
        return build

    @staticmethod
    def _host_dir(tmp_path: Path) -> Path:
        host = tmp_path / "host"
        host.mkdir()
        (host / "tool").write_text("x", encoding="utf-8")
        (host / "tool").chmod(0o644)
        return host

    async def test_a_symlinked_mock_is_never_made_executable(self, tmp_path: Path) -> None:
        """On a detached grade the agent controls ``mocks/``, so a link could reach a host file."""
        outside = tmp_path / "host-file"
        outside.write_text("x", encoding="utf-8")
        outside.chmod(0o644)
        before = outside.stat().st_mode
        (tmp_path / "work" / "mocks").mkdir(parents=True)
        (tmp_path / "work" / "mocks" / "tool").symlink_to(outside)
        build = await self._apply(tmp_path, "mocks")
        assert outside.stat().st_mode == before
        assert build.path_prepend == [f"{(tmp_path / 'work').as_posix()}/mocks"]

    async def test_a_mock_directory_linked_outside_the_workspace_is_skipped(self, tmp_path: Path) -> None:
        host = self._host_dir(tmp_path)
        before = (host / "tool").stat().st_mode
        (tmp_path / "work").mkdir()
        (tmp_path / "work" / "mocks").symlink_to(host, target_is_directory=True)
        build = await self._apply(tmp_path, "mocks")
        assert (host / "tool").stat().st_mode == before
        assert build.path_prepend == []

    async def test_a_mock_directory_under_a_linked_parent_is_skipped(self, tmp_path: Path) -> None:
        host = tmp_path / "parent"
        host.mkdir()
        mocks = self._host_dir(host)
        before = (mocks / "tool").stat().st_mode
        (tmp_path / "work").mkdir()
        (tmp_path / "work" / "a").symlink_to(host, target_is_directory=True)
        build = await self._apply(tmp_path, "a/host")
        assert (mocks / "tool").stat().st_mode == before
        assert build.path_prepend == []

    async def test_a_mock_directory_linked_inside_the_workspace_is_kept(self, tmp_path: Path) -> None:
        real = tmp_path / "work" / "real"
        real.mkdir(parents=True)
        (real / "tool").write_text("x", encoding="utf-8")
        (real / "tool").chmod(0o644)
        (tmp_path / "work" / "mocks").symlink_to(real, target_is_directory=True)
        build = await self._apply(tmp_path, "mocks")
        assert bool((real / "tool").stat().st_mode & 0o111) is host.POSIX
        assert build.path_prepend == [f"{(tmp_path / 'work').as_posix()}/mocks"]


PACKAGES = SandboxConfig(
    python=PythonEnvConfig(env_packages=["six==1.16.0"]), node=NodeEnvConfig(env_packages=["left-pad"])
)
PYTHON_ONLY = SandboxConfig(python=PythonEnvConfig(env_packages=["six==1.16.0"]))
NODE_ONLY = SandboxConfig(python=None, node=NodeEnvConfig(env_packages=["left-pad"]))


class TestDeclaredTrees:
    @pytest.mark.parametrize(
        ("sandbox", "expected"),
        [
            (SandboxConfig(), {}),
            (SandboxConfig(python=PythonEnvConfig(env_packages=[])), {}),
            (PYTHON_ONLY, {VENV_DIRNAME: ["six==1.16.0"]}),
            (NODE_ONLY, {NODE_MODULES_DIRNAME: ["left-pad"]}),
            (PACKAGES, {VENV_DIRNAME: ["six==1.16.0"], NODE_MODULES_DIRNAME: ["left-pad"]}),
        ],
        ids=["no-packages", "an-empty-list", "python", "node", "both"],
    )
    def test_each_declared_list_names_its_root_tree(
        self, sandbox: SandboxConfig, expected: dict[str, list[str]]
    ) -> None:
        assert declared_trees(sandbox) == expected


class TestReinstallMissing:
    """`ReinstallStep`: a grade installs again only what the adopted workspace lost."""

    async def test_a_present_venv_is_adopted_not_reinstalled(self) -> None:
        recorder = RecordingEnvironment(present={"/work/.venv", "/work/.venv/bin/python"})
        build = _build()
        await ReinstallStep(PYTHON_ONLY).apply(_env(recorder), build)
        assert (recorder.commands, build.venv_bin) == ([], "/work/.venv/bin")

    async def test_a_present_venv_whose_interpreter_is_gone_is_kept_and_not_adopted(self) -> None:
        recorder = RecordingEnvironment(present={"/work/.venv"})
        build = _build()
        await ReinstallStep(PYTHON_ONLY).apply(_env(recorder), build)
        assert (recorder.commands, recorder.removed, build.venv_bin) == ([], [], None)

    @pytest.mark.parametrize(
        "sandbox", [SandboxConfig(), SandboxConfig(python=PythonEnvConfig(env_packages=[]))], ids=["default", "empty"]
    )
    async def test_nothing_is_installed_without_env_packages(self, sandbox: SandboxConfig) -> None:
        recorder = RecordingEnvironment()
        build = _build()
        await ReinstallStep(sandbox).apply(_env(recorder), build)
        assert (recorder.commands, recorder.removed, build.venv_bin) == ([], [], None)

    async def test_a_lost_venv_is_created_and_installed(self) -> None:
        recorder = RecordingEnvironment(present={"/work/.venv/bin"})
        build = _build()
        await ReinstallStep(PYTHON_ONLY).apply(_env(recorder), build)
        assert recorder.commands == ["uv venv --system-site-packages /work/.venv", "uv pip install six==1.16.0"]
        assert (build.venv_bin, recorder.removed) == ("/work/.venv/bin", [])

    async def test_a_failed_python_install_removes_the_venv_and_raises(self, slept: list[float]) -> None:
        recorder = RecordingEnvironment([OK, NO_NETWORK, NO_NETWORK, NO_NETWORK], present={"/work/.venv/bin"})
        with pytest.raises(BuildError, match="no network"):
            await ReinstallStep(PYTHON_ONLY).apply(_env(recorder), _build())
        assert recorder.removed == ["/work/.venv"]

    async def test_a_cancelled_install_removes_the_venv_and_is_re_raised(self, monkeypatch: pytest.MonkeyPatch) -> None:
        async def cancelled(*_args: object) -> None:
            raise asyncio.CancelledError

        monkeypatch.setattr(PythonEnvStep, "apply", cancelled)
        recorder = RecordingEnvironment([])
        with pytest.raises(asyncio.CancelledError):
            await ReinstallStep(PYTHON_ONLY).apply(_env(recorder), _build())
        assert recorder.removed == ["/work/.venv"]

    async def test_a_cancel_during_the_removal_waits_for_it(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """A second cancel lands while the half-installed tree is removed: the removal still ends first."""
        installing, removing, release = asyncio.Event(), asyncio.Event(), asyncio.Event()

        async def blocked(*_args: object) -> None:
            installing.set()
            await asyncio.Event().wait()

        class _SlowRemoval(RecordingEnvironment):
            async def remove(self, path: str) -> None:
                removing.set()
                await release.wait()
                await super().remove(path)

        monkeypatch.setattr(PythonEnvStep, "apply", blocked)
        recorder = _SlowRemoval()
        caller = asyncio.create_task(ReinstallStep(PYTHON_ONLY).apply(_env(recorder), _build()))
        await installing.wait()
        caller.cancel()
        await removing.wait()
        caller.cancel()
        await asyncio.sleep(0)
        assert not caller.done(), "the cancel reached the caller while the removal still ran"
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await caller
        assert recorder.removed == ["/work/.venv"]

    async def test_an_environment_error_after_the_install_removes_the_tree_and_is_re_raised(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        async def unreadable(*_args: object) -> None:
            raise EnvError("the manifest could not be read")

        monkeypatch.setattr(NodeEnvStep, "apply", unreadable)
        recorder = RecordingEnvironment()
        with pytest.raises(EnvError, match="manifest"):
            await ReinstallStep(NODE_ONLY).apply(_env(recorder), _build())
        assert recorder.removed == ["/work/node_modules"]

    async def test_lost_node_modules_are_installed(self) -> None:
        recorder = RecordingEnvironment()
        await ReinstallStep(NODE_ONLY).apply(_env(recorder), _build())
        assert recorder.commands == ["bun add left-pad"]

    async def test_a_failed_node_install_removes_node_modules_and_raises(self, slept: list[float]) -> None:
        recorder = RecordingEnvironment([NO_NETWORK, NO_NETWORK, NO_NETWORK])
        with pytest.raises(BuildError, match="no network"):
            await ReinstallStep(NODE_ONLY).apply(_env(recorder), _build())
        assert recorder.removed == ["/work/node_modules"]

    async def test_present_node_modules_are_kept(self) -> None:
        recorder = RecordingEnvironment(present={"/work/node_modules"})
        await ReinstallStep(NODE_ONLY).apply(_env(recorder), _build())
        assert (recorder.commands, recorder.removed) == ([], [])

    async def test_a_kept_venv_does_not_stop_a_lost_node_install(self) -> None:
        recorder = RecordingEnvironment(present={"/work/.venv", "/work/.venv/bin/python"})
        await ReinstallStep(PACKAGES).apply(_env(recorder), _build())
        assert recorder.commands == ["bun add left-pad"]


class _ImageEnvironment(RecordingEnvironment):
    """A container `RecordingEnvironment` whose `read` answers the image manifest, or raises."""

    def __init__(self, manifest: bytes | OSError | None) -> None:
        super().__init__()
        self.capabilities = EnvCapabilities(isolation="container", user="root")
        self._manifest = manifest
        self.reads: list[str] = []

    async def read(self, path: str) -> bytes:
        self.reads.append(path)
        if self._manifest is None:
            raise FileNotFoundError(path)
        if isinstance(self._manifest, OSError):
            raise self._manifest
        return self._manifest


class TestImageVersionsStep:
    async def test_a_flat_manifest_is_recorded(self) -> None:
        env, build = _ImageEnvironment(b'{"flow-sdk": "6.87.1", "uip": "1.2.3"}'), _build()
        await ImageVersionsStep().apply(_env(env), build)
        assert build.image_versions == {"flow-sdk": "6.87.1", "uip": "1.2.3"}
        assert env.reads == [IMAGE_VERSIONS_PATH]

    @pytest.mark.parametrize("manifest", [None, b"{}"], ids=["missing", "empty"])
    async def test_no_declared_version_records_none_and_logs_nothing(
        self, caplog: pytest.LogCaptureFixture, manifest: bytes | None
    ) -> None:
        build = _build()
        with caplog.at_level(logging.DEBUG):
            await ImageVersionsStep().apply(_env(_ImageEnvironment(manifest)), build)
        assert build.image_versions is None
        assert caplog.records == []

    @pytest.mark.parametrize(
        ("manifest", "why"),
        [
            (b"{not json", "it is not JSON"),
            (b'["flow-sdk"]', "it is not a JSON object of string to string"),
            (b'{"flow-sdk": 6}', "it is not a JSON object of string to string"),
            (IsADirectoryError(21, "Is a directory"), "it is a directory"),
        ],
        ids=["invalid-json", "a-list", "a-non-string-value", "a-directory"],
    )
    async def test_a_bad_manifest_records_none_with_one_warning(
        self, caplog: pytest.LogCaptureFixture, manifest: bytes | OSError, why: str
    ) -> None:
        build = _build()
        with caplog.at_level(logging.WARNING):
            await ImageVersionsStep().apply(_env(_ImageEnvironment(manifest)), build)
        assert build.image_versions is None
        assert [r.getMessage() for r in caplog.records] == [
            f"{IMAGE_VERSIONS_PATH} is not recorded as the image's versions: {why}"
        ]

    async def test_a_local_environment_reads_nothing(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        reads: list[str] = []

        async def read(_self: LocalEnvironment, path: str) -> bytes:
            reads.append(path)
            return b"{}"

        monkeypatch.setattr(LocalEnvironment, "read", read)
        env = LocalEnvironment(
            EnvSpec(
                workspace=tmp_path / "ws",
                preservation=PreservationMode.NONE,
                sandbox=SandboxConfig(),
                task_id="t",
                capture_ignore=frozenset(),
                environ={},
            )
        )
        build = _build()
        await ImageVersionsStep().apply(env, build)
        assert (build.image_versions, reads) == (None, [])

    def test_the_build_reads_the_manifest_first(self, tmp_path: Path) -> None:
        steps = build_steps(factories.task_plan(load_error=None, task=factories.task()), host_home=tmp_path)
        assert isinstance(steps[0], ImageVersionsStep)
