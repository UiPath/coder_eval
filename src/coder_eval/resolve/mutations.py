"""The prompt's layers: a variant's replacement, a defaults' fallback, then the ordered mutations."""

from __future__ import annotations

from coder_eval.schema.inputs.experiment import ExperimentDefaults, ExperimentDefinition, ExperimentVariant
from coder_eval.schema.inputs.mutations import apply_prompt_mutations
from coder_eval.schema.inputs.task import TaskDefinition
from coder_eval.schema.records.plan import LineageEntry, LineageSource


def apply_prompt_overrides(
    task: TaskDefinition,
    default: ExperimentDefaults | None,
    experiment: ExperimentDefinition,
    variant: ExperimentVariant,
    lineage: dict[str, LineageEntry],
) -> None:
    """Apply the variant's prompt replacement, or the defaults' fallback and the mutations, in place.

    A variant ``initial_prompt`` replaces the prompt outright and skips every mutation. A task
    that needs a prompt and has none (`TaskDefinition.needs_prompt`: not simulated, not
    ``type: none``) takes the experiment defaults' ``initial_prompt``, else ``default``'s. Then the
    default layer's mutations run first, then the experiment defaults', then the variant's.

    Args:
        task: The resolved task, all five layers applied.
        default: Layer 1 (``layers.default_layer``), for its ``initial_prompt`` and ``prompt_mutations``.
        experiment: The active experiment, for ``defaults.initial_prompt`` and ``defaults.prompt_mutations``.
        variant: The variant being resolved.
        lineage: The lineage dict this updates under ``initial_prompt``.

    Raises:
        ValueError: There are mutations and no prompt to apply them to, or a regex is invalid.
    """
    if variant.initial_prompt is not None:
        task.initial_prompt = variant.initial_prompt
        lineage["initial_prompt"] = LineageEntry(
            value="(overridden)", source="variant", source_detail="initial_prompt override"
        )
        return

    if task.needs_prompt:
        _apply_defaulted_prompt(task, default, experiment.defaults, lineage)

    layers = [
        (source, mutations)
        for source, mutations in (
            ("default", default.prompt_mutations if default else None),
            ("experiment-defaults", experiment.defaults.prompt_mutations if experiment.defaults else None),
            (f"variant '{variant.variant_id}'", variant.prompt_mutations),
        )
        if mutations
    ]
    combined = [mutation for _source, mutations in layers for mutation in mutations]

    if not combined:
        return

    if task.initial_prompt is None:
        raise ValueError(
            f"prompt_mutations rewrite initial_prompt, and task '{task.task_id}' has none: a simulated task's "
            + "opener comes from the simulator, a scripted task's from simulation.turns, and a type: none task "
            + "sends none"
        )

    task.initial_prompt = apply_prompt_mutations(task.initial_prompt, combined)

    type_names = [m.type for m in combined]
    detail = f"{len(combined)} ops ({', '.join(type_names)}) from {' + '.join(source for source, _ in layers)}"

    lineage["initial_prompt"] = LineageEntry(value="(mutated)", source="mutation", source_detail=detail)


def _apply_defaulted_prompt(
    task: TaskDefinition,
    default: ExperimentDefaults | None,
    experiment_defaults: ExperimentDefaults | None,
    lineage: dict[str, LineageEntry],
) -> None:
    """Give a prompt-less task the experiment defaults' ``initial_prompt``, else ``default``'s."""
    candidates: tuple[tuple[LineageSource, ExperimentDefaults | None], ...] = (
        ("experiment-defaults", experiment_defaults),
        ("default", default),
    )
    for source, layer in candidates:
        if layer is not None and layer.initial_prompt is not None:
            task.initial_prompt = layer.initial_prompt
            lineage["initial_prompt"] = LineageEntry(value="(defaulted)", source=source)
            return
