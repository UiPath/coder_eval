"""``run.json`` and ``rows.jsonl``: one :class:`RowSummary` per planned replicate, plus tallies.

:func:`row_summary` is the one builder. Every field a row carries either comes from a record or
from a view over the trajectory — nothing is stored twice and nothing is re-derived downstream.
The field names are 0.12.7's, so a migrated run compares name for name.

:class:`Tally` is built by :mod:`coder_eval.schema.records.tally`, which holds the rate and cost
rules; this module holds their shapes.
"""

from __future__ import annotations

from typing import Any, Self

from pydantic import Field, model_validator

from coder_eval.schema.records import views
from coder_eval.schema.records.common import (
    Cost,
    ErrorCategory,
    FailureBoundary,
    Millis,
    Outcome,
    Part,
    Record,
    ReplicateKey,
    Score,
    Seconds,
    Stamp,
    Unmeasured,
    as_score,
    reports_tokens,
    seconds,
    sum_costs,
    sum_int_measured,
)
from coder_eval.schema.records.execution import EarlyStopReason, ExecutionRecord
from coder_eval.schema.records.extension import TurnEntry
from coder_eval.schema.records.grade import CriterionResult, Grade
from coder_eval.schema.records.plan import TaskPlan
from coder_eval.schema.records.replicate import Replicate
from coder_eval.schema.records.suite import ExperimentStatistics, SuiteVerdict
from coder_eval.schema.status import FinalStatus, ReportBucket, report_bucket


ROW_ERROR_MESSAGE_MAX_CHARS = 400
"""How much of an error message a row carries. The whole text stays on the execution record."""


class IterationDigest(Part):
    """The six per-turn numbers a row carries, so no renderer reopens the trajectory."""

    iteration: int = Field(description="The turn number.")
    duration_seconds: Seconds | None = Field(default=None, description="The turn's wall clock, in seconds.")
    command_count: int = Field(description="Tool calls issued in this attempt.")
    assistant_turn_count: int | None = Field(
        default=None, description="Agent messages the harness counted; None when it counted none."
    )
    crashed: bool = Field(description="Whether the attempt crashed or timed out.")
    crash_reason: str | None = Field(default=None, description="Why it crashed or timed out; None when it did not.")


class RowSummary(Part):
    """One planned replicate, as ``run.json`` and ``rows.jsonl`` carry it.

    Every name outside the first block is the older ``run.json`` row's own name, so a
    migrated run is compared field for field with no mapping table; ``ended_at`` alone is new.
    """

    key: ReplicateKey = Field(description="The replicate this row summarises.")
    row_id: str | None = Field(default=None, description="The dataset row that was run.")
    suite_id: str | None = Field(default=None, description="The suite the task belongs to.")
    category: ReportBucket = Field(
        description="Which reporting bucket the status and the error boundary put the row in."
    )
    outcome: Outcome | None = Field(default=None, description="How the agent phase ended; None when it never ran.")
    harness_kind: str | None = Field(default=None, description="The harness that ran the replicate.")
    harness_version: str | None = Field(default=None, description="The harness CLI version.")
    quarantine: str | None = Field(
        default=None, description="Why a record could not be read. A torn record is a field, never a renamed file."
    )
    has_grade: bool = Field(
        default=False,
        description="Whether the replicate has a grade, a diagnostic one after an execution fact included.",
    )

    task_id: str = Field(description="The task id.")
    variant_id: str | None = Field(default=None, description="The experiment variant.")
    replicate_index: int | None = Field(default=None, description="Zero-based replicate index.")
    status: FinalStatus = Field(description="The derived status.")
    weighted_score: Score = Field(description="The last grade's weighted score.")
    duration: Seconds | None = Field(default=None, description="The execute phase's wall clock, in seconds.")
    ended_at: Stamp | None = Field(default=None, description="When the execute phase ended.")
    iteration_count: int = Field(default=0, description="Turns the replicate ran.")
    tags: list[str] = Field(default_factory=list, description="The task's tags.")
    task_path: str | None = Field(
        default=None, description="The task file's path, its directory made real (absolute, links resolved)."
    )
    iterations: list[IterationDigest] = Field(default_factory=list, description="One digest per turn.")
    startup_ms: Millis | None = Field(default=None, description="Sum of the turns' head buckets.")
    generation_ms: Millis | None = Field(default=None, description="Sum of the turns' generation buckets.")
    tool_ms: Millis | None = Field(default=None, description="Sum of the turns' tool buckets.")
    teardown_ms: Millis | None = Field(default=None, description="Sum of the turns' tail buckets.")
    agent_wall_ms: Millis | None = Field(
        default=None, description="Sum of the turns' wall clocks: the agent's own time, without setup or grading."
    )
    setup_ms: Millis | None = Field(default=None, description="Workspace build and pre-run of the execute phase.")
    grading_ms: Millis | None = Field(default=None, description="How long the last grade took.")
    model_used: str | None = Field(
        default=None, description="The model the harness reported, else the model requested."
    )
    reference_similarity: Score = Field(default_factory=Unmeasured, description="The reference_comparison score.")
    input_tokens: int | None = Field(default=None, description="Uncached prompt tokens, not the full prompt.")
    output_tokens: int | None = Field(default=None, description="Completion tokens.")
    cache_creation_input_tokens: int | None = Field(default=None, description="Prompt tokens written to the cache.")
    cache_read_input_tokens: int | None = Field(default=None, description="Prompt tokens served from the cache.")
    total_tokens: int | None = Field(default=None, description="Full prompt plus completion.")
    total_cost_usd: float | None = Field(default=None, description="Agent plus check plus simulator spend.")
    agent_cost_usd: float | None = Field(default=None, description="Subject-agent spend alone.")
    cost_complete: bool = Field(
        default=True,
        description=(
            "False when any part of total_cost_usd is a floor: the agent's, a check's or the simulator's spend."
        ),
    )
    judge_cost_usd: float | None = Field(default=None, description="What the checks' own model calls cost.")
    simulator_cost_usd: float | None = Field(default=None, description="Simulator spend, in dialog mode.")
    error_message: str | None = Field(default=None, description="The failure text, capped for the index.")
    error_category: ErrorCategory | None = Field(default=None, description="The persisted taxonomy value.")
    error_boundary: FailureBoundary | None = Field(default=None, description="Whose fault the failure was.")
    expected_commands: int | None = Field(default=None, description="The task's expected_commands target.")
    actual_commands: int | None = Field(default=None, description="Tool calls the agent issued.")
    commands_efficiency: Score = Field(default_factory=Unmeasured, description="expected / max(actual, expected).")
    agent_config: dict[str, Any] | None = Field(default=None, description="The resolved agent config, dumped.")
    sdk_options: dict[str, Any] | None = Field(default=None, description="The vendor options the launch built.")
    installed_tools: dict[str, str] | None = Field(default=None, description="Packages the build installed.")
    tool_calls_exhausted: bool = Field(
        default=False, description="Whether the tool-call cap ended the run or one of its attempts."
    )
    max_turns_exhausted: bool = Field(default=False, description="Whether the model-turn cap ended the run.")
    expected_tool_calls_overage: list[int] | None = Field(
        default=None, description="[visible_turns, expected] when the target was exceeded."
    )
    total_turns: int = Field(default=0, description="The harness's own inner-loop turn counts, summed.")
    visible_turns: int = Field(default=0, description="Tool calls plus a final reply: what the timeline renders.")
    expected_tool_calls: int | None = Field(default=None, description="The run_limits.expected_tool_calls target.")
    model_turns: int | None = Field(default=None, description="Main-thread model turns the monitor counted.")
    expected_turns: int | None = Field(default=None, description="The run_limits.expected_turns target.")
    expected_turns_overage: list[int] | None = Field(
        default=None, description="[model_turns, expected] when the target was exceeded."
    )
    has_final_reply: bool = Field(default=False, description="Whether any turn produced a final reply.")
    stopped_early: bool = Field(default=False, description="Whether an armed criterion cut the run short.")
    early_stop_reason: EarlyStopReason | None = Field(default=None, description="Which early-stop condition fired.")
    tool_calls_remaining_at_stop: int | None = Field(default=None, description="Cap headroom left at the stop.")
    gate_threshold: float | None = Field(default=None, description="The weighted-gate threshold at the stop.")


def assistant_turns(row: RowSummary) -> int | None:
    """The harness's agent-message counts over the row's attempts; None when it counted none."""
    return sum_int_measured(digest.assistant_turn_count for digest in row.iterations)


class PassAtK(Part):
    """pass@k and pass^k at one k, averaged over the problems with at least k graded replicates."""

    k: int = Field(ge=1, description="Tries per problem.")
    problems: int = Field(ge=1, description="Problems (variant, task, dataset row) with at least k graded replicates.")
    pass_at_k: float = Field(ge=0.0, le=1.0, description="Mean chance that at least one of k tries succeeds.")
    pass_hat_k: float = Field(ge=0.0, le=1.0, description="pass^k: mean chance that all k tries succeed.")


class Tally(Part):
    """Counts, rates and cost floors over a set of rows. Built by ``tally.rollup``."""

    rows: int = Field(default=0, description="Rows in the set.")
    succeeded: int = Field(default=0, description="Rows in the succeeded bucket.")
    failed: int = Field(default=0, description="Rows in the failed bucket.")
    error: int = Field(default=0, description="Rows in the error bucket.")
    infra_error: int = Field(
        default=0,
        description=(
            "Rows that errored on provider, sandbox or framework infrastructure; excluded from both "
            "sides of every rate."
        ),
    )
    ungraded: int = Field(default=0, description="Rows never measured; excluded from both sides of every rate.")
    measured: int = Field(default=0, description="Graded rows that carry a recorded verdict. Gates the rates.")
    token_budget_exceeded: int = Field(default=0, description="Subset of failed where a token cap tripped.")
    cost_budget_exceeded: int = Field(default=0, description="Subset of failed where the cost cap tripped.")
    graded: int = Field(default=0, description="rows minus ungraded minus infra_error: the denominator of both rates.")
    pass_rate: Score = Field(
        default_factory=Unmeasured, description="succeeded / graded. Unmeasured when nothing produced a verdict."
    )
    error_share: Score = Field(
        default_factory=Unmeasured, description="error / graded, on the same denominator as pass_rate."
    )
    pass_at: list[PassAtK] = Field(
        default_factory=list,
        description="One entry per k from 1 to the most graded replicates of a problem; empty when there is no rate.",
    )
    cost_incomplete: int = Field(default=0, description="Rows whose recorded spend is a floor.")
    cost_complete: bool = Field(default=True, description="False when any row's spend is incomplete.")
    agent_cost_usd: float | None = Field(default=None, description="Subject-agent spend across the rows.")
    eval_overhead_cost_usd: float | None = Field(default=None, description="Check plus simulator spend.")
    total_cost_usd: float | None = Field(default=None, description="What the rows cost in total.")
    suite: SuiteVerdict | None = Field(
        default=None,
        description="The across-row verdict of one suite under one variant; set on `by_variant_suite` tallies only.",
    )

    @model_validator(mode="after")
    def _buckets_account_for_every_row(self) -> Self:
        buckets = self.succeeded + self.failed + self.error + self.infra_error + self.ungraded
        if buckets != self.rows:
            raise ValueError(f"tally buckets do not account for every row: {buckets} != {self.rows}")
        graded = self.rows - self.ungraded - self.infra_error
        if self.graded != graded:
            raise ValueError(f"graded must be rows minus ungraded minus infra_error: {self.graded} != {graded}")
        return self


class Tallies(Part):
    """The run tally and the same rollup grouped three ways."""

    run: Tally = Field(default_factory=Tally, description="Over every row.")
    by_variant: dict[str, Tally] = Field(default_factory=dict, description="Keyed by variant id.")
    by_suite: dict[str, Tally] = Field(default_factory=dict, description="Keyed by suite id.")
    by_task: dict[str, Tally] = Field(default_factory=dict, description="Keyed by task id, across replicates.")
    by_variant_suite: dict[str, Tally] = Field(
        default_factory=dict,
        description=(
            "Keyed by '<variant id>/<suite id>', for the rows that belong to a suite: where a suite's "
            "verdict lives, one per variant, because a verdict pooled across variants compares nothing."
        ),
    )
    experiment: ExperimentStatistics | None = Field(
        default=None, description="The cross-variant statistics; None unless the run has two or more variants."
    )


class RunIndex(Record):
    """``run.json``: the typed rows and their tallies, composed from ``rows.jsonl``. The file
    also has keys this schema does not list: the older header keys and ``task_results``.

    Those keys are merged at write time for evalboard and older readers, and are not fields of
    this model.
    """

    run_id: str = Field(description="The run identifier.")
    experiment_id: str = Field(description="The experiment this run belongs to, or 'default'.")
    created_at: Stamp | None = Field(default=None, description="When the plan the run came from was compiled.")
    plan_digest: str = Field(description="sha256 of the plan the rows were produced under.")
    rows: list[RowSummary] = Field(default_factory=list, description="One row per planned replicate.")
    tallies: Tallies = Field(default_factory=Tallies, description="The rollups over those rows.")
    quarantined_keys: list[ReplicateKey] = Field(
        default_factory=list,
        description=(
            "Keys a stored row named that the plan does not carry. They get no row, because the plan is"
            " the source of truth for the key set, so they are reported here instead of dropped."
        ),
    )


def row_summary(replicate: Replicate, *, quarantine: str | None = None) -> RowSummary:
    """Build one executed replicate's row. Every computed field reads a fact of the replicate or a
    view; nothing is re-derived downstream.

    Raises:
        ValueError: the replicate has no execution record (its row is :func:`not_started_row`).
    """
    execution = replicate.executed()
    task_plan, verdict = replicate.task_plan, replicate.last_grade
    usage = execution.usage
    buckets = replicate.timing
    judge_cost = _checks_cost(verdict)
    simulator_cost = execution.dialog.cost.usd if execution.dialog and execution.dialog.cost else None
    agent_cost = execution.cost.usd
    overage = replicate.tool_calls_overage
    turns_overage = views.expected_turns_overage(task_plan, execution)
    early_stop = execution.early_stop
    return RowSummary(
        key=execution.plan_ref.task_key,
        row_id=execution.identity.row_id,
        suite_id=execution.identity.suite_id,
        category=replicate.category,
        outcome=execution.outcome,
        harness_kind=execution.harness.kind,
        harness_version=execution.harness.version,
        quarantine=quarantine,
        task_id=execution.identity.task_id,
        variant_id=execution.identity.variant_id,
        replicate_index=execution.identity.replicate,
        status=replicate.status,
        weighted_score=verdict.weighted_score if verdict is not None else Unmeasured(),
        has_grade=verdict is not None,
        duration=seconds(execution.timing.total_ms),
        ended_at=execution.ended_at,
        iteration_count=replicate.iteration_count,
        tags=task_plan.row_tags,
        task_path=task_plan.row_task_path,
        iterations=[_iteration_digest(entry, replicate) for entry in replicate.entries],
        startup_ms=buckets.head_ms,
        generation_ms=buckets.generation_ms,
        tool_ms=buckets.tool_ms,
        teardown_ms=buckets.tail_ms,
        agent_wall_ms=views.agent_wall_ms(replicate.entries),
        setup_ms=execution.timing.setup_ms,
        grading_ms=verdict.duration_ms if verdict is not None else None,
        model_used=replicate.model_used,
        reference_similarity=verdict.reference_similarity if verdict is not None else Unmeasured(),
        input_tokens=usage.uncached_input,
        output_tokens=usage.output,
        cache_creation_input_tokens=usage.cache_creation,
        cache_read_input_tokens=usage.cache_read,
        total_tokens=_total_tokens(execution),
        total_cost_usd=sum_costs(agent_cost, judge_cost, simulator_cost),
        agent_cost_usd=agent_cost,
        cost_complete=_cost_complete(task_plan, execution, verdict),
        judge_cost_usd=judge_cost,
        simulator_cost_usd=simulator_cost,
        error_message=_capped(execution.error.message if execution.error is not None else None),
        error_category=execution.error.category if execution.error is not None else None,
        error_boundary=execution.error.boundary if execution.error is not None else None,
        expected_commands=replicate.expected_commands,
        actual_commands=replicate.actual_commands,
        commands_efficiency=as_score(replicate.commands_efficiency),
        agent_config=views.agent_config(task_plan),
        sdk_options=views.launch_options(execution),
        installed_tools=execution.environment.versions.installed_tools,
        **replicate.cap_flags,
        expected_tool_calls_overage=list(overage) if overage is not None else None,
        total_turns=replicate.total_turns,
        visible_turns=replicate.visible_turns,
        expected_tool_calls=views.recorded_run_limit(task_plan, lambda limits: limits.expected_tool_calls),
        model_turns=execution.model_turns,
        expected_turns=views.recorded_run_limit(task_plan, lambda limits: limits.expected_turns),
        expected_turns_overage=list(turns_overage) if turns_overage is not None else None,
        has_final_reply=replicate.has_final_reply,
        stopped_early=early_stop is not None,
        early_stop_reason=early_stop.reason if early_stop is not None else None,
        tool_calls_remaining_at_stop=early_stop.tool_calls_remaining_at_stop if early_stop is not None else None,
        gate_threshold=early_stop.gate_threshold if early_stop is not None else None,
    )


def not_started_row(task_plan: TaskPlan, *, quarantine: str | None = None) -> RowSummary:
    """The row for a planned replicate nothing has written yet: the index has one row per key."""
    row_status = FinalStatus.NOT_GRADED
    return RowSummary(
        key=task_plan.key,
        category=report_bucket(row_status, boundary=None),
        harness_kind=task_plan.harness.kind,
        harness_version=task_plan.harness.version,
        quarantine=quarantine,
        task_id=task_plan.key.task_id,
        variant_id=task_plan.key.variant_id,
        replicate_index=task_plan.key.replicate,
        status=row_status,
        weighted_score=Unmeasured(),
        tags=task_plan.row_tags,
        task_path=task_plan.row_task_path,
    )


def _iteration_digest(entry: TurnEntry, replicate: Replicate) -> IterationDigest:
    failed = views.crashed(entry)
    return IterationDigest(
        iteration=entry.turn,
        duration_seconds=seconds(entry.duration_ms),
        command_count=len(replicate.calls_of(entry.turn, entry.attempt)),
        assistant_turn_count=entry.assistant_turns,
        crashed=failed,
        crash_reason=entry.error if failed else None,
    )


def _total_tokens(execution: ExecutionRecord) -> int | None:
    return sum_int_measured(execution.usage.billed())


def _checks_cost(verdict: Grade | None) -> float | None:
    return sum_costs(*(result.cost.usd for result in _criterion_results(verdict) if result.cost is not None))


def _cost_complete(task_plan: TaskPlan, execution: ExecutionRecord, verdict: Grade | None) -> bool:
    simulator = execution.dialog.cost if execution.dialog is not None else None
    return (
        execution.cost.complete
        and all(_spend_is_complete(result) for result in _criterion_results(verdict))
        and (simulator is None or simulator.complete)
        and not _paid_checks_between_turns(task_plan, execution)
    )


def _paid_checks_between_turns(task_plan: TaskPlan, execution: ExecutionRecord) -> bool:
    """A dialog whose criteria ran after each turn and whose task plans a criterion that makes paid calls:
    those calls are not booked on the row, whatever the last grade holds."""
    task = task_plan.task
    if execution.dialog is None or task is None or task.simulation is None:
        return False
    return task.simulation.check_criteria != "end_of_dialog" and any(c.makes_paid_calls for c in task.success_criteria)


def _criterion_results(verdict: Grade | None) -> list[CriterionResult]:
    return [*verdict.criteria, *verdict.diagnostics] if verdict is not None else []


def _spend_is_complete(result: CriterionResult) -> bool:
    """Whether the check's cost is its whole spend: tokens that nothing priced are not (as `price_turn`)."""
    cost = result.cost or Cost()
    return cost.complete and (cost.usd is not None or result.usage is None or not reports_tokens(result.usage))


def _capped(message: str | None) -> str | None:
    if not message:
        return None
    if len(message) <= ROW_ERROR_MESSAGE_MAX_CHARS:
        return message
    return message[:ROW_ERROR_MESSAGE_MAX_CHARS] + "…"
