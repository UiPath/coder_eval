"""``simulation:``: the multi-turn dialog a simulated user drives. The dialog driver runs it."""

from __future__ import annotations

from typing import Literal, Self

from pydantic import Field, field_validator, model_validator

from coder_eval.schema.inputs.base import Input
from coder_eval.schema.inputs.judge_defaults import DEFAULT_JUDGE_MODEL


DEFAULT_SIMULATION_STOP_TOKEN = "<<<END>>>"  # noqa: S105 — a sentinel the simulator emits
"""Sentinel token the user simulator emits when it considers the task complete."""


DEFAULT_DIALOG_TOKEN_BUDGET = 2_000_000
"""Default ``SimulationConfig.max_total_tokens`` over one dialog."""


DEFAULT_SIMULATOR_MODEL = DEFAULT_JUDGE_MODEL
"""Default model for the simulated user (``SimulationConfig.model``).

Aliased to the judge default so both evaluator-side models move together: neither
is the subject under test, and both must stay fixed while the subject varies.
Distinct constants (rather than one shared name at the use sites) so pinning the
simulator to something else later does not drag the judge with it.
"""


CriteriaCheckTiming = Literal["end_of_dialog", "every_turn", "both"]
"""When success criteria are evaluated inside a simulated dialog."""


SimulatorEffort = Literal["low", "medium", "high", "xhigh", "max"]  # noqa: R14 reason: the Messages API's levels, not Delegate's docs/adr/0015-tallies-suites-and-experiments.md#simulator-effort-adaptive-only
"""The effort levels of the Messages API."""


_MODEL_USER_FIELDS = (
    "persona",
    "goal",
    "constraints",
    "model",
    "max_turns",
    "max_reply_tokens",
    "effort",
    "stop_token",
    "stop_on_criteria_pass",
    "check_criteria",
)
"""The fields that steer a model-played user; a scripted user needs each at its default."""


class SimulationConfig(Input):
    """Configuration for multi-turn user simulation.

    When present on a TaskDefinition, the orchestrator replaces its single-shot
    iteration loop with a dialog between the coding agent and a simulated user
    (a second LLM). The simulator is configured with a persona, a goal, and
    optional behavioral constraints; it generates each subsequent user prompt
    after the first (which is still the task's ``initial_prompt``). ``turns`` scripts the user
    instead: no model plays it, and ``turns[0]`` is the first prompt.

    Semantics relative to the existing task fields:
      - ``turn_limit`` bounds the intra-dialog agent<->user exchanges: ``max_turns`` (below), or
        the script's length when ``turns`` is set.

    Security: ``persona``, ``goal``, and ``constraints`` are passed to the
    simulator only. The task's ``reference`` is NEVER passed to the simulator,
    mirroring the guarantee already in place for the coding agent.
    """

    enabled: bool = Field(default=False, description="Master switch — when false, simulation is skipped entirely.")

    turns: list[str] | None = Field(
        default=None,
        min_length=1,
        max_length=500,
        description=(
            "Scripted user turns, sent verbatim and in order in one agent session. turns[0] is the first "
            "prompt, so the task sets no initial_prompt. No model plays the user: persona, goal, "
            "constraints, model, max_turns, max_reply_tokens, effort, stop_token, stop_on_criteria_pass "
            "and check_criteria must keep their defaults. The dialog ends after the last turn with "
            "stop_reason 'max_turns', or earlier with stop_reason 'budget' when max_total_tokens is spent."
        ),
    )

    model: str = Field(
        default=DEFAULT_SIMULATOR_MODEL,
        description=(
            "Model that plays the simulated user. Pinned to a constant by default, NOT "
            "inherited from the route: leaving it unset let BEDROCK_MODEL swap the "
            "simulated user underneath an A/B, so a run comparing two subject models was "
            "silently also comparing two interlocutors. Mirrors llm_judge's `model` field — "
            "hold it fixed to keep the dialog partner constant across variants. "
            "Each simulator call asks for extended thinking: a fixed budget where the model takes one, as the "
            "default (Claude Sonnet 4.6) does, else adaptive thinking. A model without extended thinking "
            "refuses the call at run time, and the dialog counts a simulator failure."
        ),
    )

    # Persona / goal.
    persona: str | None = Field(
        default=None,
        description=(
            "Who the simulator is roleplaying — background, tone, level of domain knowledge. "
            "Passed verbatim into the simulator system prompt. Required unless ``turns`` is set."
        ),
    )
    goal: str | None = Field(
        default=None,
        description=(
            "What the simulated user wants to achieve. This drives the conversation. "
            "You can optionally withhold information (see ``constraints``) to force clarification behavior. "
            "Required unless ``turns`` is set."
        ),
    )
    constraints: list[str] = Field(
        default_factory=list,
        description=(
            "Optional behavioral rules the simulator must follow "
            "(e.g., 'do not paste code', 'reveal requirement X only if asked')."
        ),
    )

    # Termination.
    max_turns: int = Field(
        default=8,
        ge=1,
        le=500,
        description="Hard cap on simulated user<->agent exchanges within a single dialog.",
    )
    max_reply_tokens: int = Field(
        default=1024,
        ge=1,
        le=16384,
        description=(
            "Output tokens that a simulator call has for its message, beside a fixed amount for thinking. The "
            "call has one cap, the sum of both, so a message can be longer when the model thinks less. On a "
            "model that takes only adaptive thinking, the thinking can spend the whole cap. A reply with no "
            "text, or one that the provider cut or refused, ends the dialog as a simulator failure."
        ),
    )
    effort: SimulatorEffort | None = Field(
        default=None,
        description=(
            "How much the simulator thinks, on a model that takes only adaptive thinking (Claude Opus 4.7 and "
            "later, Sonnet 5 and later, Haiku 5 and later, Fable, Mythos). A lower level leaves more of the "
            "call's cap for the message. None sends nothing, so the model's default applies. `plan` refuses it "
            "for another model, whose thinking has a fixed budget."
        ),
    )
    stop_token: str = Field(
        default=DEFAULT_SIMULATION_STOP_TOKEN,
        min_length=1,
        description="If the simulator emits a message containing this token, the dialog ends.",
    )
    stop_on_criteria_pass: bool = Field(
        default=False,
        description=(
            "When True, end the dialog as soon as all success criteria pass. "
            "Requires ``check_criteria: every_turn`` or ``both``."
        ),
    )
    max_total_tokens: int | None = Field(
        default=DEFAULT_DIALOG_TOKEN_BUDGET,
        gt=0,
        description=(
            "Budget across the whole dialog: the uncached input and the output of the simulator and the "
            "agent. No cached token counts, neither written nor read. None removes it. "
            "When exceeded, the dialog terminates with stop_reason='budget'."
        ),
    )

    # Sampling.
    n_trials: int = Field(
        default=1,
        ge=1,
        le=100,
        description="Number of independent dialog trajectories to run per (task, variant).",
    )

    # Criteria timing.
    check_criteria: CriteriaCheckTiming = Field(
        default="end_of_dialog",
        description=(
            "When the criteria run besides the final grade: end_of_dialog (only the final grade, the "
            "cheapest), every_turn (also after each agent turn; stop_on_criteria_pass needs it), or both "
            "(the same as every_turn: the final grade is the check at the end of the dialog)."
        ),
    )

    @property
    def scripted(self) -> bool:
        """True when ``turns`` scripts the user, so no model plays it."""
        return self.turns is not None

    @property
    def turn_limit(self) -> int:
        """The cap on agent turns: the script's length when scripted, else ``max_turns``.

        A crash, a timeout, a run limit or the ``max_total_tokens`` budget can end the dialog earlier.
        """
        return len(self.turns) if self.turns is not None else self.max_turns

    @field_validator("persona", "goal")
    @classmethod
    def _non_blank(cls, v: str | None) -> str | None:
        if v is not None and not v.strip():
            raise ValueError("must be a non-empty string")
        return v

    @field_validator("turns")
    @classmethod
    def _non_blank_turns(cls, v: list[str] | None) -> list[str] | None:
        if v is not None and any(not turn.strip() for turn in v):
            raise ValueError("every turn must be a non-empty string")
        return v

    @property
    def changed_model_user_fields(self) -> tuple[str, ...]:
        """The model-user fields whose value differs from their default, in declaration order.

        By value, not by ``model_fields_set``: a value set to its default has no effect.
        """
        fields = type(self).model_fields
        return tuple(
            name
            for name in _MODEL_USER_FIELDS
            if getattr(self, name) != fields[name].get_default(call_default_factory=True)
        )

    @model_validator(mode="after")
    def _validate_user_source(self) -> Self:
        """A model plays the user (``persona`` and ``goal``) or ``turns`` scripts it.

        A model-user field beside ``turns`` is refused at plan (ADR 0015#scripted-dialog-sends-turns).
        """
        if self.turns is None:
            if self.persona is None or self.goal is None:
                raise ValueError("simulation.persona and simulation.goal are required unless simulation.turns is set")
            return self
        if not self.enabled:
            raise ValueError("simulation.turns needs simulation.enabled: true")
        return self

    @model_validator(mode="after")
    def _validate_timing(self) -> Self:
        if self.stop_on_criteria_pass and self.check_criteria == "end_of_dialog":
            raise ValueError(
                "simulation.stop_on_criteria_pass=True requires check_criteria='every_turn' or 'both' — "
                + "set check_criteria accordingly, or disable stop_on_criteria_pass."
            )
        return self
