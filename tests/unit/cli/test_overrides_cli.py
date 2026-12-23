"""``-D``, ``--model`` and ``--driver`` through the CLI and the resolver.

The docker working-directory override needs a docker run; the resolve suite's override cases
cover it. The alias folding is
`resolve/overrides.py::build_overrides`; the resolution cases assert on the compiled plan.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from coder_eval.cli import app
from coder_eval.resolve.load import load_experiments
from coder_eval.resolve.options import PlanOptions
from coder_eval.resolve.overrides import OverrideError, build_overrides
from coder_eval.resolve.plan import Plan, compile_plan
from coder_eval.schema.inputs.task import TaskDefinition
from coder_eval.schema.settings import Settings


runner = CliRunner()
_ANSI = re.compile(r"\x1b\[[0-9;]*m")

TASK = """task_id: t
description: x
initial_prompt: do
agent:
  type: claude-code
{agent_extra}sandbox:
  driver: tempdir
{run_limits}success_criteria:
  - type: file_exists
    path: f.txt
    description: x
"""


def _out(result: Any) -> str:
    return _ANSI.sub("", result.output)


def _task_file(tmp_path: Path, *, agent_extra: str = "", run_limits: str = "") -> Path:
    path = tmp_path / "t.yaml"
    path.write_text(TASK.format(agent_extra=agent_extra, run_limits=run_limits), encoding="utf-8")
    return path


def _resolved(tmp_path: Path, *set_overrides: str, **task: str) -> TaskDefinition:
    experiment, default_experiment = load_experiments(None, environ={})
    plan = compile_plan(
        [_task_file(tmp_path, **task)],
        experiment=experiment,
        default_experiment=default_experiment,
        options=PlanOptions(overrides=build_overrides(set_overrides=set_overrides), cwd=tmp_path),
        settings=Settings(anthropic_api_key="test-key"),
        run_id="r",
        created_at=datetime(2026, 3, 5, tzinfo=UTC),
    )
    assert isinstance(plan, Plan), plan
    resolved = plan.tasks[0].task
    assert resolved is not None
    return resolved


class TestCliHelp:
    def test_help_lists_set_and_dash_d(self) -> None:
        result = runner.invoke(app, ["run", "--help"])
        assert result.exit_code == 0
        assert "--set" in _out(result)
        assert "-D" in _out(result)


class TestCliValidationErrors:
    def test_typo_suggests_field(self, tmp_path: Path) -> None:
        result = runner.invoke(app, ["run", str(_task_file(tmp_path)), "-D", "agent.modle=x"])
        assert result.exit_code != 0
        assert "did you mean 'model'" in _out(result)

    def test_unknown_root_rejected(self) -> None:
        result = runner.invoke(app, ["run", "-D", "foo.bar=1"])
        assert result.exit_code == 2
        assert "unknown override root" in _out(result)

    def test_alias_and_dash_d_collision_hard_errors(self) -> None:
        result = runner.invoke(app, ["run", "--model", "opus", "-D", "agent.model=sonnet"])
        assert result.exit_code == 2
        assert "agent.model" in _out(result)
        assert "--model" in _out(result)

    def test_two_dash_d_collision_hard_errors(self) -> None:
        result = runner.invoke(app, ["run", "-D", "run_limits.max_tool_calls=30", "-D", "run_limits.max_tool_calls=40"])
        assert result.exit_code == 2
        assert "more than once" in _out(result)


class TestSemanticErrorsCleanExit:
    """A bad value surfaces at resolution: a clean non-zero exit, never a traceback."""

    @staticmethod
    def _assert_clean_nonzero(result: Any) -> None:
        assert result.exit_code != 0
        assert result.exception is None or isinstance(result.exception, SystemExit), result.exception

    def test_invalid_driver_value_exits_cleanly(self, tmp_path: Path) -> None:
        args = ["run", str(_task_file(tmp_path)), "--run-dir", str(tmp_path / "run"), "-D", "sandbox.driver=bogus"]
        self._assert_clean_nonzero(runner.invoke(app, args))

    def test_sdk_options_framework_key_exits_cleanly(self, tmp_path: Path) -> None:
        args = [
            "run",
            str(_task_file(tmp_path)),
            "--run-dir",
            str(tmp_path / "run"),
            "-D",
            "agent.sdk_options.hooks={}",
        ]
        self._assert_clean_nonzero(runner.invoke(app, args))


class TestBuildOverridesAliasParity:
    def test_model_alias_matches_dash_d(self) -> None:
        assert build_overrides(model="opus") == build_overrides(set_overrides=["agent.model=opus"])

    def test_driver_alias_matches_dash_d(self) -> None:
        assert build_overrides(driver="docker") == build_overrides(set_overrides=["sandbox.driver=docker"])

    def test_dash_d_value_coercion(self) -> None:
        assert build_overrides(set_overrides=["run_limits.max_tool_calls=30"])["run_limits.max_tool_calls"] == 30
        assert build_overrides(set_overrides=["agent.model=on"])["agent.model"] == "on"

    def test_collision_with_model_alias(self) -> None:
        with pytest.raises(OverrideError, match=r"agent\.model"):
            build_overrides(model="opus", set_overrides=["agent.model=sonnet"])


class TestResolutionLevel:
    def test_sdk_option_merges_without_clobbering(self, tmp_path: Path) -> None:
        task = _resolved(
            tmp_path,
            "agent.sdk_options.effort=high",
            agent_extra="  sdk_options:\n    max_thinking_tokens: 1024\n",
        )
        assert task.agent is not None
        assert task.agent.sdk_options == {"max_thinking_tokens": 1024, "effort": "high"}  # type: ignore[attr-defined]

    def test_max_tool_calls_leaves_task_timeout_intact(self, tmp_path: Path) -> None:
        task = _resolved(tmp_path, "run_limits.max_tool_calls=5", run_limits="run_limits:\n  task_timeout: 600\n")
        assert task.run_limits is not None
        assert (task.run_limits.max_tool_calls, task.run_limits.task_timeout) == (5, 600)

    def test_dash_d_run_limits_max_turns_is_accepted(self, tmp_path: Path) -> None:
        task = _resolved(tmp_path, "run_limits.max_turns=5", run_limits="run_limits:\n  task_timeout: 600\n")
        assert task.run_limits is not None
        assert (task.run_limits.max_turns, task.run_limits.task_timeout) == (5, 600)
