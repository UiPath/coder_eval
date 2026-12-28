"""What the run-level sections keep of each executed replicate, read one key at a time.

`loaded` reads each executed replicate once, lazily; `replicate_extract` keeps from it only what
the run-level sections need, so a run of thousands of rows never holds every trajectory.
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator
from dataclasses import dataclass

from coder_eval.pipeline.run_store import RunStore
from coder_eval.reports.row_facts import driver_label
from coder_eval.reports.templating import task_link
from coder_eval.schema.records import views
from coder_eval.schema.records.common import Outcome, ReplicateKey
from coder_eval.schema.records.execution import DialogStopReason
from coder_eval.schema.records.grade import Grade
from coder_eval.schema.records.index import RowSummary, RunIndex
from coder_eval.schema.records.replicate import Replicate


@dataclass(frozen=True)
class ReplicateExtract:
    """What the run-level sections keep of one executed replicate. ``driver`` is ``None`` when its
    execution record could not be read, or when the plan refused the replicate and no environment ran."""

    key: ReplicateKey
    href: str
    calls: tuple[views.ToolCallView, ...]
    grade: Grade | None
    driver: str | None
    dialog_stop: DialogStopReason | None = None


def loaded(store: RunStore, index: RunIndex) -> Iterator[tuple[RowSummary, Replicate]]:
    """Each executed row with its records, read one key at a time. A not-started row is skipped."""
    for row in index.rows:
        if row.outcome is not None:
            yield row, store.load(row.key)


def replicate_extract(replicate: Replicate, href: str) -> ReplicateExtract:
    """The part of ``replicate`` the run-level sections read. The calls are every thread's, as
    0.12.7's ``turn.commands`` held them."""
    execution = replicate.execution
    return ReplicateExtract(
        key=replicate.task_plan.key,
        href=href,
        calls=replicate.calls,
        grade=replicate.last_grade,
        driver=driver_label(execution.environment)
        if execution is not None and execution.outcome is not Outcome.REFUSED
        else None,
        dialog_stop=execution.dialog.stop_reason if execution is not None and execution.dialog is not None else None,
    )


def extracts(store: RunStore, index: RunIndex) -> tuple[ReplicateExtract, ...]:
    """One extract per executed row, in plan order."""
    return tuple(
        replicate_extract(replicate, task_link(store.task_report_href(row.key)))
        for row, replicate in loaded(store, index)
    )


def last_grades(pulled: Iterable[ReplicateExtract]) -> dict[ReplicateKey, Grade]:
    """Each graded replicate's last grade, keyed by its ``ReplicateKey``."""
    return {e.key: e.grade for e in pulled if e.grade is not None}
