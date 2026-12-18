"""``ExperimentDefinition``: the variants one experiment runs the same tasks under.

Only the authored classes live here. The result facts have one home in the current records.
"""

from __future__ import annotations

import re
from types import MappingProxyType
from typing import Any, ClassVar, Self

from pydantic import Field, field_validator, model_validator

from coder_eval.schema.inputs.base import Input
from coder_eval.schema.inputs.limits import RunLimits
from coder_eval.schema.inputs.mutations import PromptMutation
from coder_eval.schema.inputs.sandbox import SandboxConfig
from coder_eval.schema.inputs.task import PostRunCommand, PreRunCommand
from coder_eval.schema.inputs.templates import TemplateSource


class ExperimentLayer(Input):
    """The fields an experiment sets at both of its layers: the defaults and each variant."""

    agent: dict[str, Any] | None = Field(
        default=None,
        description=(
            "Partial agent config. Under defaults it may carry `by_type: {<kind>: {...}}`, a sub-layer "
            "applied only when the resolved agent kind matches; it sits below the task."
        ),
    )
    simulation: dict[str, Any] | None = Field(
        default=None,
        description=(
            "Partial SimulationConfig (enabled, persona, goal, model, max_turns, n_trials, ...). "
            "Each key replaces the same key from a lower layer."
        ),
    )
    repeats: int | None = Field(
        default=None,
        ge=1,
        description="Replicates for each task. None inherits from a lower layer; 1 when no layer sets it.",
    )
    checker_context: dict[str, dict[str, Any]] | None = Field(
        default=None,
        description=(
            "Partial TaskDefinition.checker_context, currently the reserved `api_route` namespace "
            "(`route`/`model`). Merged per namespace with the other layers' checker_context."
        ),
    )
    template_sources: list[TemplateSource] | None = Field(
        default=None,
        description="Template sources appended after the task's own templates; the defaults' come first.",
    )
    prompt_mutations: list[PromptMutation] | None = Field(
        default=None,
        description="Ordered mutations of the task's initial_prompt; the defaults' apply before a variant's.",
    )
    run_limits: RunLimits | None = Field(
        default=None,
        description=(
            "Run-time caps (turns, wall-clock, tokens, USD). Field-merge: a higher layer overrides "
            "single keys without replacing the block."
        ),
    )
    initial_prompt: str | None = Field(
        default=None,
        description=(
            "A variant's replaces the task's initial_prompt and skips every prompt_mutations, so a variant "
            "sets at most one of the two. The defaults' is a fallback for a task that needs one (no prompt "
            "of its own, not simulated, not type none); the mutations then apply to it."
        ),
    )
    sandbox: SandboxConfig | None = Field(
        default=None,
        description=(
            "Partial sandbox config. Field-merge: the defaults' sit below the task, a variant's above it. "
            "Its template_sources key is refused; declare it as defaults.template_sources or "
            "variant.template_sources."
        ),
    )
    pre_run: list[PreRunCommand] | None = Field(
        default=None,
        description=(
            "Pre-run commands, appended in layer order: default.yaml's, the experiment defaults', the "
            "task's, then the variant's."
        ),
    )
    post_run: list[PostRunCommand] | None = Field(
        default=None,
        description=(
            "Post-run commands, in reverse layer order: the variant's run first, then the task's, the "
            "experiment defaults', then default.yaml's."
        ),
    )

    layer_name: ClassVar[str]
    """The layer's YAML name, ``defaults`` or ``variant``, for its refusals."""

    @model_validator(mode="after")
    def _refuse_nested_template_sources(self) -> Self:
        """Refuse ``sandbox.template_sources``: only the top-level spelling is ever applied."""
        if self.sandbox is not None and "template_sources" in self.sandbox.model_fields_set:
            raise ValueError(
                f"{self.layer_name}.sandbox.template_sources is never applied; "
                + f"declare it as {self.layer_name}.template_sources"
            )
        return self


class ExperimentVariant(ExperimentLayer):
    """A named configuration variant within an experiment."""

    layer_name = "variant"
    removed_keys = MappingProxyType(
        {
            "initial_prompt_file": ("initial_prompt_file is not a field; paste the file's text into initial_prompt."),
            "driver": "variant.driver is not a field; set variant.sandbox.driver instead.",
        }
    )

    variant_id: str = Field(description="Unique identifier for this variant (e.g., 'sonnet', 'opus')")
    description: str = Field(default="", description="Human-readable description of what this variant tests")

    @model_validator(mode="after")
    def check_prompt_exclusivity(self) -> Self:
        """``prompt_mutations`` and ``initial_prompt`` are mutually exclusive."""
        if self.prompt_mutations is not None and self.initial_prompt is not None:
            raise ValueError("Only one of prompt_mutations, initial_prompt can be provided, not multiple")
        return self


class ExperimentDefaults(ExperimentLayer):
    """Default settings applied to all variants (overridable per-variant and per-task)."""

    layer_name = "defaults"
    removed_keys = MappingProxyType({"driver": "defaults.driver is not a field; set defaults.sandbox.driver instead."})


class ExperimentDefinition(Input):
    """Complete experiment definition with base settings and variants."""

    experiment_id: str = Field(description="Kebab-case identifier for this experiment")
    description: str = Field(default="", description="Human-readable description")
    defaults: ExperimentDefaults | None = Field(default=None, description="Default settings applied to all variants")
    variants: list[ExperimentVariant] = Field(description="Configuration variants (at least 1)")

    @field_validator("experiment_id")
    @classmethod
    def validate_experiment_id(cls, v: str) -> str:
        if not re.fullmatch(r"[a-z0-9]+(-[a-z0-9]+)*", v):
            raise ValueError(f"experiment_id '{v}' must be kebab-case (e.g., 'model-comparison')")
        return v

    @model_validator(mode="after")
    def validate_variants(self) -> ExperimentDefinition:
        if len(self.variants) < 1:
            raise ValueError("Experiment must have at least 1 variant")
        ids = [v.variant_id for v in self.variants]
        if len(ids) != len(set(ids)):
            raise ValueError(f"Variant IDs must be unique, got duplicates in: {ids}")
        return self
