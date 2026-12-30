"""``compile_plan``: task files, an experiment and the CLI overrides to one frozen ``Plan``.

It is pure. The clock, the run id and the settings arrive as arguments; the only ambient reads
are the ``$VAR`` expansions the YAML semantics depend on, and those take the mapping
``PlanOptions`` carries. Nothing here writes a file.
"""

from __future__ import annotations

import hashlib
import logging
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from types import MappingProxyType

from coder_eval.harness.base import Harness
from coder_eval.harness.registry import registry, resolved_contract
from coder_eval.resolve.checks import real_path, validate_resolved_task
from coder_eval.resolve.contract import (
    RESOLUTION_FAILURES,
    TaskDefinitionError,
    TaskResolutionError,
    drop_unhonoured_fields,
)
from coder_eval.resolve.dataset import expand_dataset
from coder_eval.resolve.digests import template_digest
from coder_eval.resolve.layers import replicate_count, resolve_variant_task
from coder_eval.resolve.load import (
    LEGACY_TASK_KEYS,
    LOAD_FAILURES,
    LoadedTask,
    authored_tags,
    authored_task_id,
    legacy_key_reason,
    load_task,
)
from coder_eval.resolve.options import PlanOptions, resolve_preservation_mode
from coder_eval.resolve.plugins import PluginReads, plugin_sources
from coder_eval.schema.inputs.criteria.judges import ReferenceLimits
from coder_eval.schema.inputs.enums import PreservationMode
from coder_eval.schema.inputs.experiment import ExperimentDefinition, ExperimentVariant
from coder_eval.schema.inputs.harness_contract import HarnessContract
from coder_eval.schema.inputs.task import TaskDefinition
from coder_eval.schema.records.common import ReplicateKey
from coder_eval.schema.records.extension import HarnessRef
from coder_eval.schema.records.plan import (
    IgnoredInput,
    ImageRef,
    LineageEntry,
    LineageSource,
    Plan,
    Routes,
    SkippedTask,
    StagedPlugins,
    TaskPlan,
)
from coder_eval.schema.settings import HarnessSettings, Settings


logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class PlanError:
    """One task x variant the plan refuses, and enough to say who set the offending value."""

    task_file: str
    variant_id: str | None
    error: str
    message: str
    path: str | None = None
    layer: LineageSource | None = None

    @property
    def line(self) -> str:
        """The refusal as `plan` prints it: the file, the variant, the error, and the layer that set the value."""
        variant = f" [{self.variant_id}]" if self.variant_id is not None else ""
        where = f"{self.task_file}{variant} " if self.task_file else ""
        layer = f" (set by {self.layer})" if self.layer else ""
        return _indent_continuations(f"{where}{self.error}: {self.message}{layer}")


def _indent_continuations(text: str) -> str:
    """Keep a multi-line message inside its own entry.

    A Pydantic message puts the offending field on a line of its own, unindented, which would
    read as the next entry in the listing.
    """
    first, *rest = text.splitlines() or [""]
    return "\n".join([first, *(f"    {line.lstrip()}" for line in rest)])


@dataclass(frozen=True)
class PlanErrors:
    """The refusals of one compile. A plan with any error is not a plan."""

    errors: tuple[PlanError, ...] = ()


@dataclass
class _Accumulator:
    """What one compile builds up before it becomes a ``Plan`` or a ``PlanErrors``."""

    tasks: list[TaskPlan] = field(default_factory=list)
    skipped: list[SkippedTask] = field(default_factory=list)
    errors: list[PlanError] = field(default_factory=list)


def tags_pass(tags: frozenset[str], include: frozenset[str] | None, exclude: frozenset[str] | None) -> bool:
    """Whether ``tags`` pass both filters; an exclude beats an include, and an empty filter is none."""
    if include and not tags & include:
        return False
    return not (exclude and tags & exclude)


def _staged_plugins(task: TaskDefinition, options: PlanOptions, reads: PluginReads) -> StagedPlugins | None:
    """What the plugins offer this replicate, already validated by the checks."""
    plugins = task.agent.plugins if task.agent is not None else None
    if not plugins:
        return None
    skills = reads.skills(plugins, environ=options.environ)
    return StagedPlugins(
        sources=plugin_sources(plugins, environ=options.environ),
        skills_offered=sorted(skills),
        digests=reads.digests(skills),
    )


@dataclass(frozen=True)
class _Derived:
    """The facts one task x variant derives once, and every replicate of it shares.

    Sharing is the point: two replicates that disagreed about a skill digest would mean the
    plan recorded two different offers for one resolution.
    """

    kind: str
    contract: HarnessContract | None
    routes: Routes
    staged_plugins: StagedPlugins | None
    template_digest: str | None
    image: ImageRef | None
    preservation: PreservationMode


def _derive(
    resolved: TaskDefinition,
    harness_cls: type[Harness],
    contract: HarnessContract | None,
    routes: Routes,
    options: PlanOptions,
    reads: PluginReads,
) -> _Derived:
    """Scan the plugins and take the digests for a task the checks admitted.

    Once per task x variant, so two replicates cannot disagree about what the plan recorded.
    """
    driver = resolved.sandbox.driver
    return _Derived(
        kind=harness_cls.kind,
        contract=contract,
        routes=routes,
        staged_plugins=_staged_plugins(resolved, options, reads),
        template_digest=template_digest(resolved.sandbox.template_sources),
        # The digest is known once the docker driver builds the image.
        image=ImageRef(name=resolved.sandbox.docker.image, digest=None) if driver == "docker" else None,
        preservation=resolve_preservation_mode(options.preservation_mode, driver),
    )


def _task_plan(
    resolved: TaskDefinition,
    loaded: LoadedTask,
    lineage: dict[str, LineageEntry],
    derived: _Derived,
    *,
    task_file: Path,
    variant_id: str,
    replicate: int,
    ignored: list[IgnoredInput],
    effective_model: str | None,
) -> TaskPlan:
    """One planned replicate: the resolved task and everything the later phases need."""
    return TaskPlan(
        key=ReplicateKey(variant_id=variant_id, task_id=resolved.task_id, replicate=replicate),
        task=resolved,
        load_error=None,
        authored=loaded.authored,
        source_yaml=loaded.source_yaml,
        source_file=str(task_file),
        lineage=dict(lineage),
        # The version is probed at execute, never here.
        harness=HarnessRef(kind=derived.kind, version=None, contract=derived.contract),
        effective_model=effective_model,
        routes=derived.routes,
        staged_plugins=derived.staged_plugins,
        template_digest=derived.template_digest,
        image=derived.image,
        preservation=derived.preservation,
        ignored=list(ignored),
    )


def _load(
    task_file: Path, options: PlanOptions, acc: _Accumulator, *, run_id: str
) -> tuple[LoadedTask, list[TaskDefinition]] | None:
    """Load and expand one file, or record why it is skipped or refused.

    A file that the tag filter drops by its authored tags is neither: it is not loaded.
    """
    if options.include_tags or options.exclude_tags:
        tags = authored_tags(task_file)
        if tags is not None and not tags_pass(tags, options.include_tags, options.exclude_tags):
            return None
    try:
        loaded = load_task(task_file, environ=options.environ)
        legacy = _legacy_ignored(loaded)
        if legacy and options.strict:
            them = "them" if len(legacy) > 1 else "it"
            raise TaskDefinitionError(
                f"Invalid task definition: {task_file}: "
                + " ".join(entry.reason for entry in legacy)
                + f" Remove {them}, or run without --strict to ignore {them}."
            )
        if loaded.task.skip and not options.include_skipped:
            reason = f"skip: true (task_id={loaded.task.task_id!r})"
            logger.info("Skipping task %s — skip: true in YAML", loaded.task.task_id)
            acc.skipped.append(SkippedTask(path=str(task_file), reason=reason))
            return None
        # Before variant resolution, which is what makes "a variant cannot override the
        # dataset" an invariant rather than a convention.
        expanded = expand_dataset(
            loaded.task,
            task_file.parent,
            max_rows=options.max_rows,
            sample_per_stratum=options.sample_per_stratum,
            run_id=run_id,
        )
    except LOAD_FAILURES as exc:
        acc.errors.append(_plan_error(task_file, None, exc, {}))
        return None
    return loaded, expanded


def harness_class_of(task: TaskDefinition) -> type[Harness] | None:
    """The registered harness class of the task's kind; ``None`` without a kind or for an unregistered one."""
    agent = task.agent
    return registry().get(str(agent.type)) if agent is not None and agent.type is not None else None


def _contract_of(
    harness_cls: type[Harness] | None,
    task: TaskDefinition,
    settings: Settings,
    harness_settings: Mapping[str, HarnessSettings],
) -> HarnessContract | None:
    """The contract the task runs under (`resolved_contract`); ``None`` without an agent or a registered kind."""
    if harness_cls is None or task.agent is None:
        return None
    return resolved_contract(harness_cls, task.agent, settings, harness_settings.get(harness_cls.kind))


def _drop_unhonoured(
    resolved: TaskDefinition,
    lineage: dict[str, LineageEntry],
    harness_cls: type[Harness] | None,
    contract: HarnessContract | None,
) -> tuple[TaskDefinition, dict[str, LineageEntry], list[IgnoredInput]]:
    """The task without the inputs its harness cannot honour, the lineage without them, and
    one ``IgnoredInput`` per drop: the value it had, the layer that set it and the refusal it replaces.
    """
    resolved, dropped = drop_unhonoured_fields(resolved, harness_cls=harness_cls, contract=contract)
    ignored: list[IgnoredInput] = []
    for i in dropped:
        ignored.append(i.model_copy(update={"layer": _layer_of(i.path, lineage)}))
        lineage = {k: e for k, e in lineage.items() if not (k == i.path or k.startswith(f"{i.path}."))}
    return resolved, lineage, ignored


def _legacy_ignored(loaded: LoadedTask) -> list[IgnoredInput]:
    """The legacy keys the file sets, in ``LEGACY_TASK_KEYS`` order, as the inputs the plan ignores."""
    return [
        IgnoredInput(path=key, value=loaded.authored[key], layer="task", reason=legacy_key_reason(key))
        for key in LEGACY_TASK_KEYS
        if key in loaded.authored
    ]


def _plan_error(
    task_file: Path, variant: ExperimentVariant | None, exc: Exception, lineage: dict[str, LineageEntry]
) -> PlanError:
    """One refusal, with the layer that set the offending value when the check named a path."""
    path = getattr(exc, "path", None)
    path = path if isinstance(path, str) else None
    return PlanError(
        task_file=str(task_file),
        variant_id=variant.variant_id if variant is not None else None,
        error=type(exc).__name__,
        message=str(exc),
        path=path,
        layer=_layer_of(path, lineage),
    )


def _layer_of(path: str | None, lineage: dict[str, LineageEntry]) -> LineageSource | None:
    """The layer that set a dotted path, or the nearest key above it; ``None`` when none did."""
    keys = [".".join(path.split(".")[:end]) for end in range(path.count(".") + 1, 0, -1)] if path is not None else []
    entry = next((lineage[key] for key in keys if key in lineage), None)
    return entry.source if entry is not None else None


def _plan_errors(
    task_file: Path, variant: ExperimentVariant | None, exc: Exception, lineage: dict[str, LineageEntry]
) -> list[PlanError]:
    """One refusal per error the error carries, at any depth, or the error itself when it carries none."""
    carried = exc.errors if isinstance(exc, TaskResolutionError) else ()
    if not carried:
        return [_plan_error(task_file, variant, exc, lineage)]
    return [error for each in carried for error in _plan_errors(task_file, variant, each, lineage)]


def _duplicate_error(tasks: Sequence[TaskPlan]) -> PlanError | None:
    """The refusal for two files planning the same replicate, or ``None``.

    Simulation replicates legitimately share ``(task_id, variant_id)``, so the replicate index
    is part of the key.
    """
    seen: dict[ReplicateKey, list[str]] = {}
    for entry in tasks:
        seen.setdefault(entry.key, []).append(entry.source_file or "")
    duplicates = {k: files for k, files in seen.items() if len(files) > 1}
    if not duplicates:
        return None
    lines = [
        f"  - '{key.task_id}' (variant '{key.variant_id}', replicate {key.replicate}): {', '.join(files)}"
        for key, files in duplicates.items()
    ]
    message = "Duplicate task IDs found:\n" + "\n".join(lines)
    return PlanError(task_file="", variant_id=None, error="ValueError", message=message)


def _refused_task_id(task_file: Path) -> str:
    """The task id of a refused file: its own ``task_id``, else its stem, made a name the store
    accepts, then ``-`` and 8 hex digits of the hash of its path."""
    base = re.sub(r"[^A-Za-z0-9_-]", "_", authored_task_id(task_file) or task_file.stem)[:64]
    return f"{base}-{hashlib.sha256(str(task_file).encode()).hexdigest()[:8]}"


def _refused_entries(
    groups: Mapping[str, Sequence[PlanError]], *, variants: Sequence[ExperimentVariant]
) -> list[TaskPlan]:
    """One unresolved entry per refused file and variant, replicate 0, holding every refusal line of the file
    and the file's authored tags, or no tags when they cannot be read."""
    task_ids = {task_file: _refused_task_id(Path(task_file)) for task_file in groups}
    tags = {task_file: sorted(read) for task_file in groups if (read := authored_tags(Path(task_file))) is not None}
    return [
        TaskPlan(
            key=ReplicateKey(variant_id=variant.variant_id, task_id=task_ids[task_file], replicate=0),
            load_error="\n".join(error.line for error in errors),
            source_file=task_file,
            tags=tags.get(task_file),
            harness=HarnessRef(kind="unknown"),
            preservation=PreservationMode.NONE,
        )
        for task_file, errors in groups.items()
        for variant in variants
    ]


def _planned_or_refused(
    acc: _Accumulator, options: PlanOptions, variants: Sequence[ExperimentVariant]
) -> list[TaskPlan] | PlanErrors:
    """The entries of the plan, unsorted, or the refusals that stop it.

    With ``options.refusals_as_rows`` and at least one resolved entry, each refused file becomes
    unresolved entries instead of a refusal.
    """
    errors = tuple(dict.fromkeys(acc.errors))
    refused: list[TaskPlan] = []
    if errors and options.refusals_as_rows and acc.tasks:
        groups: dict[str, list[PlanError]] = {}
        for error in errors:
            groups.setdefault(error.task_file, []).append(error)
        refused, errors = _refused_entries(groups, variants=variants), ()
    if (duplicate := _duplicate_error([*acc.tasks, *refused])) is not None:
        errors = (*dict.fromkeys(acc.errors), duplicate)
    if errors:
        return PlanErrors(errors=errors)
    return [*acc.tasks, *refused]


def compile_plan(
    task_files: Sequence[Path],
    *,
    experiment: ExperimentDefinition,
    default_experiment: ExperimentDefinition,
    options: PlanOptions,
    settings: Settings,
    run_id: str,
    created_at: datetime,
    harness_settings: Mapping[str, HarnessSettings] = MappingProxyType({}),
) -> Plan | PlanErrors:
    """Compile every task file against every variant into one plan, or the refusals.

    A task marked ``skip: true`` is recorded in ``Plan.skipped`` and the compile continues. A file
    the loader could not read, and anything a task asks for that the run cannot honour —
    including its own definition failing its schema — is a
    :class:`PlanError`, and one of those makes the whole result a :class:`PlanErrors`: a plan
    refusal is a value, not an exception.

    With ``options.refusals_as_rows``, each refused file is planned instead as one unresolved
    entry per variant (replicate 0, ``task`` None, ``load_error`` its refusal lines), and the
    other files plan. The result is still a :class:`PlanErrors` when no entry resolved, or when
    two entries plan one replicate.

    Args:
        task_files: The task YAMLs, in the order the plan should list them. Each is recorded
            by its canonical path (see ``_canonical``), so two spellings of one file compile
            to one digest, and a file given twice compiles once.
        experiment: The experiment supplying the variants and their defaults.
        default_experiment: The baseline experiment merged under it.
        options: The run inputs, including the environment and working directory.
        settings: The settings the routes resolve from.
        run_id: The run identifier to stamp on the plan.
        created_at: When this plan was compiled.
        harness_settings: Kind → that kind's own settings, which its `preflight` reads.

    Returns:
        The ``Plan``, or the ``PlanErrors`` that stopped it.
    """
    task_files = list(dict.fromkeys(_canonical(task_file, options.cwd) for task_file in task_files))
    effective_settings = (
        settings.model_copy(update={"api_backend": options.backend}) if options.backend is not None else settings
    )
    acc = _Accumulator()
    reads = PluginReads()
    checked_references: set[tuple[Path, ReferenceLimits]] = set()
    for task_file in task_files:
        loaded_and_expanded = _load(task_file, options, acc, run_id=run_id)
        if loaded_and_expanded is None:
            continue
        loaded, expanded = loaded_and_expanded
        legacy_ignored = _legacy_ignored(loaded)

        # Buffered per file, so a mid-file failure discards that file's fan-out as a unit.
        file_tasks: list[TaskPlan] = []
        failed = False
        for expanded_task in expanded:
            for variant in experiment.variants:
                lineage: dict[str, LineageEntry] = {}
                try:
                    resolved, lineage, repeats = resolve_variant_task(
                        default_experiment,
                        expanded_task,
                        experiment,
                        variant,
                        options,
                    )
                    ignored = list(legacy_ignored)
                    found = harness_class_of(resolved)
                    contract = _contract_of(found, resolved, effective_settings, harness_settings)
                    if not options.strict:
                        resolved, lineage, dropped = _drop_unhonoured(resolved, lineage, found, contract)
                        ignored += dropped
                    harness_cls, routes = validate_resolved_task(
                        resolved,
                        harness_cls=found,
                        contract=contract,
                        task_dir=task_file.parent,
                        environ=options.environ,
                        settings=effective_settings,
                        harness_settings=harness_settings,
                        dataset=loaded.task.dataset,
                        plugin_reads=reads,
                        checked_references=checked_references,
                        for_this_host=options.for_this_host,
                    )
                    derived = _derive(resolved, harness_cls, contract, routes, options, reads)
                    assert resolved.agent is not None  # noqa: S101 — registration_for already refused a kindless task
                    model = harness_cls.effective_model(
                        resolved.agent, routes.agent, harness_settings.get(harness_cls.kind)
                    )
                    file_tasks += [
                        _task_plan(
                            resolved,
                            loaded,
                            lineage,
                            derived,
                            task_file=task_file,
                            variant_id=variant.variant_id,
                            replicate=replicate,
                            ignored=ignored,
                            effective_model=model,
                        )
                        for replicate in range(replicate_count(resolved, repeats))
                    ]
                except RESOLUTION_FAILURES as exc:
                    acc.errors += _plan_errors(task_file, variant, exc, lineage)
                    failed = True
        if not failed:
            acc.tasks += file_tasks

    tasks = _planned_or_refused(acc, options, experiment.variants)
    if isinstance(tasks, PlanErrors):
        return tasks

    # Interleaved: replicate 0 of every (task, variant) first, declaration order within one.
    order = {path: index for index, path in enumerate(dict.fromkeys(str(f) for f in task_files))}
    variant_order = {v.variant_id: i for i, v in enumerate(experiment.variants)}
    tasks.sort(key=lambda t: (t.key.replicate, order.get(t.source_file or "", 0), variant_order[t.key.variant_id]))

    return Plan(
        run_id=run_id,
        created_at=created_at,
        experiment_id=experiment.experiment_id,
        experiment_description=experiment.description,
        tasks=tasks,
        skipped=acc.skipped,
        max_parallel=options.max_parallel,
    )


def _canonical(task_file: Path, cwd: Path) -> Path:
    """The task file with its directory made real and its own name kept, so a file link's
    relative references still resolve from the link's directory."""
    absolute = task_file if task_file.is_absolute() else cwd / task_file
    return real_path(absolute.parent) / absolute.name
