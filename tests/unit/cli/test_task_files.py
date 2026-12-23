"""`expand_task_files`: every pattern resolves on its own, or the command exits 1 naming it."""

from __future__ import annotations

from pathlib import Path

import pytest
import typer

import coder_eval.cli.task_files as task_files_module
from coder_eval.cli.task_files import discover_default_tasks, expand_task_files
from tests.unit.resolve.conftest import REPO


@pytest.fixture
def tasks_tree(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    (tmp_path / "tasks" / "sub").mkdir(parents=True)
    (tmp_path / "tasks" / "top.yaml").write_text("task_id: top\n", encoding="utf-8")
    (tmp_path / "tasks" / "sub" / "deep.yaml").write_text("task_id: deep\n", encoding="utf-8")
    (tmp_path / "empty").mkdir()
    monkeypatch.chdir(tmp_path)
    return tmp_path


def _names(paths: list[Path]) -> list[str]:
    return sorted(path.name for path in paths)


class TestRecursiveGlob:
    def test_double_star_matches_both_depths(self, tasks_tree: Path) -> None:
        assert _names(expand_task_files([Path("tasks/**/*.yaml")])) == ["deep.yaml", "top.yaml"]

    def test_a_literal_file_is_passed_through(self, tasks_tree: Path) -> None:
        assert _names(expand_task_files([Path("tasks/top.yaml")])) == ["top.yaml"]


class TestFailsClosed:
    def test_a_single_unmatched_pattern_exits(self, tasks_tree: Path) -> None:
        with pytest.raises(typer.Exit):
            expand_task_files([Path("nope/*.yaml")])

    def test_one_stale_pattern_among_several_exits(self, tasks_tree: Path) -> None:
        """One renamed suite among several must not run the survivors and exit 0."""
        with pytest.raises(typer.Exit):
            expand_task_files([Path("tasks/*.yaml"), Path("renamed/*.yaml")])

    def test_the_unmatched_pattern_is_named(self, tasks_tree: Path, capsys: pytest.CaptureFixture[str]) -> None:
        with pytest.raises(typer.Exit):
            expand_task_files([Path("tasks/*.yaml"), Path("renamed/*.yaml")])
        err = capsys.readouterr().err
        assert "renamed" in err
        assert "no match: tasks/" not in err

    def test_an_empty_directory_exits(self, tasks_tree: Path) -> None:
        with pytest.raises(typer.Exit):
            expand_task_files([Path("empty/*.yaml")])

    def test_no_patterns_at_all_exits(self, tasks_tree: Path) -> None:
        with pytest.raises(typer.Exit):
            expand_task_files([])


class TestTheCommandLineCases:
    def test_cli_handles_empty_glob_results(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
        (tmp_path / "tasks").mkdir()
        (tmp_path / "tasks" / "readme.txt").write_text("Not a yaml file", encoding="utf-8")
        with pytest.raises(typer.Exit) as exited:
            expand_task_files([tmp_path / "tasks" / "*.yaml"])
        assert exited.value.exit_code == 1
        assert "No task files found!" in capsys.readouterr().err

    def test_cli_handles_invalid_glob_pattern(self, tmp_path: Path) -> None:
        (tmp_path / "tasks").mkdir()
        with pytest.raises(typer.Exit) as exited:
            expand_task_files([tmp_path / "tasks" / "[invalid-brackets-*.yaml"])
        assert exited.value.exit_code == 1

    def test_cli_accepts_explicit_file_paths(self, tmp_path: Path) -> None:
        task = tmp_path / "test_task.yaml"
        task.write_text("task_id: test\n", encoding="utf-8")
        assert expand_task_files([task]) == [task]
        with pytest.raises(typer.Exit):
            expand_task_files([tmp_path / "missing.yaml"])

    def test_cli_expands_valid_glob_patterns(self, tmp_path: Path) -> None:
        for name in ("a.yaml", "b.yaml", "c.txt"):
            (tmp_path / name).write_text("task_id: x\n", encoding="utf-8")
        assert _names(expand_task_files([tmp_path / "*.yaml"])) == ["a.yaml", "b.yaml"]


def test_discovery_reads_no_fixture(monkeypatch: pytest.MonkeyPatch) -> None:
    """`plan` and `run` with no task files read no fixture."""
    monkeypatch.chdir(REPO)
    found = discover_default_tasks()
    assert found
    parts = [path.resolve().relative_to(REPO).parts for path in found]
    assert not [part for part in parts if "fixtures" in part]


class TestDiscoveryRefuses:
    def test_a_missing_tasks_directory_exits_1_with_the_checkout_hint(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        monkeypatch.setattr(task_files_module, "default_tasks_dir", lambda: tmp_path / "absent")
        with pytest.raises(typer.Exit) as exited:
            discover_default_tasks()
        err = capsys.readouterr().err
        assert exited.value.exit_code == 1
        assert "Default tasks directory not found" in err
        assert "needs a source checkout" in err

    def test_an_empty_tasks_directory_exits_1(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        monkeypatch.setattr(task_files_module, "default_tasks_dir", lambda: tmp_path)
        with pytest.raises(typer.Exit) as exited:
            discover_default_tasks()
        assert exited.value.exit_code == 1
        assert "No .yaml files found" in capsys.readouterr().err
