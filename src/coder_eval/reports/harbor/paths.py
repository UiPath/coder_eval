"""The names and pins a Harbor export writes, declared once."""

from __future__ import annotations

from coder_eval.schema.inputs.experiment import ExperimentDefinition, ExperimentVariant


UV_IMAGE = "ghcr.io/astral-sh/uv:0.9.9"
"""The image the install layer copies ``uv`` from."""

WHEELS_DIR = "coder-eval-wheels"
"""``environment/<WHEELS_DIR>/``: wheels the install layer prefers over PyPI."""

TASK_CONTEXT_DIR = "coder-eval-task"
"""``environment/<TASK_CONTEXT_DIR>/``: what the image bakes in at ``AGENT_TASK_DIR``."""

HARBOR_SCHEMA_VERSION = "1.4"
"""The ``task.toml`` schema version the pinned Harbor range reads."""

FORWARDED_SETTINGS = ("TELEMETRY_ENABLED", "EVALUATION_BACKEND")
"""Settings both phases run coder-eval under, forwarded by name so the operator's choice holds."""


def identity_experiment() -> dict[str, object]:
    """The experiment that re-resolves an exported task to itself: one variant, no defaults."""
    experiment = ExperimentDefinition(experiment_id="harbor-export", variants=[ExperimentVariant(variant_id="default")])
    return experiment.model_dump(mode="json", exclude_unset=True)
