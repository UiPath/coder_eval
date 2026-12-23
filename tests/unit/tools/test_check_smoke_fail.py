"""The check `make test-smoke` runs over the smoke-fail bucket's run directory.

Each case writes a ``run.json`` as ``publish`` leaves it: the rows beside the Evalboard bridge keys.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from coder_eval.pipeline.run_layout import RUN_JSON
from coder_eval.schema.records.common import FailureBoundary, ReplicateKey, Unmeasured
from coder_eval.schema.records.index import RowSummary
from coder_eval.schema.status import FinalStatus, report_bucket
from tools.check_smoke_fail import main


def _row(task_id: str, status: FinalStatus, *, boundary: FailureBoundary | None = None) -> RowSummary:
    return RowSummary(
        key=ReplicateKey(variant_id="default", task_id=task_id, replicate=0),
        category=report_bucket(status, boundary=boundary),
        task_id=task_id,
        status=status,
        weighted_score=Unmeasured(),
        error_message=None if status is not FinalStatus.ERROR else "the attempt crashed",
    )


def _run(run_dir: Path, *rows: RowSummary) -> Path:
    run_dir.mkdir()
    published = {
        "schema_version": "1",
        "rows": [row.model_dump(mode="json") for row in rows],
        "start_time": "2026-01-01T00:00:00Z",
        "tasks_run": len(rows),
        "task_results": [],
    }
    (run_dir / RUN_JSON).write_text(json.dumps(published), encoding="utf-8")
    return run_dir


FAILED = [
    _row("smoke_budget_exceeded", FinalStatus.TOKEN_BUDGET_EXCEEDED),
    _row("smoke_negative_path", FinalStatus.FAILURE),
    _row("smoke_task_timeout", FinalStatus.TIMEOUT),
]


def test_a_run_whose_every_row_failed_exits_0(tmp_path: Path) -> None:
    assert main([str(_run(tmp_path / "fail", *FAILED))]) == 0


@pytest.mark.parametrize(
    ("row", "category"),
    [
        (_row("smoke_negative_path", FinalStatus.ERROR), "error"),
        (_row("smoke_negative_path", FinalStatus.ERROR, boundary=FailureBoundary.PROVIDER), "infra_error"),
        (_row("smoke_negative_path", FinalStatus.SUCCESS), "succeeded"),
    ],
    ids=["error", "infra_error", "succeeded"],
)
def test_a_row_that_is_not_failed_exits_1_and_is_named(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], row: RowSummary, category: str
) -> None:
    assert row.category == category
    assert main([str(_run(tmp_path / "fail", *FAILED[:2], row))]) == 1
    printed = capsys.readouterr().err
    assert f"smoke_negative_path: {category}" in printed
    assert "smoke_budget_exceeded" not in printed


def test_a_run_with_no_row_exits_1(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert main([str(_run(tmp_path / "fail"))]) == 1
    assert "holds no row" in capsys.readouterr().err


def test_a_run_directory_with_no_run_json_exits_1(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert main([str(tmp_path)]) == 1
    assert f"{tmp_path / RUN_JSON} is missing" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("text", "problem"),
    [
        ('{"schema_version": "1", "tasks_run": 0}', "rows: Field required"),
        ('{"rows": [', "Invalid JSON"),
        ('{"rows": [{"task_id": "smoke_negative_path"}]}', "rows.0.key: Field required"),
    ],
    ids=["no-rows-key", "invalid-json", "refused-row"],
)
def test_a_run_json_that_is_not_a_published_run_exits_1_with_one_line(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], text: str, problem: str
) -> None:
    published = tmp_path / RUN_JSON
    published.write_text(text, encoding="utf-8")
    assert main([str(tmp_path)]) == 1
    [line] = capsys.readouterr().err.splitlines()
    assert line.startswith(f"{published} is not a published run: ")
    assert problem in line
