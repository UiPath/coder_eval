"""The 0.12.7 roll-up files of the Evalboard bridge, as views of the index
(ADR 0030#bridge-writes-0-12-rollups).

Every number is the 0.12.7 formula over the rows, except a suite's ``criterion_aggregates``, which
are the stored `SuiteVerdict`'s. A row's old category is its status's bucket with no boundary, so an
``infra_error`` row counts as ``error``, as its ``ERROR`` status did in 0.12.7.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any

from coder_eval.pipeline.legacy.bridge import legacy_duration, old_category, run_elapsed_seconds
from coder_eval.pipeline.legacy.compat import legacy_criterion, legacy_status
from coder_eval.pipeline.legacy.compat_values import legacy_weighted_score
from coder_eval.schema.records.common import Measured, ReplicateKey
from coder_eval.schema.records.grade import Grade
from coder_eval.schema.records.index import RowSummary, RunIndex, Tally, assistant_turns
from coder_eval.schema.records.plan import Plan, variant_ids
from coder_eval.schema.records.suite import CriterionAggregate
from coder_eval.schema.records.tally import variant_suite_key
from coder_eval.schema.status import FinalStatus, ReportBucket


FAILED_SAMPLE_LIMIT = 20
"""0.12.7's own limit in ``suite.json``: the failed rows it samples."""

FAILURE_REASONS_PER_ROW = 3
"""0.12.7's own limit in ``suite.json``: the reasons it keeps per failed row."""

FAILURE_REASON_MAX_LEN = 240
"""0.12.7's own limit in ``suite.json``: the characters it keeps of one reason."""

_WORST_FIRST: dict[ReportBucket, int] = {"error": 0, "failed": 1, "succeeded": 2, "ungraded": 3}
"""0.12.7's fold picks the replicate whose category is first here."""

type _Pair = tuple[RowSummary, Grade | None]


@dataclass(frozen=True)
class LegacyRollups:
    """The bridge's ``experiment.json`` and each (variant id, suite id, ``suite.json``), in
    ``by_variant_suite`` order. Each ``variant.json`` is ``experiment["variant_aggregates"][id]``."""

    experiment: dict[str, Any]
    suites: tuple[tuple[str, str, dict[str, Any]], ...]


@dataclass(frozen=True)
class _Folded:
    """One ``variant_results`` entry and the status and category of the replicate the fold picked."""

    view: dict[str, Any]
    status: FinalStatus
    category: ReportBucket


def legacy_rollups(
    index: RunIndex,
    plan: Plan,
    grades: Sequence[Grade | None],
    task_json_relpath: Callable[[ReplicateKey], str],
) -> LegacyRollups:
    """The 0.12.7 roll-ups of ``index``. ``grades[i]`` is the last grade of ``index.rows[i]``, and
    ``task_json_relpath`` names a row's ``task.json`` relative to the run's root."""
    if len(grades) != len(index.rows):
        raise ValueError(f"{len(grades)} grades for {len(index.rows)} rows")
    pairs = list(zip(index.rows, grades, strict=True))
    groups: dict[tuple[str, str], list[_Pair]] = {}
    for pair in pairs:
        groups.setdefault((pair[0].task_id, pair[0].key.variant_id), []).append(pair)
    folded = {group: _fold(members) for group, members in groups.items()}
    by_task: dict[str, list[_Folded]] = {}
    for (task_id, _), entry in folded.items():
        by_task.setdefault(task_id, []).append(entry)
    per_replicate: dict[str, dict[str, list[float]]] = {}
    for (task_id, variant_id), members in groups.items():
        per_replicate.setdefault(variant_id, {})[task_id] = _legacy_measured_scores([row for row, _ in members])
    variants = variant_ids(plan)
    experiment = {
        "experiment_id": plan.experiment_id,
        "description": plan.experiment_description or "",
        "variant_ids": list(variants),
        "task_summaries": [_task_summary(task_id, entries) for task_id, entries in by_task.items()],
        "variant_aggregates": {
            variant: _variant_aggregate(
                variant,
                [entry for entries in by_task.values() for entry in entries if entry.view["variant_id"] == variant],
            )
            for variant in variants
        },
        "total_duration_seconds": run_elapsed_seconds(index),
        "per_replicate_scores": per_replicate,
    }
    by_suite: dict[str | None, list[_Pair]] = {}
    for pair in pairs:
        by_suite.setdefault(variant_suite_key(pair[0]), []).append(pair)
    suites: list[tuple[str, str, dict[str, Any]]] = []
    for name, tally in index.tallies.by_variant_suite.items():
        if members := by_suite.get(name):
            view = _suite(members, tally, task_json_relpath)
            suites.append((view["variant_id"], view["suite_id"], view))
    return LegacyRollups(experiment=experiment, suites=tuple(suites))


def _legacy_measured_scores(rows: Sequence[RowSummary]) -> list[float]:
    """0.12.7's ``_measured_scores``: each graded row's score, an unmeasured one (an error) as ``0.0``.

    Not `grading.experiment.measured_scores`, which leaves ``infra_error`` rows out.
    """
    return [
        row.weighted_score.value if isinstance(row.weighted_score, Measured) else 0.0
        for row in rows
        if old_category(row) != "ungraded"
    ]


def _mean(values: Sequence[float]) -> float | None:
    return sum(values) / len(values) if values else None


def _sum_or_none(values: Sequence[int]) -> int | None:
    return sum(values) if values else None


def _fold(members: Sequence[_Pair]) -> _Folded:
    """0.12.7's ``_fold_replicates`` of one (task, variant) group, in index order."""
    rows = [row for row, _ in members]
    worst = min(rows, key=lambda row: _WORST_FIRST[old_category(row)])
    durations = [
        duration
        for row, grade in members
        if old_category(row) != "error" and (duration := legacy_duration(row, grade)) is not None
    ]
    iterations = [row.iteration_count for row in rows if row.outcome is not None]
    turns = [count for row in rows if (count := assistant_turns(row)) is not None]
    references = [
        score
        for _, grade in members
        if grade is not None
        for result in grade.criteria
        if result.type == "reference_comparison" and (score := legacy_criterion(result)["score"]) is not None
    ]
    view = {
        "variant_id": worst.key.variant_id,
        "task_id": worst.task_id,
        "weighted_score": _mean(_legacy_measured_scores(rows)),
        "final_status": legacy_status(worst.status),
        "duration_seconds": sum(durations) if durations else 0.0,
        "total_tokens": _sum_or_none([row.total_tokens for row in rows if row.total_tokens is not None]),
        "iteration_count": round(sum(iterations) / len(iterations)) if iterations else None,
        "total_assistant_turns": round(sum(turns) / len(turns)) if turns else None,
        "reference_similarity": _mean(references),
        "replicate_index": 0,
        "replicate_count": len(rows),
    }
    return _Folded(view=view, status=worst.status, category=old_category(worst))


def _task_summary(task_id: str, entries: Sequence[_Folded]) -> dict[str, Any]:
    results = [entry.view for entry in entries]
    scored = [result for result in results if result["weighted_score"] is not None]
    if scored:
        best = max(scored, key=lambda result: (result["weighted_score"], result["variant_id"]))
        is_tie = sum(1 for result in scored if result["weighted_score"] == best["weighted_score"]) > 1
        scores = [result["weighted_score"] for result in scored]
        spread = max(scores) - min(scores)
    else:
        best = min(results, key=lambda result: result["variant_id"])
        is_tie, spread = len(results) > 1, 0.0
    return {
        "task_id": task_id,
        "variant_results": results,
        "best_variant": best["variant_id"],
        "is_tie": is_tie,
        "score_spread": spread,
        "replicate_count": min(result["replicate_count"] for result in results),
    }


def _variant_aggregate(variant_id: str, entries: Sequence[_Folded]) -> dict[str, Any]:
    """0.12.7's ``VariantAggregate`` over the variant's folded entries; with none, 0.12.7's empty aggregate."""
    results = [entry.view for entry in entries]
    categories = [entry.category for entry in entries]
    scores = [
        entry.view["weighted_score"] if entry.view["weighted_score"] is not None else 0.0
        for entry in entries
        if entry.category != "ungraded"
    ]
    not_graded = categories.count("ungraded")
    measured = sum(1 for result in results if result["weighted_score"] is not None)
    graded = len(results) - not_graded
    succeeded = categories.count("succeeded")
    return {
        "variant_id": variant_id,
        "tasks_run": len(results),
        "tasks_succeeded": succeeded,
        "tasks_failed": categories.count("failed"),
        "tasks_error": categories.count("error"),
        "tasks_not_graded": not_graded,
        "average_score": _mean(scores),
        "average_duration": _mean([result["duration_seconds"] / result["replicate_count"] for result in results])
        if results
        else 0.0,
        "total_tokens": _sum_or_none(
            [result["total_tokens"] for result in results if result["total_tokens"] is not None]
        ),
        "replicate_count": results[0]["replicate_count"] if results else 1,
        "tasks_token_budget_exceeded": sum(1 for e in entries if e.status is FinalStatus.TOKEN_BUDGET_EXCEEDED),
        "tasks_cost_budget_exceeded": sum(1 for e in entries if e.status is FinalStatus.COST_BUDGET_EXCEEDED),
        "tasks_measured": measured,
        "tasks_graded": graded,
        "pass_rate": _pass_rate(succeeded, graded, not_graded=not_graded, measured=measured),
    }


def _pass_rate(passed: int, graded: int, *, not_graded: int, measured: int) -> float | None:
    """0.12.7's rate: ``None`` when nothing graded was measured, or nothing was graded."""
    if not_graded > 0 and measured == 0:
        return None
    return passed / graded if graded else None


def _suite(members: Sequence[_Pair], tally: Tally, task_json_relpath: Callable[[ReplicateKey], str]) -> dict[str, Any]:
    """0.12.7's ``SuiteRollup`` of one (variant, suite), with the stored verdict's aggregates."""
    rows = [row for row, _ in members]
    categories = [old_category(row) for row in rows]
    numeric = [
        score
        for row, grade in members
        if (score := legacy_weighted_score(row.weighted_score, row.status, grade)) is not None
    ]
    not_graded = categories.count("ungraded")
    graded = len(rows) - not_graded
    passed = categories.count("succeeded")
    verdict = tally.suite
    return {
        "suite_id": rows[0].suite_id,
        "variant_id": rows[0].key.variant_id,
        "rows_total": len(rows),
        "rows_passed": passed,
        "rows_failed": categories.count("failed"),
        "rows_error": categories.count("error"),
        "rows_not_graded": not_graded,
        "pass_rate": _pass_rate(passed, graded, not_graded=not_graded, measured=len(numeric)),
        "average_weighted_score": _mean(numeric),
        "criterion_stats": _criterion_stats(members),
        "failed_samples": _failed_samples(members, task_json_relpath),
        "criterion_aggregates": [_legacy_aggregate(agg) for agg in verdict.criterion_aggregates]
        if verdict is not None
        else [],
        "passed": verdict.passed if verdict is not None else True,
        "rows_graded": graded,
    }


def _criterion_stats(members: Sequence[_Pair]) -> list[dict[str, Any]]:
    by_type: dict[str, list[dict[str, Any]]] = {}
    for _, grade in members:
        for result in grade.criteria if grade is not None else ():
            by_type.setdefault(result.type, []).append(legacy_criterion(result))
    return [
        {
            "criterion_type": criterion_type,
            "rows_evaluated": len(results),
            "average_score": _mean([result["score"] for result in results if result["score"] is not None]),
            "error_count": sum(1 for result in results if result["error"] is not None),
        }
        for criterion_type, results in sorted(by_type.items())
    ]


def _failed_samples(members: Sequence[_Pair], task_json_relpath: Callable[[ReplicateKey], str]) -> list[dict[str, Any]]:
    failed = [(row, grade) for row, grade in members if old_category(row) in ("failed", "error")]
    return [
        {
            "row_id": row.row_id,
            "task_id": row.task_id,
            "final_status": legacy_status(row.status),
            "weighted_score": legacy_weighted_score(row.weighted_score, row.status, grade),
            "failure_reasons": _failure_reasons(grade),
            "error_message": row.error_message,
            "task_json_relpath": task_json_relpath(row.key),
            "replicate_index": row.key.replicate,
        }
        for row, grade in failed[:FAILED_SAMPLE_LIMIT]
    ]


def _failure_reasons(grade: Grade | None) -> list[str]:
    """The first gating results that errored or scored under their threshold, as 0.12.7 wrote them."""
    reasons: list[str] = []
    for result in grade.criteria if grade is not None else ():
        if len(reasons) >= FAILURE_REASONS_PER_ROW:
            break
        old = legacy_criterion(result)
        if not old["gating"]:
            continue
        score, error = old["score"], old["error"]
        if error is not None or (score is not None and score < old["pass_threshold"]):
            text = error or old["details"] or f"{old['criterion_type']}: score={score:.2f}"
            reasons.append(text[:FAILURE_REASON_MAX_LEN])
    return reasons


def _legacy_aggregate(aggregate: CriterionAggregate) -> dict[str, Any]:
    """The stored aggregate in 0.12.7's shape: a classification's ``per_label`` and ``confusion``
    are under ``details``, with the labels and the pair count; any other aggregate's ``details`` is empty."""
    out = aggregate.model_dump(mode="json", exclude={"per_label", "confusion"})
    out["details"] = (
        {
            "labels": [stats.label for stats in aggregate.per_label],
            "per_label": [stats.model_dump(mode="json") for stats in aggregate.per_label],
            "confusion": [entry.model_dump(mode="json") for entry in aggregate.confusion],
            "total_pairs": sum(entry.count for entry in aggregate.confusion),
        }
        if aggregate.per_label or aggregate.confusion
        else {}
    )
    return out
