"""``execution.json``: how the agent phase ran, folded from the runner lines of the stream.

A derived view, like the trajectory. The reducer folds ``src: runner`` lines into it at the end
of the execute phase and ``RunStore`` writes it once; the stream stays the truth. Nothing here
is a verdict — :func:`coder_eval.schema.status.status` combines :class:`Outcome` with the
grades.
"""

from __future__ import annotations

from typing import Literal, Self

from pydantic import Field, JsonValue, model_validator

from coder_eval.schema.inputs.container_paths import IMAGE_VERSIONS_PATH
from coder_eval.schema.inputs.routing import ApiRoute
from coder_eval.schema.inputs.task import TaskDefinition
from coder_eval.schema.records.common import (
    Cost,
    ErrorCategory,
    FailureBoundary,
    Millis,
    Outcome,
    Part,
    Record,
    ReplicateKey,
    Seconds,
    Stamp,
    Usage,
)
from coder_eval.schema.records.extension import HarnessInfo


Isolation = Literal["none", "container"]
"""How isolated the agent's processes were: the host or a container.

Declared here because the record is the surface that persists it; ``env.EnvCapabilities``
imports it so a driver and its record cannot name two different sets.
"""

BudgetName = Literal["input_tokens", "output_tokens", "total_tokens", "usd"]
"""Which cap a run is over."""


EarlyStopReason = Literal["criterion_passed", "criterion_failed", "decision_budget_exceeded"]
"""Why an early-stop-on-criterion run was cut short. All three gate through the same weighted gate."""

DialogStopReason = Literal[
    "criteria_passed",
    "stop_token",
    "max_turns",
    "tool_call_cap",
    "budget",
    "error",
    "run_limit_exceeded",
    "agent_crashed",
]
"""Why a simulated dialog terminated."""


class Identity(Part):
    """Which replicate of which run this record describes."""

    run_id: str = Field(description="The run this replicate belongs to.")
    task_id: str = Field(description="The task id.")
    variant_id: str = Field(description="The experiment variant, or 'default'.")
    replicate: int = Field(ge=0, description="Zero-based replicate index.")
    row_id: str | None = Field(default=None, description="The dataset row this replicate ran, when there was one.")
    suite_id: str | None = Field(default=None, description="The suite this task belongs to, when there is one.")
    execution_nonce: str | None = Field(
        default=None,
        description="The nonce this execution tagged its provider calls with; None when no gateway route was used.",
    )


def identity_of(
    key: ReplicateKey, *, run_id: str, task: TaskDefinition | None = None, nonce: str | None = None
) -> Identity:
    """The identity every execution record of ``key`` carries; no task gives no row or suite id."""
    return Identity(
        run_id=run_id,
        task_id=key.task_id,
        variant_id=key.variant_id,
        replicate=key.replicate,
        row_id=task.row_id if task is not None else None,
        suite_id=task.suite_id if task is not None else None,
        execution_nonce=nonce,
    )


class PlanRef(Part):
    """A pointer into ``plan.json``. The plan is the config record; nothing is copied."""

    task_key: ReplicateKey = Field(description="The plan entry this execution ran.")
    plan_digest: str = Field(description="sha256 of the plan the run was compiled from.")


class ExecutionError(Part):
    """Why the agent phase failed. ``None`` on the record means it did not."""

    category: ErrorCategory | None = Field(
        default=None, description="The persisted taxonomy value; None when nothing classified the failure."
    )
    boundary: FailureBoundary | None = Field(
        default=None,
        description=(
            "Whose fault the failure was; None only on a record that coder-eval migrate converted from an "
            "older release."
        ),
    )
    message: str = Field(description="The failure text.")
    retryable: bool = Field(
        default=False,
        description=(
            "Whether the error's kind is transient, so the retry table allows a retry; the run's retry option and "
            + "the tool-call guard can still have stopped one. On a record that coder-eval migrate converted, the "
            + "0.12 value: whether the kind had a retry at the dialog iteration of the error, also when the turn "
            + "had spent its retries."
        ),
    )
    component: str | None = Field(default=None, description="Which part of the pipeline raised.")
    attempt: int | None = Field(default=None, description="One-based attempt the failure happened on.")
    exception_type: str | None = Field(default=None, description="The exception class name.")
    stack_trace: str | None = Field(default=None, description="The traceback, as captured.")
    stdout_tail: str | None = Field(default=None, description="The tail of the harness's stdout.")
    stderr_tail: str | None = Field(default=None, description="The tail of the harness's stderr.")
    error_tip: str | None = Field(default=None, description="An operator-facing hint for this category.")
    retry_delay_seconds: Seconds | None = Field(
        default=None,
        description=(
            "How long the runner waited before the attempt that ended the phase; None on a first attempt. On a "
            + "record that coder-eval migrate converted, the 0.12 value: a jittered backoff that 0.12 computed for a "
            + "next retry, not a wait that occurred; 0.0 when is_retryable was false."
        ),
    )
    disk_usage_gb: float | None = Field(default=None, description="Disk in use when a disk_full failure was raised.")
    memory_usage_gb: float | None = Field(default=None, description="Memory in use when an OOM was raised.")
    occurred_at: Stamp | None = Field(default=None, description="When the failure was observed.")


class PhaseTiming(Part):
    """The execute phase's wall clock, in milliseconds. ``None`` is unmeasured."""

    setup_ms: Millis | None = Field(default=None, description="Workspace build and pre-run.")
    agent_ms: Millis | None = Field(default=None, description="The agent turns.")
    teardown_ms: Millis | None = Field(
        default=None, description="Post-run, which runs after the in-run grade; None when the task has no post_run."
    )
    total_ms: Millis | None = Field(
        default=None, description="From the first stream line to the outcome line; post_run is not in it."
    )


class Versions(Part):
    """What produced the run: coder-eval itself, the interpreter, the harness and the host tools."""

    coder_eval: str | None = Field(default=None, description="The coder-eval version that ran the replicate.")
    python: str | None = Field(default=None, description="The interpreter version on the host.")
    harness_cli: str | None = Field(default=None, description="The harness CLI version found in the environment.")
    git_commit: str | None = Field(default=None, description="The coder-eval commit.")
    skills_git_commit: str | None = Field(
        default=None,
        description=(
            "The short commit of the git checkout that contains the first staged plugin source (the nearest "
            + "enclosing checkout, which is the skills repository when the source is its root or one of its "
            + "folders); None when no plugin is staged or the source is in no checkout."
        ),
    )
    tool_plugins: dict[str, str] | None = Field(
        default=None, description="Tool name -> version, as the workspace step measured them."
    )
    packages: dict[str, str] = Field(
        default_factory=dict, description="Host tool and package versions, e.g. anthropic, uv, claude_code_cli."
    )
    installed_tools: dict[str, str] | None = Field(
        default=None, description="Packages the workspace build installed into the environment."
    )
    image_versions: dict[str, str] | None = Field(
        default=None,
        description=(
            f"Name -> version from the image's {IMAGE_VERSIONS_PATH}; None when the environment has no image "
            + "or the image declares none."
        ),
    )


class EnvironmentInfo(Part):
    """Where the agent ran, and what the harness reported about itself while it did."""

    kind: Literal["local", "docker", "harbor"] = Field(description="Which environment implementation ran.")
    isolation: Isolation = Field(description="How isolated the agent's processes were.")
    image: str | None = Field(default=None, description="The container image name, under docker.")
    image_digest: str | None = Field(default=None, description="The image digest, when it is known.")
    user: str | None = Field(default=None, description="The user the agent ran as: 'root' or a uid.")
    versions: Versions = Field(default_factory=Versions, description="Versions observed at execute time.")
    reported: dict[str, JsonValue] = Field(
        default_factory=dict,
        description="What the harness and the route reported about themselves, keyed by the writer's vocabulary.",
    )


class CommandResult(Part):
    """One ``pre_run`` or ``post_run`` command."""

    command: str = Field(description="The command as the task definition wrote it.")
    exit_code: int | None = Field(default=None, description="The exit code; None when it never started or timed out.")
    stdout: str = Field(default="", description="Captured stdout.")
    stderr: str = Field(default="", description="Captured stderr.")
    duration_ms: Millis | None = Field(default=None, description="How long it ran.")
    error: str | None = Field(default=None, description="Why it could not be executed.")


class EarlyStopInfo(Part):
    """Why and when the run stopped early. Present on the record means it did."""

    reason: EarlyStopReason = Field(description="Which of the three early-stop conditions fired.")
    deciding_criterion_type: str = Field(description="Type of the criterion whose live verdict fired the stop.")
    deciding_criterion_description: str = Field(description="Human-readable label of the deciding criterion.")
    armed_criteria: list[str] = Field(default_factory=list, description="'type: description' for the armed set.")
    sdk_turn_index: int = Field(description="Main-thread model turns started at the stop.")
    tool_call_index: int = Field(description="One-based index of the tool call that decided the stop.")
    elapsed_seconds: Seconds = Field(description="Wall-clock seconds from the first agent-start event to the stop.")
    tool_calls_remaining_at_stop: int | None = Field(
        default=None, description="max_tool_calls minus tool_call_index; None when the cap is unset."
    )
    gate_threshold: float = Field(ge=0.0, le=1.0, description="The weighted-gate threshold in effect for this stop.")


class DialogInfo(Part):
    """One simulated dialog trajectory. ``None`` on the record means simulation was off."""

    n_trials: int = Field(ge=1, description="Trials the task was expanded into.")
    trial_index: int = Field(ge=0, description="Zero-based trial number within (task, variant).")
    total_turns: int = Field(ge=0, description="User-agent exchanges completed.")
    stop_reason: DialogStopReason = Field(description="Why the dialog terminated.")
    simulator_model: str | None = Field(default=None, description="The model that played the user.")
    simulator_usage: Usage = Field(default_factory=Usage, description="Tokens the simulator burned.")
    simulator_failures: int = Field(
        default=0,
        ge=0,
        description="Simulator calls that raised, gave no text, or whose reply the provider cut or refused.",
    )
    cost: Cost | None = Field(default=None, description="What the simulator's turns cost.")
    route: ApiRoute | None = Field(default=None, description="The route the simulator ran on.")


class WorkspaceInfo(Part):
    """Where the agent's files ended up."""

    path: str = Field(description="The workspace path, as the environment saw it.")
    snapshot_ref: str | None = Field(default=None, description="The snapshot the grade adopted, when there was one.")
    tree_digest: str | None = Field(default=None, description="A digest over the workspace tree.")
    changed_files: int | None = Field(default=None, description="How many files the agent changed.")
    plugin_root: str | None = Field(
        default=None,
        description="The staged plugin root, as the environment saw it; None when nothing was staged "
        + "(no plugins, or a tempdir run that references the source).",
    )


class ExecutionRecord(Record):
    """What the execute phase did. Written once per replicate, derived from ``stream.jsonl``."""

    identity: Identity = Field(description="Which replicate of which run.")
    plan_ref: PlanRef = Field(description="The plan entry and digest this execution ran.")
    outcome: Outcome = Field(description="How the agent phase ended.")
    error: ExecutionError | None = Field(default=None, description="Why it failed, when it did.")
    log_tail: str | None = Field(
        default=None, description="The tail of the task log. A run can leave one without failing."
    )
    started_at: Stamp | None = Field(default=None, description="When the execute phase started.")
    ended_at: Stamp | None = Field(default=None, description="When the execute phase ended.")
    timing: PhaseTiming = Field(default_factory=PhaseTiming, description="The phase's wall-clock buckets.")
    environment: EnvironmentInfo = Field(description="Where the agent ran.")
    harness: HarnessInfo = Field(description="Which harness ran, and what it asked for and applied.")
    pre_run: list[CommandResult] = Field(default_factory=list, description="The pre-run commands.")
    post_run: list[CommandResult] = Field(default_factory=list, description="The post-run commands.")
    early_stop: EarlyStopInfo | None = Field(default=None, description="Set when the run stopped early.")
    dialog: DialogInfo | None = Field(default=None, description="Set in dialog mode.")
    workspace: WorkspaceInfo | None = Field(default=None, description="Where the agent's files ended up.")
    model_turns: int | None = Field(
        default=None,
        description="Main-thread model turns the monitor counted. None when nothing counted them.",
    )
    usage: Usage = Field(default_factory=Usage, description="Token totals, copied from the trajectory.")
    cost: Cost = Field(
        default_factory=Cost,
        description="Agent spend, copied from the trajectory. A TIMEOUT row's cost is a floor (complete is false): "
        + "the kill lost an in-flight turn.",
    )

    @model_validator(mode="after")
    def _one_key_per_record(self) -> Self:
        """``identity`` and ``plan_ref.task_key`` name the same replicate, or the record is wrong.

        A row reads its key from one and its task and variant from the other, so two spellings
        would file a row under a key whose directory holds nothing.
        """
        key = self.plan_ref.task_key
        named = (self.identity.variant_id, self.identity.task_id, self.identity.replicate)
        if named != (key.variant_id, key.task_id, key.replicate):
            raise ValueError(f"identity {named} and plan_ref.task_key {key} name different replicates")
        return self
