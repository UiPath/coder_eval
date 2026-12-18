"""One task x variant through all five layers.

Layers 1-4 (``default.yaml`` → experiment defaults → task → variant) and layer 5 (the CLI) both
go through :func:`coder_eval.resolve.merge.resolve_root`, so a field merges the same way
whichever layer supplied it. The resolved task is validated once, at the end, because
``model_copy`` skips validators.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Literal

from pydantic import BaseModel

from coder_eval.harness.registry import registry
from coder_eval.resolve.merge import Layer, MergeError, merge_layers, removed_key_hint, resolve_root, unknown_key_error
from coder_eval.resolve.mutations import apply_prompt_overrides
from coder_eval.resolve.options import PlanOptions
from coder_eval.resolve.overrides import apply_overrides, cli_agent_type
from coder_eval.schema.inputs.agent_config import install_hint, kind_configs
from coder_eval.schema.inputs.experiment import ExperimentDefaults, ExperimentDefinition, ExperimentVariant
from coder_eval.schema.inputs.simulation import SimulationConfig
from coder_eval.schema.inputs.task import CheckerContext, ResolvedTask, TaskDefinition
from coder_eval.schema.records.plan import LineageEntry, LineageSource


MAX_REPEATS = 99
"""The store zero-pads a replicate index to two digits."""


_ALL_FOUR: tuple[LineageSource, ...] = ("default", "experiment-defaults", "task", "variant")


def default_layer(
    default_experiment: ExperimentDefinition, experiment: ExperimentDefinition
) -> ExperimentDefaults | None:
    """Layer 1, ``default.yaml``'s defaults; ``None`` when the default experiment is the experiment.

    So an append field takes the defaults' value once, not twice.
    """
    return None if default_experiment is experiment else default_experiment.defaults


@dataclass(frozen=True)
class _Stack:
    """Layers 1-4 of one task x variant: the two experiment defaults, the task and the variant."""

    default: ExperimentDefaults | None
    experiment: ExperimentDefaults | None
    task: TaskDefinition
    variant: ExperimentVariant


def _layers(
    field: str, stack: _Stack, sources: tuple[LineageSource, ...] = _ALL_FOUR
) -> list[tuple[LineageSource, Any]]:
    """``(source, value)`` for each of ``sources`` that sets ``field``, lowest layer first.

    A layer whose value is ``None`` is left out; a model value is its ``exclude_unset`` dump.
    ``sources`` names exactly the layers that ``field`` merges across, so every holder it
    names must declare the field.
    """
    holders = {"default": stack.default, "experiment-defaults": stack.experiment, "task": stack.task}
    found: list[tuple[LineageSource, Any]] = []
    for source in sources:
        holder = stack.variant if source == "variant" else holders[source]
        value = getattr(holder, field) if holder is not None else None
        if value is not None:
            found.append((source, value.model_dump(exclude_unset=True) if isinstance(value, BaseModel) else value))
    return found


def _resolve_coarse[M: BaseModel](
    root: Literal["simulation", "checker_context"], model: type[M], stack: _Stack, lineage: dict[str, LineageEntry]
) -> M | None:
    """Merge ``root`` across the four layers; ``None`` when no layer sets it.

    Every field replaces, and the merged dict is validated by constructing ``model``. Lineage
    stays coarse: one entry crediting the most specific source.
    """
    specs = _layers(root, stack)
    if not specs:
        return None
    merged = merge_layers((model,), [Layer(source=src, patch=patch) for src, patch in specs], lineage_root=root)
    resolved = model(**merged)
    lineage[root] = LineageEntry(value=merged, source=specs[-1][0])
    return resolved


def _resolve_repeats(stack: _Stack, options: PlanOptions, lineage: dict[str, LineageEntry]) -> int:
    """The effective ``repeats``: the experiment layers, the variant, then the CLI; a task declares none.

    Raises:
        ValueError: the resolved value exceeds :data:`MAX_REPEATS`.
    """
    specs = _layers("repeats", stack, ("default", "experiment-defaults", "variant"))
    source, effective = specs[-1] if specs else ("default", 1)
    if options.repeats is not None:
        source, effective = "cli", options.repeats

    if effective > MAX_REPEATS:
        raise ValueError(
            f"repeats must be <= {MAX_REPEATS} (got {effective}); "
            + "widen replicate_subdir_name padding to support more"
        )

    lineage["repeats"] = LineageEntry(value=effective, source=source)
    return effective


def replicate_count(task: TaskDefinition, repeats: int) -> int:
    """How many replicates one resolved task x variant fans out to.

    A simulation's ``n_trials`` beats the experiment's ``repeats`` when it asks for more than
    one; otherwise ``repeats`` decides. The one home of that rule.
    """
    sim = task.simulation
    n_trials = sim.n_trials if (sim is not None and sim.enabled) else 1
    return n_trials if n_trials > 1 else repeats


def _build_sandbox_layers(stack: _Stack) -> list[Layer]:
    """The ordered sandbox layers for layers 1-4.

    ``template_sources`` is popped from the task's sandbox dump and re-added as its own layers,
    because its append order is not layer order: the task's templates are the base, and
    experiment-defaults then variant are overlays appended after. An experiment sets them only
    as ``<layer>.template_sources``: ``ExperimentLayer`` refuses the nested spelling. The
    variant's ``sandbox`` is layered after the task's, its lineage detail the variant id.
    """
    layers = [
        Layer(source=source, patch=patch)
        for source, patch in _layers("sandbox", stack, ("default", "experiment-defaults"))
        if patch
    ]
    task_patch = stack.task.sandbox.model_dump(exclude_unset=True)
    task_template_sources = task_patch.pop("template_sources", None)
    if task_patch:
        layers.append(Layer(source="task", patch=task_patch))
    if stack.variant.sandbox is not None and (variant_patch := stack.variant.sandbox.model_dump(exclude_unset=True)):
        layers.append(Layer(source="variant", patch=variant_patch, detail=stack.variant.variant_id))
    if task_template_sources:
        layers.append(Layer(source="task", patch={"template_sources": task_template_sources}))
    layers += [
        Layer(source=source, patch={"template_sources": [s.model_dump() for s in sources]})
        for source, sources in _layers("template_sources", stack, ("default", "experiment-defaults", "variant"))
        if sources
    ]
    return layers


def _split_by_type(
    patch: dict[str, Any] | None, layer: LineageSource
) -> tuple[dict[str, Any] | None, dict[str, dict[str, Any]]]:
    """Separate an experiment layer's ``by_type`` sub-layers from its plain agent fields.

    Every entry is checked, also one the resolved kind does not select, so a typo never waits
    for the one run that would have selected it.

    Raises:
        ValueError: ``by_type`` is not a mapping of kind to mapping, an entry sets ``type``, names
            a kind that is not registered, or sets a field that kind's config does not declare.
    """
    if not patch or "by_type" not in patch:
        return patch, {}
    by_type = patch["by_type"]
    if not isinstance(by_type, Mapping) or not all(
        isinstance(kind, str) and isinstance(entry, Mapping) for kind, entry in by_type.items()
    ):
        raise ValueError(f"{layer} agent.by_type must map each agent kind to a mapping of agent fields")
    for kind, entry in by_type.items():
        if "type" in entry:
            raise ValueError(f"{layer} agent.by_type.{kind} must not set 'type'; the entry is selected by it")
        _refuse_unknown_by_type_fields(kind, entry, layer)
    rest = {key: value for key, value in patch.items() if key != "by_type"}
    return rest, {kind: dict(entry) for kind, entry in by_type.items()}


def _refuse_unknown_by_type_fields(kind: str, entry: Mapping[str, Any], layer: LineageSource) -> None:
    """Refuse a kind nothing registered, then a field its config class does not declare.

    Only field names are checked, as the merge walk checks them when the entry is selected, so a
    validation alias is refused here too. A partial entry would trip whole-model validators.
    """
    if kind not in registry():
        raise ValueError(
            f"{layer} agent.by_type.{kind}: {kind!r} is not a registered agent kind "
            + f"(registered kinds: {sorted(registry())}; is the providing plugin installed?)"
            + install_hint(kind)
        )
    config = kind_configs()[kind]
    unknown = sorted(set(entry) - set(config.model_fields))
    if unknown:
        if (hint := removed_key_hint(unknown[0], [config])) is not None:
            raise MergeError(hint)
        raise unknown_key_error(unknown[0], [config], f"{layer} agent.by_type.{kind}")


def _effective_agent_kind(
    default_agent: Mapping[str, Any] | None,
    exp_defaults_agent: Mapping[str, Any] | None,
    task_agent: Mapping[str, Any] | None,
    variant_agent: Mapping[str, Any] | None,
    options: PlanOptions,
) -> str | None:
    """The kind all five layers resolve to: the highest layer that sets ``type``."""
    if (kind := cli_agent_type(options.overrides, options.agent_type)) is not None:
        return kind
    for patch in (variant_agent, task_agent, exp_defaults_agent, default_agent):
        if patch and patch.get("type") is not None:
            return str(patch["type"])
    return None


def _agent_layers(stack: _Stack, options: PlanOptions) -> list[Layer]:
    """The six agent layers: each of the four, with the two experiment ones' ``by_type`` after."""
    raw: dict[LineageSource, Any] = dict(_layers("agent", stack))
    default_agent, default_by_type = _split_by_type(raw.get("default"), "default")
    exp_defaults_agent, exp_by_type = _split_by_type(raw.get("experiment-defaults"), "experiment-defaults")
    task_agent, variant_agent = raw.get("task"), raw.get("variant")
    kind = _effective_agent_kind(default_agent, exp_defaults_agent, task_agent, variant_agent, options)

    by_type_detail = f"by_type.{kind}"
    specs: list[tuple[LineageSource, dict[str, Any] | None, str | None]] = [
        ("default", default_agent, None),
        ("default", default_by_type.get(kind) if kind else None, by_type_detail),
        ("experiment-defaults", exp_defaults_agent, None),
        ("experiment-defaults", exp_by_type.get(kind) if kind else None, by_type_detail),
        ("task", task_agent, None),
        ("variant", variant_agent, None),
    ]
    layers = [Layer(source=source, patch=patch, detail=detail) for source, patch, detail in specs if patch]
    if cli_agent_type(options.overrides, options.agent_type) is not None:
        # The CLI kind selected the by_type entry, so layers 1-4 must validate against its
        # config class too. Lineage-silent: layer 5 records the type itself.
        layers.append(Layer(source="cli", patch={"type": kind}, record_lineage=False))
    return layers


def _run_limits_layers(stack: _Stack) -> list[Layer]:
    """The ``run_limits`` blocks across the four layers, each a non-empty ``exclude_unset`` dump.

    ``exclude_unset``, not ``exclude_none``: ``count_cached_input`` defaults to False, and
    ``exclude_none`` would write it back over a True from a lower layer.
    """
    return [Layer(source=source, patch=patch) for source, patch in _layers("run_limits", stack) if patch]


def _resolve_pre_post_run(stack: _Stack) -> tuple[list[Any], list[Any]]:
    """``pre_run`` and ``post_run`` through the same engine, under their declared strategies.

    All four layers carry them. ``pre_run`` appends in layer order; ``post_run`` declares
    ``append_order="reverse"``, so the variant's commands run first and the default's cleanup last.
    """
    layers = [
        Layer(source=source, patch={field: list(commands)})
        for field in ("pre_run", "post_run")
        for source, commands in _layers(field, stack)
        if commands
    ]
    prepost = merge_layers((TaskDefinition,), layers, lineage_root="task") if layers else {}
    return prepost.get("pre_run", []), prepost.get("post_run", [])


def resolve_task_for_variant(
    default_experiment: ExperimentDefinition,
    task: TaskDefinition,
    experiment: ExperimentDefinition,
    variant: ExperimentVariant,
    options: PlanOptions,
) -> tuple[TaskDefinition, dict[str, LineageEntry], int]:
    """Merge layers 1-4 into one resolved task, its lineage and its replicate count.

    Precedence, lowest first: the default experiment's defaults and their ``by_type``, the
    experiment's defaults and their ``by_type``, the task, the variant. ``by_type`` is selected
    by the kind all five layers resolve to, the CLI included. Layer 5 is applied separately, by
    :func:`apply_cli_overrides`, which also refuses a task no layer gave an ``agent.type``.

    Raises:
        MergeError: a layer sets an unknown key.
        ValidationError: a merged value is invalid for its model.
        ValueError: ``by_type`` is malformed, or ``repeats`` is too large.
    """
    lineage: dict[str, LineageEntry] = {}
    stack = _Stack(
        default=default_layer(default_experiment, experiment),
        experiment=experiment.defaults,
        task=task,
        variant=variant,
    )

    resolved_agent = resolve_root("agent", _agent_layers(stack, options), lineage=lineage)
    resolved_run_limits = resolve_root("run_limits", _run_limits_layers(stack), lineage=lineage)
    # resolve_root returns None only when no layer set anything; the task's own sandbox is
    # already a valid default, so resolved.sandbox is never None.
    resolved_sandbox = resolve_root("sandbox", _build_sandbox_layers(stack), lineage=lineage) or task.sandbox
    resolved_pre_run, resolved_post_run = _resolve_pre_post_run(stack)
    resolved_simulation = _resolve_coarse("simulation", SimulationConfig, stack, lineage)
    resolved_checker_context = _resolve_coarse("checker_context", CheckerContext, stack, lineage)

    resolved_task = task.model_copy(
        update={
            "agent": resolved_agent,
            "run_limits": resolved_run_limits,
            "sandbox": resolved_sandbox,
            "post_run": resolved_post_run,
            "pre_run": resolved_pre_run,
            "simulation": resolved_simulation,
            "checker_context": CheckerContext() if resolved_checker_context is None else resolved_checker_context,
        }
    )
    return resolved_task, lineage, _resolve_repeats(stack, options, lineage)


def apply_cli_overrides(
    task: TaskDefinition,
    options: PlanOptions,
    lineage: dict[str, LineageEntry] | None = None,
) -> None:
    """Apply layer 5 to a resolved task, in place, and enforce the ``agent.type`` contract.

    Raises:
        OverrideError: an unknown ``-D`` root or key, or a value a root's model rejects.
        ValueError: the task has no agent config, or no layer set ``agent.type``.
    """
    if task.agent is None:
        raise ValueError(f"Task '{task.task_id}' has no agent config")

    apply_overrides(task, options.overrides, agent_type=options.agent_type, lineage=lineage)

    if task.agent.type is None:
        raise ValueError(
            "Agent 'type' is required but was not set by any layer (default experiment, "
            + f"experiment defaults, task, variant, or CLI) for task {task.task_id!r}. "
            + "Set it in the task YAML, the experiment, or via --type."
        )


def resolve_variant_task(
    default_experiment: ExperimentDefinition,
    task: TaskDefinition,
    experiment: ExperimentDefinition,
    variant: ExperimentVariant,
    options: PlanOptions,
) -> tuple[TaskDefinition, dict[str, LineageEntry], int]:
    """One task x variant through all five layers, then validated once.

    ``plan`` and ``run`` both resolve through here, so ``plan`` rejects what ``run`` rejects.
    The rules that read a layer-settable field run here, on the resolved task (``ResolvedTask``).
    The single re-validation at the end is what ``model_copy`` skipped; it dumps with
    ``exclude_unset`` because the harness contract reads ``agent.model_fields_set``, which a full
    dump would widen to every field.

    Raises:
        MergeError: a layer sets an unknown key.
        OverrideError: a layer-5 override is unknown or invalid.
        ValidationError: the resolved task is not a valid ``ResolvedTask``.
        ValueError: a layer does not resolve.
    """
    resolved_task, lineage, effective_repeats = resolve_task_for_variant(
        default_experiment, task, experiment, variant, options
    )
    apply_cli_overrides(resolved_task, options, lineage)
    apply_prompt_overrides(resolved_task, default_layer(default_experiment, experiment), experiment, variant, lineage)
    checked = ResolvedTask.model_validate(resolved_task.model_dump(exclude_unset=True))
    resolved_task = TaskDefinition.model_construct(checked.model_fields_set, **dict(checked))
    return resolved_task, lineage, effective_repeats
