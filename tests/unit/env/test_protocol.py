"""The values the two drivers exchange, and the one refusal the protocol makes by itself."""

from __future__ import annotations

import asyncio
import logging
import shutil
from pathlib import Path
from typing import get_args

import pytest

from coder_eval.env.protocol import (
    BuildError,
    EnvCapabilities,
    EnvError,
    EnvSpec,
    ImageBuildError,
    SweepReport,
    command_text,
    refuse_path_overlay,
    remove_after_failure,
    require_ok,
    sanitize_task_id,
    stage_config_files,
    staging_dir,
    why_failed,
)
from coder_eval.pipeline.redact import Redactor
from coder_eval.schema.records.execution import CommandResult, Isolation
from coder_eval.schema.settings import REDACTED
from tests.factories import env_spec


def _spec(tmp_path: Path) -> EnvSpec:
    return env_spec(tmp_path, workspace=tmp_path / "ws", task_id="suite/row 1")


def test_the_spec_is_frozen(tmp_path: Path) -> None:
    spec = _spec(tmp_path)
    with pytest.raises(AttributeError):
        spec.task_id = "other"  # type: ignore[misc]


def test_a_credential_in_the_environ_is_redacted_in_the_repr(tmp_path: Path) -> None:
    """``environ`` is the FULL host mapping, and pytest prints every local.

    Before this, any failing assertion in a frame that held an `EnvSpec` printed the run's own
    keys into the terminal and into a CI log.
    """
    spec = env_spec(
        tmp_path,
        workspace=tmp_path / "ws",
        task_id="suite/row 1",
        environ={"AZURE_API_KEY": "a1b2c3d4e5f60718", "CLAUDE_CODE_OAUTH_TOKEN": "sk-ant-oat01-x", "PATH": "/usr/bin"},
    )
    printed = repr(spec)
    assert "a1b2c3d4e5f60718" not in printed
    assert "sk-ant-oat01-x" not in printed
    assert f"'AZURE_API_KEY': '{REDACTED}'" in printed
    assert "'PATH': '/usr/bin'" in printed, "only a credential-named value is withheld"
    assert "task_id='suite/row 1'" in printed, "every other field is still printed"


def test_the_capabilities_are_frozen() -> None:
    caps = EnvCapabilities(isolation="none", user="root")
    with pytest.raises(AttributeError):
        caps.user = "1000"  # type: ignore[misc]


@pytest.mark.parametrize("isolation", get_args(Isolation))
def test_only_a_container_has_a_grader_layer(isolation: Isolation) -> None:
    assert EnvCapabilities(isolation=isolation, user="root").grader_layer is (isolation == "container")


@pytest.mark.parametrize(
    ("raw", "safe"),
    [("a/b c", "a_b_c"), ("suite/row", "suite_row"), ("ok-1.2", "ok-1.2"), ("a:b", "a_b")],
    ids=["slash-and-space", "a-dataset-row", "already-safe", "a-colon"],
)
def test_sanitize_task_id_flattens_what_docker_refuses(raw: str, safe: str) -> None:
    assert sanitize_task_id(raw) == safe


def test_the_spec_exposes_the_sanitised_id(tmp_path: Path) -> None:
    assert _spec(tmp_path).safe_task_id == "suite_row_1"


def test_a_sweep_report_counts_what_it_killed() -> None:
    assert SweepReport().count == 0
    assert SweepReport((7, 9)).count == 2


def test_a_build_error_carries_the_results_so_far() -> None:
    results = [CommandResult(command="a", exit_code=0), CommandResult(command="b", error="boom")]
    error = BuildError("pre_run failed", results)
    assert error.results == tuple(results)
    assert isinstance(error, EnvError)


def test_a_build_error_without_results_carries_an_empty_tuple() -> None:
    assert BuildError("nothing ran").results == ()


def test_an_image_build_error_carries_the_daemon_log() -> None:
    error = ImageBuildError("build failed", build_log="step 3/9")
    assert error.build_log == "step 3/9"
    assert isinstance(error, BuildError)


@pytest.mark.parametrize(
    ("cmd", "text"),
    [("ls -la", "ls -la"), (["ls", "-la"], "ls -la"), (["echo", "a b"], "echo 'a b'")],
    ids=["a-shell-string", "an-argv", "an-argv-needing-quotes"],
)
def test_command_text_is_how_a_command_is_recorded(cmd: str | list[str], text: str) -> None:
    assert command_text(cmd) == text


def test_a_path_overlay_is_refused() -> None:
    """An overlay replaces, so a PATH in it discards what only the environment knows."""
    with pytest.raises(ValueError, match="path_prepend"):
        refuse_path_overlay({"PATH": "/usr/bin"})


@pytest.mark.parametrize("env", [None, {}, {"A": "b"}, {"Path": "x"}], ids=["none", "empty", "other", "wrong-case"])
def test_an_overlay_without_path_passes(env: dict[str, str] | None) -> None:
    refuse_path_overlay(env)


@pytest.mark.parametrize("error", [BuildError("refused"), KeyboardInterrupt()])
def test_a_staging_dir_whose_build_raises_is_removed(error: BaseException) -> None:
    made: list[Path] = []

    def build() -> None:
        with staging_dir("coder_eval_unit_") as staged:
            made.append(staged)
            (staged / "half.txt").write_text("partial", encoding="utf-8")
            raise error

    with pytest.raises(type(error)):
        build()
    assert not made[0].exists()


def test_a_staging_dir_whose_build_returns_is_kept_for_stage_tree() -> None:
    with staging_dir("coder_eval_unit_") as staged:
        (staged / "done.txt").write_text("built", encoding="utf-8")
    try:
        assert staged.name.startswith("coder_eval_unit_")
        assert (staged / "done.txt").read_text(encoding="utf-8") == "built"
    finally:
        shutil.rmtree(staged)


class _RecordingUpload:
    """An environment's `upload`, recording whether each call wrote as the agent."""

    def __init__(self) -> None:
        self.as_agent: list[bool] = []

    async def upload(self, local: Path, remote: str, *, mode: int | None = None, as_agent: bool = False) -> None:
        _ = (local, remote, mode)
        self.as_agent.append(as_agent)


async def test_a_config_file_is_written_as_the_agent() -> None:
    """It lands after the hand-over, where the agent owns the path; a planted link must redirect
    nothing the agent could not write itself."""
    env = _RecordingUpload()
    await stage_config_files(env, [("/root/.config/prompt.md", b"be brief")])  # type: ignore[arg-type]
    assert env.as_agent == [True]


class _FailingRemove:
    def __init__(self, error: BaseException) -> None:
        self.error = error

    async def remove(self, path: str) -> None:
        raise self.error


async def test_a_removal_after_a_failure_logs_and_returns(caplog: pytest.LogCaptureFixture) -> None:
    """The error in flight is the one to report."""
    with caplog.at_level(logging.WARNING):
        await remove_after_failure(_FailingRemove(EnvError("rm failed")), "/s/task_dir")  # type: ignore[arg-type]
    assert [record.getMessage() for record in caplog.records] == [
        "could not remove /s/task_dir after a failure: rm failed"
    ]


async def test_a_removal_after_a_failure_lets_another_error_through() -> None:
    with pytest.raises(asyncio.CancelledError):
        await remove_after_failure(_FailingRemove(asyncio.CancelledError()), "/s/task_dir")  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("result", "expected"),
    [
        (CommandResult(command="x", error="timed out after 3s"), "timed out after 3s"),
        (CommandResult(command="x", exit_code=2, stderr="  boom  "), "exit 2: boom"),
        (CommandResult(command="x", exit_code=2), "exit 2"),
        (
            CommandResult(command="x", exit_code=2, stderr="e " * 250),
            f"exit 2: {'e ' * 80}\n\n... [truncated] ...\n\ne{' e' * 108}",
        ),
        (CommandResult(command="x", error="not started", stderr="noise"), "not started"),
        (CommandResult(command="x", exit_code=0), "exit 0"),
    ],
    ids=["an-error", "an-exit-with-stderr", "a-bare-exit", "a-long-stderr-is-cut", "the-error-wins", "a-clean-exit"],
)
def test_why_failed_names_the_failure_without_repeating_the_command(result: CommandResult, expected: str) -> None:
    assert why_failed(result) == expected


class TestWhyFailedCutsSafely:
    def test_a_credential_at_the_cut_is_whole_for_the_redactor(self) -> None:
        secret = "planted-" + "Q" * 40
        failed = CommandResult(command="x", exit_code=1, stderr="x " * 195 + secret)
        assert "planted-" not in Redactor.from_environ({"CUSTOM_TOKEN": secret}).redact(why_failed(failed))

    def test_the_last_line_of_a_long_stderr_is_kept(self) -> None:
        """pip and most tools print the real error last."""
        stderr = "noise line\n" * 200 + "ERROR: No matching distribution found for nope"
        assert why_failed(CommandResult(command="x", exit_code=1, stderr=stderr)).endswith(
            "ERROR: No matching distribution found for nope"
        )


class TestRequireOk:
    def test_a_clean_exit_is_returned(self) -> None:
        result = CommandResult(command="x", exit_code=0, stdout="out", stderr="a warning")
        assert require_ok(result, "do x") is result

    def test_a_failed_exit_names_what_and_why(self) -> None:
        with pytest.raises(EnvError, match=r"^could not do x: exit 2: boom$"):
            require_ok(CommandResult(command="x", exit_code=2, stderr="boom\n"), "do x")

    def test_the_given_error_class_is_raised(self) -> None:
        with pytest.raises(BuildError, match="could not build x"):
            require_ok(CommandResult(command="x", exit_code=1), "build x", error=BuildError)

    def test_a_timeout_names_the_timeout(self) -> None:
        timed_out = CommandResult(command="x", exit_code=None, stderr="", error="timed out after 3s")
        with pytest.raises(EnvError, match=r"^could not do x: timed out after 3s$"):
            require_ok(timed_out, "do x")
