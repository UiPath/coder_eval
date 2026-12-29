"""``coder-eval init``: create a task or experiment YAML file through interactive prompts."""

from __future__ import annotations

import contextlib
import os
import sys
from enum import StrEnum
from pathlib import Path
from typing import Annotated, Any, NoReturn

import typer
import yaml
from pydantic import ValidationError

from coder_eval.cli.console import first_message
from coder_eval.cli.options import SandboxDriver
from coder_eval.harness.registry import registry
from coder_eval.schema.inputs.experiment import ExperimentDefinition
from coder_eval.schema.inputs.task import ResolvedTask


class InitKind(StrEnum):
    """The two YAML definitions ``coder-eval init`` creates."""

    TASK = "task"
    EXPERIMENT = "experiment"


class _CriterionKind(StrEnum):
    """The starter criterion types offered by the interactive task flow."""

    FILE_EXISTS = "file_exists"
    FILE_CONTAINS = "file_contains"
    RUN_COMMAND = "run_command"


def init(
    kind: Annotated[
        InitKind | None,
        typer.Argument(
            case_sensitive=False,
            help="What to create: 'task' or 'experiment'. Prompts when omitted.",
        ),
    ] = None,
    output: Annotated[
        Path | None,
        typer.Option(
            "--output",
            "-o",
            help="Output YAML path. Defaults to tasks/<task_id>.yaml or experiments/<experiment_id>.yaml.",
        ),
    ] = None,
) -> None:
    """Create a validated task or experiment YAML definition through interactive prompts.

    Refuses to overwrite an existing file and validates the result against the schema before
    writing.
    """
    if output is not None:
        _refuse_unwritable_target(output)

    selected = kind or InitKind(
        _prompt_choice(
            "What do you want to create?",
            tuple(member.value for member in InitKind),
            default=InitKind.TASK.value,
        )
    )
    if selected is InitKind.TASK:
        data, identifier = _build_task()
        target = output if output is not None else _default_output("tasks", identifier)
        next_step = f"coder-eval plan {target}"
    else:
        data, identifier = _build_experiment()
        target = output if output is not None else _default_output("experiments", identifier)
        next_step = f"coder-eval plan <task.yaml> -e {target}"

    _refuse_unwritable_target(target)
    _write_new_file(target, yaml.safe_dump(data, sort_keys=False, allow_unicode=True))
    typer.echo(f"Created {target}")
    typer.echo(f"Next step: {next_step}")


def _build_task() -> tuple[dict[str, Any], str]:
    task_id = _prompt_non_empty("Task ID", default="my_task")
    description = str(typer.prompt("Description", default="")).strip()
    agent_type, agentless = _prompt_agent_type()
    initial_prompt = None if agentless else _prompt_non_empty("Initial prompt")
    tags = _split_csv(str(typer.prompt("Tags (comma-separated, kebab-case, optional)", default="")))
    driver = _prompt_choice(
        "Sandbox driver",
        tuple(member.value for member in SandboxDriver),
        default=SandboxDriver.TEMPDIR.value,
    )
    criteria = _prompt_criteria()

    data: dict[str, Any] = {"task_id": task_id, "description": description}
    if initial_prompt is not None:
        data["initial_prompt"] = initial_prompt
    if tags:
        data["tags"] = tags
    if agent_type is not None:
        data["agent"] = {"type": agent_type}
    data["sandbox"] = {"driver": driver}
    data["success_criteria"] = criteria

    _validate_or_fail(ResolvedTask, data)
    return data, task_id


def _build_experiment() -> tuple[dict[str, Any], str]:
    experiment_id = _prompt_non_empty("Experiment ID (kebab-case)", default="my-experiment")
    description = str(typer.prompt("Description", default="")).strip()
    repeats = _prompt_repeats()
    variants = _prompt_variants()

    data: dict[str, Any] = {"experiment_id": experiment_id}
    if description:
        data["description"] = description
    if repeats is not None:
        data["defaults"] = {"repeats": repeats}
    data["variants"] = variants

    _validate_or_fail(ExperimentDefinition, data)
    return data, experiment_id


def _prompt_agent_type() -> tuple[str | None, bool]:
    registered = registry()
    raw = str(typer.prompt("Agent type (blank to inherit from experiment)", default="")).strip()
    if not raw:
        return None, False
    harness_cls = registered.get(raw)
    if harness_cls is None:
        _fail(f"Unknown agent type {raw!r}. Installed kinds: {', '.join(sorted(registered))}.")
    return raw, harness_cls.config_model.agentless


def _prompt_criteria() -> list[dict[str, Any]]:
    criteria: list[dict[str, Any]] = []
    while True:
        criteria.append(_prompt_criterion())
        if not typer.confirm("Add another criterion?", default=False):
            return criteria


def _prompt_criterion() -> dict[str, Any]:
    kind = _CriterionKind(
        _prompt_choice(
            "Criterion type",
            tuple(member.value for member in _CriterionKind),
            default=_CriterionKind.FILE_EXISTS.value,
        )
    )
    if kind is _CriterionKind.FILE_EXISTS:
        path = _prompt_non_empty("File path")
        description = str(typer.prompt("Criterion description", default=f"{path} must exist")).strip()
        return {"type": kind.value, "path": path, "description": description}
    if kind is _CriterionKind.FILE_CONTAINS:
        path = _prompt_non_empty("File path")
        includes = _split_csv(str(typer.prompt("Required substrings (comma-separated)", default="")))
        description = str(typer.prompt("Criterion description", default=f"{path} contains required text")).strip()
        return {"type": kind.value, "path": path, "includes": includes, "description": description}
    command = _prompt_non_empty("Command")
    description = str(typer.prompt("Criterion description", default=f"{command} exits 0")).strip()
    return {"type": kind.value, "command": command, "description": description}


def _prompt_repeats() -> int | None:
    raw = str(typer.prompt("Repeats (optional integer >= 1, blank to inherit)", default="")).strip()
    if not raw:
        return None
    try:
        repeats = int(raw)
    except ValueError:
        _fail("Repeats must be an integer >= 1.")
    if repeats < 1:
        _fail("Repeats must be an integer >= 1.")
    return repeats


def _prompt_variants() -> list[dict[str, Any]]:
    variants: list[dict[str, Any]] = []
    while True:
        variant_id = _prompt_non_empty("Variant ID")
        description = str(typer.prompt("Variant description", default="")).strip()
        model = str(typer.prompt("Model override (optional, blank to inherit)", default="")).strip()
        variant: dict[str, Any] = {"variant_id": variant_id}
        if description:
            variant["description"] = description
        if model:
            variant["agent"] = {"model": model}
        variants.append(variant)
        if not typer.confirm("Add another variant?", default=False):
            return variants


def _prompt_choice(label: str, choices: tuple[str, ...], *, default: str) -> str:
    def parse(raw: str) -> str:
        value = raw.strip().lower()
        if value not in choices:
            raise typer.BadParameter(f"choose one of: {', '.join(choices)}")
        return value

    return str(typer.prompt(f"{label} ({', '.join(choices)})", default=default, value_proc=parse))


def _prompt_non_empty(label: str, *, default: str | None = None) -> str:
    value = str(typer.prompt(label) if default is None else typer.prompt(label, default=default)).strip()
    if not value:
        _fail(f"{label} must not be empty.")
    return value


def _split_csv(raw: str) -> list[str]:
    return [item for part in raw.split(",") if (item := part.strip())]


def _default_output(folder: str, identifier: str) -> Path:
    if (
        not identifier
        or identifier in {".", ".."}
        or "/" in identifier
        or "\\" in identifier
        or "\x00" in identifier
        or Path(identifier).name != identifier
    ):
        _fail(f"{identifier!r} cannot be used as a filename; pass --output to choose a path.")
    return Path(folder) / f"{identifier}.yaml"


def _refuse_unwritable_target(path: Path) -> None:
    if path.is_symlink() or path.exists():
        _fail(f"{path} already exists; refusing to overwrite.")
    if path.parent.exists() and not path.parent.is_dir():
        _fail(f"{path.parent} is not a directory.")


def _write_new_file(target: Path, text: str) -> None:
    nofollow = os.O_NOFOLLOW if sys.platform != "win32" else 0
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(target, os.O_CREAT | os.O_EXCL | os.O_WRONLY | nofollow, 0o644)  # noqa: R02 reason: user-authored YAML input, not a run-directory record docs/adr/0020-tests-ci-and-the-dev-loop.md#every-file-write-named-site
    except FileExistsError:
        _fail(f"{target} already exists; refusing to overwrite.")
    except OSError as exc:
        _fail(str(exc))
    opened = False
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            opened = True
            handle.write(text)
    except BaseException as exc:
        if not opened:
            with contextlib.suppress(OSError):
                os.close(fd)
        with contextlib.suppress(OSError):
            target.unlink()
        if isinstance(exc, OSError):
            _fail(str(exc))
        raise


def _validate_or_fail(model: type[ResolvedTask | ExperimentDefinition], data: dict[str, Any]) -> None:
    try:
        model.model_validate(data)
    except ValidationError as exc:
        _fail(first_message(exc))


def _fail(message: str) -> NoReturn:
    typer.echo(f"Error: {message}", err=True)
    raise typer.Exit(1)


__all__ = ["InitKind", "init"]
