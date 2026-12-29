"""``coder-eval init`` end to end through the CLI runner."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Self

import pytest
import yaml
from typer.testing import CliRunner

import coder_eval.cli.telemetry as telemetry
from coder_eval.cli import app
from coder_eval.harness.registry import registry
from coder_eval.schema.inputs.experiment import ExperimentDefinition
from coder_eval.schema.inputs.task import ResolvedTask, TaskDefinition
from tests.unit.resolve.conftest import REPO


runner = CliRunner()


def _agent_kind(*, agentless: bool) -> str:
    registered = registry()
    if not agentless:
        default_exp = yaml.safe_load((REPO / "experiments" / "default.yaml").read_text(encoding="utf-8"))
        default_type = default_exp.get("defaults", {}).get("agent", {}).get("type")
        if default_type in registered and not registered[default_type].config_model.agentless:
            return str(default_type)
    return next(kind for kind, cls in sorted(registered.items()) if cls.config_model.agentless is agentless)


def _prompt_lines(*lines: str) -> str:
    return "\n".join(lines) + "\n"


def test_init_task_with_all_starter_criteria(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    user_input = _prompt_lines(
        "task",
        "sample_task",
        "Checks three starter criteria",
        "",
        "Write hello.py and run it",
        "smoke, cli:init",
        "tempdir",
        "file_exists",
        "hello.py",
        "hello.py exists",
        "y",
        "file_contains",
        "hello.py",
        "print, hello",
        "hello.py prints greeting",
        "y",
        "run_command",
        "python hello.py",
        "hello.py exits 0",
        "n",
    )

    result = runner.invoke(app, ["init"], input=user_input)

    assert result.exit_code == 0, result.output
    out_path = tmp_path / "tasks" / "sample_task.yaml"
    assert out_path.exists()
    assert f"coder-eval plan {Path('tasks') / 'sample_task.yaml'}" in result.output

    loaded = yaml.safe_load(out_path.read_text(encoding="utf-8"))
    task = TaskDefinition.model_validate(loaded)
    assert task.task_id == "sample_task"
    assert task.agent is None
    assert task.tags == ["smoke", "cli:init"]
    assert [c.type for c in task.success_criteria] == ["file_exists", "file_contains", "run_command"]

    planned = runner.invoke(app, ["plan", str(out_path)])
    assert planned.exit_code == 0, planned.output


def test_init_task_agentless_skips_initial_prompt(tmp_path: Path) -> None:
    kind = _agent_kind(agentless=True)
    out_path = tmp_path / "agentless_task.yaml"
    user_input = _prompt_lines(
        "check_task",
        "Agentless smoke check",
        kind,
        "",
        "tempdir",
        "file_exists",
        "marker.txt",
        "",
        "n",
    )

    result = runner.invoke(app, ["init", "task", "-o", str(out_path)], input=user_input)

    assert result.exit_code == 0, result.output
    loaded = yaml.safe_load(out_path.read_text(encoding="utf-8"))
    assert "initial_prompt" not in loaded
    assert loaded["agent"] == {"type": kind}
    ResolvedTask.model_validate(loaded)

    planned = runner.invoke(app, ["plan", str(out_path)])
    assert planned.exit_code == 0, planned.output


def test_init_task_with_non_agentless_kind(tmp_path: Path) -> None:
    kind = _agent_kind(agentless=False)
    out_path = tmp_path / "agent_task.yaml"
    user_input = _prompt_lines(
        "agent_task",
        "Uses a registered harness",
        kind,
        "Create out.txt",
        "smoke",
        "tempdir",
        "file_exists",
        "out.txt",
        "out.txt must exist",
        "n",
    )

    result = runner.invoke(app, ["init", "task", "-o", str(out_path)], input=user_input)

    assert result.exit_code == 0, result.output
    loaded = yaml.safe_load(out_path.read_text(encoding="utf-8"))
    assert loaded["agent"] == {"type": kind}
    assert loaded["initial_prompt"] == "Create out.txt"
    ResolvedTask.model_validate(loaded)

    planned = runner.invoke(app, ["plan", str(out_path)])
    assert planned.exit_code == 0, planned.output


def test_init_experiment_with_two_variants(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, smoke_task: str) -> None:
    monkeypatch.chdir(tmp_path)
    user_input = _prompt_lines(
        "model-check",
        "Compare two variants",
        "2",
        "baseline",
        "Default model",
        "",
        "y",
        "candidate",
        "Overridden model",
        "candidate-model",
        "n",
    )

    result = runner.invoke(app, ["init", "experiment"], input=user_input)

    assert result.exit_code == 0, result.output
    out_path = tmp_path / "experiments" / "model-check.yaml"
    assert out_path.exists()
    assert f"coder-eval plan <task.yaml> -e {Path('experiments') / 'model-check.yaml'}" in result.output

    loaded = yaml.safe_load(out_path.read_text(encoding="utf-8"))
    exp = ExperimentDefinition.model_validate(loaded)
    assert exp.experiment_id == "model-check"
    assert exp.defaults is not None
    assert exp.defaults.repeats == 2
    assert len(exp.variants) == 2
    assert exp.variants[0].agent is None
    assert exp.variants[1].agent == {"model": "candidate-model"}

    planned = runner.invoke(app, ["plan", smoke_task, "-e", str(out_path)])
    assert planned.exit_code == 0, planned.output


def test_init_refuses_existing_explicit_output_before_prompting(tmp_path: Path) -> None:
    out_path = tmp_path / "existing.yaml"
    out_path.write_text("keep: true\n", encoding="utf-8")

    result = runner.invoke(app, ["init", "task", "-o", str(out_path)], input="")

    assert result.exit_code == 1
    assert "already exists" in result.output
    assert out_path.read_text(encoding="utf-8") == "keep: true\n"


def test_init_refuses_existing_default_output(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    existing = tmp_path / "tasks" / "dup_task.yaml"
    existing.parent.mkdir(parents=True)
    existing.write_text("keep: true\n", encoding="utf-8")
    user_input = _prompt_lines(
        "dup_task",
        "Duplicate task",
        "",
        "Do something",
        "",
        "tempdir",
        "file_exists",
        "a.txt",
        "",
        "n",
    )

    result = runner.invoke(app, ["init", "task"], input=user_input)

    assert result.exit_code == 1
    assert "already exists" in result.output
    assert existing.read_text(encoding="utf-8") == "keep: true\n"


@pytest.mark.parametrize(
    ("kind", "lines", "expected"),
    [
        (
            "task",
            ("bad_tag_task", "d", "", "Do it", "Bad_Tag", "tempdir", "file_exists", "a.txt", "", "n"),
            "kebab-case",
        ),
        (
            "task",
            ("empty_inc", "d", "", "Do it", "", "tempdir", "file_contains", "a.txt", "", "", "n"),
            "includes",
        ),
        (
            "experiment",
            ("Bad_Id", "d", "", "v1", "", "", "n"),
            "kebab-case",
        ),
    ],
)
def test_init_rejects_invalid_schema_input(tmp_path: Path, kind: str, lines: tuple[str, ...], expected: str) -> None:
    out_path = tmp_path / "never.yaml"

    result = runner.invoke(app, ["init", kind, "-o", str(out_path)], input=_prompt_lines(*lines))

    assert result.exit_code == 1
    assert expected in result.output
    assert not out_path.exists()


@pytest.mark.parametrize("bad_id", ["sub/task", "../escape", "dir\\task"])
def test_init_refuses_path_separator_in_default_task_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bad_id: str
) -> None:
    monkeypatch.chdir(tmp_path)
    user_input = _prompt_lines(
        bad_id,
        "d",
        "",
        "Do it",
        "",
        "tempdir",
        "file_exists",
        "a.txt",
        "",
        "n",
    )

    result = runner.invoke(app, ["init", "task"], input=user_input)

    assert result.exit_code == 1
    assert "filename" in result.output
    assert not (tmp_path / "tasks").exists()


@pytest.mark.parametrize("bad_repeats", ["abc", "0", "-2"])
def test_init_rejects_invalid_repeats(tmp_path: Path, bad_repeats: str) -> None:
    out_path = tmp_path / "never.yaml"

    result = runner.invoke(
        app,
        ["init", "experiment", "-o", str(out_path)],
        input=_prompt_lines("valid-exp", "d", bad_repeats),
    )

    assert result.exit_code == 1
    assert "Repeats" in result.output
    assert not out_path.exists()


def test_init_rejects_unknown_agent_type(tmp_path: Path) -> None:
    out_path = tmp_path / "never.yaml"

    result = runner.invoke(
        app,
        ["init", "task", "-o", str(out_path)],
        input=_prompt_lines("t", "d", "not-a-registered-kind"),
    )

    assert result.exit_code == 1
    assert "Unknown agent type" in result.output
    assert not out_path.exists()


def test_init_rejects_invalid_kind_argument() -> None:
    result = runner.invoke(app, ["init", "invalid"])
    assert result.exit_code == 2


def test_init_emits_telemetry_event(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    recorded: list[tuple[str, dict[str, Any]]] = []
    monkeypatch.setattr(telemetry, "track_event", lambda name, props=None: recorded.append((name, dict(props or {}))))
    out_path = tmp_path / "t.yaml"
    user_input = _prompt_lines(
        "t",
        "d",
        "",
        "Do it",
        "",
        "tempdir",
        "file_exists",
        "a.txt",
        "",
        "n",
    )

    result = runner.invoke(app, ["init", "task", "-o", str(out_path)], input=user_input)

    assert result.exit_code == 0, result.output
    assert [name for name, _ in recorded] == ["CoderEval.Cli.init"]


def test_init_refuses_dangling_symlink_explicit_output(tmp_path: Path) -> None:
    victim = tmp_path / "victim.yaml"
    link = tmp_path / "link.yaml"
    link.symlink_to(victim)

    result = runner.invoke(app, ["init", "task", "-o", str(link)], input="")

    assert result.exit_code == 1
    assert "already exists" in result.output
    assert not victim.exists()


def test_init_refuses_dangling_symlink_default_output(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    victim = tmp_path / "victim.yaml"
    link = tmp_path / "tasks" / "sym_task.yaml"
    link.parent.mkdir(parents=True)
    link.symlink_to(victim)
    user_input = _prompt_lines(
        "sym_task",
        "d",
        "",
        "Do it",
        "",
        "tempdir",
        "file_exists",
        "a.txt",
        "",
        "n",
    )

    result = runner.invoke(app, ["init", "task"], input=user_input)

    assert result.exit_code == 1
    assert "already exists" in result.output
    assert not victim.exists()


def test_init_invalid_choice_reprompts_and_accepts_uppercase(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    user_input = _prompt_lines(
        "bogus",
        "TASK",
        "retry_task",
        "d",
        "",
        "Do it",
        "",
        "TEMPDIR",
        "FILE_EXISTS",
        "a.txt",
        "",
        "n",
    )

    result = runner.invoke(app, ["init"], input=user_input)

    assert result.exit_code == 0, result.output
    assert "choose one of" in result.output
    out_path = tmp_path / "tasks" / "retry_task.yaml"
    assert out_path.exists()
    loaded = yaml.safe_load(out_path.read_text(encoding="utf-8"))
    assert loaded["sandbox"] == {"driver": "tempdir"}
    assert loaded["success_criteria"][0]["type"] == "file_exists"


def test_init_refuses_explicit_output_under_existing_file(tmp_path: Path) -> None:
    blocker = tmp_path / "blocker"
    blocker.write_text("not a dir\n", encoding="utf-8")

    result = runner.invoke(app, ["init", "task", "-o", str(blocker / "out.yaml")], input="")

    assert result.exit_code == 1
    assert "not a directory" in result.output


def test_init_refuses_nul_byte_in_default_task_id(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    user_input = _prompt_lines(
        "bad\x00id",
        "d",
        "",
        "Do it",
        "",
        "tempdir",
        "file_exists",
        "a.txt",
        "",
        "n",
    )

    result = runner.invoke(app, ["init", "task"], input=user_input)

    assert result.exit_code == 1
    assert "filename" in result.output
    assert not (tmp_path / "tasks").exists()


def test_init_refuses_existing_default_experiment_output(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    existing = tmp_path / "experiments" / "dup-exp.yaml"
    existing.parent.mkdir(parents=True)
    existing.write_text("keep: true\n", encoding="utf-8")
    user_input = _prompt_lines(
        "dup-exp",
        "Duplicate experiment",
        "",
        "v1",
        "",
        "",
        "n",
    )

    result = runner.invoke(app, ["init", "experiment"], input=user_input)

    assert result.exit_code == 1
    assert "already exists" in result.output
    assert existing.read_text(encoding="utf-8") == "keep: true\n"


def test_init_cleans_up_partial_file_on_write_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    out_path = tmp_path / "partial.yaml"
    real_fdopen = os.fdopen

    class _FailingHandle:
        def __init__(self, real: Any) -> None:
            self._real = real

        def __enter__(self) -> Self:
            return self

        def __exit__(self, *exc: object) -> None:
            self._real.close()

        def write(self, _text: str) -> int:
            raise OSError("disk full")

    monkeypatch.setattr(
        "coder_eval.cli.init_command.os.fdopen",
        lambda fd, *a, **kw: _FailingHandle(real_fdopen(fd, *a, **kw)),
    )
    user_input = _prompt_lines("t", "d", "", "Do it", "", "tempdir", "file_exists", "a.txt", "", "n")

    result = runner.invoke(app, ["init", "task", "-o", str(out_path)], input=user_input)

    assert result.exit_code == 1
    assert "disk full" in result.output
    assert not out_path.exists()


def test_init_closes_fd_and_unlinks_when_fdopen_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    out_path = tmp_path / "fdopen_fail.yaml"
    closed: list[int] = []
    real_close = os.close

    def fail_fdopen(_fd: int, *_args: Any, **_kwargs: Any) -> Any:
        raise ValueError("fdopen boom")

    def track_close(fd: int) -> None:
        closed.append(fd)
        real_close(fd)

    monkeypatch.setattr("coder_eval.cli.init_command.os.fdopen", fail_fdopen)
    monkeypatch.setattr("coder_eval.cli.init_command.os.close", track_close)
    user_input = _prompt_lines("t", "d", "", "Do it", "", "tempdir", "file_exists", "a.txt", "", "n")

    result = runner.invoke(app, ["init", "task", "-o", str(out_path)], input=user_input)

    assert isinstance(result.exception, ValueError)
    assert len(closed) == 1
    assert not out_path.exists()
