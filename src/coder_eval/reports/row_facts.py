"""The facts of one index row that `run_view` and `task_view` both show.

Each view keeps its own absent marker. The latency, the overages and the token counts are values
here; the command telemetry and the early-stop gate note are the text both views print.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from typing import Literal

from coder_eval.reports.templating import MISSING, Line, Table, preview
from coder_eval.schema.records import views
from coder_eval.schema.records.common import seconds
from coder_eval.schema.records.execution import EarlyStopReason, EnvironmentInfo
from coder_eval.schema.records.grade import CriterionResult
from coder_eval.schema.records.index import IterationDigest, RowSummary


SLOW_PARAMS_PREVIEW_CHARS = 50

TOKEN_COUNTS: tuple[tuple[str, Callable[[RowSummary], int | None]], ...] = (
    ("Input (uncached)", lambda row: row.input_tokens),
    ("Output", lambda row: row.output_tokens),
    ("Cache Write", lambda row: row.cache_creation_input_tokens),
    ("Cache Read", lambda row: row.cache_read_input_tokens),
    ("Total", lambda row: row.total_tokens),
)
"""The five token counts, labelled as both views show them."""

NO_ISOLATION_LABEL = "tempdir (no isolation)"
"""What a report shows for a replicate that ran with no isolation."""

CriterionMark = Literal["PASS", "FAIL", "INFO", "NOT EVALUATED", "DIAGNOSTIC PASS", "DIAGNOSTIC FAIL"]


def criterion_mark(result: CriterionResult, *, diagnostic: bool = False) -> CriterionMark:
    """The one word a surface shows for a criterion. Unavailable evidence is never a failed check:
    ``not_evaluated`` wins over every other rule, then a diagnostic, then a non-gating result."""
    if result.status == "not_evaluated":
        return "NOT EVALUATED"
    if diagnostic:
        return "DIAGNOSTIC PASS" if result.passed else "DIAGNOSTIC FAIL"
    if not result.gating:
        return "INFO"
    return "PASS" if result.passed else "FAIL"


@dataclass(frozen=True)
class CommandTelemetry:
    total: str
    success_rate: str
    by_tool: Table
    performance: tuple[Line, ...]
    slowest: Table | None
    pattern: str | None
    skill_invocations: str | None


def command_telemetry(stats: views.CommandStatistics) -> CommandTelemetry | None:
    """The Command Telemetry section over one replicate's or a run's pooled statistics."""
    total = stats.total_commands
    if not total:
        return None
    by_tool = sorted(stats.commands_by_tool.items(), key=lambda item: item[1], reverse=True)
    performance: tuple[Line, ...] = ()
    if stats.avg_command_time_ms is not None:
        total_seconds = seconds(stats.total_command_time_ms)
        performance = (
            ("Average Command Time", f"{stats.avg_command_time_ms:.1f}ms"),
            ("Total Command Time", f"{total_seconds:.2f}s" if total_seconds is not None else MISSING),
        )
    slowest = tuple(
        (command.tool, f"{command.duration_ms:.0f}ms", preview(str(command.parameters), SLOW_PARAMS_PREVIEW_CHARS))
        for command in stats.slowest_commands
    )
    skill = stats.commands_by_tool.get("Skill", 0)
    return CommandTelemetry(
        total=str(total),
        success_rate=f"{stats.successful_commands}/{total} ({stats.successful_commands / total * 100:.1f}%)",
        by_tool=Table(
            header=("Tool", "Count", "%"),
            rows=tuple((tool, str(count), f"{count / total * 100:.1f}%") for tool, count in by_tool),
        ),
        performance=performance,
        slowest=Table(header=("Tool", "Duration", "Parameters"), rows=slowest) if slowest else None,
        pattern=stats.most_common_sequence,
        skill_invocations=f"{skill} time(s)" if skill else None,
    )


def driver_label(environment: EnvironmentInfo) -> str:
    """Where a replicate ran or was to run, as a report shows it: the environment kind in a container,
    else `NO_ISOLATION_LABEL`."""
    return environment.kind if environment.isolation == "container" else NO_ISOLATION_LABEL


def driver_summary(labels: Iterable[str]) -> str | None:
    """One label when every row has it, ``mixed: <label> <n>, …`` (sorted) when not, ``None`` for no row."""
    counts = Counter(labels)
    if not counts:
        return None
    if len(counts) == 1:
        return next(iter(counts))
    return "mixed: " + ", ".join(f"{label} {count}" for label, count in sorted(counts.items()))


def early_stop_gate_note(reason: EarlyStopReason | None) -> str:
    """The sentence that explains the gate of an early-stopped run, shared by every surface."""
    generic = "gated on armed criteria only; other criteria are advisory"
    match reason:
        case "decision_budget_exceeded":
            return (
                "decision-step budget exceeded (criterion timed out undecided, treated as a failed "
                "armed criterion); gated on armed criteria only; other criteria are advisory"
            )
        case "criterion_passed" | "criterion_failed" | None:
            return generic


def group_consecutive_by_iteration(iterations: Sequence[IterationDigest]) -> list[list[IterationDigest]]:
    """Consecutive digests that share an iteration number: one turn and its retried attempts."""
    groups: list[list[IterationDigest]] = []
    for digest in iterations:
        if groups and groups[-1][0].iteration == digest.iteration:
            groups[-1].append(digest)
        else:
            groups.append([digest])
    return groups


def count_partials_by_outcome(groups: Sequence[Sequence[IterationDigest]]) -> tuple[int, int, int]:
    """``(total, recovered, terminal)`` crashed attempts. Recovered: its turn also has a clean one."""
    total = recovered = terminal = 0
    for group in groups:
        partials = sum(1 for digest in group if digest.crashed)
        if not partials:
            continue
        total += partials
        if any(not digest.crashed for digest in group):
            recovered += partials
        else:
            terminal += partials
    return total, recovered, terminal


def turn_latency_avg(row: RowSummary) -> float | None:
    """The mean of the row's measured turn durations, in seconds; ``None`` when none was measured."""
    turns = [digest.duration_seconds for digest in row.iterations if digest.duration_seconds is not None]
    return sum(turns) / len(turns) if turns else None


def overages(row: RowSummary) -> list[tuple[str, str, tuple[int, int]]]:
    """Each expectation the row ran over: its name, its unit, and ``(actual, expected)``."""
    found: list[tuple[str, str, tuple[int, int]]] = []
    for name, unit, overage in (
        ("expected_tool_calls", "cumulative visible tool calls", row.expected_tool_calls_overage),
        ("expected_turns", "cumulative model turns", row.expected_turns_overage),
    ):
        if overage is not None:
            actual, expected = overage
            found.append((name, unit, (actual, expected)))
    return found
