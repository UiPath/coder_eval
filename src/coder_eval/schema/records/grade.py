"""``grades.jsonl``: one :class:`Grade` per line, appended, never overwritten.

The last line is the current verdict and the earlier lines are its history, so a re-grade adds
a line rather than replacing one. A grade says what the criteria decided; it never says how the
agent phase ended — that is :class:`~coder_eval.schema.records.common.Outcome`.
"""

from __future__ import annotations

from typing import Annotated, Any, Literal, Self

from pydantic import AfterValidator, ConfigDict, Field, JsonValue, model_validator

from coder_eval.schema.inputs.criteria import SuccessCriterion
from coder_eval.schema.inputs.routing import ApiRoute
from coder_eval.schema.records.common import (
    Cost,
    Measured,
    Millis,
    Part,
    Record,
    Score,
    Seconds,
    Stamp,
    Unmeasured,
    Usage,
)


GraderTrigger = Literal["run", "resume", "evaluate", "migrate"]
"""What asked for the grade. ``migrate`` marks a grade rebuilt from an old ``task.json``."""

GradedWorkspace = Literal["snapshot", "adopted", "path"]
"""Which workspace the checkers saw, as a grade records it."""

CriterionStatus = Literal["evaluated", "not_evaluated", "error"]
"""Whether the criterion ran. ``not_evaluated`` differs from an evaluated score of ``0.0``."""


def _storable[T](value: T) -> T:
    """``value`` with the escape (``\\udcff``) of each lone surrogate in its text, keys included: UTF-8 cannot
    hold one, so the whole grade line would be lost."""
    stored: Any = value
    if isinstance(value, str):
        stored = value.encode("utf-8", "backslashreplace").decode("utf-8")
    elif isinstance(value, list):
        stored = [_storable(item) for item in value]
    elif isinstance(value, dict):
        stored = {_storable(key): _storable(item) for key, item in value.items()}
    return stored


PLUGIN_DATA_MAX_LEVELS = 50
"""How many levels `PluginDetail.data` may nest. Pydantic reads fewer than 100 on Windows, and a grade
written on one platform is read on another."""


def _readable_back(data: dict[str, JsonValue]) -> dict[str, JsonValue]:
    level: list[dict[str, JsonValue] | list[JsonValue]] = [data]
    for _ in range(PLUGIN_DATA_MAX_LEVELS):
        children = [child for item in level for child in (item.values() if isinstance(item, dict) else item)]
        level = [child for child in children if isinstance(child, dict | list)]
        if not level:
            return data
    raise ValueError(f"data nests more than {PLUGIN_DATA_MAX_LEVELS} levels, so its grade could not be read back")


StoredText = Annotated[str, AfterValidator(_storable)]
"""Text that a check wrote, which can hold what the agent wrote."""


class Grader(Part):
    """Who graded, where, and against what. Today's ``graded_by_*`` stamps, typed."""

    where: Literal["host", "environment"] = Field(description="Whether the checkers ran on the host or inside it.")
    image_digest: str | None = Field(default=None, description="The image the grade ran in, under docker.")
    coder_eval_version: str | None = Field(default=None, description="The coder-eval version that graded.")
    trigger: GraderTrigger = Field(description="What asked for this grade.")
    workspace: GradedWorkspace = Field(
        description=(
            "Which workspace the checkers saw: snapshot (a copy of artifacts/ in a detached grade, or the "
            "workspace in a container restored from a snapshot under grade_isolation: fresh), adopted (the "
            "agent's workspace in its own environment), or path (a directory the operator named)."
        )
    )
    success_criteria: list[SuccessCriterion] | None = Field(
        default=None,
        description=(
            "The criteria that were run, with their suite_thresholds, when they differ from the plan's (an "
            "operator's task file); None when the plan's criteria were run, and on a migrated 0.12.7 grade."
        ),
    )
    route: ApiRoute | None = Field(default=None, description="The route the judge criteria used.")
    environment_versions: dict[str, str] = Field(
        default_factory=dict, description="Tool versions observed where the checkers ran."
    )


class Integrity(Part):
    """What the checkers' own commands ran on, and what changed outside the workspace.

    ``None`` on a :class:`Grade` under ``driver: tempdir``, under docker unless the task sets
    ``sandbox.docker.integrity``, on a detached grade (``run --resume``, ``evaluate``), because its
    container is not the one the agent ran in, and on every migrated grade: an old run carries no
    ``docker diff``.
    It is a fact, not a verdict — nothing gates on it.
    """

    toolset: Literal["grader_layer", "environment"] = Field(description="Which toolset the checkers used.")
    changed_outside_workspace: list[str] | None = Field(
        default=None, description="Paths ``docker diff`` found changed outside the workspace after the agent."
    )


class Gate(Part):
    """The gate that turned the criteria into a verdict."""

    kind: Literal["all", "armed"] = Field(description="Whether every criterion gated, or only the armed set.")
    passed: bool = Field(
        description="Whether the gate passed: for `all`, every gating criterion with a verdict passed; for "
        + "`armed`, the weighted share of armed criteria that passed their own threshold cleared `threshold`."
    )
    threshold: float = Field(
        ge=0.0,
        le=1.0,
        description="The bound the gate required: for `armed`, the minimum weighted share of armed criteria that "
        + "passed; for `all`, 1.0.",
    )


class JudgeDetail(Part):
    """What an ``llm_judge`` or ``agent_judge`` criterion reported beyond its score."""

    kind: Literal["judge"] = "judge"
    findings: list[StoredText] = Field(
        default_factory=list,
        description=(
            "The judge's findings: one for each point that lowered the score, and empty when it found nothing "
            "that lowered it; a migrated 0.12.7 grade holds the findings as 0.12.7 stored them."
        ),
    )
    transcript_file: str | None = Field(
        default=None, description="Name of the sibling transcript file, relative to the replicate directory."
    )


class ClassificationDetail(Part):
    """What a ``classification_match`` or ``skill_triggered`` criterion observed."""

    kind: Literal["classification"] = "classification"
    observed_label: StoredText = Field(description="The label the criterion observed.")
    expected_label: str = Field(description="The ground-truth label from the task or dataset row.")


class CommandDetail(Part):
    """What a ``run_command`` criterion's process did."""

    kind: Literal["command"] = "command"
    exit_code: int | None = Field(default=None, description="The command's exit code.")
    stdout_tail: StoredText | None = Field(default=None, description="The tail of its stdout.")
    stderr_tail: StoredText | None = Field(default=None, description="The tail of its stderr.")


class PluginDetail(Part):
    """What a plugin's criterion reported beyond its score, in the plugin's own shape."""

    model_config = ConfigDict(allow_inf_nan=False)

    kind: Literal["plugin"] = "plugin"
    data: Annotated[dict[str, JsonValue], AfterValidator(_readable_back), AfterValidator(_storable)] = Field(
        description=f"The plugin's own data, at most {PLUGIN_DATA_MAX_LEVELS} levels deep; coder-eval stores it and "
        + "does not read it."
    )


CriterionDetail = Annotated[
    JudgeDetail | ClassificationDetail | CommandDetail | PluginDetail, Field(discriminator="kind")
]
"""The per-family payload a criterion result carries, or ``None`` for a criterion with none."""


class CriterionResult(Part):
    """One criterion's verdict on one replicate."""

    type: str = Field(description="The criterion type name, e.g. 'file_exists'.")
    description: str = Field(description="What was checked, from the task YAML.")
    weight: float = Field(ge=0.0, description="The criterion's weight in the weighted score.")
    pass_threshold: float = Field(ge=0.0, le=1.0, description="The score this criterion needed to pass.")
    gating: bool = Field(description="False marks an informational criterion, excluded from the gate.")
    score: Score = Field(description="The measurement, or the explicit absence of one.")
    passed: bool | None = Field(default=None, description="None when the criterion did not produce a verdict.")
    status: CriterionStatus = Field(description="Whether the criterion ran.")
    details: StoredText | None = Field(default=None, description="The human text the checker wrote.")
    error: StoredText | None = Field(default=None, description="Why the check itself failed.")
    detail: CriterionDetail | None = Field(default=None, description="The per-family payload, when there is one.")
    usage: Usage | None = Field(default=None, description="Tokens the check's own model calls burned.")
    cost: Cost | None = Field(default=None, description="What the check's own model calls cost.")
    duration_ms: Millis | None = Field(default=None, description="How long the check took.")

    @model_validator(mode="after")
    def _gating_is_a_positive_weight(self) -> Self:
        """``gating`` IS ``weight > 0``: the criterion's own rule, held here so no constructor can disagree."""
        if self.gating != (self.weight > 0.0):
            raise ValueError(f"gating={self.gating!r} disagrees with weight={self.weight!r}")
        return self


def is_unrunnable(outcome: CriterionResult) -> bool:
    """Whether ``outcome`` is unrunnable: ``status="error"`` with no measured score.

    ``grading.checkers.unrunnable`` makes such a result. A captured exception is a measured 0.0,
    so it is not unrunnable.
    """
    return outcome.status == "error" and not isinstance(outcome.score, Measured)


class JudgeTranscriptToolCall(Part):
    """One tool call an agent judge made, reduced to what a reviewer needs to audit it."""

    tool_name: str = Field(description="The tool the judge called.")
    detail: str = Field(default="", description="The call's most telling argument, capped.")
    status: str = Field(default="unknown", description="How the call ended, as the harness reported it.")
    result_preview: str = Field(default="", description="The start of what the tool returned.")


class JudgeTranscript(Part):
    """What a judge was shown and what it answered: the sibling ``judge/<grade>-<n>.yaml``.

    A part and not a record: the store names the file and derives its position from the grade,
    and nothing reads it back. Field order is 0.12.7's YAML order, so a migrated file and a
    fresh one read alike.
    """

    duration_seconds: Seconds | None = Field(
        default=None, ge=0.0, description="How long the judge took, in seconds; None when it was not measured."
    )
    truncated: bool = Field(default=False, description="Whether any field was clipped to the budget.")
    token_usage: Usage | None = Field(default=None, description="Tokens the judge's calls burned.")
    tool_calls: list[JudgeTranscriptToolCall] = Field(
        default_factory=list, description="The agent judge's tool calls, in order; empty for an LLM judge."
    )
    judge_system_prompt: str = Field(default="", description="The system prompt the judge ran under, scrubbed.")
    judge_prompt: str = Field(default="", description="The user message the judge was shown, scrubbed.")
    raw_verdict: str = Field(default="", description="The verdict as the judge returned it, scrubbed.")


class Grade(Record):
    """One grading pass over one replicate."""

    graded_at: Stamp = Field(description="When the grading pass finished.")
    duration_ms: Millis | None = Field(default=None, description="How long grading took.")
    grader: Grader = Field(description="Who graded, where, and against what.")
    integrity: Integrity | None = Field(
        default=None,
        description="What the checkers ran on; None under tempdir, under docker unless the task sets "
        + "sandbox.docker.integrity, and on a detached grade (run --resume, evaluate), because its container "
        + "is not the one the agent ran in.",
    )
    criteria: list[CriterionResult] = Field(default_factory=list, description="The canonical criteria results.")
    weighted_score: Score = Field(description="The weighted score over the gating criteria.")
    gate: Gate = Field(description="The gate that produced the verdict.")
    verdict: Literal["PASS", "FAIL"] = Field(description="What the gate decided.")
    diagnostics: list[CriterionResult] = Field(
        default_factory=list,
        description=(
            "After a terminal agent failure: one result per criterion, from the checks that may run after a "
            "failure, and not_evaluated for the others; they cannot change the verdict."
        ),
    )
    reference_similarity: Score = Field(
        default_factory=Unmeasured, description="The reference_comparison score, carried onto the row."
    )
