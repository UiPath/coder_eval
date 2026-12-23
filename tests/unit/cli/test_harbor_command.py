"""``coder-eval harbor reward``: exit 0 and the file for a measured run; exit 1 and no file otherwise."""

from __future__ import annotations

import json
from pathlib import Path

from typer.testing import CliRunner

from coder_eval.cli import app
from coder_eval.pipeline.redact import Redactor
from coder_eval.pipeline.run_layout import PLAN_JSON
from coder_eval.pipeline.run_store import RunStore
from tests import factories
from tests.unit.pipeline.conftest import KEY_A, execution_for, plan_for


runner = CliRunner()


def _run(tmp_path: Path, *, graded: bool) -> Path:
    store = RunStore(tmp_path / "run", redactor=Redactor())
    store.write_plan(plan_for(KEY_A))
    store.write_execution(KEY_A, execution_for(KEY_A))
    if graded:
        store.append_grade(KEY_A, factories.grade())
    return store.run_dir


def test_a_measured_run_writes_the_reward(tmp_path: Path) -> None:
    out = tmp_path / "verifier" / "reward.json"
    result = runner.invoke(app, ["harbor", "reward", str(_run(tmp_path, graded=True)), "--out", str(out)])
    assert result.exit_code == 0, result.output
    assert json.loads(out.read_text(encoding="utf-8")) == {"reward": 1.0}
    assert f"wrote {out}" in result.output


def test_an_ungraded_run_exits_1_and_writes_nothing(tmp_path: Path) -> None:
    out = tmp_path / "verifier" / "reward.json"
    result = runner.invoke(app, ["harbor", "reward", str(_run(tmp_path, graded=False)), "--out", str(out)])
    assert result.exit_code == 1
    assert isinstance(result.exception, SystemExit), result.exception
    assert "NOT_GRADED" in result.output
    assert not out.exists()


def test_a_run_without_a_plan_exits_1_and_writes_nothing(tmp_path: Path) -> None:
    out = tmp_path / "reward.json"
    result = runner.invoke(app, ["harbor", "reward", str(tmp_path), "--out", str(out)])
    assert result.exit_code == 1
    assert isinstance(result.exception, SystemExit), result.exception
    assert "plan.json" in result.output
    assert not out.exists()


def test_harbor_help_lists_reward() -> None:
    result = runner.invoke(app, ["harbor", "--help"])
    assert result.exit_code == 0
    assert "reward" in result.output


def test_an_out_path_that_is_a_directory_exits_1(tmp_path: Path) -> None:
    out = tmp_path / "reward.json"
    out.mkdir()
    result = runner.invoke(app, ["harbor", "reward", str(_run(tmp_path, graded=True)), "--out", str(out)])
    assert result.exit_code == 1
    assert isinstance(result.exception, SystemExit), result.exception


def test_a_plan_that_is_not_utf8_exits_1(tmp_path: Path) -> None:
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    (run_dir / PLAN_JSON).write_bytes(b"\xff\xfe")
    result = runner.invoke(app, ["harbor", "reward", str(run_dir), "--out", str(tmp_path / "reward.json")])
    assert result.exit_code == 1
    assert isinstance(result.exception, SystemExit), result.exception
