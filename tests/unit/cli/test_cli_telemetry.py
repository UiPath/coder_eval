"""Telemetry at the CLI seam: init in the root callback, the events of each command, flush in `main`."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

import coder_eval.cli as cli_module
import coder_eval.cli.run_command as run_command_module
import coder_eval.cli.telemetry as telemetry
from coder_eval.cli import app
from coder_eval.env import host
from coder_eval.pipeline.admit import Admission, admit
from coder_eval.pipeline.redact import Redactor
from coder_eval.pipeline.run_store import RunStore
from coder_eval.pipeline.session import Session
from coder_eval.schema.settings import load_settings
from tests import factories


runner = CliRunner()
_ANSI = re.compile(r"\x1b\[[0-9;]*m")


def _event(events: list[tuple[str, dict[str, Any]]], name: str) -> dict[str, Any]:
    """The properties of the one event called ``name``."""
    (props,) = [props for event, props in events if event == name]
    return props


@pytest.fixture
def events(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, dict[str, Any]]]:
    recorded: list[tuple[str, dict[str, Any]]] = []
    monkeypatch.setattr(telemetry, "track_event", lambda name, props=None: recorded.append((name, dict(props or {}))))
    return recorded


def test_telemetry_is_disabled_by_default_in_the_suite() -> None:
    assert load_settings().telemetry_enabled is False


def test_callback_inits_telemetry_once(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[dict[str, Any]] = []
    monkeypatch.setattr(cli_module, "init_telemetry", lambda settings, **kwargs: calls.append(kwargs))
    assert runner.invoke(app, []).exit_code == 0
    assert len(calls) == 1
    assert "version" in calls[0]


def test_wrapped_run_command_still_parses_its_options() -> None:
    result = runner.invoke(app, ["run", "--help"])
    assert result.exit_code == 0
    output = _ANSI.sub("", result.output)
    for flag in ("--max-parallel", "--type", "--experiment"):
        assert flag in output


def test_help_never_crashes_when_telemetry_enabled_and_config_unwritable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TELEMETRY_ENABLED", "true")
    monkeypatch.setenv("TELEMETRY_CONNECTION_STRING", "invalid-connection-string")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    (tmp_path / "coder-eval").write_text("not a dir", encoding="utf-8")
    try:
        for argv in (["--help"], ["run", "--help"]):
            result = runner.invoke(app, argv)
            assert result.exit_code == 0, f"{argv} exited {result.exit_code}: {result.output}"
    finally:
        telemetry.shutdown_telemetry()


def test_run_emits_its_start_and_its_command_event_and_flushes(
    smoke_task: str, tmp_path: Path, events: list[tuple[str, dict[str, Any]]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """``Run.Start`` names how the run was asked for; the command event carries the counts."""
    flushed: list[bool] = []
    monkeypatch.setattr(cli_module, "flush_telemetry", lambda: flushed.append(True))
    monkeypatch.setattr("sys.argv", ["coder-eval", "run", smoke_task, "--run-dir", str(tmp_path / "run")])
    with pytest.raises(SystemExit) as exited:
        cli_module.main()
    assert exited.value.code == 0
    assert [name for name, _ in events] == ["CoderEval.Run.Start", "CoderEval.Task.End", "CoderEval.Cli.run"]
    assert _event(events, "CoderEval.Run.Start")["TaskFileCount"] == 1
    task_end = _event(events, "CoderEval.Task.End")
    assert (task_end["Status"], task_end["Driver"]) == ("SUCCESS", "tempdir")
    props = _event(events, "CoderEval.Cli.run")
    assert (props["Rows"], props["Succeeded"], props["Grade"], props["Driver"], props["Resume"]) == (
        1,
        1,
        True,
        "tempdir",
        False,
    )
    assert flushed == [True]


def test_a_command_with_no_outcome_carries_no_counts(smoke_task: str, events: list[tuple[str, dict[str, Any]]]) -> None:
    """Was ``test_run_start_uses_default_fallbacks_for_none_inputs``: `plan` has no counts to give."""
    runner.invoke(app, ["plan", smoke_task])
    ((name, props),) = events
    assert name == "CoderEval.Cli.plan"
    assert "Rows" not in props


def test_run_flushes_even_when_experiment_raises(
    smoke_task: str, tmp_path: Path, events: list[tuple[str, dict[str, Any]]], monkeypatch: pytest.MonkeyPatch
) -> None:
    flushed: list[bool] = []
    monkeypatch.setattr(cli_module, "flush_telemetry", lambda: flushed.append(True))

    def broken(*_args: Any, **_kwargs: Any) -> Any:
        raise OSError("boom")

    monkeypatch.setattr("coder_eval.pipeline.compile.load_experiments", broken)
    monkeypatch.setattr("sys.argv", ["coder-eval", "run", smoke_task, "--run-dir", str(tmp_path / "run")])
    with pytest.raises(SystemExit):
        cli_module.main()
    assert flushed == [True]
    assert [name for name, _ in events] == ["CoderEval.Run.Start", "CoderEval.Cli.run"]
    assert _event(events, "CoderEval.Cli.run")["Status"] == "Failed"


def test_a_task_file_pattern_that_matches_nothing_sends_no_run_start(
    tmp_path: Path, events: list[tuple[str, dict[str, Any]]]
) -> None:
    result = runner.invoke(app, ["run", str(tmp_path / "missing.yaml"), "--run-dir", str(tmp_path / "run")])
    assert result.exit_code == 1, result.output
    assert [name for name, _ in events] == ["CoderEval.Cli.run"]


def test_run_start_names_the_expanded_files_and_the_options_even_when_the_run_is_refused(
    smoke_task: str, tmp_path: Path, events: list[tuple[str, dict[str, Any]]]
) -> None:
    """A directory counts as the files it expands to; a refused ``--resume`` has already started."""
    tasks = tmp_path / "tasks"
    tasks.mkdir()
    for name in ("one", "two"):
        (tasks / f"{name}.yaml").write_text(Path(smoke_task).read_text(encoding="utf-8"), encoding="utf-8")
    argv = [str(tasks), "--run-dir", str(tmp_path / "run"), "--resume", "--stream", "minimal", "-j", "3"]
    argv += ["--type", "codex", "--experiment", str(tmp_path / "missing.yaml")]
    result = runner.invoke(app, ["execute", *argv])
    assert result.exit_code == 1, result.output
    assert [name for name, _ in events] == ["CoderEval.Run.Start", "CoderEval.Cli.execute"]
    assert _event(events, "CoderEval.Run.Start") == {
        "TaskFileCount": 2,
        "MaxParallel": 3,
        "AgentType": "codex",
        "StreamMode": "minimal",
        "Resume": True,
        "ExperimentProvided": True,
        "Grade": False,
    }


@pytest.mark.parametrize("name", ["run", "execute", "plan", "aggregate", "evaluate", "migrate"])
@pytest.mark.usefixtures("in_smoke_checkout")
def test_each_command_emits_its_events(
    smoke_task: str, tmp_path: Path, events: list[tuple[str, dict[str, Any]]], name: str
) -> None:
    run_dir = tmp_path / "run"
    assert runner.invoke(app, ["execute", smoke_task, "--run-dir", str(run_dir)]).exit_code == 0
    events.clear()
    arguments = {
        "run": [smoke_task, "--run-dir", str(tmp_path / "second")],
        "execute": [smoke_task, "--run-dir", str(tmp_path / "third")],
        "plan": [smoke_task],
        "aggregate": [str(run_dir)],
        "evaluate": [str(run_dir)],
        "migrate": [str(tmp_path / "old")],
    }[name]
    (tmp_path / "old").mkdir()
    result = runner.invoke(app, [name, *arguments])
    assert result.exit_code == 0, result.output
    before = {
        "run": ["CoderEval.Run.Start", "CoderEval.Task.End"],
        "execute": ["CoderEval.Run.Start", "CoderEval.Task.End"],
        "evaluate": ["CoderEval.Task.End"],
    }.get(name, [])
    assert [event for event, _ in events] == [*before, f"CoderEval.Cli.{name}"]


def test_a_resumed_run_of_done_rows_sends_no_task_end(
    smoke_task: str, tmp_path: Path, events: list[tuple[str, dict[str, Any]]]
) -> None:
    run_dir = str(tmp_path / "run")
    assert runner.invoke(app, ["run", smoke_task, "--run-dir", run_dir]).exit_code == 0
    events.clear()
    result = runner.invoke(app, ["run", smoke_task, "--run-dir", run_dir, "--resume"])
    assert result.exit_code == 0, result.output
    assert [name for name, _ in events] == ["CoderEval.Run.Start", "CoderEval.Cli.run"]


def test_a_resumed_grade_of_an_executed_run_sends_its_task_end(
    smoke_task: str, tmp_path: Path, events: list[tuple[str, dict[str, Any]]]
) -> None:
    run_dir = str(tmp_path / "run")
    assert runner.invoke(app, ["execute", smoke_task, "--run-dir", run_dir]).exit_code == 0
    events.clear()
    result = runner.invoke(app, ["run", smoke_task, "--run-dir", run_dir, "--resume"])
    assert result.exit_code == 0, result.output
    assert [name for name, _ in events] == ["CoderEval.Run.Start", "CoderEval.Task.End", "CoderEval.Cli.run"]
    assert _event(events, "CoderEval.Task.End")["Status"] == "SUCCESS"


def test_a_directory_evaluate_sends_one_task_end(
    smoke_task: str, tmp_path: Path, events: list[tuple[str, dict[str, Any]]]
) -> None:
    """A directory row never executed, so it has no duration to send."""
    work = tmp_path / "work"
    work.mkdir()
    (work / "proof.txt").write_text("coder-eval-ran-without-a-coder", encoding="utf-8")
    result = runner.invoke(app, ["evaluate", smoke_task, str(work), "--run-dir", str(tmp_path / "graded")])
    assert result.exit_code == 0, result.output
    assert [name for name, _ in events] == ["CoderEval.Task.End", "CoderEval.Cli.evaluate"]
    assert "DurationMs" not in _event(events, "CoderEval.Task.End")


def test_the_driver_dimension_names_a_docker_plan(
    smoke_task: str, tmp_path: Path, events: list[tuple[str, dict[str, Any]]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A docker-planned entry reports ``Driver: docker``; the run itself executes on a tempdir.

    The plan is compiled as a POSIX host compiles it; the tempdir run spawns with this host's flag.
    """
    real = run_command_module.run
    posix = host.POSIX

    async def on_a_tempdir(admission: Admission, session: Session, **kwargs: Any) -> Any:
        """The CLI has written the docker plan, so the tempdir copy runs in a run directory of its own."""
        monkeypatch.setattr(host, "POSIX", posix)
        plan = admission.plan
        tempdir = plan.model_copy(update={"tasks": [factories.with_driver(e, "tempdir") for e in plan.tasks]})
        elsewhere = RunStore(admission.store.run_dir.with_name("tempdir-run"), redactor=Redactor())
        return await real(admit(tempdir, admission.options, elsewhere, session), session, **kwargs)

    monkeypatch.setattr(run_command_module, "run", on_a_tempdir)
    monkeypatch.setattr(host, "POSIX", True)
    result = runner.invoke(app, ["run", smoke_task, "--driver", "docker", "--run-dir", str(tmp_path / "run")])
    assert result.exit_code == 0, result.output
    assert _event(events, "CoderEval.Cli.run")["Driver"] == "docker"
    assert _event(events, "CoderEval.Task.End")["Driver"] == "docker"


def test_a_directory_grade_that_failed_sends_no_task_end(
    smoke_task: str, tmp_path: Path, events: list[tuple[str, dict[str, Any]]], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def failed(*_args: Any, **_kwargs: Any) -> None:
        return None

    monkeypatch.setattr("coder_eval.pipeline.evaluation.grade_path", failed)
    work = tmp_path / "work"
    work.mkdir()
    result = runner.invoke(app, ["evaluate", smoke_task, str(work), "--run-dir", str(tmp_path / "graded")])
    assert "grading failed" in result.output
    assert [name for name, _ in events] == ["CoderEval.Cli.evaluate"]


@pytest.mark.usefixtures("in_smoke_checkout")
def test_evaluate_carries_its_grade_counts(
    smoke_task: str, tmp_path: Path, events: list[tuple[str, dict[str, Any]]]
) -> None:
    run_dir = tmp_path / "run"
    assert runner.invoke(app, ["execute", smoke_task, "--run-dir", str(run_dir)]).exit_code == 0
    events.clear()
    assert runner.invoke(app, ["evaluate", str(run_dir)]).exit_code == 0
    props = _event(events, "CoderEval.Cli.evaluate")
    assert (props["Rows"], props["Succeeded"], props["Failed"]) == (1, 1, 0)
