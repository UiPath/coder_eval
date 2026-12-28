"""`run_command`.

A `ScriptedWorkspace` answers one `CommandResult`, and the four integration cases run real
commands through the `EnvWorkspace` the conftest builds. The model cases live in
`tests/unit/schema/`.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from pathlib import PurePosixPath
from typing import Any

import pytest
from pydantic import ValidationError

from coder_eval.env.protocol import SPAWN_FAILED, EnvError
from coder_eval.env.workspace import EnvWorkspace
from coder_eval.grading.checkers import Evidence, check_one
from coder_eval.grading.commands import (
    OUTPUT_BUDGET_CHARS,
    RunCommand,
    command_detail,
    format_stream,
    match_stdout,
    tail,
)
from coder_eval.kernel.errors import JudgeInfrastructureError
from coder_eval.kernel.ports import Workspace
from coder_eval.pipeline.redact import Redactor
from coder_eval.schema.inputs.criteria import RunCommandCriterion
from coder_eval.schema.records.execution import CommandResult
from coder_eval.schema.records.grade import CommandDetail, CriterionResult
from tests.factories import score_of
from tests.hermetic import shell_python


class ScriptedWorkspace:
    """A `Workspace` whose ``run`` answers one prepared result and records what it was asked."""

    def __init__(self, result: CommandResult) -> None:
        self.result = result
        self.calls: list[tuple[str, float, Mapping[str, str]]] = []

    @property
    def root(self) -> PurePosixPath:
        return PurePosixPath("/workspace")

    async def read_text(self, path: str) -> str:
        raise FileNotFoundError(path)

    async def exists(self, path: str) -> bool:
        return False

    async def label(self, path: str) -> str:
        return path

    async def run(
        self, cmd: str, *, timeout_seconds: float, env: Mapping[str, str], path_prepend: Sequence[str] = ()
    ) -> CommandResult:
        self.calls.append((cmd, timeout_seconds, env))
        return self.result


def outcome(exit_code: int | None = 0, stdout: str = "", stderr: str = "", error: str | None = None) -> CommandResult:
    return CommandResult(command="cmd", exit_code=exit_code, stdout=stdout, stderr=stderr, error=error)


async def run(criterion: RunCommandCriterion, result: CommandResult, **fields: Any) -> CriterionResult:
    return await RunCommand().check(criterion, Evidence(workspace=ScriptedWorkspace(result), **fields))


class TestStdoutMatching:
    async def test_no_stdout_check(self) -> None:
        criterion = RunCommandCriterion(command="echo hi", description="d")
        assert score_of(await run(criterion, outcome(0, "hi"))) == 1.0

    async def test_exact_match_pass(self) -> None:
        criterion = RunCommandCriterion(command="echo hi", description="d", expected_stdout="hi")
        assert score_of(await run(criterion, outcome(0, "hi\n"))) == 1.0

    async def test_exact_match_fail(self) -> None:
        criterion = RunCommandCriterion(command="echo hi", description="d", expected_stdout="hello")
        result = await run(criterion, outcome(0, "hi\n"))
        assert score_of(result) == 0.0
        assert "FAIL" in (result.details or "")

    async def test_contains_match_pass(self) -> None:
        criterion = RunCommandCriterion(
            command="cmd", description="d", expected_stdout="world", stdout_match="contains"
        )
        assert score_of(await run(criterion, outcome(0, "hello world foo"))) == 1.0

    async def test_contains_match_fail(self) -> None:
        criterion = RunCommandCriterion(command="cmd", description="d", expected_stdout="bar", stdout_match="contains")
        assert score_of(await run(criterion, outcome(0, "hello world foo"))) == 0.0

    async def test_regex_match_pass(self) -> None:
        criterion = RunCommandCriterion(command="cmd", description="d", expected_stdout=r"\d{3}", stdout_match="regex")
        assert score_of(await run(criterion, outcome(0, "code 200 ok"))) == 1.0

    async def test_regex_match_fail(self) -> None:
        criterion = RunCommandCriterion(command="cmd", description="d", expected_stdout=r"\d{5}", stdout_match="regex")
        assert score_of(await run(criterion, outcome(0, "code 200 ok"))) == 0.0

    async def test_exit_code_fail_with_stdout_match(self) -> None:
        criterion = RunCommandCriterion(command="cmd", description="d", expected_stdout="hi")
        assert score_of(await run(criterion, outcome(1, "hi"))) == 0.0

    async def test_exit_code_pass_stdout_fail(self) -> None:
        criterion = RunCommandCriterion(command="cmd", description="d", expected_stdout="bye")
        assert score_of(await run(criterion, outcome(0, "hi"))) == 0.0

    def test_match_stdout_regex_preserves_whitespace_in_pattern(self) -> None:
        """Regex mode must not strip the authored pattern — whitespace is meaningful."""
        assert match_stdout("  hello  ", r"^\s*hello\s*$", "regex") is True
        assert match_stdout("hello", r"^   hello$", "regex") is False

    def test_match_stdout_exact_still_strips_both_sides(self) -> None:
        assert match_stdout("  hi\n", "hi", "exact") is True

    def test_match_stdout_contains_still_strips_both_sides(self) -> None:
        assert match_stdout("  hello world  ", "hello", "contains") is True

    def test_an_unknown_match_mode_is_a_programming_error(self) -> None:
        with pytest.raises(ValueError, match="Unknown stdout_match mode"):
            match_stdout("a", "a", "fuzzy")


class TestDetailsSurfacing:
    """The details block names the command, both exit codes and both streams, always."""

    async def test_failure_details_include_command_exit_and_both_streams(self) -> None:
        criterion = RunCommandCriterion(
            command="uip rpa get-errors --project-dir .", description="get-errors", expected_exit_code=0
        )
        result = await run(criterion, outcome(1, "", "Project not found: .\n"))
        details = result.details or ""
        assert score_of(result) == 0.0
        assert "Command: uip rpa get-errors --project-dir ." in details
        assert "Exit code: 1 (expected: 0)" in details
        assert "Stdout: (empty)" in details
        assert "Stderr:" in details
        assert "Project not found" in details

    async def test_success_details_include_command_and_both_streams(self) -> None:
        criterion = RunCommandCriterion(command="echo hello", description="d")
        result = await run(criterion, outcome(0, "hello\n"))
        details = result.details or ""
        assert score_of(result) == 1.0
        assert "Command: echo hello" in details
        assert "Exit code: 0 (expected: 0)" in details
        assert "Stdout:\nhello" in details
        assert "Stderr: (empty)" in details

    async def test_long_stream_is_truncated_with_marker(self) -> None:
        result = await run(RunCommandCriterion(command="cmd", description="d"), outcome(1, "x" * 9000, ""))
        details = result.details or ""
        assert "x" * 9000 not in details
        assert "more chars truncated" in details

    async def test_score_from_stdout_failure_includes_stdout_and_stderr(self) -> None:
        criterion = RunCommandCriterion(command="pytest --tb=short -q", description="tests", score_from_stdout=True)
        result = await run(criterion, outcome(2, "", "ImportError: no module named foo"))
        details = result.details or ""
        assert score_of(result) == 0.0
        assert "Command: pytest --tb=short -q" in details
        assert "Exit code: 2" in details
        assert "ImportError" in details


SECRET = "planted-" + "Q" * 40


class TestTheStreamCapsCutAtASeparator:
    """A credential at the cut stays whole, so the store's redactor still matches it."""

    @pytest.mark.parametrize("offset", range(-48, 2, 7))
    def test_a_planted_value_at_the_head_cut_is_never_split(self, offset: int) -> None:
        filler = "x " * ((OUTPUT_BUDGET_CHARS + offset) // 2)
        text = f"{filler}{SECRET} {'y ' * 100}"
        redacted = Redactor.from_environ({"CUSTOM_TOKEN": SECRET}).redact(format_stream("Stdout", text))
        assert "planted-" not in redacted

    @pytest.mark.parametrize("offset", range(-48, 2, 7))
    def test_a_planted_value_at_the_tail_cut_is_never_split(self, offset: int) -> None:
        filler = "x " * ((OUTPUT_BUDGET_CHARS + offset) // 2)
        text = f"{'y ' * 100}{SECRET} {filler}"
        kept = tail(text) or ""
        assert "planted-" not in Redactor.from_environ({"CUSTOM_TOKEN": SECRET}).redact(kept)
        assert SECRET[-8:] not in kept or SECRET in kept


class TestTheUngradedExitCode:
    """The one exit code by which a command says that it could not grade (ADR 0013#grader-says-it-could-not-grade)."""

    @pytest.mark.parametrize("score_from_stdout", [False, True])
    async def test_the_reserved_code_escalates_with_the_stderr(self, score_from_stdout: bool) -> None:
        criterion = RunCommandCriterion(
            command="grade", description="d", ungraded_exit_code=75, score_from_stdout=score_from_stdout
        )
        with pytest.raises(JudgeInfrastructureError, match=r"'grade' exited 75 .*login expired"):
            await run(criterion, outcome(75, "1.0", "login expired"))

    @pytest.mark.parametrize("code", [1, 2, None])
    async def test_another_code_and_a_timeout_score_zero(self, code: int | None) -> None:
        criterion = RunCommandCriterion(command="grade", description="d", ungraded_exit_code=75)
        assert score_of(await run(criterion, outcome(code))) == 0.0

    async def test_a_task_that_reserves_no_code_scores_75_as_zero(self) -> None:
        criterion = RunCommandCriterion(command="grade", description="d")
        assert score_of(await run(criterion, outcome(75, "", "login expired"))) == 0.0

    @pytest.mark.parametrize("code", [3, 75, 125])
    def test_a_code_in_the_range_is_accepted(self, code: int) -> None:
        assert RunCommandCriterion(command="grade", description="d", ungraded_exit_code=code).ungraded_exit_code == code

    @pytest.mark.parametrize(
        "fields",
        [
            {"ungraded_exit_code": 0},
            {"ungraded_exit_code": 1},
            {"ungraded_exit_code": 2},
            {"ungraded_exit_code": 126},
            {"ungraded_exit_code": 3, "expected_exit_code": 3},
            {"ungraded_exit_code": 75, "weight": 0},
        ],
        ids=["zero", "crash", "usage-error", "shell-code", "expected-code", "informational"],
    )
    def test_a_code_with_another_meaning_is_refused(self, fields: dict[str, Any]) -> None:
        with pytest.raises(ValidationError, match="ungraded_exit_code"):
            RunCommandCriterion(command="grade", description="d", **fields)


class TestScoreFromStdout:
    @staticmethod
    def criterion(**overrides: object) -> RunCommandCriterion:
        return RunCommandCriterion(command="cmd", description="d", score_from_stdout=True, **overrides)  # type: ignore[arg-type]

    async def test_valid_score_1_0(self) -> None:
        assert score_of(await run(self.criterion(), outcome(0, "1.0\n"))) == 1.0

    async def test_valid_score_0_75(self) -> None:
        assert score_of(await run(self.criterion(), outcome(0, "0.75\n"))) == 0.75

    async def test_valid_score_0_0(self) -> None:
        assert score_of(await run(self.criterion(), outcome(0, "0.0\n"))) == 0.0

    async def test_nonzero_exit_returns_0(self) -> None:
        result = await run(self.criterion(), outcome(1, "0.9\n", "error msg"))
        assert score_of(result) == 0.0
        assert result.error is not None
        assert "exit" in result.error.lower() or "code" in result.error.lower()

    async def test_a_failure_never_passes_even_at_a_threshold_of_zero(self) -> None:
        result = await run(self.criterion(pass_threshold=0.0), outcome(0, "not a number\n"))
        assert (score_of(result), result.passed) == (0.0, False)

    async def test_custom_expected_exit_code_respected(self) -> None:
        assert score_of(await run(self.criterion(expected_exit_code=1), outcome(1, "0.8\n"))) == 0.8

    async def test_empty_stdout_returns_0(self) -> None:
        result = await run(self.criterion(), outcome(0, ""))
        assert score_of(result) == 0.0
        assert result.error == "No output from command (empty stdout)"

    async def test_non_numeric_returns_0(self) -> None:
        result = await run(self.criterion(), outcome(0, "not a number\n"))
        assert score_of(result) == 0.0
        assert result.error is not None

    async def test_nan_returns_0(self) -> None:
        result = await run(self.criterion(), outcome(0, "nan\n"))
        assert score_of(result) == 0.0
        assert result.error is not None

    async def test_inf_returns_0(self) -> None:
        result = await run(self.criterion(), outcome(0, "inf\n"))
        assert score_of(result) == 0.0
        assert result.error is not None

    async def test_score_above_1_clamped(self) -> None:
        result = await run(self.criterion(), outcome(0, "1.5\n"))
        assert score_of(result) == 1.0
        assert "clamped" in (result.details or "")

    async def test_score_below_0_clamped(self) -> None:
        result = await run(self.criterion(), outcome(0, "-0.3\n"))
        assert score_of(result) == 0.0
        assert "clamped" in (result.details or "")

    async def test_remaining_lines_in_details(self) -> None:
        result = await run(self.criterion(), outcome(0, "0.8\nline2\nline3\n"))
        assert score_of(result) == 0.8
        assert "line2" in (result.details or "")
        assert "line3" in (result.details or "")


class TestTheResultCarriesWhatRan:
    """The timeout path, the command detail, and the explicit environment."""

    async def test_a_timeout_is_a_scored_result_and_never_an_exception(self) -> None:
        criterion = RunCommandCriterion(command="sleep 100", description="d")
        result = await run(criterion, outcome(None, "", "", error="timed out after 30s"))
        assert score_of(result) == 0.0
        assert result.passed is False
        assert result.error == "timed out after 30s"
        assert isinstance(result.detail, CommandDetail)
        assert result.detail.exit_code is None

    async def test_the_detail_carries_both_stream_tails(self) -> None:
        result = await run(RunCommandCriterion(command="cmd", description="d"), outcome(0, "out", "err"))
        assert isinstance(result.detail, CommandDetail)
        assert (result.detail.stdout_tail, result.detail.stderr_tail) == ("out", "err")

    async def test_an_empty_stream_leaves_its_tail_unmeasured(self) -> None:
        result = await run(RunCommandCriterion(command="cmd", description="d"), outcome(0, "", ""))
        assert isinstance(result.detail, CommandDetail)
        assert (result.detail.stdout_tail, result.detail.stderr_tail) == (None, None)

    async def test_the_criterion_environment_is_what_the_command_receives(self) -> None:
        workspace = ScriptedWorkspace(outcome(0, ""))
        criterion = RunCommandCriterion(command="env", description="d", timeout=7)
        await RunCommand().check(criterion, Evidence(workspace=workspace, criterion_env={"REFERENCE_DIR": "/ref"}))
        assert workspace.calls == [("env", 7, {"REFERENCE_DIR": "/ref"})]

    async def test_the_command_logs_its_exit_and_output_at_debug(self, caplog: pytest.LogCaptureFixture) -> None:
        with caplog.at_level(logging.DEBUG, logger="coder_eval.grading.commands"):
            await run(RunCommandCriterion(command="cmd", description="d"), outcome(2, "out", ""))
        assert "'cmd' exited 2; stdout: out; stderr: (empty)" in [record.getMessage() for record in caplog.records]


class TestAgainstARealWorkspace:
    """Real commands through the `EnvWorkspace` the conftest builds."""

    @staticmethod
    async def score(criterion: RunCommandCriterion, workspace: EnvWorkspace) -> float:
        return score_of(await RunCommand().check(criterion, Evidence(workspace=workspace)))

    async def test_exact_stdout_match(self, workspace: EnvWorkspace) -> None:
        criterion = RunCommandCriterion(
            command=shell_python("print('Hello, World')"),
            expected_stdout="Hello, World",
            stdout_match="exact",
            description="exact match",
        )
        assert await self.score(criterion, workspace) == 1.0

    async def test_contains_stdout_match(self, workspace: EnvWorkspace) -> None:
        criterion = RunCommandCriterion(
            command=shell_python("print('hello world')"),
            expected_stdout="world",
            stdout_match="contains",
            description="contains match",
        )
        assert await self.score(criterion, workspace) == 1.0

    async def test_score_from_stdout(self, workspace: EnvWorkspace) -> None:
        criterion = RunCommandCriterion(
            command=shell_python("print(0.75)"), score_from_stdout=True, description="score from stdout"
        )
        assert await self.score(criterion, workspace) == 0.75

    async def test_regex_stdout_match(self, workspace: EnvWorkspace) -> None:
        criterion = RunCommandCriterion(
            command=shell_python("print('version 3.13.0')"),
            expected_stdout=r"version \d+\.\d+\.\d+",
            stdout_match="regex",
            description="regex match",
        )
        assert await self.score(criterion, workspace) == 1.0

    @pytest.mark.parametrize("score_from_stdout", [False, True])
    async def test_a_command_that_could_not_start_escalates(
        self, workspace: EnvWorkspace, monkeypatch: pytest.MonkeyPatch, score_from_stdout: bool
    ) -> None:
        async def refuse(*_args: object, **_kwargs: object) -> object:
            raise EnvError(f"{SPAWN_FAILED} 'x': stubbed")

        monkeypatch.setattr("coder_eval.env.host.spawn", refuse)
        criterion = RunCommandCriterion(
            command=shell_python("print(1)"), description="d", score_from_stdout=score_from_stdout
        )
        with pytest.raises(EnvError, match="stubbed"):
            await check_one(criterion, Evidence(workspace=workspace), checkers={"run_command": RunCommand()})


def test_the_scripted_workspace_is_a_workspace() -> None:
    assert isinstance(ScriptedWorkspace(outcome()), Workspace)


def test_command_detail_cuts_both_tails_at_its_budget() -> None:
    outcome = CommandResult(command="c", exit_code=1, stdout="out " * 10, stderr="err " * 10)
    detail = command_detail(outcome, budget=10)
    assert (detail.exit_code, detail.stdout_tail, detail.stderr_tail) == (1, " out out ", " err err ")


def test_command_detail_has_no_tail_for_an_empty_stream() -> None:
    detail = command_detail(CommandResult(command="c", exit_code=0))
    assert (detail.stdout_tail, detail.stderr_tail) == (None, None)
