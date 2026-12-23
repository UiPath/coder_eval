"""``coder-eval execute --format harbor``: the run root holds the single replicate's ``trajectory.json``.

A replicate stores ATIF, so ``--format harbor`` copies it to the run root, where Harbor reads
it. Each case runs the agentless smoke task (no model call). Two replicates warn and write
nothing.
"""

from __future__ import annotations

import json
from pathlib import Path

from click import unstyle
from typer.testing import CliRunner

from coder_eval.cli import app
from coder_eval.pipeline.redact import Redactor
from coder_eval.pipeline.run_layout import TRAJECTORY_JSON
from coder_eval.pipeline.run_store import RunStore


runner = CliRunner()


def test_execute_format_harbor_writes_trajectory_json(smoke_task: str, tmp_path: Path) -> None:
    run_dir = tmp_path / "run"
    result = runner.invoke(app, ["execute", smoke_task, "--run-dir", str(run_dir), "--format", "harbor"])
    assert result.exit_code == 0, result.output
    store = RunStore(run_dir, redactor=Redactor())
    replicate = store.replicate_dir(store.read_plan().tasks[0].key) / TRAJECTORY_JSON
    flat = run_dir / TRAJECTORY_JSON
    assert flat.read_bytes() == replicate.read_bytes()
    assert json.loads(flat.read_text(encoding="utf-8"))["schema_version"].startswith("ATIF-v1.")


def test_execute_without_format_does_not_write_trajectory_json(smoke_task: str, tmp_path: Path) -> None:
    run_dir = tmp_path / "run"
    result = runner.invoke(app, ["execute", smoke_task, "--run-dir", str(run_dir)])
    assert result.exit_code == 0, result.output
    assert not (run_dir / TRAJECTORY_JSON).exists()


def test_unknown_format_value_errors_cleanly(smoke_task: str, tmp_path: Path) -> None:
    result = runner.invoke(app, ["execute", smoke_task, "--run-dir", str(tmp_path / "run"), "--format", "atif"])
    assert result.exit_code == 2
    assert "Invalid value for '--format': 'atif' is not one of 'harbor'" in unstyle(result.output)


def test_two_replicates_warn_and_write_nothing(smoke_task: str, tmp_path: Path) -> None:
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    (run_dir / TRAJECTORY_JSON).write_text("{}", encoding="utf-8")
    result = runner.invoke(
        app, ["execute", smoke_task, "--run-dir", str(run_dir), "--repeats", "2", "--format", "harbor"]
    )
    assert result.exit_code == 0, result.output
    assert "2 replicates have a trajectory; the run root holds none" in result.output
    assert not (run_dir / TRAJECTORY_JSON).exists(), "an earlier root copy does not survive"
