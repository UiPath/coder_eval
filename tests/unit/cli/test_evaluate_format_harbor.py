"""``coder-eval evaluate TASK DIR --format harbor --trajectory FILE``: grade with a foreign trajectory.

The trajectory is a plain ATIF file with no coder-eval extension, as another agent writes one,
and the grade is read from ``grades.jsonl``. Also: the three other refusals, and a file that is
not ATIF v1.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from click import unstyle
from typer.testing import CliRunner

from coder_eval.cli import app
from coder_eval.pipeline.redact import Redactor
from coder_eval.pipeline.run_layout import TRAJECTORY_JSON
from coder_eval.pipeline.run_store import RunStore
from coder_eval.schema.records.common import Measured


runner = CliRunner()

TASK_YAML = """\
task_id: atif_format_harbor_evaluate_test
description: evaluate --format harbor smoke test
initial_prompt: unused
agent:
  type: claude-code
  model: claude-haiku-4-5-20251001
sandbox:
  driver: tempdir
success_criteria:
  - type: file_exists
    path: test.txt
    description: Test file must exist
  - type: command_executed
    tool_name: Bash
    command_pattern: touch test.txt
    min_count: 1
    description: The agent must have run touch
"""

TRAJECTORY: dict[str, Any] = {
    "schema_version": "ATIF-v1.7",
    "agent": {"name": "harbor-agent", "version": "1"},
    "steps": [
        {"step_id": 1, "source": "user", "message": "create test.txt"},
        {
            "step_id": 2,
            "source": "agent",
            "message": "done",
            "tool_calls": [
                {"tool_call_id": "toolu_1", "function_name": "Bash", "arguments": {"command": "touch test.txt"}}
            ],
            "observation": {
                "results": [{"source_call_id": "toolu_1", "content": "", "extra": {"result_status": "success"}}]
            },
        },
    ],
}


@pytest.fixture
def paths(tmp_path: Path) -> tuple[Path, Path, Path]:
    task_file = tmp_path / "task.yaml"
    task_file.write_text(TASK_YAML, encoding="utf-8")
    work_dir = tmp_path / "workdir"
    work_dir.mkdir()
    (work_dir / "test.txt").write_text("hi", encoding="utf-8")
    trajectory = tmp_path / "trajectory.json"
    trajectory.write_text(json.dumps(TRAJECTORY), encoding="utf-8")
    return task_file, work_dir, trajectory


def _evaluate(*args: str) -> Any:
    return runner.invoke(app, ["evaluate", *args])


def test_evaluate_format_harbor_grades_with_hydrated_trajectory(tmp_path: Path, paths: tuple[Path, Path, Path]) -> None:
    task_file, work_dir, trajectory = paths
    run_dir = tmp_path / "run"
    result = _evaluate(
        str(task_file), str(work_dir), "--format", "harbor", "--trajectory", str(trajectory), "--run-dir", str(run_dir)
    )
    assert result.exit_code == 0, result.output
    store = RunStore(run_dir, redactor=Redactor())
    key = store.read_plan().tasks[0].key
    replicate = store.load(key)
    assert replicate.grades[-1].weighted_score == Measured(value=1.0)
    scores = {criterion.type: criterion.score for criterion in replicate.grades[-1].criteria}
    assert scores == {"file_exists": Measured(value=1.0), "command_executed": Measured(value=1.0)}
    assert (store.replicate_dir(key) / TRAJECTORY_JSON).is_file()


def test_evaluate_format_harbor_requires_trajectory(paths: tuple[Path, Path, Path]) -> None:
    task_file, work_dir, _ = paths
    result = _evaluate(str(task_file), str(work_dir), "--format", "harbor")
    assert result.exit_code == 2
    assert "--trajectory" in unstyle(result.output)


def test_another_format_is_refused(paths: tuple[Path, Path, Path]) -> None:
    task_file, work_dir, trajectory = paths
    result = _evaluate(str(task_file), str(work_dir), "--format", "atif", "--trajectory", str(trajectory))
    assert result.exit_code == 2
    assert "Invalid value for '--format': 'atif' is not one of 'harbor'" in unstyle(result.output)


def test_trajectory_without_format_is_refused(paths: tuple[Path, Path, Path]) -> None:
    task_file, work_dir, trajectory = paths
    result = _evaluate(str(task_file), str(work_dir), "--trajectory", str(trajectory))
    assert result.exit_code == 2
    assert "--format harbor" in unstyle(result.output)


def test_a_run_directory_is_refused(tmp_path: Path, paths: tuple[Path, Path, Path]) -> None:
    task_file, work_dir, trajectory = paths
    run_dir = tmp_path / "run"
    setup = ("--format", "harbor", "--trajectory", str(trajectory), "--run-dir", str(run_dir))
    assert _evaluate(str(task_file), str(work_dir), *setup).exit_code == 0
    result = _evaluate(str(run_dir), "--format", "harbor", "--trajectory", str(trajectory))
    assert result.exit_code == 2
    assert "a run directory has its own trajectory" in " ".join(unstyle(result.output).replace("│", " ").split())


def test_a_file_that_is_not_atif_v1_exits_1(tmp_path: Path, paths: tuple[Path, Path, Path]) -> None:
    task_file, work_dir, trajectory = paths
    trajectory.write_text(json.dumps(TRAJECTORY | {"schema_version": "ATIF-v2.0"}), encoding="utf-8")
    result = _evaluate(
        str(task_file),
        str(work_dir),
        "--format",
        "harbor",
        "--trajectory",
        str(trajectory),
        "--run-dir",
        str(tmp_path / "r"),
    )
    assert result.exit_code == 1
    assert "is not an ATIF v1 trajectory" in result.output
    assert not (tmp_path / "r").exists()


def test_a_malformed_extension_exits_1_before_anything_is_stored(
    tmp_path: Path, paths: tuple[Path, Path, Path]
) -> None:
    task_file, work_dir, trajectory = paths
    trajectory.write_text(json.dumps(TRAJECTORY | {"extra": {"coder_eval": {"junk": 1}}}), encoding="utf-8")
    run_dir = tmp_path / "r"
    result = _evaluate(
        str(task_file), str(work_dir), "--format", "harbor", "--trajectory", str(trajectory), "--run-dir", str(run_dir)
    )
    assert result.exit_code == 1
    assert isinstance(result.exception, SystemExit), result.exception
    assert not run_dir.exists()
