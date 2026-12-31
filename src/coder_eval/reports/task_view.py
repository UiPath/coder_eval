"""The view of one replicate's `task.html`, from its four records and its index row."""

from __future__ import annotations

import json
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any

from coder_eval.kernel.pricing import total_cost
from coder_eval.kernel.timing import unaccounted_ms
from coder_eval.reports.row_facts import (
    TOKEN_COUNTS,
    CommandTelemetry,
    command_telemetry,
    count_partials_by_outcome,
    early_stop_gate_note,
    group_consecutive_by_iteration,
    overages,
    turn_latency_avg,
)
from coder_eval.reports.settings_view import collect_agent_settings_rows
from coder_eval.reports.templating import (
    MISSING,
    NOT_AVAILABLE,
    Line,
    Table,
    count_text,
    ms_text,
    preview,
    score_text,
    seconds_text,
    usd,
)
from coder_eval.reports.trace_view import Iteration, iterations
from coder_eval.schema.records import views
from coder_eval.schema.records.atif import Trajectory
from coder_eval.schema.records.common import Cost, Score, reports_tokens, score_value, sum_usage
from coder_eval.schema.records.execution import ExecutionRecord
from coder_eval.schema.records.extension import ModelSpend
from coder_eval.schema.records.grade import CriterionResult, Grade, JudgeDetail, JudgeTranscript
from coder_eval.schema.records.index import RowSummary, assistant_turns
from coder_eval.schema.records.replicate import Replicate
from coder_eval.schema.status import ReportBucket


ENV_TABLE_EXCLUDE = frozenset({"installed_tools", "command_base_path", "reference_digest", "harness_contract"})
UNRUNNABLE_ADVISORY = "failed — evidence missing, the check raised, or no judge score in range"
_TONES: dict[ReportBucket, str] = {
    "succeeded": "success",
    "failed": "failure",
    "error": "error",
    "infra_error": "error",
    "ungraded": "neutral",
}
_STOP_REASONS = {
    "criteria_passed": "criteria passed",
    "stop_token": "simulator ended dialog",
    "max_turns": "turn cap reached",
    "tool_call_cap": "tool-call cap reached",
    "budget": "token budget exhausted",
    "error": "simulator error",
    "run_limit_exceeded": "run limit exceeded",
    "agent_crashed": "agent crashed",
}
_HIGH, _MID = 0.8, 0.5


@dataclass(frozen=True)
class Badge:
    text: str
    tone: str = "neutral"
    title: str = ""


@dataclass(frozen=True)
class TranscriptView:
    meta: str
    tool_calls: Table | None
    raw_verdict: str
    system_prompt: str
    prompt: str


@dataclass(frozen=True)
class JudgeCard:
    criterion_type: str
    description: str
    score: str
    tone: str
    rationale: str
    findings: tuple[str, ...]
    transcript: TranscriptView | None
    transcript_missing: bool


@dataclass(frozen=True)
class CriterionRow:
    criterion_type: str
    description: str
    advisory: str
    score: str
    tone: str
    evaluated: bool
    error: str
    details: str
    summary: str


@dataclass(frozen=True)
class CriteriaSection:
    heading: str
    summary: str
    rows: tuple[CriterionRow, ...]
    judges: tuple[JudgeCard, ...]
    diagnostic: bool


@dataclass(frozen=True)
class ErrorView:
    badges: tuple[Badge, ...]
    message: str
    logs: str


@dataclass(frozen=True)
class TaskView:
    """Every section of one `task.html`. A ``None`` or empty section is not rendered."""

    title: str
    task_id: str
    subtitle: str
    badges: tuple[Badge, ...]
    stats: tuple[Line, ...]
    simulation: tuple[Line, ...]
    criteria: CriteriaSection | None
    diagnostics: CriteriaSection | None
    error: ErrorView | None
    run_steps: Table | None
    trace_count: str
    iterations: tuple[Iteration, ...]
    commands: CommandTelemetry | None
    generation: tuple[Line, ...]
    tokens: tuple[Line, ...]
    efficiency: tuple[Line, ...]
    agent_settings: tuple[Line, ...]
    installed_tools: Table | None
    environment: tuple[Line, ...]
    grader: tuple[Line, ...]


def task_view(replicate: Replicate, row: RowSummary, transcripts: Callable[[str], JudgeTranscript | None]) -> TaskView:
    """The view of one executed replicate. ``transcripts`` reads a judge transcript by its name."""
    execution, trajectory = replicate.execution, replicate.trajectory
    grade = replicate.last_grade
    task = replicate.task_plan.task
    groups = iterations(replicate)
    early_stop = execution.early_stop if execution else None
    armed = frozenset(early_stop.armed_criteria) if early_stop else None
    return TaskView(
        title=f"coder_eval · {row.task_id} · {row.key.variant_id}",
        task_id=row.task_id,
        subtitle=task.description.strip().splitlines()[0] if task and task.description.strip() else "",
        badges=_badges(row, execution, grade),
        stats=_stats(row, execution),
        simulation=_simulation(execution),
        criteria=_criteria(grade.criteria, armed, transcripts, diagnostic=False) if grade else None,
        diagnostics=_criteria(grade.diagnostics, armed, transcripts, diagnostic=True) if grade else None,
        error=_error(row, execution),
        run_steps=_run_steps(execution),
        trace_count=_trace_count(groups),
        iterations=groups,
        commands=command_telemetry(views.statistics_of([replicate.calls])) if trajectory is not None else None,
        generation=_generation(row, execution),
        tokens=_tokens(row, trajectory),
        efficiency=_efficiency(row),
        agent_settings=_agent_settings(row, execution),
        installed_tools=Table(("Tool", "Version"), tuple(sorted(row.installed_tools.items())))
        if row.installed_tools
        else None,
        environment=_environment(execution),
        grader=_grader(grade),
    )


def score_tone(score: Score) -> str:
    """The pill colour of a 0-1 score; an unmeasured one gets the middle colour, never the low one."""
    value = score_value(score)
    if value is None:
        return "score-mid"
    return "score-high" if value >= _HIGH else "score-mid" if value >= _MID else "score-low"


def status_badge(row: RowSummary) -> Badge:
    return Badge(row.status.value, _TONES[row.category])


def _badges(row: RowSummary, execution: ExecutionRecord | None, grade: Grade | None) -> tuple[Badge, ...]:
    badges = [status_badge(row)]
    if grade is not None and score_value(row.weighted_score) is not None:
        badges.append(Badge(score_text(row.weighted_score), score_tone(row.weighted_score)))
    badges.append(Badge(f"{row.harness_kind or MISSING} · {row.model_used or MISSING}"))
    badges.append(Badge(seconds_text(row.duration)))
    if row.total_cost_usd is not None:
        badges.append(Badge(usd(row.total_cost_usd)))
    for name, _, (actual, expected) in overages(row):
        badges.append(Badge(f"{name} exceeded ({actual}/{expected})", "warning"))
    if execution is not None and execution.early_stop is not None:
        reason = execution.early_stop.reason
        badges.append(Badge(f"stopped early ({reason})", "warning", early_stop_gate_note(reason)))
    return tuple(badges)


def _stats(row: RowSummary, execution: ExecutionRecord | None) -> tuple[Line, ...]:
    started = execution.started_at.isoformat(timespec="seconds") if execution and execution.started_at else MISSING
    return (
        ("Variant", row.key.variant_id),
        ("Started", started),
        ("Duration", seconds_text(row.duration)),
        ("Turns (SDK)", count_text(assistant_turns(row))),
        ("Commands", count_text(row.actual_commands)),
    )


def _simulation(execution: ExecutionRecord | None) -> tuple[Line, ...]:
    dialog = execution.dialog if execution else None
    if dialog is None:
        return ()
    label = _STOP_REASONS.get(dialog.stop_reason, dialog.stop_reason)
    lines: list[Line] = [("Stop reason", f"{label} ({dialog.stop_reason})"), ("Total turns", str(dialog.total_turns))]
    if dialog.n_trials > 1:
        lines.append(("Trial", f"{dialog.trial_index + 1} of {dialog.n_trials}"))
    usage = dialog.simulator_usage
    lines.append(("Simulator model", dialog.simulator_model or MISSING))
    lines.append(("Simulator tokens", f"in {count_text(usage.uncached_input)} · out {count_text(usage.output)}"))
    if usage.cache_creation or usage.cache_read:
        cached = f"write {count_text(usage.cache_creation)} · read {count_text(usage.cache_read)}"
        lines.append(("Simulator cache tokens", cached))
    if dialog.cost is not None and dialog.cost.usd is not None:
        lines.append(("Simulator cost", usd(dialog.cost.usd)))
    if dialog.simulator_failures:
        lines.append(("Simulator failures", str(dialog.simulator_failures)))
    return tuple(lines)


def _criteria(
    results: Sequence[CriterionResult],
    armed: frozenset[str] | None,
    transcripts: Callable[[str], JudgeTranscript | None],
    *,
    diagnostic: bool,
) -> CriteriaSection | None:
    if diagnostic and not results:
        return None
    evaluated = [r for r in results if r.passed is not None]
    missing = len(results) - len(evaluated)
    if diagnostic:
        summary = f"{sum(1 for r in evaluated if r.passed)}/{len(evaluated)} evaluated checks passed"
        summary += f" · {missing} not evaluated" if missing else ""
    else:
        gating = [r for r in evaluated if r.gating]
        summary = f"{sum(1 for r in gating if r.passed)}/{len(gating)} passed"
        summary += f" + {len(evaluated) - len(gating)} informational" if len(evaluated) > len(gating) else ""
        summary += f" + {missing} not evaluated" if missing else ""
    return CriteriaSection(
        heading="Post-failure Artifact Evidence" if diagnostic else "Success Criteria",
        summary=summary,
        rows=tuple(_criterion_row(r, armed, diagnostic=diagnostic) for r in results),
        judges=tuple(card for r in results if (card := _judge_card(r, transcripts)) is not None),
        diagnostic=diagnostic,
    )


def _criterion_row(result: CriterionResult, armed: frozenset[str] | None, *, diagnostic: bool) -> CriterionRow:
    evaluated = result.status != "not_evaluated"
    advisory = ""
    if not evaluated:
        advisory = "no verdict — the check did not run"
    elif result.status == "error":
        advisory = UNRUNNABLE_ADVISORY
    elif not result.gating and not diagnostic:
        advisory = "informational — not gated (weight: 0)"
    elif not diagnostic and armed is not None and f"{result.type}: {result.description}" not in armed:
        advisory = "advisory — not gated (run stopped early)"
    details = (result.details or "").strip()
    return CriterionRow(
        criterion_type=result.type,
        description=result.description,
        advisory=advisory,
        score=score_text(result.score, "ERROR") if evaluated else "NOT EVALUATED",
        tone="score-low" if result.status == "error" else score_tone(result.score),
        evaluated=evaluated,
        error=result.error or "",
        details=details,
        summary=details.splitlines()[0] if "\n" in details else "",
    )


def _judge_card(result: CriterionResult, transcripts: Callable[[str], JudgeTranscript | None]) -> JudgeCard | None:
    detail = result.detail
    if not isinstance(detail, JudgeDetail) or not (detail.findings or detail.transcript_file):
        return None
    transcript = transcripts(detail.transcript_file) if detail.transcript_file else None
    rationale = next(
        (
            line.removeprefix("rationale: ")
            for line in (result.details or "").splitlines()
            if line.startswith("rationale: ")
        ),
        "",
    )
    return JudgeCard(
        criterion_type=result.type,
        description=result.description,
        score=score_text(result.score, MISSING),
        tone=score_tone(result.score),
        rationale=rationale,
        findings=tuple(f.strip() for f in detail.findings if f.strip()),
        transcript=_transcript(transcript) if transcript is not None else None,
        transcript_missing=detail.transcript_file is not None and transcript is None,
    )


def _transcript(transcript: JudgeTranscript) -> TranscriptView:
    meta = [f"duration: {transcript.duration_seconds:.1f}s"] if transcript.duration_seconds else []
    if (usage := transcript.token_usage) is not None and (usage.uncached_input, usage.output) != (None, None):
        meta.append(f"tokens: in={count_text(usage.uncached_input)}, out={count_text(usage.output)}")
    if transcript.truncated:
        meta.append("truncated")
    calls = tuple((c.tool_name, c.status, c.detail, c.result_preview) for c in transcript.tool_calls)
    return TranscriptView(
        meta=" • ".join(meta),
        tool_calls=Table(("Tool", "Status", "Detail", "Result"), calls) if calls else None,
        raw_verdict=transcript.raw_verdict.strip(),
        system_prompt=transcript.judge_system_prompt,
        prompt=transcript.judge_prompt,
    )


def _error(row: RowSummary, execution: ExecutionRecord | None) -> ErrorView | None:
    error = execution.error if execution else None
    if error is None and not row.error_message:
        return None
    badges = [Badge(error.category if error and error.category else "unknown", "error")]
    if error is not None and error.component:
        badges.append(Badge(error.component))
    if error is not None:
        badges.append(Badge("retryable" if error.retryable else "non-retryable"))
    logs = (execution.log_tail if execution else None) or (error.stack_trace if error else None) or ""
    message = (error.message if error else None) or row.error_message or "(no message)"
    return ErrorView(badges=tuple(badges), message=message, logs=logs)


def _run_steps(execution: ExecutionRecord | None) -> Table | None:
    """The task's `pre_run` and `post_run` commands, with how each ended."""
    steps = (
        [("pre_run", s) for s in execution.pre_run] + [("post_run", s) for s in execution.post_run] if execution else []
    )
    body = tuple(
        (phase, s.command, MISSING if s.exit_code is None else str(s.exit_code), ms_text(s.duration_ms), s.error or "")
        for phase, s in steps
    )
    return Table(("Step", "Command", "Exit", "Duration", "Error"), body) if body else None


def _trace_count(groups: Sequence[Iteration]) -> str:
    attempts = sum(len(group.attempts) for group in groups)
    label = f"{len(groups)} iteration" + ("s" if len(groups) != 1 else "")
    if any(attempt.crashed for group in groups for attempt in group.attempts):
        label += f", {attempts} attempt" + ("s" if attempts != 1 else "")
    return label


def signed_ms(value: float | None) -> str:
    """`ms_text`, keeping a negative residual visible and signed: it is never clamped to zero."""
    return f"-{ms_text(-value)}" if value is not None and value < 0 else ms_text(value)


def _generation(row: RowSummary, execution: ExecutionRecord | None) -> tuple[Line, ...]:
    buckets = (row.startup_ms, row.generation_ms, row.tool_ms, row.teardown_ms)
    lines: list[Line] = [
        ("Total Latency", seconds_text(row.duration)),
        ("Turns", str(len(row.iterations))),
        ("Assistant Turns", count_text(assistant_turns(row))),
        ("Avg Turn Latency", seconds_text(turn_latency_avg(row))),
        ("Agent Wall", ms_text(row.agent_wall_ms)),
        ("Setup", ms_text(row.setup_ms)),
        ("Grading", ms_text(row.grading_ms)),
    ]
    total, recovered, terminal = count_partials_by_outcome(group_consecutive_by_iteration(row.iterations))
    if total:
        lines.append(("Crashed Partials", f"{total} ({recovered} recovered, {terminal} terminal)"))
    lines += [
        (label, ms_text(ms))
        for label, ms in zip(("Startup", "Generation", "Tool exec", "Teardown"), buckets, strict=True)
    ]
    total_ms = execution.timing.total_ms if execution else None
    lines.append(("Unaccounted (incl. setup)", signed_ms(unaccounted_ms(total_ms, buckets))))
    return tuple(lines)


def _tokens(row: RowSummary, trajectory: Trajectory | None) -> tuple[Line, ...]:
    if row.total_tokens is None:
        return ()
    lines: list[Line] = [
        *((label, count_text(count(row))) for label, count in TOKEN_COUNTS),
        ("Cost", usd(row.total_cost_usd) if row.total_cost_usd is not None else NOT_AVAILABLE),
    ]
    spend = _spend_by_model(trajectory) if trajectory is not None else None
    if spend is not None:
        lines.append(("Cost by model", " · ".join(f"{model} {_cost_text(part.cost)}" for model, part in spend.items())))
    return tuple(lines)


def _cost_text(cost: Cost | None) -> str:
    return usd(cost.usd) if cost is not None and cost.usd is not None else NOT_AVAILABLE


def _spend_by_model(trajectory: Trajectory) -> dict[str, ModelSpend] | None:
    """The run's usage and cost by model, summed over its turns, when it ran two or more models.

    A turn with no split counts under its own ``model``, and one that burned no tokens counts
    nowhere. ``None`` when a turn burned tokens and names no model, since its spend belongs to no
    key. A model's cost is ``None`` when any of its parts is.
    """
    parts: dict[str, list[ModelSpend]] = {}
    for entry in views.turn_entries(trajectory):
        if entry.by_model is not None:
            split = entry.by_model
        elif not reports_tokens(entry.usage):
            continue
        elif entry.model is None:
            return None
        else:
            split = {entry.model: ModelSpend(usage=entry.usage, cost=entry.cost)}
        for model, spend in split.items():
            parts.setdefault(model, []).append(spend)
    if len(parts) < 2:
        return None
    return {model: _summed_spend(spends) for model, spends in parts.items()}


def _summed_spend(spends: list[ModelSpend]) -> ModelSpend:
    costs = [spend.cost for spend in spends if spend.cost is not None]
    return ModelSpend(
        usage=sum_usage(*[spend.usage for spend in spends]),
        cost=total_cost(costs) if len(costs) == len(spends) else None,
    )


def _efficiency(row: RowSummary) -> tuple[Line, ...]:
    efficiency = score_value(row.commands_efficiency)
    if efficiency is None or row.expected_commands is None or row.actual_commands is None:
        return ()
    return (
        ("Efficiency", f"{efficiency * 100:.1f}%"),
        ("Expected / Actual", f"{row.expected_commands}/{row.actual_commands}"),
    )


def _agent_settings(row: RowSummary, execution: ExecutionRecord | None) -> tuple[Line, ...]:
    settings, is_sdk = (row.sdk_options, True) if row.sdk_options else (row.agent_config, False)
    if not settings:
        return ()
    semantics = execution.harness.applied.system_prompt_semantics if execution else None
    return tuple(collect_agent_settings_rows(settings, is_sdk, system_prompt_semantics=semantics))


def is_env_table_key(key: str) -> bool:
    """Whether a reported environment key belongs in the Environment table."""
    return key not in ENV_TABLE_EXCLUDE and not key.startswith("graded_by_")


def _environment(execution: ExecutionRecord | None) -> tuple[Line, ...]:
    if execution is None:
        return ()
    environment = execution.environment
    fields: dict[str, Any] = {
        "kind": environment.kind,
        "isolation": environment.isolation,
        "image": environment.image,
        "image_digest": environment.image_digest,
        "user": environment.user,
        **environment.versions.model_dump(exclude={"installed_tools", "packages"}),
    }
    for key, value in [*environment.versions.packages.items(), *environment.reported.items()]:
        if is_env_table_key(key):
            fields.setdefault(key, value)
    return tuple((key, _text(value)) for key, value in fields.items() if value is not None)


def _grader(grade: Grade | None) -> tuple[Line, ...]:
    if grade is None:
        return ()
    grader = grade.grader
    lines: list[Line] = [("Where", grader.where), ("Trigger", grader.trigger), ("Workspace", grader.workspace)]
    if grader.image_digest:
        lines.append(("Image", grader.image_digest))
    if grade.integrity is not None:
        lines.append(("Toolset", grade.integrity.toolset))
        changed = grade.integrity.changed_outside_workspace
        lines.append(("Changed outside the workspace", ", ".join(changed) if changed else "(none)"))
    return tuple(lines)


def _text(value: object) -> str:
    return value if isinstance(value, str) else preview(json.dumps(value, default=str), 400)
