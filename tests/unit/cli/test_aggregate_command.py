"""``coder-eval aggregate RUN_DIR [-o DIR] [--rederive]``.

The CLI cases. ``test_run_store_reindex.py`` holds the cases that rebuild the index.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from coder_eval.cli import app
from coder_eval.pipeline.redact import REDACTED, Redactor
from coder_eval.pipeline.run_layout import (
    ARTIFACTS_DIR,
    PLAN_JSON,
    ROWS_JSONL,
    RUN_JSON,
    RUN_MD,
    STREAM_JSONL,
    TASK_LOG,
    TRAJECTORY_JSON,
)
from coder_eval.pipeline.run_store import RunStore
from coder_eval.schema.records.common import Outcome
from coder_eval.schema.status import FinalStatus


runner = CliRunner()
SMOKE_PROOF = "coder-eval-ran-without-a-coder"
"""What the smoke task writes and checks, so its records hold it; long enough to be a secret."""
SMOKE_TASK_ID = "agentless_smoke_test"
"""Every report names the task, so a shell that holds it as a credential shows the redaction."""


def _ran(tmp_path: Path, task: str) -> Path:
    run_dir = tmp_path / "run"
    assert runner.invoke(app, ["run", task, "--run-dir", str(run_dir)]).exit_code == 0
    return run_dir


def test_aggregate_cli_rebuilds_run_json(smoke_task: str, tmp_path: Path) -> None:
    run_dir = _ran(tmp_path, smoke_task)
    before = json.loads((run_dir / RUN_JSON).read_text(encoding="utf-8"))
    (run_dir / RUN_JSON).unlink()
    result = runner.invoke(app, ["aggregate", str(run_dir)])
    assert result.exit_code == 0, result.output
    assert json.loads((run_dir / RUN_JSON).read_text(encoding="utf-8")) == before
    assert "rows 1  succeeded 1" in result.output


def test_aggregate_cli_to_separate_output_dir(smoke_task: str, tmp_path: Path) -> None:
    run_dir = _ran(tmp_path, smoke_task)
    result = runner.invoke(app, ["aggregate", str(run_dir), "-o", str(tmp_path / "merged")])
    assert result.exit_code == 0, result.output
    assert json.loads((tmp_path / "merged" / RUN_JSON).read_text(encoding="utf-8"))["run_id"]


def test_aggregate_cli_errors_on_empty_dir(tmp_path: Path) -> None:
    (tmp_path / "empty").mkdir()
    result = runner.invoke(app, ["aggregate", str(tmp_path / "empty")])
    assert result.exit_code == 1
    assert "plan.json" in result.output


def test_aggregate_cli_output_rejects_a_file(smoke_task: str, tmp_path: Path) -> None:
    run_dir = _ran(tmp_path, smoke_task)
    (tmp_path / "a-file").write_text("x", encoding="utf-8")
    assert runner.invoke(app, ["aggregate", str(run_dir), "-o", str(tmp_path / "a-file")]).exit_code == 2


def test_aggregate_cli_carries_skipped_tasks(smoke_task: str, tmp_path: Path) -> None:
    """A planned key with no records still gets its row: the plan, not the tree, is the key set."""
    run_dir = _ran(tmp_path, smoke_task)
    store = RunStore(run_dir, redactor=Redactor())
    key = store.read_plan().tasks[0].key
    for path in store.replicate_dir(key).iterdir():
        if path.is_file():
            path.unlink()
    result = runner.invoke(app, ["aggregate", str(run_dir), "--rederive"])
    assert result.exit_code == 0, result.output
    assert "rows 1" in result.output
    assert "kept 1" in result.output


def test_aggregate_rebuilds_a_row_whose_records_changed(smoke_task: str, tmp_path: Path) -> None:
    """A stored row that no longer says what the records say (a crash, before a repair of the
    records) is rebuilt by a plain `aggregate`, without `--rederive`."""
    run_dir = _ran(tmp_path, smoke_task)
    store = RunStore(run_dir, redactor=Redactor())
    key = store.read_plan().tasks[0].key
    rows = run_dir / ROWS_JSONL
    last = json.loads(rows.read_text(encoding="utf-8").splitlines()[-1])
    stale = last | {"status": FinalStatus.ERROR.value, "outcome": Outcome.CRASHED.value, "category": "error"}
    with rows.open("a", encoding="utf-8") as lines:
        lines.write(json.dumps(stale) + "\n")
    assert store.index().rows[0].status is FinalStatus.ERROR, "the stale line is what the index reads"
    result = runner.invoke(app, ["aggregate", str(run_dir)])
    assert result.exit_code == 0, result.output
    (stored,) = json.loads((run_dir / RUN_JSON).read_text(encoding="utf-8"))["rows"]
    assert stored == store.row(key).model_dump(mode="json"), "run.json holds its JSON view, rounded"
    assert stored["status"] == FinalStatus.SUCCESS.value
    assert store.index().rows[0].model_dump(mode="json") == stored, "the repaired row is appended"


def test_aggregate_rederive_restores_a_deleted_trajectory(smoke_task: str, tmp_path: Path) -> None:
    run_dir = _ran(tmp_path, smoke_task)
    store = RunStore(run_dir, redactor=Redactor())
    trajectory = store.replicate_dir(store.read_plan().tasks[0].key) / TRAJECTORY_JSON
    before = json.loads(trajectory.read_text(encoding="utf-8"))
    trajectory.unlink()
    result = runner.invoke(app, ["aggregate", str(run_dir), "--rederive"])
    assert result.exit_code == 0, result.output
    assert "rederived 1  kept 0" in result.output
    assert json.loads(trajectory.read_text(encoding="utf-8")) == before


def test_aggregate_publishes_run_md_and_exports_it_with_output(smoke_task: str, tmp_path: Path) -> None:
    run_dir = _ran(tmp_path, smoke_task)
    (run_dir / RUN_MD).unlink()
    result = runner.invoke(app, ["aggregate", str(run_dir), "-o", str(tmp_path / "merged")])
    assert result.exit_code == 0, result.output
    assert (run_dir / RUN_MD).is_file()
    assert (tmp_path / "merged" / RUN_JSON).is_file()
    assert (tmp_path / "merged" / RUN_MD).read_text(encoding="utf-8") == (run_dir / RUN_MD).read_text(encoding="utf-8")


def test_aggregate_rederive_redacts_the_shells_credential_values(
    smoke_task: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The records it rewrites drop the value. The plan, the stream it replays,
    the run's log and the kept workspace's bytes are not rewritten, so they keep it."""
    run_dir = _ran(tmp_path, smoke_task)
    monkeypatch.setenv("CUSTOM_TOKEN", SMOKE_PROOF)
    result = runner.invoke(app, ["aggregate", str(run_dir), "--rederive"])
    assert result.exit_code == 0, result.output
    records = [path for path in run_dir.rglob("*") if path.is_file() and ARTIFACTS_DIR not in path.parts]
    assert {path.name for path in records if SMOKE_PROOF.encode() in path.read_bytes()} == {
        PLAN_JSON,
        STREAM_JSONL,
        TASK_LOG,
    }


def test_aggregate_output_redacts_the_shells_credential_values(
    smoke_task: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``-o DIR`` is outside the run, and its ``run.json`` and ``run.md`` still drop the value."""
    run_dir = _ran(tmp_path, smoke_task)
    monkeypatch.setenv("CUSTOM_TOKEN", SMOKE_TASK_ID)
    result = runner.invoke(app, ["aggregate", str(run_dir), "-o", str(tmp_path / "merged")])
    assert result.exit_code == 0, result.output
    for name in (RUN_JSON, RUN_MD):
        text = (tmp_path / "merged" / name).read_text(encoding="utf-8")
        assert REDACTED in text
        assert SMOKE_TASK_ID not in text
