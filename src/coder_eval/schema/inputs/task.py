"""``TaskDefinition``: the top-level task YAML, and the blocks only it carries.

``simulation:`` and ``dataset:`` live in their own modules, split for the module cap.
"""

from __future__ import annotations

import re
from pathlib import Path
from types import MappingProxyType
from typing import Any, Self

from pydantic import ConfigDict, Field, field_validator, model_validator

from coder_eval.schema.inputs.agent_config import ResolvedAgentConfig
from coder_eval.schema.inputs.base import Input
from coder_eval.schema.inputs.container_paths import REFERENCE_DIR_TOKEN
from coder_eval.schema.inputs.criteria import ReferenceComparisonCriterion, SuccessCriterion
from coder_eval.schema.inputs.criteria.judges import JudgeCriterion
from coder_eval.schema.inputs.dataset import Dataset
from coder_eval.schema.inputs.enums import ApiBackend
from coder_eval.schema.inputs.limits import RunLimits
from coder_eval.schema.inputs.merge_strategy import AppendField
from coder_eval.schema.inputs.sandbox import SandboxConfig
from coder_eval.schema.inputs.simulation import SimulationConfig


NORMALIZED_CRITERION_ALIASES: dict[str, dict[str, Any]] = {
    "command_not_executed": {"type": "command_executed", "min_count": 0, "max_count": 0},
}
"""Legacy criterion ``type:`` values the loader still accepts, mapped to the field overlay
applied to each before validation.

Module-level rather than local to
:meth:`TaskDefinition.check_removed_criteria_types` so the generated plugin criteria
reference can render its "Accepted aliases" table from the same declaration the loader
enforces. A hand-written alias list in that reference would be a second declaration, free
to drift from this one.

The overlay is applied as ``{**item, **overlay}`` — it OVERRIDES what the task supplied,
which is why the values are stated here in full rather than as defaults.
"""


REMOVED_CRITERION_TYPES: dict[str, str] = {
    "program_stdout_equals": "Use 'run_command' with 'expected_stdout' and 'stdout_match' instead.",
    "code_lints": "Use 'run_command' to run your linter directly instead.",
    "scored_command": "Use 'run_command' with 'score_from_stdout: true' instead.",
    "system_one_judge": "Use 'llm_judge' or 'agent_judge' to grade with a rubric instead.",
}
"""Criterion ``type:`` values that were removed, mapped to the migration hint the
resulting error carries. Module-level for the same reason as
:data:`NORMALIZED_CRITERION_ALIASES`."""


class ApiRouteContext(Input):
    """``checker_context.api_route`` — see ``TaskDefinition.checker_context`` for
    the full picture. A typed replacement for what used to be a hand-validated
    open dict: ``extra="forbid"`` catches an unknown key (e.g. a misspelled
    ``rotue:``) at load time for free, and ``model``/``params``/``env_params``
    are now real types instead of ``Any`` — a YAML ``model: 5`` is rejected here
    rather than silently ``str()``-ified into a model id downstream.
    """

    route: ApiBackend | None = Field(
        default=None,
        description=(
            "Backend the judge side (llm_judge/agent_judge) calls. Has no bearing on the simulator, "
            "which always resolves its own route independently."
        ),
    )
    model: str | None = Field(default=None, description="Model override for the resolved route.")
    params: dict[str, Any] | None = Field(
        default=None,
        description="`route: litellm` only — arbitrary passthrough kwargs to litellm.acompletion.",
    )
    env_params: dict[str, str] | None = Field(
        default=None,
        description=(
            "`route: litellm` only — maps a litellm.acompletion kwarg name to the ENV VAR NAME "
            "(never the value) to resolve it from at call time."
        ),
    )

    @model_validator(mode="after")
    def _validate_litellm_only_fields(self) -> Self:
        """``params``/``env_params`` only ever reach the litellm judge transport
        (see ``invoke_litellm_judge_async``) — on any other backend they'd be
        silently dropped, which is worse than a load-time error."""
        if (self.params is not None or self.env_params is not None) and self.route != ApiBackend.LITELLM:
            raise ValueError("checker_context.api_route.params/env_params require route: litellm")
        return self


class CheckerContext(Input):
    """Task-authored config for the success-checking side. See
    ``TaskDefinition.checker_context``'s field description for the full picture.
    """

    api_route: ApiRouteContext | None = None


class ReferenceSource(Input):
    """Defines the source for the reference solution — always a directory.

    The reference is NEVER shown to the agent being evaluated. It reaches a
    private copy only when the agent's process tree has been reaped and swept,
    and that copy lives in the grade environment's own scratch directory --
    never in the workspace, and never inside the container while the agent
    runs.

    Criteria address files inside it with the ``$REFERENCE_DIR`` token:

    - ``LLMJudgeCriterion`` / ``AgentJudgeCriterion``: name files in ``files:``
      as ``$REFERENCE_DIR/rubric.md``, or set ``include_reference: true``.
    - ``ReferenceComparisonCriterion``: names one file via ``reference_file``.

    Inline ``code`` and single-file ``file`` forms were removed: a directory is
    the only form that can be staged and digested as a unit, and a one-file
    reference is expressible as a directory containing one file.
    """

    removed_keys = MappingProxyType(
        {
            key: f"reference.{key} is not a field: a reference is always a DIRECTORY. "
            + "Move the solution into a directory and use `reference: {directory: <dir>}` "
            + "(a single-file reference is a directory containing one file). "
            + "See docs/TASK_DEFINITION_GUIDE.md#reference-solutions."
            for key in ("code", "file")
        }
    )

    directory: str = Field(
        description=(
            "Path to a directory containing the reference solution, relative to the "
            "task YAML's own directory. Exposed to criteria as the REFERENCE_DIR env "
            "var and the $REFERENCE_DIR token; copied into the grade environment's "
            "private scratch directory under driver: docker. Never readable by the "
            "agent under evaluation."
        ),
    )

    def under(self, task_dir: Path) -> Path:
        """The reference directory on the host: ``directory`` under ``task_dir``, or itself when absolute."""
        return task_dir / self.directory

    @field_validator("directory")
    @classmethod
    def _non_empty_directory(cls, v: str) -> str:
        cleaned = v.strip()
        if not cleaned:
            raise ValueError("reference.directory must be a non-empty path relative to the task YAML directory.")
        return cleaned


class _ShellCommand(Input):
    """A shell command a task runs in its sandbox, with a time limit."""

    command: str = Field(description="Shell command to execute (run via shell, supports pipes/redirects)")
    timeout: int = Field(default=30, ge=1, le=300, description="Maximum seconds to wait for the command to complete")


class PostRunCommand(_ShellCommand):
    """A command to execute after the in-run grade and before the snapshot.

    Post-run commands run inside the sandbox after the in-run grade, once the grading material is
    removed; under ``execute`` they run at the end of the agent phase. Their exit code does not
    affect pass/fail status, and the criteria do not see their effects: the preserved artifacts and
    a later detached grade do. A detached grade of a stored run does not run them again;
    ``evaluate <task> <dir> --copy`` runs them on its copy after its criteria.
    """


class PreRunCommand(_ShellCommand):
    """A command to execute before agent evaluation starts.

    Pre-run commands run inside the sandbox after setup completes but before
    the agent starts. By default (fail_on_error=True), a non-zero exit code,
    timeout, or exception aborts the replicate as ``BUILD_FAILED`` — the
    agent should not run against a broken environment.
    """

    fail_on_error: bool = Field(
        default=True,
        description=(
            "When True (default), a non-zero exit code, timeout, or exception aborts the evaluation "
            "as BUILD_FAILED. Set to False for optional/informational setup commands."
        ),
    )


class TaskDefinition(Input):
    """Everything one evaluation task declares: the prompt, the sandbox, the criteria.

    ``extra="forbid"`` like every other YAML model, so a stale or misspelled top-level key is
    named at load rather than dropped.
    """

    removed_keys = MappingProxyType(
        {
            "initial_prompt_file": "initial_prompt_file is not a field; paste the file's text into initial_prompt.",
            "working_directory_prefix": (
                "working_directory_prefix is not a field; 0.20 sends each prompt as written, so delete the key."
            ),
            "environment_notes": "environment_notes is not a field; put the text in initial_prompt.",
        }
    )

    task_id: str = Field(description="Unique identifier for this task")
    description: str = Field(description="Human-readable description of what the task is testing")
    initial_prompt: str | None = Field(default=None, description="The initial prompt to send to the agent.")
    tags: list[str] = Field(
        default_factory=list,
        description=(
            "Tags for categorizing and filtering tasks. Each tag is kebab-case, optionally namespaced "
            "as 'key:value' where both key and value are kebab-case (e.g., 'smoke', 'lifecycle:generate')."
        ),
    )
    skip: bool = Field(
        default=False,
        description=(
            "When true, the task is recorded in RunSummary.skipped_tasks at resolution time and "
            "never reaches the orchestrator. Use to quarantine known-blocked tasks without deleting "
            "the YAML — pair with a comment citing the blocker (e.g. Jira link, upstream dependency)."
        ),
    )
    # ResolvedAgentConfig: the concrete subclass is chosen by parse_agent_config, not
    # a static union, so a plugin kind validates and its subclass-only fields survive
    # model_dump().
    agent: ResolvedAgentConfig | None = Field(
        default=None,
        description=(
            "Agent configuration (resolved from experiment if omitted). Set `agent: {type: none}` for a "
            "no-op / system task: no coding agent runs and no model API call is made — coder-eval sets up "
            "the sandbox, executes pre_run, and checks the success_criteria directly. Use for system / "
            "canary checks (e.g. verifying Orchestrator or Integration Service connectivity) that reuse the "
            "eval infrastructure without involving an agent. A `type: none` task must declare no "
            "`initial_prompt` and no `simulation` (no agent reads them), and every "
            "criterion must be agent-independent (no `requires_agent` criteria such as command_executed / "
            "skill_triggered / reference_comparison / commands_efficiency)."
        ),
    )
    sandbox: SandboxConfig = Field(
        default_factory=SandboxConfig,
        description="Sandbox configuration (defaults to tempdir if omitted)",
    )
    success_criteria: list[SuccessCriterion] = Field(
        description="List of criteria that must all pass for task success",
    )
    checker_context: CheckerContext | None = Field(
        default=None,
        description=(
            "Task-authored config for the success-checking side. Currently carries only `api_route` "
            "(see ApiRouteContext), e.g. `{api_route: {route: litellm, model: gpt-5}}`: `route` selects "
            "the backend the judge side (llm_judge, agent_judge) calls, decoupled from the agent's own "
            "route; has no bearing on the simulator, which always resolves its own route independently. "
            "`model` overrides the model that route uses. Both "
            "are consumed by the orchestrator (`route_for_task`) BEFORE a checker's `Evidence` "
            "is built and baked into the resolved route's own `model` field — no criterion ever reads "
            "`checker_context` directly, only `Evidence.judge.route.model`. Credentials are always "
            "resolved from environment variables, never from this field — EXCEPT `route: litellm`, "
            "whose call is built entirely from `params`/`env_params` (no implicit fallback to the "
            "agent's own LITELLM_BASE_URL/LITELLM_AUTH_TOKEN): `params` is an arbitrary passthrough "
            "dict of extra kwargs to the underlying `litellm.acompletion` call (e.g. `{api_base: "
            "https://my-gateway/v1}`), and `env_params` maps a kwarg name to the ENV VAR NAME (not "
            "the value!) to resolve it from at call time (e.g. `{api_key: MY_GATEWAY_TOKEN, "
            "aws_access_key_id: AWS_ACCESS_KEY_ID}`) — so an arbitrary provider's config, including "
            "secrets, is representable without ever putting one in the task YAML. `model` is required "
            "when `route: litellm` (no default open-weight/gateway model). Merged field-by-field "
            "across default -> experiment-defaults -> task -> variant (same engine as `agent`/`simulation`)."
        ),
    )
    run_limits: RunLimits | None = Field(
        default=None,
        description=(
            "Run-time caps (turns, wall-clock, tokens, USD) that abort the task when exceeded. See RunLimits."
        ),
    )
    reference: ReferenceSource | None = Field(
        default=None,
        description=(
            "Reference solution for llm_judge / agent_judge and reference_comparison criteria. "
            "HIDDEN from the agent - never included in prompts."
        ),
    )
    expected_commands: int | None = Field(
        default=None,
        ge=1,
        description="Expected number of tool commands for orchestrator-level efficiency tracking",
    )
    pre_run: list[PreRunCommand] = AppendField(
        default_factory=list,
        description=(
            "Commands to execute before agent evaluation starts. "
            "By default a failing command aborts the replicate as BUILD_FAILED. "
            "Set fail_on_error=False per command to make it informational. "
            "default.yaml's pre_run runs first, then the experiment defaults', the task's, then the variant's."
        ),
    )
    post_run: list[PostRunCommand] = AppendField(
        order="reverse",
        default_factory=list,
        description=(
            "Commands to execute in the environment after the in-run grade (in `execute`, at the end of "
            "the agent phase) and before the snapshot. Their exit code does not affect "
            "pass/fail. A variant's commands run first, then the task's, the experiment defaults', then "
            "default.yaml's."
        ),
    )
    dataset: Dataset | None = Field(
        default=None,
        description=(
            "Optional dataset to fan out this task into one sub-task per row. "
            "Row values substitute into initial_prompt and success_criteria via ${row.<field>}. "
            "Expansion happens before variant resolution, so variants cannot override the dataset."
        ),
    )
    suite_id: str | None = Field(
        default=None,
        description=(
            "Set by the dataset expander on expanded row-tasks to the original task_id. "
            "Signal for suite-level pass-rate rollup reporting. Refused in an authored task file."
        ),
    )
    row_id: str | None = Field(
        default=None,
        description=(
            "Set by the dataset expander on expanded row-tasks to the value from Dataset.id_field. "
            "Refused in an authored task file."
        ),
    )
    simulation: SimulationConfig | None = Field(
        default=None,
        description=(
            "Optional multi-turn user-simulation config. When present and enabled, the orchestrator runs "
            "the task as a dialog between the coding agent and a simulated user LLM instead of "
            "the default single-shot iteration loop."
        ),
    )

    @property
    def is_none_agent(self) -> bool:
        """True when this task runs an agentless harness (``agent: {type: none}``).

        The single signal for "no coding agent runs" — read off the config class's
        ``agentless`` flag, not a kind name. An unresolved task that omits ``agent``, or one
        whose kind no layer set, is False: a bare ``BaseAgentConfig`` is not agentless.
        """
        return self.agent is not None and type(self.agent).agentless

    @property
    def simulated(self) -> bool:
        """True when a simulated user drives this task's dialog."""
        return self.simulation is not None and self.simulation.enabled

    @property
    def has_enabled_judge(self) -> bool:
        """True when an enabled ``llm_judge`` or ``agent_judge`` is among the criteria: a judge call the task makes."""
        return any(isinstance(c, JudgeCriterion) and c.enabled for c in self.success_criteria)

    @property
    def needs_prompt(self) -> bool:
        """True when the task has no ``initial_prompt`` and needs one: no simulator opens it, and an agent runs."""
        return self.initial_prompt is None and not self.simulated and not self.is_none_agent

    @property
    def arms_early_stop(self) -> bool:
        """Whether this run arms the monitor: an armed criterion, and the kill switch not thrown.

        The one home of the predicate. ``run_limits.stop_early: true`` — the removed master arm —
        is not read here: the resolver refuses it before any run reaches a monitor.
        """
        limits = self.run_limits
        if limits is not None and limits.stop_early is False:
            return False
        return any(criterion.is_stop_armed for criterion in self.success_criteria)

    @model_validator(mode="after")
    def check_a_script_sets_no_prompt(self) -> Self:
        """``simulation.turns`` holds every user turn, so ``initial_prompt`` beside it is refused.

        It runs again on the resolved task, so a variant ``initial_prompt`` is refused too.
        """
        if self.initial_prompt is not None and self.simulation is not None and self.simulation.scripted:
            raise ValueError(
                "'initial_prompt' cannot be set beside 'simulation.turns': turns[0] is the first prompt. "
                + "Remove initial_prompt, or put the prompt first in simulation.turns."
            )
        return self

    @model_validator(mode="after")
    def check_reference_consumers_have_a_reference(self) -> Self:
        """Reject criteria that DEMAND the reference when no ``reference:`` block is set.

        These degrade otherwise — ``reference_comparison`` deterministically scores
        0.0, a ``$REFERENCE_DIR/...`` entry in ``files:`` records a missing file, and
        such a ``json_schema`` escalates at grade. Catch it at load time instead.

        ``include_reference`` is deliberately NOT an offender, even when true: its
        documented contract is "silently omitted if no reference is configured", it
        DEFAULTS to true, and most judge tasks legitimately run without a reference.
        (Keying on ``model_fields_set`` to catch only an explicit ``true`` doesn't
        work either — a ``model_dump()`` round-trip marks every field as set.)
        """
        if self.reference is not None:
            return self
        offenders: list[str] = []
        for c in self.success_criteria:
            if isinstance(c, ReferenceComparisonCriterion):
                offenders.append(f"{c.type} (needs a reference to compare against)")
            offenders.extend(
                f"{c.type} ({field}: uses {REFERENCE_DIR_TOKEN})" for field in c.token_fields(REFERENCE_DIR_TOKEN)
            )
        if offenders:
            raise ValueError(
                "These criteria consume the reference solution but the task defines no "
                + f"'reference:' block: {offenders}. Add `reference: {{directory: <path>}}`."
            )
        return self

    @model_validator(mode="after")
    def check_suite_thresholds_require_dataset(self) -> Self:
        """Across-row suite_thresholds only make sense for dataset-backed tasks.

        Skipped for expanded row-tasks (``suite_id`` set), which have dataset
        cleared by design — the original parent task already passed this check.
        """
        if self.dataset is None and self.suite_id is None:
            for c in self.success_criteria:
                # Direct attribute access, not getattr: declared on
                # BaseSuccessCriterion, so pyright can see a rename.
                if c.suite_thresholds:
                    raise ValueError(
                        f"success_criteria[{c.type!r}].suite_thresholds requires a dataset: block "
                        + "(thresholds are evaluated on aggregated across-row metrics)"
                    )
        return self

    @field_validator("tags")
    @classmethod
    def validate_tags(cls, v: list[str]) -> list[str]:
        """Validate tags are kebab-case, optionally namespaced as 'key:value'.

        Each side of an optional single colon must be lowercase kebab-case (a-z0-9, hyphens
        between segments). Examples: 'smoke', 'uipath-python', 'lifecycle:generate',
        'connector:google-tasks'. Rejected: leading/trailing colons, multiple colons,
        underscores, uppercase, spaces.
        """
        tag_pattern = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)*(:[a-z0-9]+(-[a-z0-9]+)*)?$")
        for tag in v:
            if not tag_pattern.fullmatch(tag):
                msg = (
                    f"Tag '{tag}' must be lowercase kebab-case, optionally namespaced as "
                    "'key:value' (e.g., 'smoke', 'uipath-python', 'lifecycle:generate')"
                )
                raise ValueError(msg)
        return v

    @field_validator("success_criteria", mode="before")
    @classmethod
    def check_removed_criteria_types(cls, v: Any) -> Any:
        """Normalize legacy criterion aliases and error on removed types."""
        if isinstance(v, list):
            normalized: list[Any] = []
            for item in v:
                if isinstance(item, dict) and isinstance(ctype := item.get("type"), str):
                    if ctype in REMOVED_CRITERION_TYPES:
                        raise ValueError(f"Criterion type '{ctype}' is not supported. {REMOVED_CRITERION_TYPES[ctype]}")
                    if ctype in NORMALIZED_CRITERION_ALIASES:
                        # HAZARD: the overlay WINS, and the order is load-bearing. A
                        # legacy `command_not_executed` with `min_count: 2` still
                        # means "was NOT run"; letting that count survive inverts it.
                        item = {**item, **NORMALIZED_CRITERION_ALIASES[ctype]}
                normalized.append(item)
            return normalized
        return v


class ResolvedTask(TaskDefinition):
    """A task after all five layers: the rules that read a field an experiment layer may set.

    ``resolve_variant_task`` validates each resolved task through this class once. A task file
    validates as a ``TaskDefinition``, so a prompt, a simulation or a ``type: none`` that an
    experiment layer supplies satisfies these rules.
    """

    model_config = ConfigDict(hide_input_in_errors=True)

    @model_validator(mode="after")
    def check_prompt_required(self) -> Self:
        """A prompt is required unless simulation writes the opener or no agent runs.

        ``check_none_agent`` additionally rejects a prompt on a ``type: none`` task.
        """
        if self.needs_prompt:
            raise ValueError(
                "'initial_prompt' must be provided "
                + "(unless 'simulation.enabled' is true, in which case the simulator generates the opener, "
                + "or 'agent.type' is 'none', in which case no agent runs)"
            )
        return self

    @model_validator(mode="after")
    def check_none_agent(self) -> Self:
        """Validate the no-op agent (``agent: {type: none}``) contract.

        A ``type: none`` task runs no coding agent and makes no model API call, so:

        - It must declare no ``initial_prompt`` and no
          enabled ``simulation`` — there is no agent to read a prompt or hold a
          dialog, so setting them is a silent no-op; reject loudly instead.
        - Every criterion must be agent-independent: criteria with
          ``requires_agent=True`` (e.g. command_executed, skill_triggered,
          reference_comparison, commands_efficiency) inspect the agent's
          trajectory, which does not exist when no agent runs.
        """
        if not self.is_none_agent:
            return self
        if self.initial_prompt is not None:
            raise ValueError(
                "A 'type: none' task must not set 'initial_prompt' "
                + "(no agent runs to read it). Remove the prompt or pick a real agent type."
            )
        if self.simulated:
            raise ValueError(
                "A 'type: none' task cannot enable 'simulation' (no agent for the simulator to talk to). "
                + "Remove the simulation block or pick a real agent type."
            )
        offending = sorted({c.type for c in self.success_criteria if c.requires_agent})
        if offending:
            raise ValueError(
                f"A 'type: none' task cannot use criteria that require an agent trajectory: {offending}. "
                + "Use agent-independent criteria (run_command, file_exists, file_contains, json_check, "
                + "file_matches_regex, file_check, ...)."
            )
        return self
