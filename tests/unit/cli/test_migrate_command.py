"""``coder-eval migrate``: where it writes, what it prints, and when it exits non-zero."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest
from typer.testing import CliRunner

from coder_eval.cli import app
from coder_eval.cli.migrate_command import INCOMPLETE_EXIT, REFUSED_EXIT
from coder_eval.pipeline.redact import REDACTED
from coder_eval.pipeline.run_layout import PLAN_JSON, RUN_JSON, RUN_MD


FIXTURE_RUNS = Path(__file__).resolve().parents[3] / "fixtures" / "legacy" / "runs"
SMOKE_RUN = FIXTURE_RUNS / "2026-02-27_20-16-41"
COMPLETE_RUN = FIXTURE_RUNS / "timing-cc-conc"
"""A run whose ``run.json`` lists exactly the replicate directories it holds."""

runner = CliRunner()


def _run_copy(tmp_path: Path, *tasks: str) -> Path:
    destination = tmp_path / SMOKE_RUN.name
    destination.mkdir(parents=True)
    shutil.copyfile(SMOKE_RUN / "run.json", destination / "run.json")
    for task in tasks:
        shutil.copytree(SMOKE_RUN / "default" / task, destination / "default" / task)
    return destination


def test_a_healthy_run_migrates_and_reports_its_tally(tmp_path: Path) -> None:
    result = runner.invoke(app, ["migrate", str(COMPLETE_RUN), "--out", str(tmp_path / "out")])
    assert result.exit_code == 0, result.output
    assert "rows 1" in result.output
    assert str(tmp_path / "out") in result.output
    assert (tmp_path / "out" / RUN_JSON).is_file()


def test_a_run_missing_replicates_its_index_lists_says_so_and_exits_one(tmp_path: Path) -> None:
    """The smoke fixture's ``run.json`` lists nine replicates; three directories were kept."""
    result = runner.invoke(app, ["migrate", str(SMOKE_RUN), "--out", str(tmp_path / "out")])
    assert result.exit_code == 1
    assert "rows 3" in result.output
    assert "6 replicate(s) the old index lists have no directory" in result.output


def test_a_warning_reaches_stderr_formatted_and_redacted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The root callback sets up logging for every command, not only ``run``, ``execute`` and ``evaluate``."""
    monkeypatch.setenv("FIXTURE_API_KEY", "smoke_llm_judge")
    result = runner.invoke(app, ["migrate", str(SMOKE_RUN), "--out", str(tmp_path / "out")])
    assert result.exit_code == 1
    assert f"[WARNING] pipeline.legacy.run: default/{REDACTED}/00 is in run.json" in result.stderr
    assert "smoke_llm_judge" not in result.stderr


def test_two_directories_for_one_replicate_say_so_and_exit_one(tmp_path: Path) -> None:
    run = tmp_path / COMPLETE_RUN.name
    shutil.copytree(COMPLETE_RUN, run)
    replicate = next(path for path in run.rglob("task.json")).parent
    shutil.copytree(replicate, replicate.with_name(str(int(replicate.name))))
    result = runner.invoke(app, ["migrate", str(run), "--out", str(tmp_path / "out")])
    assert result.exit_code == INCOMPLETE_EXIT
    assert "rows 1" in result.output
    assert "1 old replicate director(y/ies) address a key another directory already has; skipped" in result.output


@pytest.mark.parametrize(
    ("key", "value"), [("max_parallel", True), ("start_time", "garbage"), ("run_id", 7)], ids=["bool", "stamp", "id"]
)
def test_a_bad_header_value_migrates_with_a_warning_and_exits_zero(tmp_path: Path, key: str, value: object) -> None:
    run = tmp_path / COMPLETE_RUN.name
    shutil.copytree(COMPLETE_RUN, run)
    record = json.loads((run / RUN_JSON).read_text(encoding="utf-8"))
    (run / RUN_JSON).write_text(json.dumps(record | {key: value}), encoding="utf-8")
    result = runner.invoke(app, ["migrate", str(run), "--out", str(tmp_path / "out")])
    assert result.exit_code == 0, result.output
    assert f"[WARNING] pipeline.legacy.run: ignoring {key} {value!r} in the old run" in result.stderr


def test_the_default_destination_sits_beside_the_old_run(tmp_path: Path) -> None:
    run = tmp_path / COMPLETE_RUN.name
    shutil.copytree(COMPLETE_RUN, run)
    result = runner.invoke(app, ["migrate", str(run)])
    assert result.exit_code == 0, result.output
    assert (tmp_path / f"{COMPLETE_RUN.name}-vnext" / RUN_JSON).is_file()


def test_a_quarantined_row_exits_one(tmp_path: Path) -> None:
    run = _run_copy(tmp_path, "agentless_smoke_test")
    (run / "default" / "agentless_smoke_test" / "00" / "task.json").write_text("{ not json", encoding="utf-8")
    result = runner.invoke(app, ["migrate", str(run), "--out", str(tmp_path / "out")])
    assert result.exit_code == 1
    assert "quarantined 1" in result.output


def test_an_existing_non_empty_destination_is_refused(tmp_path: Path) -> None:
    destination = tmp_path / "out"
    destination.mkdir()
    (destination / "something").write_text("already here", encoding="utf-8")
    result = runner.invoke(app, ["migrate", str(COMPLETE_RUN), "--out", str(destination)])
    assert result.exit_code == 2
    assert "not empty" in result.output


def test_an_empty_destination_is_fine(tmp_path: Path) -> None:
    destination = tmp_path / "out"
    destination.mkdir()
    result = runner.invoke(app, ["migrate", str(COMPLETE_RUN), "--out", str(destination)])
    assert result.exit_code == 0, result.output


def test_a_destination_that_is_a_file_is_refused_without_a_traceback(tmp_path: Path) -> None:
    destination = tmp_path / "out"
    destination.write_text("not a directory", encoding="utf-8")
    result = runner.invoke(app, ["migrate", str(COMPLETE_RUN), "--out", str(destination)])
    assert result.exit_code == 2
    assert "already exists" in result.output


def test_a_refusal_and_an_incomplete_migration_have_different_exit_codes(tmp_path: Path) -> None:
    """A script has to tell "nothing was written" from "written, some rows bad"."""
    destination = tmp_path / "out"
    destination.mkdir()
    (destination / "something").write_text("already here", encoding="utf-8")
    refused = runner.invoke(app, ["migrate", str(COMPLETE_RUN), "--out", str(destination)])
    incomplete = runner.invoke(app, ["migrate", str(SMOKE_RUN), "--out", str(tmp_path / "other")])
    assert (refused.exit_code, incomplete.exit_code) == (2, 1)


def test_a_missing_run_directory_is_refused(tmp_path: Path) -> None:
    result = runner.invoke(app, ["migrate", str(tmp_path / "absent")])
    assert result.exit_code != 0


def test_the_help_describes_what_it_writes() -> None:
    result = runner.invoke(app, ["migrate", "--help"])
    assert result.exit_code == 0
    assert "--out" in result.output


def test_a_migrated_run_gets_its_run_md(tmp_path: Path) -> None:
    result = runner.invoke(app, ["migrate", str(COMPLETE_RUN), "--out", str(tmp_path / "out")])
    assert result.exit_code == 0, result.output
    assert "## Task Details" in (tmp_path / "out" / RUN_MD).read_text(encoding="utf-8")


def test_a_destination_inside_the_old_run_is_refused(tmp_path: Path) -> None:
    """Copying a run into itself would copy its own copy: refused before anything is written."""
    run = tmp_path / "old"
    shutil.copytree(COMPLETE_RUN, run)
    result = runner.invoke(app, ["migrate", str(run), "--out", str(run / "default" / "nested")])
    assert result.exit_code == 2
    assert not (run / "default" / "nested").exists()


def test_a_vnext_run_is_refused_and_nothing_is_written(tmp_path: Path) -> None:
    """A bridged current run has ``task.json`` files too; ``plan.json`` tells it apart."""
    run = tmp_path / COMPLETE_RUN.name
    shutil.copytree(COMPLETE_RUN, run)
    (run / PLAN_JSON).write_text("{}", encoding="utf-8")
    destination = tmp_path / "out"
    result = runner.invoke(app, ["migrate", str(run), "--out", str(destination)])
    assert result.exit_code == REFUSED_EXIT
    assert "is already in the current layout (it has plan.json); there is nothing to migrate" in result.output
    assert not destination.exists()


def test_a_run_with_an_unportable_directory_name_is_refused_without_a_traceback(tmp_path: Path) -> None:
    """ADR 0004#ids-are-portable-names: the store refuses the plan before it writes anything."""
    run = tmp_path / "run"
    shutil.copytree(SMOKE_RUN / "default" / "agentless_smoke_test" / "00", run / "con" / "agentless_smoke_test" / "00")
    destination = tmp_path / "out"
    result = runner.invoke(app, ["migrate", str(run), "--out", str(destination)])
    assert result.exit_code == REFUSED_EXIT
    assert "'con' is a name that not every host can hold as a directory; rename it" in result.stderr
    assert isinstance(result.exception, SystemExit)
    assert not destination.exists()
