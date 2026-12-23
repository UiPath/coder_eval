"""Where a task's grading material lives on the host, and the plan refusals that keep it out of the
agent's image and workspace (arch#two-environments-per-task)."""

from __future__ import annotations

from pathlib import Path

from coder_eval.env.docker_image import build_context
from coder_eval.resolve.contract import TaskResolutionError
from coder_eval.schema.inputs.container_paths import REFERENCE_DIR_TOKEN, resolve_host_path
from coder_eval.schema.inputs.criteria import (
    AgentJudgeCriterion,
    JsonCheckCriterion,
    LLMJudgeCriterion,
    ReferenceComparisonCriterion,
)
from coder_eval.schema.inputs.criteria.base import BaseSuccessCriterion
from coder_eval.schema.inputs.dataset import Dataset
from coder_eval.schema.inputs.task import TaskDefinition
from coder_eval.schema.inputs.templates import TemplateDirSource


def overlaps(one: Path, other: Path) -> bool:
    return one == other or one in other.parents or other in one.parents


def grading_paths(task: TaskDefinition, *, task_dir: Path, dataset: Dataset | None = None) -> tuple[Path, ...]:
    """The host paths that hold grading material: the task directory, the reference directory,
    the dataset files, every host path a criterion's path field names with ``$REFERENCE_DIR`` and
    every reference_comparison ``reference_file``, resolved as the grader resolves them (a ``..``
    target counts).

    Expansion clears ``task.dataset``, so a caller with an expanded task passes the file's own
    ``dataset``.
    """
    reference_dir = task.reference.under(task_dir) if task.reference is not None else None
    paths = [task_dir]
    if reference_dir is not None:
        paths.append(reference_dir)
    rows = dataset if dataset is not None else task.dataset
    if rows is not None:
        paths += [task_dir / path for path in rows.paths or ()]
    for criterion in task.success_criteria:
        for entry in _host_path_fields(criterion):
            if (found := resolve_host_path(entry, reference_dir)) is not None:
                paths.append(found)
    return tuple(paths)


def _host_path_fields(criterion: BaseSuccessCriterion) -> tuple[str, ...]:
    """The path fields a criterion reads from the host: a json_check schema, a judge's files and a
    reference_comparison ``reference_file`` (as its ``$REFERENCE_DIR`` path).

    A ``$REFERENCE_DIR`` script that a command runs does not count: the corpus stages its
    evaluation runner as a template on purpose.
    """
    match criterion:
        case JsonCheckCriterion(json_schema=str() as schema):
            return (schema,)
        case LLMJudgeCriterion() | AgentJudgeCriterion():
            return tuple(criterion.files)
        case ReferenceComparisonCriterion(reference_file=reference_file):
            return (f"{REFERENCE_DIR_TOKEN}/{reference_file}",)
        case _:
            return ()


def validate_build_and_template_sources(
    task: TaskDefinition, *, task_dir: Path, dataset: Dataset | None = None
) -> None:
    """Refuse a docker build context or a template directory that holds the grading material.

    The narrow rule (ADR 0014#build-context-template-material). A build context (docker only) is
    refused when it holds the task directory, or is, holds or sits inside another `grading_paths`
    entry; one inside the task directory passes. A template (every driver) is refused when it is
    the task directory, strictly holds the reference, or holds a grading path that is neither the
    task directory nor inside a reference that neither is nor holds the task directory. ``dataset``
    is the file's own, as for `grading_paths`.

    Raises:
        TaskResolutionError: the first build context or template that holds the material; the
            message names the field, its index and the grading path.
    """
    guarded = [path.resolve() for path in grading_paths(task, task_dir=task_dir, dataset=dataset)]
    tdir = task_dir.resolve()
    reference = task.reference.under(task_dir).resolve() if task.reference is not None else None
    dockerfile = task.sandbox.docker.dockerfile_path
    if task.sandbox.driver == "docker" and dockerfile is not None:
        context = build_context(dockerfile)
        held = (
            tdir
            if tdir.is_relative_to(context)
            else next((g for g in guarded if g != tdir and overlaps(context, g)), None)
        )
        if held is not None:
            raise TaskResolutionError(
                f"sandbox.docker.dockerfile_path {dockerfile!r}: its build context {context} holds the grading "
                + f"material ({held}); docker build sends the whole context to the image, so the agent can read "
                + "it. Move the Dockerfile into a directory that holds no reference, dataset or criterion file",
                path="sandbox.docker.dockerfile_path",
            )
    for index, written in _template_dirs(task):
        source = Path(written).resolve()
        if (held := _held_by_template(source, tdir=tdir, reference=reference, guarded=guarded)) is not None:
            raise TaskResolutionError(
                f"sandbox.template_sources[{index}] {written!r} holds the grading material ({held}); the agent's "
                + "workspace is built from it. Stage a directory that holds no task file, reference, dataset or "
                + "criterion file",
                path="sandbox.template_sources",
            )


def _held_by_template(source: Path, *, tdir: Path, reference: Path | None, guarded: list[Path]) -> Path | None:
    """The grading path a template ``source`` hands the agent, or ``None``; every path is resolved.

    A reference that is or holds the task directory gives no exemption, because it holds the task file.
    """
    if source == tdir:
        return tdir
    if reference is not None and reference != source and reference.is_relative_to(source):
        return reference
    apart = reference if reference is not None and not tdir.is_relative_to(reference) else None
    return next(
        (
            g
            for g in guarded
            if g != tdir and g.is_relative_to(source) and not (apart is not None and g.is_relative_to(apart))
        ),
        None,
    )


def _template_dirs(task: TaskDefinition) -> list[tuple[int, str]]:
    """Each ``template_dir`` source's index and path."""
    return [
        (index, source.path)
        for index, source in enumerate(task.sandbox.template_sources or ())
        if isinstance(source, TemplateDirSource)
    ]


def template_reach_warnings(task: TaskDefinition, *, task_dir: Path) -> tuple[str, ...]:
    """One warning per template directory that strictly holds the task directory.

    A warning, not a refusal: such a template stages the task file and its criteria, but the rule
    of `validate_build_and_template_sources` refuses it only when it also holds the reference or
    another grading path.
    """
    tdir = task_dir.resolve()
    return tuple(
        f"sandbox.template_sources[{index}] {written!r} holds the task directory, so the task file and its "
        + "criteria reach the agent's workspace"
        for index, written in _template_dirs(task)
        if (source := Path(written).resolve()) != tdir and tdir.is_relative_to(source)
    )
