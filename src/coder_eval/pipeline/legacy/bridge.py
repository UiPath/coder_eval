"""The run half of the Evalboard bridge: the old ``run.json`` header keys and ``task_results``.

`reports.publish.publish` writes :func:`bridge_fields` beside the ``RunIndex`` JSON, so the old
Evalboard reads a current run. Nothing in coder-eval reads these keys back. The counters and rates are
the 0.12.7 formula over the rows' 0.12.7 categories, so an ``infra_error`` row counts as ``error``.
Every other value is projected from the index, the plan, the last grades and one execution
record's versions.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from typing import Any

from coder_eval.kernel.timing import elapsed_ms
from coder_eval.pipeline.legacy.compat import legacy_status, legacy_versions
from coder_eval.pipeline.legacy.compat_values import legacy_weighted_score
from coder_eval.schema.records.common import ms, round_seconds, score_value, seconds, zulu
from coder_eval.schema.records.execution import Versions
from coder_eval.schema.records.grade import Grade
from coder_eval.schema.records.index import RowSummary, RunIndex, Tally
from coder_eval.schema.records.plan import Plan
from coder_eval.schema.records.tally import rollup
from coder_eval.schema.status import ReportBucket, report_bucket


LEGACY_TALLY_FIELDS: dict[str, str] = {
    "tasks_run": "rows",
    "tasks_succeeded": "succeeded",
    "tasks_failed": "failed",
    "tasks_error": "error",
    "tasks_not_graded": "ungraded",
    "tasks_measured": "measured",
    "tasks_token_budget_exceeded": "token_budget_exceeded",
    "tasks_cost_budget_exceeded": "cost_budget_exceeded",
    "tasks_graded": "graded",
    "tasks_cost_incomplete": "cost_incomplete",
    "cost_complete": "cost_complete",
    "agent_cost_usd": "agent_cost_usd",
    "eval_overhead_cost_usd": "eval_overhead_cost_usd",
    "total_cost_usd": "total_cost_usd",
}
"""The old ``run.json`` counter -> the ``Tally`` field. The only rule is the ``tasks_`` prefix."""

LEGACY_RATES = ("pass_rate", "error_share")
"""The ``Tally`` rates the old header carries under their own names, as numbers."""

SCORE_FIELDS = ("weighted_score", "reference_similarity", "commands_efficiency")
"""The ``RowSummary`` scores an old row carries as a number or ``null``."""


def legacy_row(row: RowSummary, grade: Grade | None) -> dict[str, Any]:
    """``row`` as an old ``task_results`` entry.

    The entry has plain scores, with the ``weighted_score`` of 0.12.7 (`legacy_weighted_score`), the
    old status, a duration that holds the last grading, as the old row's did, and the old
    expected-turns pair, which counted visible turns: the tool-call target and its overage when the
    row has one, else the row's own ``expected_turns`` pair unchanged. A ``task_path`` uses ``/``,
    so the Evalboard finds its skill on a Windows path too."""
    out = row.model_dump(mode="json")
    if row.task_path is not None:
        out["task_path"] = row.task_path.replace("\\", "/")
    for name in SCORE_FIELDS:
        score = getattr(row, name)
        out[name] = legacy_weighted_score(score, row.status, grade) if name == "weighted_score" else score_value(score)
    if row.expected_tool_calls is not None:
        out["expected_turns"] = row.expected_tool_calls
        out["expected_turns_overage"] = row.expected_tool_calls_overage
    out["status"] = legacy_status(row.status)
    out["duration"] = legacy_duration(row, grade)
    return out


def legacy_duration(row: RowSummary, grade: Grade | None) -> float | None:
    """The old row duration: the execute phase's, plus the last grading's unless the grade was
    migrated, rounded as the store writes a duration."""
    if (graded := _with_grading(row, grade)) is not None:
        return round_seconds(graded)
    return round_seconds(row.duration) if row.duration is not None else None


def old_category(row: RowSummary) -> ReportBucket:
    """The row's 0.12.7 category: its status's bucket with no boundary, so ``infra_error`` is ``error``."""
    return report_bucket(row.status, boundary=None)


def legacy_tally(rows: Sequence[RowSummary], grades: Sequence[Grade | None]) -> Tally:
    """The run tally under the 0.12.7 categories: the 0.12.7 counters and rates of ``rows``.

    ``grades[i]`` is the last grade of ``rows[i]``. A grade that `migrate` made from a ``null``
    score is not measured, as in the 0.12 ``run.json``: nothing scored that row.
    """
    return rollup(
        [
            row.model_copy(
                update={
                    "category": old_category(row),
                    "has_grade": row.has_grade
                    and legacy_weighted_score(row.weighted_score, row.status, grade) is not None,
                }
            )
            for row, grade in zip(rows, grades, strict=True)
        ]
    )


def run_elapsed_seconds(index: RunIndex) -> float | None:
    """The old ``total_duration_seconds``: from the index's creation to the last row's end."""
    return _elapsed(index.created_at, _last_end(index))


def bridge_fields(
    index: RunIndex, plan: Plan, grades: Sequence[Grade | None], versions: Versions | None
) -> dict[str, Any]:
    """The old header keys and ``task_results``. ``grades[i]`` is the last grade of ``index.rows[i]``."""
    if len(grades) != len(index.rows):
        raise ValueError(f"{len(grades)} grades for {len(index.rows)} rows")
    tally = legacy_tally(index.rows, grades)
    return {
        "start_time": _stamp(index.created_at),
        "end_time": _stamp(_last_end(index)),
        "total_duration_seconds": run_elapsed_seconds(index),
        **{old: getattr(tally, field) for old, field in LEGACY_TALLY_FIELDS.items()},
        **{name: score_value(getattr(tally, name)) for name in LEGACY_RATES},
        "skipped_tasks": [item.model_dump(mode="json") for item in plan.skipped],
        "max_parallel": plan.max_parallel,
        "framework_version": versions.coder_eval if versions is not None else None,
        "environment_info": legacy_versions(versions) if versions is not None else None,
        "task_results": [legacy_row(row, grade) for row, grade in zip(index.rows, grades, strict=True)],
    }


def _with_grading(row: RowSummary, grade: Grade | None) -> float | None:
    """The row duration plus the grade's, or ``None`` when there is nothing to add.

    A migrated grade adds nothing: the old duration it came from already holds its grading.
    """
    if grade is None or grade.duration_ms is None or grade.grader.trigger == "migrate":
        return None
    execute_ms = ms(row.duration)
    return None if execute_ms is None else seconds(execute_ms + grade.duration_ms)


def _last_end(index: RunIndex) -> datetime | None:
    return max((row.ended_at for row in index.rows if row.ended_at is not None), default=None)


def _stamp(value: datetime | None) -> str | None:
    return zulu(value) if value is not None else None


def _elapsed(start: datetime | None, end: datetime | None) -> float | None:
    if start is None or end is None or end < start:
        return None
    elapsed = seconds(elapsed_ms(start, end))
    return round_seconds(elapsed) if elapsed is not None else None
