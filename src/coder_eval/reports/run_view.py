"""The run-level view: what `run.md` and `run.html` show, built once from the index and the extracts."""

from __future__ import annotations

from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from typing import Literal

from coder_eval.grading.experiment import measured_scores
from coder_eval.reports.experiment_view import ExperimentView, experiment_view
from coder_eval.reports.extract import ReplicateExtract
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
from coder_eval.reports.settings_view import agent_settings, installed_tools
from coder_eval.reports.suite_view import JudgeFinding, SuiteView, judge_findings, suite_views
from coder_eval.reports.templating import (
    MISSING,
    NOT_AVAILABLE,
    Line,
    Table,
    count_text,
    ms_text,
    rate_text,
    score_text,
    seconds_text,
    thousands,
    usd,
)
from coder_eval.schema.records import views
from coder_eval.schema.records.common import ReplicateKey, Unmeasured, score_value, sum_int_measured
from coder_eval.schema.records.index import RowSummary, RunIndex, Tally, assistant_turns
from coder_eval.schema.records.plan import Plan
from coder_eval.schema.records.tally import token_totals, unmeasured_set


@dataclass(frozen=True)
class Note:
    """One run-time note: a ``WARNING`` or ``NOTE`` about one task."""

    level: Literal["WARNING", "NOTE"]
    task_id: str
    text: str


@dataclass(frozen=True)
class Header:
    """The page's title block. ``variant_id`` is set on a variant page only, with the experiment
    and its description."""

    run_id: str
    date: str
    models: tuple[str, ...]
    variant_id: str | None = None
    experiment_id: str | None = None
    description: str | None = None


@dataclass(frozen=True)
class TokenUsage:
    totals: tuple[Line, ...]
    table: Table


@dataclass(frozen=True)
class RunView:
    """Every section of `run.md` and `run.html`. A ``None`` or empty section is not rendered."""

    header: Header
    summary: tuple[Line, ...]
    tasks: Table
    task_links: tuple[str, ...]
    notes: tuple[Note, ...]
    generation: Table | None
    tokens: TokenUsage | None
    commands: CommandTelemetry | None
    agent_settings: tuple[Line, ...]
    installed_tools: Table | None
    experiment: ExperimentView | None
    suites: tuple[SuiteView, ...]
    findings: tuple[JudgeFinding, ...]


MEAN_SCORE_LABEL = "Avg score of graded rows"
"""The mean over the rows the pass rate counts (`grading.experiment.measured_scores`): an error is 0.0, and an
infrastructure error or an ungraded row leaves it."""


def run_view(
    index: RunIndex, extracts: Sequence[ReplicateExtract], *, plan: Plan, variant_id: str | None = None
) -> RunView:
    """The view of one run. ``extracts`` come from :func:`extracts` over the same index, and
    ``plan`` is that run's ``plan.json``. With ``variant_id``, the index holds that variant's rows
    and the header names the variant and the experiment."""
    rows = index.rows
    links = {e.key: e.href for e in extracts}
    drivers = {e.key: e.driver for e in extracts if e.driver is not None}
    by_key = {e.key: e for e in extracts}
    has_variant = len({row.key.variant_id for row in rows}) >= 2
    return RunView(
        header=Header(
            run_id=index.run_id,
            date=index.created_at.strftime("%Y-%m-%d %H:%M:%S") if index.created_at else MISSING,
            models=tuple(sorted({row.model_used for row in rows if row.model_used})),
            variant_id=variant_id,
            experiment_id=index.experiment_id if variant_id is not None else None,
            description=plan.experiment_description if variant_id is not None else None,
        ),
        summary=_summary(index.tallies.run, rows),
        tasks=_task_table(rows, drivers, has_variant=has_variant),
        task_links=tuple(links.get(row.key, "") for row in rows),
        notes=tuple(note for row in rows for note in _notes(row, by_key.get(row.key))),
        generation=_generation(rows, has_variant=has_variant),
        tokens=_tokens(index.tallies.run, rows, has_variant=has_variant),
        commands=command_telemetry(views.statistics_of([extract.calls for extract in extracts])),
        agent_settings=agent_settings(rows),
        installed_tools=installed_tools(rows),
        experiment=experiment_view(index, plan, drivers),
        suites=suite_views(index, extracts),
        findings=judge_findings(extracts),
    )


def _summary(tally: Tally, rows: Sequence[RowSummary]) -> tuple[Line, ...]:
    failed = str(tally.failed)
    if tally.token_budget_exceeded or tally.cost_budget_exceeded:
        failed += (
            f" (incl. {tally.token_budget_exceeded} token budget, {tally.cost_budget_exceeded} cost budget exceeded)"
        )
    lines: list[Line] = [
        ("Total Tasks", str(tally.rows)),
        ("Succeeded", str(tally.succeeded)),
        ("Failed", failed),
        ("Errors", str(tally.error)),
    ]
    if tally.infra_error:
        lines.append(("Infra Errors", str(tally.infra_error)))
    if tally.ungraded:
        lines.append(("Not Graded", str(tally.ungraded)))
    lines.extend(_pass_rate(tally))
    lines.extend(_pass_at(tally))
    if not unmeasured_set(tally) and (score := _mean(measured_scores(rows))) is not None:
        lines.append((MEAN_SCORE_LABEL, f"{score:.3f}"))
    if (latency := _mean(row.duration for row in rows if row.duration is not None and row.duration > 0)) is not None:
        lines.append(("Avg Generation Latency", f"{latency:.1f}s"))
    if (agent_wall := _mean(row.agent_wall_ms for row in rows)) is not None:
        lines.append(("Avg Agent Wall", ms_text(agent_wall)))
    if (grading := _mean(row.grading_ms for row in rows)) is not None:
        lines.append(("Avg Grading", ms_text(grading)))
    if total_turns := sum_int_measured(assistant_turns(row) for row in rows):
        lines.append(("Total Assistant Turns", str(total_turns)))
    crashed, recovered, terminal = _crashed_partials(rows)
    if crashed:
        lines.append(("Crashed Partials", f"{crashed} ({recovered} recovered, {terminal} terminal)"))
    if (similarity := _mean(score_value(row.reference_similarity) for row in rows)) is not None:
        lines.append(("Avg Ground Truth Similarity", f"{similarity:.3f}"))
    return tuple(lines)


def _mean(values: Iterable[float | None]) -> float | None:
    """The mean of the measured values, or ``None`` when none was measured (R04)."""
    measured = [value for value in values if value is not None]
    return sum(measured) / len(measured) if measured else None


def _pass_rate(tally: Tally) -> list[Line]:
    """The pass rate over the graded rows, the error share when some row errored, and how many
    rows infrastructure took out of the rate.

    A run where nothing was graded has no rate at all: it says so rather than ``0.0% (0/N)``.
    An empty graded run keeps ``n/a (0/0)``.
    """
    infra: list[Line] = []
    if tally.infra_error:
        infra.append(
            ("Infra Note", f"{tally.infra_error} task(s) failed on infrastructure and are left out of the rate")
        )
    if tally.ungraded and isinstance(tally.pass_rate, Unmeasured):
        return [("Pass Rate", f"n/a — {tally.ungraded} task(s) not graded"), *infra]
    lines: list[Line] = [("Pass Rate", f"{rate_text(tally.pass_rate)} ({tally.succeeded}/{tally.graded})"), *infra]
    if tally.error:
        share = rate_text(tally.error_share)
        lines.append(("Error Share", f"{share} of tasks never produced a gradeable attempt and count as misses"))
    return lines


def _pass_at(tally: Tally) -> list[Line]:
    """pass@k and pass^k for every k, once some problem has two or more graded replicates."""
    if len(tally.pass_at) < 2:
        return []
    return [
        ("Pass@k", " · ".join(f"k={e.k} {e.pass_at_k * 100:.1f}%" for e in tally.pass_at)),
        ("Pass^k", " · ".join(f"k={e.k} {e.pass_hat_k * 100:.1f}%" for e in tally.pass_at)),
    ]


def _lead(row: RowSummary, *, has_variant: bool) -> tuple[str, ...]:
    """The first cells of a task-table row: the task id, then the variant when the run has two or more."""
    return (row.task_id, row.key.variant_id) if has_variant else (row.task_id,)


def _lead_header(*, has_variant: bool) -> tuple[str, ...]:
    return ("Task ID", "Variant") if has_variant else ("Task ID",)


def _task_table(rows: Sequence[RowSummary], drivers: Mapping[ReplicateKey, str], *, has_variant: bool) -> Table:
    has_model = any(row.model_used for row in rows)
    has_tags = any(row.tags for row in rows)
    has_similarity = any(score_value(row.reference_similarity) is not None for row in rows)
    has_efficiency = any(score_value(row.commands_efficiency) is not None for row in rows)
    header = [
        *_lead_header(has_variant=has_variant),
        "Status",
        "Driver",
        "Reliability Score",
        "Latency",
        "Agent Wall",
        "Grading",
    ]
    header += [
        name
        for name, present in (
            ("Model", has_model),
            ("Tags", has_tags),
            ("Similarity", has_similarity),
            ("Cmd Efficiency", has_efficiency),
        )
        if present
    ]
    body: list[tuple[str, ...]] = []
    for row in rows:
        cells = [
            *_lead(row, has_variant=has_variant),
            row.status.value,
            drivers.get(row.key, NOT_AVAILABLE),
            score_text(row.weighted_score, NOT_AVAILABLE),
            seconds_text(row.duration),
            ms_text(row.agent_wall_ms),
            ms_text(row.grading_ms),
        ]
        if has_model:
            cells.append(row.model_used or NOT_AVAILABLE)
        if has_tags:
            cells.append(", ".join(row.tags))
        if has_similarity:
            cells.append(score_text(row.reference_similarity, NOT_AVAILABLE))
        if has_efficiency:
            efficiency = rate_text(row.commands_efficiency, NOT_AVAILABLE)
            if row.expected_commands is not None and row.actual_commands is not None:
                efficiency += f" ({row.expected_commands}/{row.actual_commands})"
            cells.append(efficiency)
        body.append(tuple(cells))
    return Table(header=tuple(header), rows=tuple(body))


def _notes(row: RowSummary, extract: ReplicateExtract | None) -> Iterator[Note]:
    if row.quarantine:
        yield Note("WARNING", row.task_id, f"quarantined: {row.quarantine}")
    if row.tool_calls_exhausted:
        yield Note("WARNING", row.task_id, "tool-call cap reached")
    if row.max_turns_exhausted:
        yield Note("WARNING", row.task_id, "max_turns exhausted")
    if extract is not None and extract.dialog_stop == "budget":
        yield Note("WARNING", row.task_id, "the dialog ended on its token budget (simulation.max_total_tokens)")
    for key, unit, (actual, expected) in overages(row):
        yield Note("WARNING", row.task_id, f"{key} exceeded: {actual}/{expected} ({unit})")
    if row.stopped_early:
        reason = row.early_stop_reason
        yield Note("NOTE", row.task_id, f"stopped early ({reason or 'unknown'}); {early_stop_gate_note(reason)}")


def _generation(rows: Sequence[RowSummary], *, has_variant: bool) -> Table | None:
    if not any(row.iterations for row in rows):
        return None
    body: list[tuple[str, ...]] = []
    for row in rows:
        average = turn_latency_avg(row)
        body.append(
            (
                *_lead(row, has_variant=has_variant),
                seconds_text(row.duration),
                ms_text(row.agent_wall_ms),
                str(len(row.iterations)),
                MISSING if (turns := assistant_turns(row)) is None else str(turns),
                NOT_AVAILABLE if average is None else f"{average:.1f}s",
                *(ms_text(bucket) for bucket in (row.startup_ms, row.generation_ms, row.tool_ms, row.teardown_ms)),
            )
        )
    header = (
        *_lead_header(has_variant=has_variant),
        "Total Latency",
        "Agent Wall",
        "Turns",
        "Asst Turns",
        "Avg Turn Latency",
    )
    return Table(header=(*header, "Startup", "Generation", "Tool exec", "Teardown"), rows=tuple(body))


def _tokens(tally: Tally, rows: Sequence[RowSummary], *, has_variant: bool) -> TokenUsage | None:
    sums = token_totals(rows)
    if sums is None:
        return None
    cache_write, cache_read = sums.cache_creation, sums.cache_read
    uncached, output = count_text(sums.input), count_text(sums.output)
    totals: list[Line] = [("Total Tokens", f"{thousands(sums.total)} (input: {uncached}, output: {output})")]
    if cache_write or cache_read:
        totals.append(("Cache Tokens", f"write: {count_text(cache_write)}, read: {count_text(cache_read)}"))
    if tally.eval_overhead_cost_usd is not None:
        if tally.agent_cost_usd is not None:
            totals.append(("Agent Cost", usd(tally.agent_cost_usd)))
        totals.append(("Eval Overhead (judge + simulator)", usd(tally.eval_overhead_cost_usd)))
    missing = f"{tally.cost_incomplete} task(s) have spend missing from this total"
    if tally.total_cost_usd is not None:
        suffix = f" (floor — {missing})" if tally.cost_incomplete else ""
        totals.append(("Total Cost", usd(tally.total_cost_usd) + suffix))
    elif tally.cost_incomplete:
        totals.append(("Total Cost", f"unavailable — {missing}"))
    totals.append(("Avg Tokens/Task", thousands(sums.total // sums.rows)))
    body = tuple(
        (
            *_lead(row, has_variant=has_variant),
            *(count_text(count(row)) for _, count in TOKEN_COUNTS),
            usd(row.total_cost_usd) if row.total_cost_usd is not None else NOT_AVAILABLE,
        )
        for row in rows
        if row.total_tokens is not None
    )
    header = (*_lead_header(has_variant=has_variant), *(label for label, _ in TOKEN_COUNTS), "Cost")
    return TokenUsage(totals=tuple(totals), table=Table(header=header, rows=body))


def _crashed_partials(rows: Sequence[RowSummary]) -> tuple[int, int, int]:
    counts = [count_partials_by_outcome(group_consecutive_by_iteration(row.iterations)) for row in rows]
    return (sum(c[0] for c in counts), sum(c[1] for c in counts), sum(c[2] for c in counts))
