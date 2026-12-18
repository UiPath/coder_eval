"""``coder-eval export --format harbor``: one resolved task entry, rendered as a Harbor task tree.

The layout::

    task.toml, instruction.md
    environment/Dockerfile              the task's image, its WORKDIR, then the install layer
    environment/coder-eval-wheels/      wheels the install layer prefers over PyPI
    environment/coder-eval-task/        task.yaml (no criteria), experiment.yaml, plugins/, templates/
    environment/docker-compose.yaml     only for sandbox.docker.extra_mounts
    tests/test.sh, tests/task.yaml, tests/reference/

Rendering is pure: it returns an `ExportTree` and `write.write_tree` puts it on disk. The
exported task is the host's resolved task, dumped with only the fields a layer set, so the
agent phase re-resolves it with the identity experiment to exactly what the host resolved.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any

import yaml

from coder_eval.env.docker_args import NEVER_FORWARDED, is_env_pattern, validate_extra_mount
from coder_eval.env.ignore import effective_ignore_patterns
from coder_eval.harness.registry import settings_models
from coder_eval.pipeline.grade import grade_material
from coder_eval.reports.harbor.paths import (
    FORWARDED_SETTINGS,
    HARBOR_SCHEMA_VERSION,
    TASK_CONTEXT_DIR,
    UV_IMAGE,
    WHEELS_DIR,
    identity_experiment,
)
from coder_eval.reports.harbor.portability import PortabilityIssue, UnknownCriterionTypeError, audit_criteria
from coder_eval.reports.templating import text_environment
from coder_eval.resolve.plugins import PluginStagingError, resolve_plugin_path
from coder_eval.schema.inputs.agent_config import kind_extra
from coder_eval.schema.inputs.container_paths import (
    AGENT_EXPERIMENT_YAML,
    AGENT_TASK_DIR,
    AGENT_TASK_YAML,
    CONTAINER_WORK_DIR,
)
from coder_eval.schema.inputs.sandbox import DockerDriverConfig
from coder_eval.schema.inputs.task import TaskDefinition
from coder_eval.schema.inputs.templates import TemplateDirSource
from coder_eval.schema.records.plan import TaskPlan
from coder_eval.schema.settings import environment_names


_ENV = PurePosixPath("environment")
_CONTEXT = _ENV / TASK_CONTEXT_DIR
_TESTS = PurePosixPath("tests")
_VCS_ONLY = frozenset({".git"})
_ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
EXPORT_MARKER = PurePosixPath("task.toml")
"""The file every export writes; a non-empty output directory without it is not an export."""
GENERATED = (_CONTEXT, _ENV / "docker-compose.yaml", _TESTS)
"""What a re-export replaces whole, so nothing an earlier export wrote survives; the wheels stay."""


class TaskNotExportableError(Exception):
    """The task cannot export to Harbor as specified: a structural refusal, not a criteria issue."""


class CriteriaNotExportableError(Exception):
    """The task's criteria include one or more that Harbor's verifier cannot grade."""

    def __init__(self, issues: list[PortabilityIssue]) -> None:
        self.issues = issues
        lines = "\n".join(
            f"  - {i.criterion_description!r} ({i.criterion_type}): {i.portability.value}" for i in issues
        )
        super().__init__(f"{len(issues)} criterion/criteria cannot export to Harbor:\n{lines}\nRemove them.")


@dataclass(frozen=True)
class TreeCopy:
    """A host directory copied into the export, without symlinks and without ``ignore`` matches."""

    source: Path
    ignore: frozenset[str]


@dataclass(frozen=True)
class ExportTree:
    """Everything one export writes, relative to its output directory."""

    files: Mapping[PurePosixPath, str]
    executable: frozenset[PurePosixPath] = frozenset()
    copies: Mapping[PurePosixPath, TreeCopy] = field(default_factory=dict[PurePosixPath, TreeCopy])
    warnings: tuple[str, ...] = ()


def render_export(task_plan: TaskPlan, *, version: str, environ: Mapping[str, str]) -> ExportTree:
    """The Harbor task tree for one plan entry. ``environ`` expands plugin and mount paths.

    Raises:
        TaskNotExportableError: the entry did not load, is not ``driver: docker``, runs a
            simulation, sets docker build arguments, names a plugin, template or reference that
            is not a directory, writes an unsafe value into a Dockerfile line, or passes through an
            env pattern or a name that is not an environment variable name.
        CriteriaNotExportableError: a criterion cannot grade inside Harbor's verifier.
    """
    task = task_plan.task
    if task is None:
        raise TaskNotExportableError(f"{task_plan.key.task_id} did not load: {task_plan.load_error}")
    try:
        issues = audit_criteria(task.success_criteria)
    except UnknownCriterionTypeError as exc:
        raise TaskNotExportableError(str(exc)) from exc
    if issues:
        raise CriteriaNotExportableError(issues)
    _refuse(task)
    warnings = _unhonored(task)
    copies: dict[PurePosixPath, TreeCopy] = {}
    dumped = _portable_dump(task, copies, warnings, environ=environ)
    files = {
        _CONTEXT / PurePosixPath(AGENT_TASK_YAML).name: _yaml(_agent_phase(dumped)),
        _CONTEXT / PurePosixPath(AGENT_EXPERIMENT_YAML).name: _yaml(identity_experiment()),
        _ENV / "Dockerfile": _dockerfile(task, version, warnings),
        _ENV / WHEELS_DIR / "README.md": _WHEELS_README,
        PurePosixPath("instruction.md"): _render("instruction.md.j2", task_context_dir=TASK_CONTEXT_DIR),
        _TESTS / "task.yaml": _yaml(_verifier(dumped, has_reference=task.reference is not None)),
        _TESTS / "test.sh": _render("test.sh.j2"),
        EXPORT_MARKER: _task_toml(task),
    }
    if task.sandbox.docker.extra_mounts:
        files[_ENV / "docker-compose.yaml"] = _compose(task, environ)
        warnings.append(
            "environment/docker-compose.yaml bind-mounts sandbox.docker.extra_mounts from this machine's "
            + "host paths: unlike the rest of the export, it is not portable to another machine."
        )
    reference = grade_material(task_plan).reference_dir
    if reference is not None:
        if not reference.is_dir():
            raise TaskNotExportableError(f"Task {task.task_id!r}'s reference {reference} is not a directory")
        copies[_TESTS / "reference"] = TreeCopy(reference, _VCS_ONLY)
    return ExportTree(files=files, executable=frozenset({_TESTS / "test.sh"}), copies=copies, warnings=tuple(warnings))


def _refuse(task: TaskDefinition) -> None:
    """What the export cannot honor, refused before anything renders."""
    if task.sandbox.driver != "docker":
        raise TaskNotExportableError(
            f"Task {task.task_id!r} uses sandbox.driver={task.sandbox.driver!r}; Harbor builds a container per "
            + "task, so only a `driver: docker` task exports."
        )
    if task.simulated:
        raise TaskNotExportableError(
            f"Task {task.task_id!r} has an enabled simulation: its dialog loop has no Harbor equivalent."
        )
    build = task.sandbox.docker.build
    if build.args or build.secrets or build.extra_args:
        raise TaskNotExportableError(
            f"Task {task.task_id!r} sets sandbox.docker.build args, secrets or extra_args; Harbor builds "
            + "environment/Dockerfile with none of them."
        )


def _unhonored(task: TaskDefinition) -> list[str]:
    """Settings a Harbor trial does not apply, named so the export does not drop them silently."""
    docker, limits = task.sandbox.docker, task.sandbox.limits
    dropped = [
        name
        for name, set_ in (
            ("limits.max_pids", limits.max_pids is not None),
            ("limits.max_disk_mb", limits.max_disk_mb is not None),
            ("docker.grade_isolation: fresh", docker.grade_isolation == "fresh"),
            ("docker.integrity: true", docker.integrity),
            (f"docker.user: {docker.user}", docker.user != DockerDriverConfig.model_fields["user"].default),
        )
        if set_
    ]
    return [f"Harbor does not apply sandbox.{name}; the export drops it." for name in dropped]


def _portable_dump(
    task: TaskDefinition, copies: dict[PurePosixPath, TreeCopy], warnings: list[str], *, environ: Mapping[str, str]
) -> dict[str, Any]:
    """The task as a layer set it, less the expander's ``suite_id`` and ``row_id``, with each plugin and template
    directory moved to its baked-in path."""
    dumped = task.model_dump(mode="json", exclude_unset=True, exclude={"suite_id", "row_id"})
    plugins = task.agent.plugins if task.agent is not None else None
    if plugins:
        rewritten: list[dict[str, str]] = []
        for index, plugin in enumerate(plugins):
            try:
                source = resolve_plugin_path(plugin["path"], environ=environ)
            except PluginStagingError as exc:
                raise TaskNotExportableError(f"agent.plugins[{index}]: {exc}") from exc
            baked = f"plugins/{index}/{source.name}"
            copies[_CONTEXT / baked] = TreeCopy(source, _VCS_ONLY)
            rewritten.append({"type": plugin["type"], "path": f"{AGENT_TASK_DIR}/{baked}"})
        dumped.setdefault("agent", {})["plugins"] = rewritten
    sources = task.sandbox.template_sources
    if sources:
        patterns = effective_ignore_patterns(task.sandbox.ignore_patterns)
        entries: list[dict[str, Any]] = []
        for index, source in enumerate(sources):
            entry = source.model_dump(mode="json", exclude_unset=True) | {"type": source.type}
            if isinstance(source, TemplateDirSource):
                if not Path(source.path).is_dir():
                    raise TaskNotExportableError(f"template_sources[{index}].path {source.path} is not a directory")
                copies[_CONTEXT / "templates" / str(index)] = TreeCopy(Path(source.path), patterns)
                entry["path"] = f"{AGENT_TASK_DIR}/templates/{index}"
            else:
                warnings.append(
                    f"template_sources[{index}] ({type(source).__name__}) is not a directory source: carried over "
                    + "unchanged, and resolved inside the container."
                )
            entries.append(entry)
        dumped.setdefault("sandbox", {})["template_sources"] = entries
    sandbox = dumped.setdefault("sandbox", {})
    sandbox["driver"] = "tempdir"
    sandbox.pop("docker", None)
    return dumped


def _agent_phase(dumped: dict[str, Any]) -> dict[str, Any]:
    """What ``CoderEvalAgent`` executes: no criteria and no reference ever enter the image."""
    phase = {key: value for key, value in dumped.items() if key != "reference"}
    phase["success_criteria"] = []
    return phase


def _verifier(dumped: dict[str, Any], *, has_reference: bool) -> dict[str, Any]:
    """What ``test.sh`` grades: ``evaluate --in-place`` runs neither ``pre_run`` nor ``post_run``."""
    verifier = {key: value for key, value in dumped.items() if key not in {"pre_run", "post_run", "reference"}}
    if has_reference:
        verifier["reference"] = {"directory": "reference"}
    return verifier


def _dockerfile(task: TaskDefinition, version: str, warnings: list[str]) -> str:
    """The task's image, the working directory rule, then the install layer."""
    docker = task.sandbox.docker
    if docker.dockerfile_path is not None:
        source = Path(docker.dockerfile_path)
        try:
            base = source.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise TaskNotExportableError(f"sandbox.docker.dockerfile_path {source} cannot be read: {exc}") from exc
        context = [path for path in source.parent.iterdir() if path != source]
        if context:
            warnings.append(
                f"{source.parent} holds {len(context)} other file(s) beside the Dockerfile (its build context); "
                + "they are not copied, so a COPY of them fails the image build."
            )
    else:
        _refuse_unsafe("sandbox.docker.image", docker.image)
        base = f"FROM {docker.image}\n"
    lines = [base.rstrip("\n")]
    if lines[0].endswith("\\"):
        raise TaskNotExportableError("the task Dockerfile ends in a line continuation; the export appends lines")
    if docker.working_dir is None:
        lines.append(f"WORKDIR {CONTAINER_WORK_DIR}")
    elif docker.working_dir == "auto":
        warnings.append(
            "sandbox.docker.working_dir is 'auto': the export writes no WORKDIR, so both phases run in the "
            + "image's own. A Harbor trial has no /root fallback; an image that sets no WORKDIR runs in /."
        )
    else:
        _refuse_unsafe("sandbox.docker.working_dir", docker.working_dir)
        lines.append(f"WORKDIR {docker.working_dir}")
    wanted = {extra for c in task.success_criteria if (extra := c.extra) is not None}
    kind = task.agent.type if task.agent is not None else None
    if kind is not None and (kind_wanted := kind_extra(kind)) is not None:
        wanted.add(kind_wanted)
    extras = f"[{','.join(sorted(wanted))}]" if wanted else ""
    layer = _render(
        "install_layer.j2",
        uv_image=UV_IMAGE,
        wheels_dir=WHEELS_DIR,
        spec=f"coder-eval{extras}=={version}",
        task_context_dir=TASK_CONTEXT_DIR,
        agent_task_dir=AGENT_TASK_DIR,
        user=_last_user(base),
    )
    return "\n".join(lines) + "\n" + layer


def _refuse_unsafe(field_name: str, value: str) -> None:
    """A value written into a Dockerfile line: a control character starts a new instruction, a
    ``$`` is expanded by the builder, and a trailing ``\\`` joins the next line."""
    if any(ord(char) < 0x20 or ord(char) == 0x7F for char in value) or "$" in value or value.endswith("\\"):
        raise TaskNotExportableError(
            f"{field_name} {value!r} holds a control character, a `$` or a trailing `\\`; it is written into "
            + "a Dockerfile line"
        )


def _last_user(dockerfile: str) -> str | None:
    """The task Dockerfile's last ``USER``, when it is not root: the install layer runs as root and restores it."""
    users = [
        line.split(None, 1)[1].strip() for line in dockerfile.splitlines() if line.strip().upper().startswith("USER ")
    ]
    return users[-1] if users and users[-1] not in {"root", "0", "0:0"} else None


def _task_toml(task: TaskDefinition) -> str:
    docker, limits = task.sandbox.docker, task.sandbox.limits
    names = set(docker.env_passthrough) | set(docker.env_passthrough_extra) | set(FORWARDED_SETTINGS)
    names |= _harness_settings_names(task)
    if patterns := sorted(name for name in names if is_env_pattern(name)):
        raise TaskNotExportableError(
            f"env passthrough pattern(s) {patterns} cannot be exported: Harbor's task.toml takes exact names; "
            + "list the names instead"
        )
    if unsafe := sorted(name for name in names if not _ENV_NAME.fullmatch(name)):
        raise TaskNotExportableError(f"env passthrough name(s) {unsafe} are not environment variable names")
    timeout = task.run_limits.task_timeout if task.run_limits is not None else None
    return _render(
        "task.toml.j2",
        schema_version=HARBOR_SCHEMA_VERSION,
        name=f"coder-eval/{task.task_id}",
        description=task.description,
        keywords=list(task.tags),
        memory_mb=limits.max_memory_mb,
        cpus=max(1, round(limits.max_cpus)) if limits.max_cpus is not None else None,
        network_mode="no-network" if docker.network == "none" else "public",
        env_names=sorted(names - NEVER_FORWARDED),
        timeout_sec=float(timeout) if timeout is not None else None,
    )


def _harness_settings_names(task: TaskDefinition) -> set[str]:
    """The variables the agent kind's own settings read: coder-eval reads them inside the Harbor container."""
    kind = task.agent.type if task.agent is not None else None
    model = settings_models().get(kind) if kind is not None else None
    if model is None:
        return set()
    return {env_name for name, field in model.model_fields.items() for env_name in environment_names(name, field)}


def _compose(task: TaskDefinition, environ: Mapping[str, str]) -> str:
    try:
        volumes = [validate_extra_mount(mount, environ=environ).volume for mount in task.sandbox.docker.extra_mounts]
    except ValueError as exc:
        raise TaskNotExportableError(str(exc)) from exc
    return _yaml({"services": {"main": {"volumes": volumes}}})


def _render(template: str, **values: Any) -> str:
    return text_environment().get_template(f"harbor/{template}").render(**values)


def _yaml(payload: Mapping[str, Any]) -> str:
    return yaml.safe_dump(dict(payload), sort_keys=False, allow_unicode=True)


_WHEELS_README = (
    "Drop coder-eval wheels here to install a build that is not on PyPI: "
    + "uv build --all-packages --wheel -o <this directory>\n"
)
