"""The variant comparison of a multi-variant run: aggregate metrics, win rates, per task, replicates.

The counts are `tallies.by_variant`. The per-task numbers fold one (task, variant)'s replicates;
the duration is the mean over the timed replicates that are not errors, and is unmeasured when
there is none. The statistics come from `grading.stats` over the stored
`per_variant_scores`, and the Wilson pass rate from the tallies' verdicts; a statistic is
computed here, a verdict never is.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from coder_eval.grading.experiment import measured_scores
from coder_eval.grading.stats import (
    bootstrap_mean_ci,
    cohens_d,
    mean,
    paired_t_ci,
    paired_t_test,
    stddev,
    welch_t_test,
    wilson_interval,
)
from coder_eval.kernel.pricing import model_family
from coder_eval.reports.row_facts import NO_ISOLATION_LABEL, driver_summary
from coder_eval.reports.templating import MISSING, NOT_AVAILABLE, Line, Table, rate_text, score_text
from coder_eval.schema.records.common import ReplicateKey, as_score
from coder_eval.schema.records.index import RowSummary, RunIndex, Tally, assistant_turns
from coder_eval.schema.records.plan import Plan, TaskPlan
from coder_eval.schema.records.suite import ExperimentStatistics, TaskComparison
from coder_eval.schema.records.tally import token_totals, unmeasured_set
from coder_eval.schema.status import ERROR_BUCKETS, FinalStatus, ReportBucket


_DIVERGENT_SHOWN = 5
_BASE_PROMPT = "(base prompt)"
_P_FLOOR = 0.001

STATUS_ICONS: dict[FinalStatus, str] = {
    FinalStatus.SUCCESS: "+",
    FinalStatus.FAILURE: "-",
    FinalStatus.ERROR: "!",
    FinalStatus.BUILD_FAILED: "B",
    FinalStatus.TIMEOUT: "T",
    FinalStatus.TOOL_CALLS_EXHAUSTED: "C",
    FinalStatus.MODEL_TURNS_EXHAUSTED: "M",
    FinalStatus.TOKEN_BUDGET_EXCEEDED: "#",
    FinalStatus.COST_BUDGET_EXCEEDED: "$",
    FinalStatus.NOT_GRADED: "?",
}

MIXED_DRIVERS_WARNING = (
    "some rows ran with no isolation (driver: tempdir) and some in a container; a tempdir agent can read the "
    + "task files and the references, so compare the variants' scores with care"
)
"""What the experiment section says when its rows ran both with no isolation and in a container."""

_URGENCY: dict[ReportBucket, int] = {"error": 0, "failed": 1, "succeeded": 2, "infra_error": 3, "ungraded": 4}
"""The worst replicate names the fold. Any verdict outranks an infrastructure error, and ungraded
is the least urgent of all."""


@dataclass(frozen=True)
class Paired:
    """The paired comparison of exactly two variants: a note, and the result when there is one."""

    note: str
    result: Line | None


@dataclass(frozen=True)
class ExperimentView:
    experiment_id: str
    variants: tuple[str, ...]
    description: str | None
    prompt_config: tuple[tuple[str, str], ...]
    aggregate: Table
    win_rates: tuple[Line, ...]
    per_task: Table
    divergent: tuple[Line, ...]
    replicate_statistics: Table | None
    paired: Paired | None
    driver_warning: str | None


@dataclass(frozen=True)
class _Fold:
    """One (task, variant)'s replicates folded into the numbers the comparison shows."""

    score: float | None
    status: FinalStatus
    duration: float | None
    tokens: int | None
    assistant_turns: int | None
    replicates: int
    models: frozenset[str]


type _Folds = dict[tuple[str, str], _Fold]


def experiment_view(index: RunIndex, plan: Plan, drivers: Mapping[ReplicateKey, str]) -> ExperimentView | None:
    """The comparison, or ``None`` for a run with fewer than two variants.

    ``plan`` gives the experiment's description and each variant's prompt configuration, and
    ``drivers`` the driver label of each executed row whose execution record was read. There is no
    paired comparison when a variant's tally is an `unmeasured_set` (ADR 0015#rollup-one-rate-rule).
    """
    stats = index.tallies.experiment
    variants = tuple(dict.fromkeys(row.key.variant_id for row in index.rows))
    if stats is None or len(variants) < 2:
        return None
    folds = _folds(index.rows)
    blind = any(unmeasured_set(index.tallies.by_variant.get(variant, Tally())) for variant in variants)
    labels = {
        variant: [drivers[row.key] for row in index.rows if row.key.variant_id == variant and row.key in drivers]
        for variant in variants
    }
    return ExperimentView(
        experiment_id=index.experiment_id,
        variants=variants,
        description=plan.experiment_description,
        prompt_config=_prompt_config(variants, plan),
        aggregate=_aggregate(variants, index.tallies.by_variant, stats, folds, labels),
        win_rates=_win_rates(variants, stats.tasks),
        per_task=_per_task(variants, stats.tasks, folds),
        divergent=_divergent(stats.tasks),
        replicate_statistics=_replicate_statistics(variants, stats.tasks, folds, index.tallies.by_variant),
        paired=None if blind else paired_comparison(variants, stats.tasks),
        driver_warning=_driver_warning(labels),
    )


def _driver_warning(labels: Mapping[str, Sequence[str]]) -> str | None:
    """`MIXED_DRIVERS_WARNING` when some rows ran with no isolation and some in a container."""
    found = {label for variant_labels in labels.values() for label in variant_labels}
    return MIXED_DRIVERS_WARNING if NO_ISOLATION_LABEL in found and len(found) > 1 else None


def fmt_mean_sd(values: Sequence[float], fmt: str = ".3f") -> str:
    """``mean ± sd``, the mean alone for one value, ``N/A`` for none."""
    if not values:
        return NOT_AVAILABLE
    if len(values) < 2:
        return f"{mean(list(values)):{fmt}}"
    return f"{mean(list(values)):{fmt}} ± {stddev(list(values)):{fmt}}"


def fmt_p(p: float | None) -> str:
    """A p-value to three places, ``<0.001`` below that, a dash when there is none."""
    if p is None:
        return MISSING
    return "<0.001" if p < _P_FLOOR else f"{p:.3f}"


def _prompt_config(variants: tuple[str, ...], plan: Plan) -> tuple[tuple[str, str], ...]:
    """Each variant's prompt, from the ``initial_prompt`` lineage of its first task that loaded;
    ``()`` when every variant uses the base prompt."""
    first: dict[str, TaskPlan] = {}
    for task in plan.tasks:
        if task.task is not None:
            first.setdefault(task.key.variant_id, task)
    config = tuple((variant, _prompt_text(first.get(variant))) for variant in variants)
    return config if any(text != _BASE_PROMPT for _, text in config) else ()


def _prompt_text(task: TaskPlan | None) -> str:
    entry = task.lineage.get("initial_prompt") if task is not None else None
    if entry is None:
        return _BASE_PROMPT
    match entry.source:
        case "variant":
            return "(prompt override)"
        case "mutation":
            return f"({entry.source_detail or 'mutated prompt'})"
        case _:
            return _BASE_PROMPT


def _folds(rows: Sequence[RowSummary]) -> _Folds:
    grouped: dict[tuple[str, str], list[RowSummary]] = {}
    for row in rows:
        grouped.setdefault((row.task_id, row.key.variant_id), []).append(row)
    return {key: _fold(reps) for key, reps in grouped.items()}


def _fold(reps: Sequence[RowSummary]) -> _Fold:
    scores = measured_scores(reps)
    tokens = token_totals(reps)
    turns = [count for row in reps if (count := assistant_turns(row)) is not None]
    timed = [row.duration for row in reps if row.duration is not None and row.category not in ERROR_BUCKETS]
    return _Fold(
        score=sum(scores) / len(scores) if scores else None,
        status=min(reps, key=lambda row: _URGENCY[row.category]).status,
        duration=sum(timed) / len(timed) if timed else None,
        tokens=tokens.total if tokens is not None else None,
        assistant_turns=round(sum(turns) / len(turns)) if turns else None,
        replicates=len(reps),
        models=frozenset(model_family(row.model_used) for row in reps if row.model_used is not None),
    )


def _aggregate(
    variants: tuple[str, ...],
    tallies: dict[str, Tally],
    stats: ExperimentStatistics,
    folds: _Folds,
    labels: Mapping[str, Sequence[str]],
) -> Table:
    two = len(variants) == 2
    counts = [tallies.get(variant, Tally()) for variant in variants]
    rows: list[tuple[str, ...]] = []

    def add(label: str, cells: Sequence[str], p: str = MISSING, *, when: bool = True) -> None:
        if when:
            rows.append((label, *cells, *((p,) if two else ())))

    series = {variant: [fold for (_, v), fold in folds.items() if v == variant] for variant in variants}
    models = [frozenset(model for f in series[v] for model in f.models) for v in variants]
    add("Model", [", ".join(sorted(m)) or MISSING for m in models], when=any(models))
    add("Driver", [driver_summary(labels[v]) or MISSING for v in variants])
    add("Tasks Run", [str(t.rows) for t in counts])
    add("Succeeded", [str(t.succeeded) for t in counts])
    add("Failed", [str(t.failed) for t in counts])
    token_budget = [t.token_budget_exceeded for t in counts]
    cost_budget = [t.cost_budget_exceeded for t in counts]
    add("- Token budget", [str(n) for n in token_budget], when=any(token_budget))
    add("- Cost budget", [str(n) for n in cost_budget], when=any(cost_budget))
    add("Errors", [str(t.error) for t in counts])
    add("Infra Errors", [str(t.infra_error) for t in counts], when=any(t.infra_error for t in counts))
    add("Not Graded", [str(t.ungraded) for t in counts], when=any(t.ungraded for t in counts))
    add("Pass Rate", [rate_text(t.pass_rate) for t in counts])
    if (k := min((len(t.pass_at) for t in counts), default=0)) >= 2:
        add(f"Pass@{k}", [f"{t.pass_at[k - 1].pass_at_k * 100:.1f}%" for t in counts])
        add(f"Pass^{k}", [f"{t.pass_at[k - 1].pass_hat_k * 100:.1f}%" for t in counts])
    scores = [
        [] if unmeasured_set(t) else [f.score for f in series[v] if f.score is not None]
        for v, t in zip(variants, counts, strict=True)
    ]
    turns = [[float(f.assistant_turns) for f in series[v] if f.assistant_turns is not None] for v in variants]
    tokens = [[float(f.tokens) for f in series[v] if f.tokens is not None] for v in variants]
    add("Score", [fmt_mean_sd(s) for s in scores], fmt_p(stats.welch_p_value))
    durations = [[f.duration for f in series[v] if f.duration is not None] for v in variants]
    add("Avg Duration (s)", [fmt_mean_sd(d, ".1f") for d in durations], _welch(durations))
    cross_model = len({m for m in models if m}) >= 2
    label = "Assistant Turns (cross-model)" if cross_model else "Assistant Turns"
    add(label, [fmt_mean_sd(t, ".1f") for t in turns], MISSING if cross_model else _welch(turns), when=any(turns))
    add("Tokens", [fmt_mean_sd(t, ",.0f") for t in tokens], _welch(tokens), when=any(tokens))
    replicates = [max((f.replicates for f in series[v]), default=1) for v in variants]
    add("Replicates/task", [str(r) for r in replicates], when=any(r > 1 for r in replicates))
    return Table(header=("Metric", *variants, *(("p-value",) if two else ())), rows=tuple(rows))


def _welch(series: Sequence[list[float]]) -> str:
    """The Welch p-value between exactly two series, the missing marker otherwise."""
    return fmt_p(welch_t_test(series[0], series[1])) if len(series) == 2 else MISSING


def _win_rates(variants: tuple[str, ...], tasks: Sequence[TaskComparison]) -> tuple[Line, ...]:
    """Wins and ties over the compared tasks, and how many tasks were not compared."""
    if not tasks:
        return ()
    compared = [t for t in tasks if _compared(t)]
    lines: list[Line] = []
    if total := len(compared):
        wins = {v: sum(1 for t in compared if not t.is_tie and t.best_variant == v) for v in variants}
        lines = [(v, f"{wins[v]}/{total} tasks ({wins[v] / total * 100:.0f}%)") for v in variants]
        if ties := sum(1 for t in compared if t.is_tie):
            lines.append(("Ties", f"{ties}/{total} tasks ({ties / total * 100:.0f}%)"))
    if len(tasks) > total:
        lines.append(("Not compared", f"{len(tasks) - total} task(s)"))
    return tuple(lines)


def _per_task(variants: tuple[str, ...], tasks: Sequence[TaskComparison], folds: _Folds) -> Table:
    show_reps = any(t.replicate_count > 1 for t in tasks)
    body: list[tuple[str, ...]] = []
    for task in tasks:
        cells = [
            f"{score_text(as_score(fold.score))} ({STATUS_ICONS[fold.status]})" if fold else NOT_AVAILABLE
            for fold in (folds.get((task.task_id, variant)) for variant in variants)
        ]
        best, spread = task.best_variant, task.score_spread
        verdict = (
            (MISSING, MISSING) if best is None or spread is None else ("TIE" if task.is_tie else best, f"{spread:.3f}")
        )
        reps = (str(task.replicate_count),) if show_reps else ()
        body.append((task.task_id, *cells, *verdict, *reps))
    header = ("Task", *variants, "Best", "Spread", *(("Reps",) if show_reps else ()))
    return Table(header=header, rows=tuple(body))


def _compared(task: TaskComparison) -> bool:
    """Whether the task has a winner: two or more variants ran it, and each scored it."""
    return task.best_variant is not None


def _divergent(tasks: Sequence[TaskComparison]) -> tuple[Line, ...]:
    ranked = sorted(
        ((t.task_id, t.score_spread, t.best_variant) for t in tasks if t.score_spread is not None),
        key=lambda ranked_task: ranked_task[1],
        reverse=True,
    )
    if not ranked or ranked[0][1] <= 0:
        return ()
    return tuple((task_id, f"spread={spread:.3f}, best={best}") for task_id, spread, best in ranked[:_DIVERGENT_SHOWN])


def _replicate_statistics(
    variants: tuple[str, ...], tasks: Sequence[TaskComparison], folds: _Folds, by_variant: Mapping[str, Tally]
) -> Table | None:
    """The bootstrap CI over ``per_variant_scores``, and the Wilson interval over the verdicts.

    A variant whose tally is an `unmeasured_set` has the missing marker in all three cells.
    """
    if not any(t.replicate_count > 1 for t in tasks):
        return None
    body: list[tuple[str, ...]] = []
    for variant in variants:
        scores = [score for t in tasks for score in t.per_variant_scores.get(variant, [])]
        tally = by_variant.get(variant, Tally())
        replicates = max((f.replicates for (_, v), f in folds.items() if v == variant), default=1)
        cells = (MISSING, MISSING, MISSING) if unmeasured_set(tally) else (*_mean_ci_cells(scores), _wilson_cell(tally))
        body.append((variant, str(replicates), *cells))
    header = ("Variant", "Replicates/task", "Mean score", "95% CI", "Pass-rate (Wilson 95%)")
    return Table(header=header, rows=tuple(body))


def _mean_ci_cells(scores: list[float]) -> tuple[str, str]:
    """The bootstrap mean and its 95% CI; the missing marker for both when nothing was scored (R04)."""
    if not scores:
        return MISSING, MISSING
    middle, low, high = bootstrap_mean_ci(scores)
    return f"{middle:.3f}", f"[{low:.3f}, {high:.3f}]"


def _wilson_cell(tally: Tally) -> str:
    """``succeeded/graded [low, high]``; the missing marker when no row was graded (R04)."""
    if not tally.graded:
        return MISSING
    low, high = wilson_interval(tally.succeeded, tally.graded)
    return f"{tally.succeeded}/{tally.graded} [{low:.2f}, {high:.2f}]"


def paired_comparison(variants: tuple[str, ...], tasks: Sequence[TaskComparison]) -> Paired | None:
    """Pair two variants' per-task mean scores: the task is the unit, not the replicate.

    ``None`` unless there are exactly two variants with a scored task in common. With one
    common task the note says so and there is no result.
    """
    if len(variants) != 2:
        return None
    a, b = variants
    ran = [t for t in tasks if a in t.per_variant_scores or b in t.per_variant_scores]
    common = sorted(
        (t for t in ran if t.per_variant_scores.get(a) and t.per_variant_scores.get(b)), key=lambda t: t.task_id
    )
    if not common:
        return None
    a_scores = [mean(t.per_variant_scores[a]) for t in common]
    b_scores = [mean(t.per_variant_scores[b]) for t in common]
    if len(common) < 2:
        return Paired(f"A paired comparison needs at least 2 tasks common to {a} and {b}; found {len(common)}.", None)
    ci = paired_t_ci(a_scores, b_scores)
    if ci is None:
        return Paired(f"The paired comparison of {a} and {b} is not computable: a score is not finite.", None)
    difference, low, high = ci
    effect = cohens_d(a_scores, b_scores)
    excluded = len(ran) - len(common)
    excluded_text = f" ({excluded} task(s) excluded — not scored by both variants)" if excluded else ""
    note = (
        f"Paired over the per-task mean score of {len(common)} task(s) common to both variants{excluded_text}"
        " — pairing cancels between-task difficulty, which the pooled Welch test above cannot."
    )
    value = (
        f"{difference:+.3f} [95% CI {low:+.3f}, {high:+.3f}], Cohen's d = "
        f"{f'{effect:.2f}' if effect is not None else 'n/a'}, p = {fmt_p(paired_t_test(a_scores, b_scores))}"
    )
    return Paired(note, (f"Paired mean diff ({a} - {b})", value))
