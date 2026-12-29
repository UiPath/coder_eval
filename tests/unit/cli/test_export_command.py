"""``coder-eval export``: the command around the packager (exit codes, the one-entry rule, writes)."""

from __future__ import annotations

import importlib.metadata
from pathlib import Path
from typing import Any

import pytest
import yaml
from click import unstyle
from typer.testing import CliRunner

from coder_eval.cli import app
from coder_eval.cli.export_command import _installed_from_index
from coder_eval.env import host
from coder_eval.resolve.checks import LIMITS_TIMEOUT_WARNING
from tests.unit.reports.harbor.test_export_golden import SOURCE_TASK


runner = CliRunner()
PROBE = "coder_eval.cli.export_command._installed_from_index"


def _export(*args: str) -> Any:
    return runner.invoke(app, ["export", *args])


def _task(tmp_path: Path, **fields: object) -> Path:
    payload = yaml.safe_load(SOURCE_TASK.read_text(encoding="utf-8")) | fields
    payload["sandbox"] = {"driver": "docker", "docker": {"image": "coder-eval-agent:latest"}}
    payload.pop("reference")
    payload["success_criteria"] = payload["success_criteria"][:1]
    task_file = tmp_path / f"{payload['task_id']}.yaml"
    task_file.write_text(yaml.safe_dump(payload), encoding="utf-8")
    return task_file


def test_a_task_exports_its_tree(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(PROBE, lambda: False)
    out = tmp_path / "out"
    result = _export(str(_task(tmp_path)), "-o", str(out))
    assert result.exit_code == 0, result.output
    assert (out / "task.toml").is_file()
    assert (out / "tests" / "test.sh").is_file()
    assert "uv build --all-packages" in result.output


def test_an_index_install_exports_without_the_wheels_warning(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(PROBE, lambda: True)
    result = _export(str(_task(tmp_path)), "-o", str(tmp_path / "out"))
    assert result.exit_code == 0, result.output
    assert "uv build" not in result.output


class _Distribution:
    def __init__(self, direct_url: str | None) -> None:
        self.direct_url = direct_url

    def read_text(self, filename: str) -> str | None:
        assert filename == "direct_url.json"
        return self.direct_url


@pytest.mark.parametrize(
    ("direct_url", "from_index"),
    [(None, True), ('{"url": "file:///x", "dir_info": {"editable": true}}', False), ("", False)],
)
def test_installed_from_index_reads_pep_610(
    monkeypatch: pytest.MonkeyPatch, direct_url: str | None, from_index: bool
) -> None:
    monkeypatch.setattr(
        "coder_eval.cli.export_command.importlib.metadata.distribution", lambda name: _Distribution(direct_url)
    )
    assert _installed_from_index() is from_index


def test_a_missing_distribution_is_not_an_index_install(monkeypatch: pytest.MonkeyPatch) -> None:
    def missing(name: str) -> object:
        raise importlib.metadata.PackageNotFoundError(name)

    monkeypatch.setattr("coder_eval.cli.export_command.importlib.metadata.distribution", missing)
    assert _installed_from_index() is False


def test_a_docker_task_exports_on_a_host_without_posix_and_plan_still_refuses_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ADR 0010#docker-needs-a-posix: `export` writes files for another host and runs nothing here."""
    monkeypatch.setattr(host, "POSIX", False)
    task_file = _task(tmp_path)
    exported = _export(str(task_file), "-o", str(tmp_path / "out"))
    assert exported.exit_code == 0, exported.output
    assert (tmp_path / "out" / "task.toml").is_file()
    planned = runner.invoke(app, ["plan", str(task_file)])
    assert planned.exit_code == 1
    assert "Linux or macOS" in planned.output


def test_two_task_files_without_e_exit_1(tmp_path: Path) -> None:
    first, second = _task(tmp_path), _task(tmp_path, task_id="second")
    result = _export(str(first), str(second), "-o", str(tmp_path / "out"))
    assert result.exit_code == 1
    assert "exactly one task YAML" in result.output
    assert not (tmp_path / "out").exists()


def test_a_dataset_task_without_e_names_e(tmp_path: Path) -> None:
    task_file = _task(
        tmp_path,
        initial_prompt="say ${row.word}",
        dataset={"rows": [{"id": "a", "word": "x"}, {"id": "b", "word": "y"}]},
    )
    result = _export(str(task_file), "-o", str(tmp_path / "out"))
    assert result.exit_code == 1
    assert "plans 2 entries; pass -e" in result.output
    assert not (tmp_path / "out").exists()


def test_a_refused_criterion_exits_1_and_writes_no_directory(tmp_path: Path) -> None:
    recorded = [{"type": "cli_called", "verb": "v", "tool": "uip", "description": "d"}]
    task_file = _task(tmp_path, success_criteria=recorded)
    payload = yaml.safe_load(task_file.read_text(encoding="utf-8"))
    payload["sandbox"]["record_cli"] = [{"tool": "uip"}]
    task_file.write_text(yaml.safe_dump(payload), encoding="utf-8")
    result = _export(str(task_file), "-o", str(tmp_path / "out"))
    assert result.exit_code == 1
    assert "the export has no CLI recorder" in result.output
    assert not (tmp_path / "out").exists()


def test_another_format_exits_2(tmp_path: Path) -> None:
    result = _export(str(_task(tmp_path)), "-o", str(tmp_path / "out"), "--format", "inspect")
    assert result.exit_code == 2
    assert "Invalid value for '--format': 'inspect' is not one of 'harbor'" in unstyle(result.output)
    assert not (tmp_path / "out").exists()


def _experiment(tmp_path: Path, *variants: dict[str, object]) -> Path:
    experiment = tmp_path / "experiment.yaml"
    experiment.write_text(yaml.safe_dump({"experiment_id": "x", "variants": list(variants)}), encoding="utf-8")
    return experiment


def test_e_exports_each_entry_and_prints_the_tally(tmp_path: Path) -> None:
    experiment = _experiment(tmp_path, {"variant_id": "a"}, {"variant_id": "b"})
    out = tmp_path / "out"
    result = _export(str(_task(tmp_path)), "-e", str(experiment), "-o", str(out))
    assert result.exit_code == 0, result.output
    assert (out / "a" / "golden_export_example" / "00" / "task.toml").is_file()
    assert (out / "b" / "golden_export_example" / "00" / "task.toml").is_file()
    assert "2 directories exported, 0 plan entries skipped, 0 task file(s) marked skip: true." in result.output


def test_an_experiment_export_warns_about_the_wheels_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(PROBE, lambda: False)
    experiment = _experiment(tmp_path, {"variant_id": "a"}, {"variant_id": "b"})
    result = _export(str(_task(tmp_path)), "-e", str(experiment), "-o", str(tmp_path / "out"))
    assert result.exit_code == 0, result.output
    assert result.output.count("uv build --all-packages") == 1


def test_e_exits_1_when_every_entry_is_skipped(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(PROBE, lambda: False)
    task_file = _task(tmp_path)
    payload = yaml.safe_load(task_file.read_text(encoding="utf-8")) | {"sandbox": {"driver": "tempdir"}}
    task_file.write_text(yaml.safe_dump(payload), encoding="utf-8")
    result = _export(str(task_file), "-e", str(_experiment(tmp_path, {"variant_id": "a"})), "-o", str(tmp_path / "o"))
    assert result.exit_code == 1
    assert "skipped a/golden_export_example/00" in result.output
    assert "0 directories exported, 1 plan entries skipped" in result.output
    assert "uv build" not in result.output


def test_a_task_file_that_does_not_load_names_why(tmp_path: Path) -> None:
    broken = tmp_path / "broken.yaml"
    broken.write_text("task_id: [not, a, string]\n", encoding="utf-8")
    result = _export(str(broken), "-o", str(tmp_path / "out"))
    assert result.exit_code == 1
    assert "plans 0 entries" not in result.output
    assert "broken.yaml" in result.output


def test_an_experiment_that_does_not_load_exits_1_without_a_traceback(tmp_path: Path) -> None:
    experiment = tmp_path / "experiment.yaml"
    experiment.write_text("experiment_id: x\nvariants: [{variant_id: a, bogus: 1}]\n", encoding="utf-8")
    result = _export(str(_task(tmp_path)), "-e", str(experiment), "-o", str(tmp_path / "out"))
    assert result.exit_code == 1
    assert isinstance(result.exception, SystemExit), result.exception
    assert "Failed to load experiment" in result.output


def test_a_traversal_after_a_valid_variant_writes_nothing(tmp_path: Path) -> None:
    experiment = _experiment(tmp_path, {"variant_id": "ok"}, {"variant_id": "../../escape"})
    out = tmp_path / "out"
    result = _export(str(_task(tmp_path)), "-e", str(experiment), "-o", str(out))
    assert result.exit_code == 1
    assert isinstance(result.exception, SystemExit), result.exception
    assert not out.exists()


def test_variants_that_differ_only_in_case_are_refused(tmp_path: Path) -> None:
    experiment = _experiment(tmp_path, {"variant_id": "A"}, {"variant_id": "a"})
    result = _export(str(_task(tmp_path)), "-e", str(experiment), "-o", str(tmp_path / "out"))
    assert result.exit_code == 1
    assert "differ only in case" in result.output


def test_a_directory_from_an_earlier_export_is_named(tmp_path: Path) -> None:
    out = tmp_path / "out"
    task_file = _task(tmp_path)
    assert (
        _export(str(task_file), "-e", str(_experiment(tmp_path, {"variant_id": "old"})), "-o", str(out)).exit_code == 0
    )
    result = _export(str(task_file), "-e", str(_experiment(tmp_path, {"variant_id": "new"})), "-o", str(out))
    assert result.exit_code == 0, result.output
    assert f"{out / 'old' / 'golden_export_example' / '00'} is from an earlier export" in result.output


def test_an_export_prints_the_plans_warnings_as_run_does(tmp_path: Path) -> None:
    task_file = _task(tmp_path, max_iterations=2)
    payload = yaml.safe_load(task_file.read_text(encoding="utf-8"))
    payload["sandbox"]["limits"] = {"timeout": 30}
    task_file.write_text(yaml.safe_dump(payload), encoding="utf-8")
    result = _export(str(task_file), "-o", str(tmp_path / "out"))
    assert result.exit_code == 0, result.output
    stderr = result.stderr.splitlines()
    assert f"warning: {LIMITS_TIMEOUT_WARNING}" in stderr
    (ignored,) = [line for line in stderr if "ignored" in line]
    assert ignored.startswith("warning: max_iterations ignored (set by task): ")
    assert ignored.endswith(" (1 replicate(s))")


INLINE = "sk-ant-" + "i" * 30
"""A token shape the redactor replaces, so a plan that holds it is refused (as ``plan`` refuses it)."""


def test_a_task_that_holds_a_credential_inline_is_refused_before_any_write(tmp_path: Path) -> None:
    out = tmp_path / "out"
    result = _export(str(_task(tmp_path, initial_prompt=f"use {INLINE}")), "-o", str(out))
    assert result.exit_code == 1, result.output
    assert ".initial_prompt" in unstyle(result.output)
    assert INLINE not in result.output
    assert not out.exists()


def test_an_experiment_with_a_credential_inline_is_refused_before_any_write(tmp_path: Path) -> None:
    out = tmp_path / "out"
    task_file = _task(tmp_path, initial_prompt=f"use {INLINE}")
    result = _export(str(task_file), "-e", str(_experiment(tmp_path, {"variant_id": "a"})), "-o", str(out))
    assert result.exit_code == 1, result.output
    assert "env_params, env_passthrough or build.secrets" in unstyle(result.output)
    assert INLINE not in result.output
    assert not out.exists()
