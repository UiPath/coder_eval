"""``coder-eval init``: create a task or experiment YAML file through interactive prompts."""

from __future__ import annotations

import os
import re
import shlex
import subprocess
from collections.abc import Callable
from enum import StrEnum
from pathlib import Path, PurePath
from typing import Annotated, Any

import typer
import yaml
from pydantic import ValidationError

from coder_eval.cli.console import fail, first_message
from coder_eval.cli.options import SandboxDriver
from coder_eval.harness.registry import registry
from coder_eval.pipeline.run_layout import RunStoreError, refuse_task_id, refuse_variant_id, write_text_atomic
from coder_eval.resolve.layers import MAX_REPEATS
from coder_eval.schema.inputs.experiment import ExperimentDefinition
from coder_eval.schema.inputs.plugin_layout import is_path_segment
from coder_eval.schema.inputs.task import ResolvedTask, TaskDefinition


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

    Refuses to overwrite an existing file or target symlink, and validates the result against the
    schema and run-store ID rules before writing.
    """
    if output is not None:
        _refuse_unwritable_target(output)

    selected = kind or _prompt_choice("What do you want to create?", InitKind.TASK)
    if selected is InitKind.TASK:
        data, identifier = _build_task()
        target = output if output is not None else _default_output("tasks", identifier)
        next_step = f"coder-eval plan {_quote_cli_path(target)}"
    else:
        data, identifier = _build_experiment()
        target = output if output is not None else _default_output("experiments", identifier)
        next_step = f"coder-eval plan <task.yaml> -e {_quote_cli_path(target)}"

    _write_new_file(target, yaml.safe_dump(data, sort_keys=False, allow_unicode=True))
    typer.echo(f"Created {target}")
    typer.echo(f"Next step: {next_step}")


def _build_task() -> tuple[dict[str, Any], str]:
    task_id = _prompt_non_empty("Task ID", default="my_task")
    _check_id(refuse_task_id, task_id)
    description = str(typer.prompt("Description", default="")).strip()
    agent_type, agentless = _prompt_agent_type()
    initial_prompt = _prompt_initial_prompt(agent_type=agent_type, agentless=agentless)
    tags = _split_csv(str(typer.prompt("Tags (comma-separated, kebab-case, optional)", default="")))
    driver = _prompt_sandbox_driver()
    criteria = _prompt_criteria()

    data: dict[str, Any] = {"task_id": task_id, "description": description}
    if initial_prompt is not None:
        data["initial_prompt"] = initial_prompt
    if tags:
        data["tags"] = tags
    if agent_type is not None:
        data["agent"] = {"type": agent_type}
    if driver is not None:
        data["sandbox"] = {"driver": driver.value}
    data["success_criteria"] = criteria

    model = TaskDefinition if agent_type is None else ResolvedTask
    _validate_or_fail(model, data)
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
        fail(f"Unknown agent type {raw!r}. Installed kinds: {', '.join(sorted(registered))}.")
    return raw, harness_cls.config_model.agentless


def _prompt_initial_prompt(*, agent_type: str | None, agentless: bool) -> str | None:
    if agentless:
        return None
    if agent_type is None:
        raw = str(typer.prompt("Initial prompt (one line, blank to inherit)", default="", show_default=False)).strip()
        return raw or None
    return _prompt_non_empty("Initial prompt (one line)")


def _prompt_sandbox_driver() -> SandboxDriver | None:
    choices = tuple(member.value for member in SandboxDriver)

    def parse(raw: str) -> str:
        value = raw.strip().lower()
        if value and value not in choices:
            raise typer.BadParameter(f"choose one of: {', '.join(choices)} (or leave blank)")
        return value

    selected = str(
        typer.prompt(
            f"Sandbox driver ({', '.join(choices)}; blank to inherit)",
            default="",
            show_default=False,
            value_proc=parse,
        )
    )
    return SandboxDriver(selected) if selected else None


def _prompt_criteria() -> list[dict[str, Any]]:
    criteria: list[dict[str, Any]] = []
    while True:
        criteria.append(_prompt_criterion())
        if not typer.confirm("Add another criterion?", default=False):
            return criteria


def _prompt_criterion() -> dict[str, Any]:
    kind = _prompt_choice("Criterion type", _CriterionKind.FILE_EXISTS)
    if kind is _CriterionKind.FILE_EXISTS:
        path = _prompt_non_empty("File path")
        description = str(typer.prompt("Criterion description", default=f"{path} must exist")).strip()
        return {"type": kind.value, "path": path, "description": description}
    if kind is _CriterionKind.FILE_CONTAINS:
        path = _prompt_non_empty("File path")
        includes = _prompt_includes()
        description = str(typer.prompt("Criterion description", default=f"{path} contains required text")).strip()
        return {"type": kind.value, "path": path, "includes": includes, "description": description}
    command = _prompt_non_empty("Command")
    description = str(typer.prompt("Criterion description", default=f"{command} exits 0")).strip()
    return {"type": kind.value, "command": command, "description": description}


def _prompt_includes() -> list[str]:
    includes: list[str] = []
    while True:
        item = str(typer.prompt("Required substring (blank to finish)", default="", show_default=False))
        if not item.strip():
            return includes
        includes.append(item)


def _prompt_repeats() -> int | None:
    raw = str(typer.prompt(f"Repeats (optional integer 1-{MAX_REPEATS}, blank to inherit)", default="")).strip()
    if not raw:
        return None
    try:
        repeats = int(raw)
    except ValueError:
        fail(f"Repeats must be an integer from 1 to {MAX_REPEATS}.")
    if not 1 <= repeats <= MAX_REPEATS:
        fail(f"Repeats must be an integer from 1 to {MAX_REPEATS}.")
    return repeats


def _prompt_variants() -> list[dict[str, Any]]:
    variants: list[dict[str, Any]] = []
    while True:
        variant_id = _prompt_non_empty("Variant ID")
        _check_id(refuse_variant_id, variant_id)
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


def _prompt_choice[E: StrEnum](label: str, default: E) -> E:
    enum_cls = type(default)
    choices = tuple(member.value for member in enum_cls)

    def parse(raw: str) -> str:
        value = raw.strip().lower()
        if value not in choices:
            raise typer.BadParameter(f"choose one of: {', '.join(choices)}")
        return value

    return enum_cls(typer.prompt(f"{label} ({', '.join(choices)})", default=default.value, value_proc=parse))


def _prompt_non_empty(label: str, *, default: str | None = None) -> str:
    value = str(typer.prompt(label, default=default)).strip()
    if not value:
        fail(f"{label} must not be empty.")
    return value


def _split_csv(raw: str) -> list[str]:
    return [item for part in raw.split(",") if (item := part.strip())]


def _check_id(validator: Callable[[str], None], identifier: str) -> None:
    try:
        validator(identifier)
    except RunStoreError as exc:
        fail(str(exc))


def _default_output(folder: str, identifier: str) -> Path:
    if not is_path_segment(identifier):
        fail(f"{identifier!r} cannot be used as a single filename; pass --output to choose a path.")
    return Path(folder) / f"{identifier}.yaml"


def _refuse_unwritable_target(path: Path) -> None:
    try:
        if path.is_symlink():
            fail(f"{path} already exists; refusing to overwrite.")
        if path.is_dir():
            fail(f"{path} is a directory; pass a YAML file path.")
        if path.exists():
            fail(f"{path} already exists; refusing to overwrite.")
        for parent in path.parents:
            if parent.exists():
                if not parent.is_dir():
                    fail(f"{parent} is not a directory.")
                break
    except OSError as exc:
        fail(str(exc))


def _write_new_file(target: Path, text: str) -> None:
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        fail(str(exc))
    try:
        write_text_atomic(target, text, exclusive=True)
    except FileExistsError:
        fail(f"{target} already exists; refusing to overwrite.")
    except OSError as exc:
        fail(str(exc))


def _validate_or_fail(model: type[TaskDefinition | ExperimentDefinition], data: dict[str, Any]) -> None:
    try:
        model.model_validate(data)
    except ValidationError as exc:
        fail(first_message(exc))


_WINDOWS_SHELL_CHARS = frozenset("&|<>^()%!;,{}'`#@\r\n")


def _quote_cli_path(path: PurePath) -> str:
    text = str(path)
    if os.name == "nt":
        quoted = subprocess.list2cmdline([text])
        if not quoted.startswith('"') and any(ch in _WINDOWS_SHELL_CHARS for ch in text):
            escaped = re.sub(r"(\\+)$", r"\1\1", quoted)
            return f'"{escaped}"'
        return quoted
    return shlex.quote(text)


__all__ = ["InitKind", "init"]
