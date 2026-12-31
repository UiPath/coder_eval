"""``coder-eval init`` end to end through the CLI runner."""

from __future__ import annotations

import os
from pathlib import Path, PurePath, PurePosixPath, PureWindowsPath
from typing import Any

import pytest
import typer
import yaml
from typer.testing import CliRunner

import coder_eval.cli.telemetry as telemetry
from coder_eval.cli import app
from coder_eval.cli.init_command import _quote_cli_path, _write_new_file
from coder_eval.env import host
from coder_eval.harness.registry import registry
from coder_eval.pipeline.compile import compile_tasks
from coder_eval.resolve.layers import MAX_REPEATS
from coder_eval.resolve.options import PlanOptions
from coder_eval.schema.inputs.experiment import ExperimentDefinition
from coder_eval.schema.inputs.task import ResolvedTask, TaskDefinition
from coder_eval.schema.settings import Settings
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


def _assert_failed(result: Any, expected: str) -> None:
    assert result.exit_code == 1, result.output
    assert isinstance(result.exception, SystemExit)
    assert expected in result.output, result.output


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
        "print",
        "hello, world",
        "",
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
    assert loaded == {
        "task_id": "sample_task",
        "description": "Checks three starter criteria",
        "initial_prompt": "Write hello.py and run it",
        "tags": ["smoke", "cli:init"],
        "sandbox": {"driver": "tempdir"},
        "success_criteria": [
            {"type": "file_exists", "path": "hello.py", "description": "hello.py exists"},
            {
                "type": "file_contains",
                "path": "hello.py",
                "includes": ["print", "hello, world"],
                "description": "hello.py prints greeting",
            },
            {"type": "run_command", "command": "python hello.py", "description": "hello.py exits 0"},
        ],
    }
    TaskDefinition.model_validate(loaded)

    planned = runner.invoke(app, ["plan", str(out_path)])
    assert planned.exit_code == 0, planned.output


def test_init_task_blank_driver_inherits_experiment_driver(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    out_path = tmp_path / "inherit_task.yaml"
    exp_path = tmp_path / "docker_exp.yaml"
    exp_path.write_text(
        yaml.safe_dump(
            {
                "experiment_id": "docker-exp",
                "defaults": {"sandbox": {"driver": "docker"}},
                "variants": [{"variant_id": "v1"}],
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    user_input = _prompt_lines(
        "inherit_task",
        "Inherits agent and driver",
        "",
        "Run in inherited docker",
        "",
        "",
        "file_exists",
        "out.txt",
        "out.txt exists",
        "n",
    )

    result = runner.invoke(app, ["init", "task", "-o", str(out_path)], input=user_input)

    assert result.exit_code == 0, result.output
    loaded = yaml.safe_load(out_path.read_text(encoding="utf-8"))
    assert loaded == {
        "task_id": "inherit_task",
        "description": "Inherits agent and driver",
        "initial_prompt": "Run in inherited docker",
        "success_criteria": [{"type": "file_exists", "path": "out.txt", "description": "out.txt exists"}],
    }
    TaskDefinition.model_validate(loaded)

    monkeypatch.setattr(host, "POSIX", True)
    plan = compile_tasks([out_path], experiment=exp_path, options=PlanOptions(cwd=tmp_path), settings=Settings())
    assert len(plan.tasks) == 1
    assert plan.tasks[0].task.sandbox.driver == "docker"


def test_init_task_blank_agent_and_prompt_inherit_from_experiment(tmp_path: Path) -> None:
    kind = _agent_kind(agentless=True)
    out_path = tmp_path / "inherit_none_task.yaml"
    exp_path = tmp_path / "none_exp.yaml"
    exp_path.write_text(
        yaml.safe_dump(
            {
                "experiment_id": "none-exp",
                "defaults": {"agent": {"type": kind}},
                "variants": [{"variant_id": "v1"}],
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    user_input = _prompt_lines(
        "inherit_none_task",
        "Inherits agent and prompt",
        "",
        "",
        "",
        "",
        "file_exists",
        "out.txt",
        "out.txt exists",
        "n",
    )

    result = runner.invoke(app, ["init", "task", "-o", str(out_path)], input=user_input)

    assert result.exit_code == 0, result.output
    loaded = yaml.safe_load(out_path.read_text(encoding="utf-8"))
    assert "agent" not in loaded
    assert "initial_prompt" not in loaded
    assert "sandbox" not in loaded
    TaskDefinition.model_validate(loaded)

    planned = runner.invoke(app, ["plan", str(out_path), "-e", str(exp_path)])
    assert planned.exit_code == 0, planned.output


def test_init_task_docker_driver_written(tmp_path: Path) -> None:
    out_path = tmp_path / "docker_task.yaml"
    user_input = _prompt_lines(
        "docker_task",
        "Pins docker driver",
        "",
        "Run in docker",
        "",
        "docker",
        "file_exists",
        "out.txt",
        "out.txt exists",
        "n",
    )

    result = runner.invoke(app, ["init", "task", "-o", str(out_path)], input=user_input)

    assert result.exit_code == 0, result.output
    loaded = yaml.safe_load(out_path.read_text(encoding="utf-8"))
    assert loaded["sandbox"] == {"driver": "docker"}
    TaskDefinition.model_validate(loaded)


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
    assert loaded == {
        "task_id": "check_task",
        "description": "Agentless smoke check",
        "agent": {"type": kind},
        "sandbox": {"driver": "tempdir"},
        "success_criteria": [{"type": "file_exists", "path": "marker.txt", "description": "marker.txt must exist"}],
    }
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
    assert loaded == {
        "task_id": "agent_task",
        "description": "Uses a registered harness",
        "initial_prompt": "Create out.txt",
        "tags": ["smoke"],
        "agent": {"type": kind},
        "sandbox": {"driver": "tempdir"},
        "success_criteria": [{"type": "file_exists", "path": "out.txt", "description": "out.txt must exist"}],
    }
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
    assert loaded == {
        "experiment_id": "model-check",
        "description": "Compare two variants",
        "defaults": {"repeats": 2},
        "variants": [
            {"variant_id": "baseline", "description": "Default model"},
            {"variant_id": "candidate", "description": "Overridden model", "agent": {"model": "candidate-model"}},
        ],
    }
    ExperimentDefinition.model_validate(loaded)

    planned = runner.invoke(app, ["plan", smoke_task, "-e", str(out_path)])
    assert planned.exit_code == 0, planned.output


def test_init_refuses_existing_explicit_output_before_prompting(tmp_path: Path) -> None:
    out_path = tmp_path / "existing.yaml"
    out_path.write_text("keep: true\n", encoding="utf-8")

    result = runner.invoke(app, ["init", "task", "-o", str(out_path)], input="")

    _assert_failed(result, f"Error: {out_path} already exists; refusing to overwrite.")
    assert out_path.read_text(encoding="utf-8") == "keep: true\n"


def test_init_refuses_existing_directory_explicit_output(tmp_path: Path) -> None:
    out_dir = tmp_path / "existing_dir"
    out_dir.mkdir()

    result = runner.invoke(app, ["init", "task", "-o", str(out_dir)], input="")

    _assert_failed(result, f"Error: {out_dir} is a directory; pass a YAML file path.")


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
        "",
        "file_exists",
        "a.txt",
        "",
        "n",
    )

    result = runner.invoke(app, ["init", "task"], input=user_input)

    _assert_failed(result, "already exists; refusing to overwrite.")
    assert existing.read_text(encoding="utf-8") == "keep: true\n"


@pytest.mark.parametrize(
    ("kind", "lines", "expected"),
    [
        (
            "task",
            ("bad_tag_task", "d", "", "Do it", "Bad_Tag", "", "file_exists", "a.txt", "", "n"),
            "Error: Tag 'Bad_Tag' must be lowercase kebab-case",
        ),
        (
            "task",
            ("empty_inc", "d", "", "Do it", "", "", "file_contains", "a.txt", "", "", "n"),
            "Error: ",
        ),
        (
            "experiment",
            ("Bad_Id", "d", "", "v1", "", "", "n"),
            "Error: ",
        ),
    ],
)
def test_init_rejects_invalid_schema_input(tmp_path: Path, kind: str, lines: tuple[str, ...], expected: str) -> None:
    out_path = tmp_path / "never.yaml"

    result = runner.invoke(app, ["init", kind, "-o", str(out_path)], input=_prompt_lines(*lines))

    _assert_failed(result, expected)
    if kind == "experiment":
        assert "kebab-case" in result.output.split("Error: ", 1)[1]
    elif lines[0] == "empty_inc":
        assert "asserts nothing: 'includes' and 'excludes' are both empty" in result.output
    assert not out_path.exists()


@pytest.mark.parametrize("bad_id", ["../escape", "dir\\task", "bad\x00id", "CON", "variant.json"])
def test_init_refuses_invalid_task_id_before_prompts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bad_id: str
) -> None:
    monkeypatch.chdir(tmp_path)

    result = runner.invoke(app, ["init", "task"], input=_prompt_lines(bad_id))

    _assert_failed(result, "Error: ")
    assert not (tmp_path / "tasks").exists()


def test_init_grouped_task_id_needs_output_or_succeeds_with_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    user_input = _prompt_lines(
        "suite/task",
        "Grouped task",
        "",
        "Do it",
        "",
        "",
        "file_exists",
        "a.txt",
        "",
        "n",
    )

    default_result = runner.invoke(app, ["init", "task"], input=user_input)
    _assert_failed(default_result, "pass --output to choose a path.")
    assert not (tmp_path / "tasks").exists()

    explicit = tmp_path / "grouped.yaml"
    explicit_result = runner.invoke(app, ["init", "task", "-o", str(explicit)], input=user_input)
    assert explicit_result.exit_code == 0, explicit_result.output
    assert yaml.safe_load(explicit.read_text(encoding="utf-8"))["task_id"] == "suite/task"


@pytest.mark.parametrize("bad_variant", ["a/b", "../v", "CON", "run.json"])
def test_init_refuses_invalid_variant_id(tmp_path: Path, bad_variant: str) -> None:
    out_path = tmp_path / "never.yaml"

    result = runner.invoke(
        app,
        ["init", "experiment", "-o", str(out_path)],
        input=_prompt_lines("valid-exp", "d", "", bad_variant),
    )

    _assert_failed(result, "Error: ")
    assert not out_path.exists()


@pytest.mark.parametrize("bad_repeats", ["abc", "0", "-2", str(MAX_REPEATS + 1)])
def test_init_rejects_invalid_repeats(tmp_path: Path, bad_repeats: str) -> None:
    out_path = tmp_path / "never.yaml"

    result = runner.invoke(
        app,
        ["init", "experiment", "-o", str(out_path)],
        input=_prompt_lines("valid-exp", "d", bad_repeats),
    )

    _assert_failed(result, f"Error: Repeats must be an integer from 1 to {MAX_REPEATS}.")
    assert not out_path.exists()


def test_init_rejects_empty_initial_prompt_when_agent_is_set(tmp_path: Path) -> None:
    kind = _agent_kind(agentless=False)
    out_path = tmp_path / "never.yaml"

    result = runner.invoke(
        app,
        ["init", "task", "-o", str(out_path)],
        input=_prompt_lines("t", "d", kind, " "),
    )

    _assert_failed(result, "Error: Initial prompt (one line) must not be empty.")
    assert not out_path.exists()


def test_init_rejects_unknown_agent_type(tmp_path: Path) -> None:
    out_path = tmp_path / "never.yaml"

    result = runner.invoke(
        app,
        ["init", "task", "-o", str(out_path)],
        input=_prompt_lines("t", "d", "not-a-registered-kind"),
    )

    _assert_failed(result, "Error: Unknown agent type")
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

    _assert_failed(result, "already exists; refusing to overwrite.")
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

    _assert_failed(result, "already exists; refusing to overwrite.")
    assert not victim.exists()


def test_write_new_file_refuses_existing_file_and_dangling_symlink(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    existing = tmp_path / "existing.yaml"
    existing.write_text("keep: true\n", encoding="utf-8")
    with pytest.raises(typer.Exit) as exc_existing:
        _write_new_file(existing, "replace: true\n")
    assert exc_existing.value.exit_code == 1
    assert "already exists" in capsys.readouterr().err
    assert existing.read_text(encoding="utf-8") == "keep: true\n"

    victim = tmp_path / "victim.yaml"
    link = tmp_path / "dangling.yaml"
    link.symlink_to(victim)
    with pytest.raises(typer.Exit) as exc_link:
        _write_new_file(link, "injected: true\n")
    assert exc_link.value.exit_code == 1
    assert "already exists" in capsys.readouterr().err
    assert not victim.exists()

    blocker = tmp_path / "blocker"
    blocker.write_text("not a dir\n", encoding="utf-8")
    with pytest.raises(typer.Exit) as exc_mkdir:
        _write_new_file(blocker / "sub" / "out.yaml", "x: 1\n")
    assert exc_mkdir.value.exit_code == 1
    assert repr(str(blocker))[1:-1] in capsys.readouterr().err  # OSError formats paths with repr()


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
        "invalid-driver",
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
    _assert_failed(result, "Error: ")
    assert "not a directory" in result.output

    sub_result = runner.invoke(app, ["init", "task", "-o", str(blocker / "sub" / "out.yaml")], input="")
    _assert_failed(sub_result, "Error: ")
    assert str(blocker) in sub_result.output


def test_init_refuses_overlong_task_id_without_traceback(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    user_input = _prompt_lines(
        "a" * 300,
        "d",
        "",
        "Do it",
        "",
        "",
        "file_exists",
        "a.txt",
        "",
        "n",
    )

    result = runner.invoke(app, ["init", "task"], input=user_input)

    _assert_failed(result, "Error: ")
    assert "Traceback" not in result.output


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

    _assert_failed(result, "already exists; refusing to overwrite.")
    assert existing.read_text(encoding="utf-8") == "keep: true\n"


@pytest.mark.parametrize(
    ("os_name", "path_cls", "raw", "expected"),
    [
        ("nt", PureWindowsPath, r"tasks\sample_task.yaml", r"tasks\sample_task.yaml"),
        ("nt", PureWindowsPath, r"my tasks\sample task.yaml", r'"my tasks\sample task.yaml"'),
        ("nt", PureWindowsPath, r"tasks\a&b.yaml", r'"tasks\a&b.yaml"'),
        ("nt", PureWindowsPath, "\\\\server\\a&b\\", '"\\\\server\\a&b\\\\"'),
        ("nt", PureWindowsPath, r"tasks\a;b.yaml", r'"tasks\a;b.yaml"'),
        ("posix", PurePosixPath, "tasks/sample_task.yaml", "tasks/sample_task.yaml"),
        ("posix", PurePosixPath, "my tasks/sample task.yaml", "'my tasks/sample task.yaml'"),
    ],
)
def test_quote_cli_path(
    monkeypatch: pytest.MonkeyPatch,
    os_name: str,
    path_cls: type[PurePath],
    raw: str,
    expected: str,
) -> None:
    target = path_cls(raw)
    monkeypatch.setattr(os, "name", os_name)
    assert _quote_cli_path(target) == expected
