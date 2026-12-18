"""Reading a task or an experiment YAML, and resolving every path it names.

Every path a YAML file carries — templates, a Dockerfile — is resolved against the file's own
directory here, before any layer merges. ``$VAR`` expansion reads the mapping the caller passes,
never ``os.environ``.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from importlib.resources import files
from pathlib import Path
from typing import Any, Final

import yaml
from pydantic import TypeAdapter, ValidationError

from coder_eval.resolve.contract import TaskDefinitionError
from coder_eval.resolve.paths import AuthoredPathError, authored_path
from coder_eval.schema.inputs.experiment import ExperimentDefinition, ExperimentLayer
from coder_eval.schema.inputs.sandbox import SandboxConfig
from coder_eval.schema.inputs.task import TaskDefinition
from coder_eval.schema.inputs.templates import TemplateDirSource, TemplateSource


_TAG_LIST: TypeAdapter[list[str]] = TypeAdapter(list[str])

LOAD_FAILURES = (OSError, ValueError, yaml.YAMLError)
"""What refuses a task file at load, before any variant: every ``TaskResolutionError`` (a
``ValueError``), an unreadable path, a YAML syntax error or a YAML value that cannot be built, and
a dataset that could not be read or expanded (a missing or bad JSONL file, a bad row id, a row
that fails re-validation). The raw authored reads return ``None`` for the same failures."""

LEGACY_TASK_KEYS: Final[tuple[str, ...]] = ("max_iterations", "llm_reviewer")
"""Top-level keys an older coder-eval accepted and ignored. The loader sets them aside; `plan`
refuses them only under `--strict`.
"""


def legacy_key_reason(key: str) -> str:
    """Why a legacy key has no effect: the one text for the warning and the `--strict` refusal."""
    return f"{key} is not a task field and has no effect."


def repo_root() -> Path:
    """The source checkout's root, as the package computes it."""
    return Path(__file__).resolve().parents[3]


def default_experiment_path() -> Path:
    """``experiments/default.yaml`` in the source checkout when it exists, else the copy the wheel
    ships as ``coder_eval/resolve/default_experiment.yaml``.

    A function, not a constant: a constant would read the filesystem at import.
    """
    checkout = repo_root() / "experiments" / "default.yaml"
    if checkout.is_file():
        return checkout
    return Path(str(files("coder_eval.resolve") / "default_experiment.yaml"))


@dataclass(frozen=True)
class LoadedTask:
    """One task YAML as read: the parsed model, the raw text, and the mapping before resolution.

    ``authored`` keeps every key the file sets, including the ``LEGACY_TASK_KEYS`` that ``task``
    was validated without.
    """

    task: TaskDefinition
    source_yaml: str
    authored: dict[str, Any]


def load_task(task_file: Path, *, environ: Mapping[str, str]) -> LoadedTask:
    """Read one task YAML and resolve every path it names against its own directory.

    Args:
        task_file: Path to the task YAML file.
        environ: The mapping ``$VAR`` references expand from.

    Returns:
        The parsed task, its raw YAML text, and the authored mapping.

    Raises:
        FileNotFoundError: The file does not exist.
        TaskDefinitionError: The document is not a task mapping, it sets ``suite_id`` or ``row_id``,
            it fails its schema, it names a file it does not have, or a template path names an
            undefined environment variable.
        ValueError: The path is a directory.
        yaml.YAMLError: The file is not valid YAML.
    """
    if not task_file.exists():
        raise FileNotFoundError(f"Task file not found: {task_file}")

    if task_file.is_dir():
        msg = (
            f"Expected a YAML task file but got a directory: {task_file}\n"
            f"Hint: use a glob pattern like '{task_file}/*.yaml' to select task files."
        )
        raise ValueError(msg)

    raw_yaml = task_file.read_text(encoding="utf-8")
    task_data = yaml.safe_load(raw_yaml)
    _refuse_unnamed_keys(task_data, task_file, kind="task", error=TaskDefinitionError)
    reserved = sorted(key for key in ("suite_id", "row_id") if key in task_data)
    if reserved:
        raise TaskDefinitionError(
            f"Invalid task definition: {task_file} sets {', '.join(reserved)}; "
            + "only the dataset expander sets them (declare a dataset: block instead)"
        )

    try:
        task = TaskDefinition(**{key: value for key, value in task_data.items() if key not in LEGACY_TASK_KEYS})
        task = resolve_template_paths(task, task_file.parent, environ=environ)
        task = resolve_dockerfile_path(task, task_file.parent, environ=environ)
        return LoadedTask(task=task, source_yaml=raw_yaml, authored=dict(task_data))
    except TaskDefinitionError:
        raise
    except (ValidationError, OSError, ValueError) as e:
        raise TaskDefinitionError(f"Invalid task definition: {e}") from e


def _refuse_unnamed_keys(data: object, path: Path, *, kind: str, error: type[Exception]) -> None:
    """Refuse a YAML document that is not a mapping, or a mapping with a top-level key that is not a string.

    YAML 1.1 reads an unquoted `on:`, `no:` or `2024:` as a bool or an int, and building the model
    from such a key raises `TypeError: keywords must be strings`, which no load refusal catches.

    Raises:
        Exception: as ``error``, with a message that names ``kind``, ``path`` and the problem.
    """
    if not isinstance(data, dict):
        found = "nothing" if data is None else type(data).__name__
        raise error(f"Invalid {kind} definition: {path} holds {found}, not a mapping")
    unnamed = sorted(f"{key!r}" for key in data if not isinstance(key, str))
    if unnamed:
        raise error(
            f"Invalid {kind} definition: {path} has non-string top-level key(s) {', '.join(unnamed)}. "
            + "Quote them — YAML reads an unquoted `on`, `no` or `2024` as a bool or an int."
        )


def authored_tags(task_file: Path) -> frozenset[str] | None:
    """The ``tags`` the file itself declares, an empty set when it declares none.

    The value is validated as ``TaskDefinition.tags`` validates it, so a YAML sequence and a
    YAML ``!!set`` are both read.

    Returns:
        The tags, or ``None`` when the file cannot be read, is not a YAML mapping, or its
        ``tags`` is a value that ``TaskDefinition`` refuses.
    """
    data = _authored_mapping(task_file)
    if data is None:
        return None
    try:
        return frozenset(TaskDefinition.validate_tags(_TAG_LIST.validate_python(data.get("tags", []))))
    except ValueError:
        return None


def authored_task_id(task_file: Path) -> str | None:
    """The ``task_id`` the file itself declares, before any validation.

    Returns:
        The id, or ``None`` when the file cannot be read, is not a YAML mapping, or its
        ``task_id`` is not a non-empty string.
    """
    data = _authored_mapping(task_file)
    task_id = data.get("task_id") if data is not None else None
    return task_id if isinstance(task_id, str) and task_id else None


def _authored_mapping(task_file: Path) -> dict[str, Any] | None:
    """The file's top-level YAML mapping, or ``None`` when it cannot be read or is not a mapping."""
    try:
        data = yaml.safe_load(task_file.read_text(encoding="utf-8"))
    except LOAD_FAILURES:
        return None
    return data if isinstance(data, dict) else None


def resolve_template_source_paths(
    sources: Sequence[TemplateSource], base_dir: Path, *, environ: Mapping[str, str]
) -> None:
    """Resolve every ``TemplateDirSource.path`` to an absolute path, in place.

    An undefined ``$VAR`` raises rather than deferring: a template directory is load-bearing
    config, and an unresolved variable would otherwise surface as a cryptic "Template directory
    not found" at sandbox setup, far from the mistake. Only environment variables expand here;
    a ``${row.X}`` is a dataset reference and is left alone.

    Args:
        sources: The template sources; entries other than a directory source are skipped.
        base_dir: The directory a relative path resolves against.
        environ: The mapping ``$VAR`` references expand from.

    Raises:
        TaskDefinitionError: A path references an undefined environment variable.
    """
    for source in sources:
        if not isinstance(source, TemplateDirSource):
            continue
        try:
            resolved = authored_path(
                source.path, base=base_dir, environ=environ, field="sandbox.template_sources path", must_be=None
            )
        except AuthoredPathError as e:
            raise TaskDefinitionError(str(e)) from e
        source.path = str(resolved)


def resolve_template_paths(task: TaskDefinition, base_dir: Path, *, environ: Mapping[str, str]) -> TaskDefinition:
    """Resolve the task's template directory paths to absolute, in place.

    Raises:
        TaskDefinitionError: A path references an undefined environment variable.
    """
    if task.sandbox.template_sources:
        try:
            resolve_template_source_paths(task.sandbox.template_sources, base_dir, environ=environ)
        except TaskDefinitionError as e:
            raise TaskDefinitionError(f"Invalid task definition: {e}") from e
    return task


def resolve_dockerfile_path(task: TaskDefinition, base_dir: Path, *, environ: Mapping[str, str]) -> TaskDefinition:
    """Resolve ``sandbox.docker.dockerfile_path`` to an absolute path, in place.

    Runs whatever the configured driver is, so the path stays stable if a later layer flips the
    driver to ``docker``. A missing Dockerfile is a config error surfaced here rather than as an
    opaque ``docker build`` failure.

    Args:
        task: The task, possibly carrying a relative ``dockerfile_path``.
        base_dir: The directory a relative path resolves against.
        environ: The mapping ``$VAR`` references expand from.

    Returns:
        The same task, with an absolute ``dockerfile_path``.

    Raises:
        FileNotFoundError: The resolved Dockerfile does not exist.
    """
    _resolve_dockerfile(task.sandbox, base_dir, environ=environ)
    return task


def _resolve_dockerfile(sandbox: SandboxConfig, base_dir: Path, *, environ: Mapping[str, str]) -> None:
    """Make ``sandbox.docker.dockerfile_path`` absolute against ``base_dir``, in place.

    Raises:
        FileNotFoundError: The resolved Dockerfile does not exist.
    """
    docker_cfg = sandbox.docker
    if docker_cfg.dockerfile_path is None:
        return
    try:
        dockerfile = authored_path(
            docker_cfg.dockerfile_path,
            base=base_dir,
            environ=environ,
            field="sandbox.docker.dockerfile_path",
            must_be="file",
        )
    except AuthoredPathError as e:
        raise FileNotFoundError(f"Dockerfile not found: {e}") from e
    docker_cfg.dockerfile_path = str(dockerfile)


def _resolve_experiment_paths(experiment: ExperimentDefinition, base_dir: Path, *, environ: Mapping[str, str]) -> None:
    """Resolve the template paths and the Dockerfile of the defaults and of every variant, in place.

    Raises:
        FileNotFoundError: A layer's Dockerfile does not exist.
        TaskDefinitionError: A template path references an undefined environment variable.
    """
    layers: list[ExperimentLayer] = [*([experiment.defaults] if experiment.defaults else []), *experiment.variants]
    for layer in layers:
        if layer.template_sources:
            resolve_template_source_paths(layer.template_sources, base_dir, environ=environ)
        if layer.sandbox is not None:
            _resolve_dockerfile(layer.sandbox, base_dir, environ=environ)


def load_experiment(experiment_file: Path, *, environ: Mapping[str, str]) -> ExperimentDefinition:
    """Read one experiment YAML and resolve the template paths and Dockerfiles it names.

    Args:
        experiment_file: Path to the experiment YAML file.
        environ: The mapping ``$VAR`` references expand from.

    Returns:
        The parsed experiment.

    Raises:
        FileNotFoundError: The file does not exist.
        ValueError: The definition, one of its template paths or a Dockerfile it names is invalid.
        yaml.YAMLError: The file is not valid YAML.
    """
    if not experiment_file.exists():
        raise FileNotFoundError(f"Experiment file not found: {experiment_file}")

    data = yaml.safe_load(experiment_file.read_text(encoding="utf-8"))
    _refuse_unnamed_keys(data, experiment_file, kind="experiment", error=ValueError)

    try:
        exp = ExperimentDefinition(**data)
        _resolve_experiment_paths(exp, experiment_file.parent, environ=environ)
        return exp
    except (ValidationError, OSError, ValueError) as e:
        raise ValueError(f"Invalid experiment definition: {e}") from e


def load_experiments(
    experiment: Path | None, *, environ: Mapping[str, str]
) -> tuple[ExperimentDefinition, ExperimentDefinition]:
    """Load the named experiment and the baseline it merges over.

    The default file is its own baseline. A custom file uses the default when that exists, and
    otherwise falls back to itself, so a checkout without the default still resolves.

    Args:
        experiment: The experiment YAML, or ``None`` for the default.
        environ: The mapping ``$VAR`` references expand from.

    Returns:
        ``(experiment, default_experiment)``.

    Raises:
        FileNotFoundError: A named file does not exist.
        ValueError: A definition is invalid.
        yaml.YAMLError: A file is not valid YAML.
    """
    default_path = default_experiment_path()
    experiment_file = experiment.resolve() if experiment is not None else default_path
    exp = load_experiment(experiment_file, environ=environ)
    if experiment_file == default_path or not default_path.exists():
        return exp, exp
    return exp, load_experiment(default_path, environ=environ)
