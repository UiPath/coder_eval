"""A credential in the shell's environment never reaches what a command prints, whatever the command.

Each case sets ``CUSTOM_TOKEN`` to a value the command would print: a run directory's name, or the
task id a report or an error names. The root callback redacts the terminal (``cli/console.py``
``redact_output``), so the value must not appear in the output.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest
import typer
from typer.core import TyperGroup
from typer.testing import CliRunner

from coder_eval.cli import app
from coder_eval.pipeline.redact import REDACTED
from tests.conftest import root_logging_restored
from tests.hermetic import shell_python
from tests.unit.resolve.conftest import REPO


CANARY = "sinkcanary0run"
"""A run directory's name, which a command prints and a plan never holds."""
TASK_ID = "agentless_smoke_test"
"""Every report names the task, so a shell that holds it as a credential shows the redaction."""
LEGACY_RUN = REPO / "fixtures" / "legacy" / "runs" / "2026-02-27_20-16-41"
runner = CliRunner()

Arguments = Callable[[Path, Path, str], list[str]]


def _existing_canary(tmp: Path) -> str:
    path = tmp / CANARY
    path.write_text("", encoding="utf-8")
    return str(path)


CASES: dict[str, tuple[Arguments, str, int]] = {
    "init": (lambda run, tmp, task: ["init", "task", "-o", _existing_canary(tmp)], CANARY, 1),
    "plan": (lambda run, tmp, task: ["plan", task], TASK_ID, 1),
    "run": (
        lambda run, tmp, task: ["run", task, "--run-dir", str(tmp / CANARY), "--stream", "full", "-v"],
        CANARY,
        0,
    ),
    "execute": (lambda run, tmp, task: ["execute", task, "--run-dir", str(tmp / CANARY)], CANARY, 0),
    "evaluate": (lambda run, tmp, task: ["evaluate", str(run)], TASK_ID, 0),
    "report": (lambda run, tmp, task: ["report", str(run)], TASK_ID, 0),
    "aggregate": (lambda run, tmp, task: ["aggregate", str(run)], TASK_ID, 0),
    "migrate": (lambda run, tmp, task: ["migrate", str(LEGACY_RUN), "--out", str(tmp / CANARY)], CANARY, 1),
    "harbor reward": (
        lambda run, tmp, task: ["harbor", "reward", str(run), "--out", str(tmp / f"{CANARY}.json")],
        CANARY,
        0,
    ),
    "export": (lambda run, tmp, task: ["export", task, "-o", str(tmp / "out")], TASK_ID, 1),
}
"""Every command: its arguments, the value it would print, and its exit code."""


def _commands(group: TyperGroup, prefix: tuple[str, ...] = ()) -> Iterator[str]:
    for name, command in group.commands.items():
        if isinstance(command, TyperGroup):
            yield from _commands(command, (*prefix, name))
        else:
            yield " ".join((*prefix, name))


@pytest.fixture(scope="module")
def graded_run(smoke_task: str, tmp_path_factory: pytest.TempPathFactory) -> Path:
    run_dir = tmp_path_factory.mktemp("session") / "run"
    with root_logging_restored():
        result = runner.invoke(app, ["run", smoke_task, "--run-dir", str(run_dir)])
    assert result.exit_code == 0, result.output
    return run_dir


def test_every_command_has_a_case() -> None:
    group = typer.main.get_command(app)
    assert isinstance(group, TyperGroup)
    assert set(_commands(group)) == set(CASES)


@pytest.mark.parametrize("name", sorted(CASES))
@pytest.mark.usefixtures("in_smoke_checkout")
def test_no_command_prints_a_credential_of_the_shell(
    graded_run: Path, smoke_task: str, tmp_path: Path, name: str
) -> None:
    arguments, value, code = CASES[name]
    result = runner.invoke(app, arguments(graded_run, tmp_path, smoke_task), env={"CUSTOM_TOKEN": value})
    assert result.exit_code == code, result.output
    assert value not in result.output


@pytest.mark.usefixtures("in_smoke_checkout")
def test_a_criterion_that_prints_a_credential_shows_it_redacted(smoke_task: str, tmp_path: Path) -> None:
    """``evaluate``'s criteria table prints a failed criterion's details, which quote the command's output."""
    value = "plain-" + "v" * 12
    task = tmp_path / "task.yaml"
    command = json.dumps(shell_python("import sys; print(open('secret.txt').read()); sys.exit(1)"))
    task.write_text(
        "task_id: prints\ndescription: x\nagent:\n  type: none\nsandbox:\n  driver: tempdir\n"
        + f"success_criteria:\n  - type: run_command\n    command: {command}\n    description: prints\n",
        encoding="utf-8",
    )
    work = tmp_path / "work"
    work.mkdir()
    (work / "secret.txt").write_text(value, encoding="utf-8")
    result = runner.invoke(
        app, ["evaluate", str(task), str(work), "--run-dir", str(tmp_path / "r")], env={"CUSTOM_TOKEN": value}
    )
    assert result.exit_code == 1, result.output
    assert value not in result.output
    assert REDACTED in result.output


def test_a_record_the_command_writes_redacts_the_shells_credential(graded_run: Path) -> None:
    """The session's redactor reaches every store a command opens: here `aggregate`'s run.md."""
    result = runner.invoke(app, ["aggregate", str(graded_run)], env={"CUSTOM_TOKEN": TASK_ID})
    assert result.exit_code == 0, result.output
    run_md = (graded_run / "run.md").read_text(encoding="utf-8")
    assert TASK_ID not in run_md
    assert REDACTED in run_md


def test_a_colored_report_redacts_a_value_in_a_table_cell(graded_run: Path) -> None:
    """On a terminal, Rich puts a color code right before a cell's text."""
    env = {"CUSTOM_TOKEN": TASK_ID, "FORCE_COLOR": "1", "COLUMNS": "220"}
    result = runner.invoke(app, ["report", str(graded_run)], env=env)
    assert result.exit_code == 0, result.output
    assert "\x1b[" in result.output
    assert TASK_ID not in result.output


def test_a_usage_error_is_redacted() -> None:
    """Typer prints a usage error after the command's context has closed.

    The path is short, so the panel does not wrap it: a value that Rich wraps is not redacted (backlog).
    """
    result = runner.invoke(app, ["report", str(Path("/") / CANARY)], env={"CUSTOM_TOKEN": CANARY})
    assert result.exit_code == 2
    assert CANARY not in result.output
    assert REDACTED in result.output
