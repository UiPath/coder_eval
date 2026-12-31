"""The ``uipath_eval`` checker over a scripted `Workspace`.

The `MockSandbox` is a `Workspace` fake whose
`run` answers a scripted `CommandResult` and whose `read_text` serves the output file the
command line named.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from pathlib import Path, PurePosixPath
from typing import Any

import pytest
from pydantic import ValidationError

from coder_eval.spi import (
    REFERENCE_DIR_VAR,
    CommandDetail,
    CommandResult,
    CriterionResult,
    Evidence,
    Measured,
    needs_staged_reference,
)
from coder_eval_uipath.criterion import (
    CLI_MISSING_HINT,
    ENTRY,
    TAIL_CHARS,
    UiPathEvalChecker,
    UiPathEvalCriterion,
    calculate_metrics,
)


class ScriptedWorkspace:
    """A `Workspace` whose one command answers what the test scripted."""

    def __init__(self, exit_code: int = 0, stderr: str = "", output: str | None = None) -> None:
        self.exit_code = exit_code
        self.stderr = stderr
        self.output = output
        self.commands: list[str] = []
        self.files: dict[str, str] = {}
        self.envs: list[Mapping[str, str]] = []
        self.timeouts: list[float] = []

    @property
    def root(self) -> PurePosixPath:
        return PurePosixPath("/work")

    async def run(
        self, cmd: str, *, timeout_seconds: float, env: Mapping[str, str], path_prepend: Sequence[str] = ()
    ) -> CommandResult:
        self.commands.append(cmd)
        self.envs.append(env)
        self.timeouts.append(timeout_seconds)
        named = re.search(r"--output-file\s+(\S+)", cmd)
        if named and self.output is not None:
            self.files[named.group(1)] = self.output
        return CommandResult(command=cmd, exit_code=self.exit_code, stdout="", stderr=self.stderr)

    async def read_text(self, path: str) -> str:
        if path not in self.files:
            raise FileNotFoundError(path)
        return self.files[path]

    async def exists(self, path: str) -> bool:
        return path in self.files

    async def glob(self, pattern: str) -> Sequence[str]:
        return [name for name in self.files if name == pattern]

    async def label(self, path: str) -> str:
        return path


def criterion(**overrides: Any) -> UiPathEvalCriterion:
    defaults: dict[str, Any] = {
        "description": "Verify UiPath eval metrics",
        "agent_name": "test_agent",
        "eval_set": "test_eval",
        "thresholds": {"success_rate": 0.90},
    }
    return UiPathEvalCriterion(**(defaults | overrides))


async def check(workspace: ScriptedWorkspace, crit: UiPathEvalCriterion, **fields: Any) -> CriterionResult:
    return await UiPathEvalChecker().check(crit, Evidence(workspace=workspace, **fields))


def score_of(found: CriterionResult) -> float:
    assert isinstance(found.score, Measured)
    return found.score.value


class TestThresholds:
    async def test_all_thresholds_met(self) -> None:
        workspace = ScriptedWorkspace(
            output=json.dumps({"success_rate": 0.95, "avg_time": 3.0, "completion_count": 100})
        )
        found = await check(
            workspace, criterion(thresholds={"success_rate": 0.90, "avg_time": 2.5, "completion_count": 50})
        )
        assert score_of(found) == 1.0
        assert "All thresholds met" in (found.details or "")
        assert found.error is None

    async def test_some_thresholds_failed(self) -> None:
        workspace = ScriptedWorkspace(
            output=json.dumps({"success_rate": 0.85, "avg_time": 5.0, "completion_count": 100})
        )
        found = await check(
            workspace, criterion(thresholds={"success_rate": 0.90, "avg_time": 3.0, "completion_count": 50})
        )
        assert score_of(found) == pytest.approx(2 / 3)
        assert "Failed metrics" in (found.details or "")
        assert "success_rate: 0.85 < 0.9" in (found.details or "")

    async def test_all_thresholds_failed(self) -> None:
        workspace = ScriptedWorkspace(output=json.dumps({"success_rate": 0.5, "avg_time": 9.0}))
        found = await check(workspace, criterion(thresholds={"success_rate": 0.90, "avg_time": 10.0}))
        assert score_of(found) == 0.0

    async def test_missing_metric_in_output(self) -> None:
        workspace = ScriptedWorkspace(output=json.dumps({"success_rate": 0.95, "completion_count": 100}))
        found = await check(
            workspace, criterion(thresholds={"success_rate": 0.90, "avg_time": 3.0, "completion_count": 50})
        )
        assert score_of(found) == pytest.approx(2 / 3)
        assert "Missing metric: avg_time" in (found.details or "")

    async def test_empty_thresholds(self) -> None:
        workspace = ScriptedWorkspace(output=json.dumps({"anything": 1}))
        found = await check(workspace, criterion(thresholds={}))
        assert score_of(found) == 1.0
        assert "All thresholds met" in (found.details or "")

    async def test_non_numeric_threshold_value(self) -> None:
        workspace = ScriptedWorkspace(output=json.dumps({"success_rate": "N/A", "completion_count": 100}))
        found = await check(workspace, criterion(thresholds={"success_rate": 0.90, "completion_count": 50}))
        assert score_of(found) == 0.5
        assert "Invalid type" in (found.details or "")
        assert "success_rate" in (found.details or "")

    @pytest.mark.parametrize("literal", ["NaN", "Infinity", "-Infinity"])
    async def test_a_non_finite_metric_fails_its_share(self, literal: str) -> None:
        """``json.loads`` admits the token and ``NaN < minimum`` is false; the share must fail, not pass."""
        workspace = ScriptedWorkspace(output=f'{{"accuracy": {literal}, "recall": 0.9}}')
        found = await check(workspace, criterion(thresholds={"accuracy": 0.8, "recall": 0.8}))
        assert score_of(found) == 0.5
        assert "Non-finite" in (found.details or "")

    async def test_integer_threshold_comparison(self) -> None:
        workspace = ScriptedWorkspace(output=json.dumps({"tests_passed": 95, "tests_total": 100}))
        found = await check(workspace, criterion(thresholds={"tests_passed": 90, "tests_total": 100}))
        assert score_of(found) == 1.0

    async def test_partial_threshold_passing(self) -> None:
        output = {"metric1": 0.95, "metric2": 0.5, "metric3": 0.85, "metric4": 0.92, "metric5": 0.45}
        thresholds = {"metric1": 0.90, "metric2": 0.80, "metric3": 0.80, "metric4": 0.90, "metric5": 0.80}
        found = await check(ScriptedWorkspace(output=json.dumps(output)), criterion(thresholds=thresholds))
        assert score_of(found) == pytest.approx(3 / 5)
        assert "metric2" in (found.details or "")
        assert "metric5" in (found.details or "")


class TestTheCommand:
    async def test_the_command_names_the_agent_the_set_and_a_unique_output_file(self) -> None:
        workspace = ScriptedWorkspace(output=json.dumps({"metric": 0.95}))
        found = await check(
            workspace, criterion(agent_name="my_agent", eval_set="production", thresholds={"metric": 0.90})
        )
        (command,) = workspace.commands
        assert command.startswith(
            "uv run uipath eval my_agent production --no-report --output-file uipath_eval_output_"
        )
        assert command.endswith(".json")
        assert score_of(found) == 1.0

    async def test_arguments_are_shell_quoted(self) -> None:
        workspace = ScriptedWorkspace(output=json.dumps({"metric": 1.0}))
        await check(workspace, criterion(agent_name="my agent", eval_set="set; rm -rf /", thresholds={"metric": 0.9}))
        assert "'my agent'" in workspace.commands[0]
        assert "'set; rm -rf /'" in workspace.commands[0]

    async def test_the_eval_set_resolves_against_the_reference_when_it_exists_there(self, tmp_path: Path) -> None:
        (tmp_path / "evals.json").write_text("{}", encoding="utf-8")
        workspace = ScriptedWorkspace(output=json.dumps({"metric": 1.0}))
        await check(workspace, criterion(eval_set="evals.json", thresholds={"metric": 0.9}), reference_dir=tmp_path)
        assert str((tmp_path / "evals.json").resolve()) in workspace.commands[0]

    async def test_a_staged_reference_is_named_through_its_variable_not_the_host_path(self, tmp_path: Path) -> None:
        """Under docker the host reference does not exist; the staged copy is what the command must name."""
        (tmp_path / "sets").mkdir()
        (tmp_path / "sets" / "evals.json").write_text("{}", encoding="utf-8")
        workspace = ScriptedWorkspace(output=json.dumps({"metric": 1.0}))
        await check(
            workspace,
            criterion(eval_set="sets/evals.json", thresholds={"metric": 0.9}),
            reference_dir=tmp_path,
            criterion_env={REFERENCE_DIR_VAR: "/opt/coder-eval/scratch/references"},
        )
        assert '"$REFERENCE_DIR"/sets/evals.json ' in workspace.commands[0]
        assert str(tmp_path) not in workspace.commands[0]

    async def test_an_eval_set_that_escapes_the_reference_is_passed_as_written(self, tmp_path: Path) -> None:
        outside = tmp_path / "outside.json"
        outside.write_text("{}", encoding="utf-8")
        reference = tmp_path / "ref"
        reference.mkdir()
        workspace = ScriptedWorkspace(output=json.dumps({"metric": 1.0}))
        await check(
            workspace,
            criterion(eval_set="../outside.json", thresholds={"metric": 0.9}),
            reference_dir=reference,
            criterion_env={REFERENCE_DIR_VAR: "/staged"},
        )
        assert " ../outside.json " in workspace.commands[0]
        assert "$REFERENCE_DIR" not in workspace.commands[0]

    async def test_an_eval_set_absent_from_the_reference_is_passed_as_written(self, tmp_path: Path) -> None:
        workspace = ScriptedWorkspace(output=json.dumps({"metric": 1.0}))
        await check(
            workspace,
            criterion(eval_set="remote-set", thresholds={"metric": 0.9}),
            reference_dir=tmp_path,
            criterion_env={REFERENCE_DIR_VAR: "/staged"},
        )
        assert " remote-set " in workspace.commands[0]

    async def test_the_criterion_env_and_timeout_reach_the_command(self) -> None:
        workspace = ScriptedWorkspace(output=json.dumps({"metric": 1.0}))
        await check(workspace, criterion(timeout=42, thresholds={"metric": 0.9}), criterion_env={"UIPATH_TOKEN": "t"})
        assert workspace.envs == [{"UIPATH_TOKEN": "t"}]
        assert workspace.timeouts == [42]

    async def test_the_criterions_own_timeout_bounds_the_command(self) -> None:
        """arch#values-limits: no task-wide bound; the criterion's timeout, 300 by default, is the bound."""
        workspace = ScriptedWorkspace(output=json.dumps({"metric": 1.0}))
        await check(workspace, criterion(timeout=42, thresholds={"metric": 0.9}))
        await check(workspace, criterion(thresholds={"metric": 0.9}))
        assert workspace.timeouts == [42, 300]

    async def test_the_detail_carries_the_exit_code_and_the_stderr_tail(self) -> None:
        workspace = ScriptedWorkspace(exit_code=2, stderr="boom")
        found = await check(workspace, criterion())
        assert found.detail == CommandDetail(exit_code=2, stdout_tail=None, stderr_tail="boom")

    async def test_a_long_stderr_is_recorded_at_the_plugin_s_budget(self) -> None:
        """2000 characters, not core's 4000: the shared `command_detail` takes the plugin's budget."""
        workspace = ScriptedWorkspace(exit_code=2, stderr="word " * 600)
        found = await check(workspace, criterion())
        assert found.detail is not None
        assert found.detail.stderr_tail is not None
        assert TAIL_CHARS - 5 <= len(found.detail.stderr_tail) <= TAIL_CHARS == 2000


class TestCommandFailure:
    async def test_a_non_zero_exit_is_a_zero_with_the_stderr(self) -> None:
        found = await check(ScriptedWorkspace(exit_code=1, stderr="Error: eval failed"), criterion())
        assert score_of(found) == 0.0
        assert "Command failed with exit code 1: Error: eval failed" in (found.details or "")

    async def test_a_failed_command_never_passes_even_at_a_threshold_of_zero(self) -> None:
        found = await check(ScriptedWorkspace(exit_code=1, stderr="boom"), criterion(pass_threshold=0.0))
        assert (score_of(found), found.passed) == (0.0, False)

    async def test_uipath_cli_missing_appends_hint(self) -> None:
        found = await check(ScriptedWorkspace(exit_code=1, stderr="bash: uipath: command not found"), criterion())
        assert CLI_MISSING_HINT in (found.details or "")

    async def test_module_not_found_appends_hint(self) -> None:
        stderr = "/usr/bin/python: No module named uipath\n"
        found = await check(ScriptedWorkspace(exit_code=1, stderr=stderr), criterion())
        assert CLI_MISSING_HINT in (found.details or "")

    async def test_exit_code_127_appends_hint_even_with_empty_stderr(self) -> None:
        found = await check(ScriptedWorkspace(exit_code=127, stderr=""), criterion())
        assert CLI_MISSING_HINT in (found.details or "")

    async def test_unrelated_stderr_does_not_append_hint(self) -> None:
        found = await check(
            ScriptedWorkspace(exit_code=1, stderr="TypeError: cannot compare 'int' and 'str'"), criterion()
        )
        assert score_of(found) == 0.0
        assert "could not resolve the `uipath` CLI" not in (found.details or "")


class TestTheOutput:
    async def test_invalid_json_output(self) -> None:
        found = await check(ScriptedWorkspace(output="{not json"), criterion())
        assert score_of(found) == 0.0
        assert "Failed to parse" in (found.details or "")

    async def test_output_nested_past_the_parsers_depth(self) -> None:
        found = await check(ScriptedWorkspace(output="[" * 100_000), criterion())
        assert score_of(found) == 0.0
        assert "Failed to parse" in (found.details or "")

    async def test_missing_output_file(self) -> None:
        found = await check(ScriptedWorkspace(output=None), criterion())
        assert score_of(found) == 0.0
        assert "Failed to parse" in (found.details or "")
        assert ".json" in (found.details or "")

    async def test_non_dict_json_output(self) -> None:
        found = await check(ScriptedWorkspace(output=json.dumps([1, 2])), criterion())
        assert score_of(found) == 0.0
        assert "Expected JSON object" in (found.details or "")
        assert "got list" in (found.details or "")


class TestEvaluationSetResults:
    def test_per_evaluator_means_and_the_macro_average(self) -> None:
        results = {
            "evaluationSetResults": [
                {
                    "evaluationRunResults": [
                        {"evaluatorId": "accuracy", "result": {"score": 1.0}},
                        {"evaluatorId": "accuracy", "result": {"score": 0.5}},
                        {"evaluatorId": "latency", "result": {"score": 0.8}},
                        {"result": {"score": 0.1}},
                    ]
                }
            ]
        }
        assert calculate_metrics(results) == {"accuracy": 0.75, "latency": 0.8, "*": 0.775}

    async def test_string_score_in_evaluations_treated_as_zero(self) -> None:
        output = {
            "evaluationSetResults": [
                {
                    "evaluationRunResults": [
                        {"evaluatorId": "accuracy", "result": {"score": "excellent"}},
                        {"evaluatorId": "accuracy", "result": {"score": 1.0}},
                    ]
                }
            ]
        }
        found = await check(ScriptedWorkspace(output=json.dumps(output)), criterion(thresholds={"accuracy": 0.6}))
        assert score_of(found) == 0.0
        assert "accuracy: 0.5 < 0.6" in (found.details or "")

    def test_an_empty_evaluation_set_falls_back_to_the_flat_map(self) -> None:
        assert calculate_metrics({"evaluationSetResults": [], "score": 0.3}) == {
            "evaluationSetResults": [],
            "score": 0.3,
        }

    def test_a_null_result_counts_zero_for_its_evaluator(self) -> None:
        runs = [{"evaluatorId": "a", "result": {"score": 1}}, {"evaluatorId": "a", "result": None}]
        assert calculate_metrics({"evaluationSetResults": [{"evaluationRunResults": runs}]}) == {"a": 0.5, "*": 0.5}

    @pytest.mark.parametrize(
        "evaluations",
        [
            [{"evaluationRunResults": {"evaluatorId": "a"}}],
            {"evaluationRunResults": []},
            ["not an evaluation"],
            [{"evaluationRunResults": [{"result": {"score": 1.0}}, {"evaluatorId": 7, "result": {"score": 1.0}}]}],
        ],
        ids=["runs-as-a-dict", "evaluations-as-a-dict", "an-evaluation-not-a-dict", "no-run-names-an-evaluator"],
    )
    async def test_output_with_no_evaluator_run_fails_a_macro_threshold_of_zero(self, evaluations: object) -> None:
        output = {"evaluationSetResults": evaluations}
        assert calculate_metrics(output) == {}
        found = await check(ScriptedWorkspace(output=json.dumps(output)), criterion(thresholds={"*": 0.0}))
        assert score_of(found) == 0.0
        assert "Missing metric: *" in (found.details or "")

    def test_a_run_result_that_is_not_a_dict_is_skipped(self) -> None:
        runs = ["not a run", {"evaluatorId": "a", "result": {"score": 1}}]
        assert calculate_metrics({"evaluationSetResults": [{"evaluationRunResults": runs}]}) == {"a": 1.0, "*": 1.0}

    def test_a_run_whose_evaluator_id_is_not_a_string_is_skipped(self) -> None:
        runs = [{"evaluatorId": 7, "result": {"score": 0.0}}, {"evaluatorId": "a", "result": {"score": 1}}]
        assert calculate_metrics({"evaluationSetResults": [{"evaluationRunResults": runs}]}) == {"a": 1.0, "*": 1.0}


def test_the_entry_names_the_type_the_model_and_the_checker() -> None:
    assert ENTRY.type_name == "uipath_eval"
    assert ENTRY.model is UiPathEvalCriterion
    assert isinstance(ENTRY.checker, UiPathEvalChecker)
    assert ENTRY.live is None


class TestReadsStagedMaterial:
    """A reference eval set is named through ``$REFERENCE_DIR``, which is not staged between turns."""

    def test_a_reference_eval_set_reads_the_staged_material(self, tmp_path: Path) -> None:
        (tmp_path / "evals.json").write_text("{}", encoding="utf-8")
        assert criterion(eval_set="evals.json").end_of_dialog_only(tmp_path) == needs_staged_reference("eval_set")
        assert criterion(eval_set="evals.json").host_files(tmp_path) == ((tmp_path / "evals.json").resolve(),)

    @pytest.mark.parametrize(
        "eval_set", ["remote-set", "../outside.json", "link.json"], ids=["remote", "escapes", "a-symlink-out"]
    )
    def test_a_remote_or_escaping_eval_set_does_not(self, tmp_path: Path, eval_set: str) -> None:
        reference = tmp_path / "ref"
        reference.mkdir()
        (tmp_path / "outside.json").write_text("{}", encoding="utf-8")
        (reference / "link.json").symlink_to(tmp_path / "outside.json")
        assert criterion(eval_set=eval_set).end_of_dialog_only(reference) is None
        assert criterion(eval_set=eval_set).host_files(reference) == ()

    def test_a_task_with_no_reference_does_not(self) -> None:
        assert criterion(eval_set="evals.json").end_of_dialog_only(None) is None


@pytest.mark.parametrize(
    ("fields", "message"),
    [({"timeout": 0}, "greater than or equal to 1"), ({"thresholds": {"m": float("nan")}}, "finite number")],
    ids=["zero-timeout", "nan-threshold"],
)
def test_a_bad_field_is_refused(fields: dict[str, Any], message: str) -> None:
    with pytest.raises(ValidationError, match=message):
        criterion(**fields)
