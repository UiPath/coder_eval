"""Builders for the report tests: rows, an index over them, extracts, and one-call rendering.

A row is a typed `RowSummary` (``extra="forbid"``, so a renamed field breaks the test) and the
tallies come from the real `tallies()`, unless a case pins a run tally of its own.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any

import pytest

from coder_eval.grading.experiment import experiment_statistics
from coder_eval.reports.extract import ReplicateExtract, replicate_extract
from coder_eval.reports.markdown import render_run_md
from coder_eval.reports.run_view import run_view
from coder_eval.reports.templating import task_link
from coder_eval.schema.inputs.task import TaskDefinition
from coder_eval.schema.records import views
from coder_eval.schema.records.common import Outcome, ReplicateKey, as_score
from coder_eval.schema.records.grade import Grade
from coder_eval.schema.records.index import IterationDigest, RowSummary, RunIndex, Tally
from coder_eval.schema.records.plan import LineageEntry, Plan, TaskPlan
from coder_eval.schema.records.replicate import Replicate
from coder_eval.schema.records.tally import tallies
from coder_eval.schema.status import FinalStatus, report_bucket
from tests import factories
from tests.unit.resolve.conftest import clear_ambient_settings


RUN_ID = "2025-10-11_12-00-00"
CREATED_AT = datetime(2025, 10, 11, 12, 0, 0, tzinfo=UTC)
NO_EXPERIMENT = factories.plan()
"""A plan with no description, whose one task uses the base prompt."""


def loaded_task_plan(variant_id: str, lineage: dict[str, LineageEntry] | None = None) -> TaskPlan:
    """A plan entry for task ``t`` of ``variant_id`` whose task loaded, with ``lineage``."""
    task = TaskDefinition(
        task_id="t",
        description="d",
        initial_prompt="go",
        success_criteria=[{"type": "file_exists", "description": "c", "path": "out.txt"}],
    )
    key = ReplicateKey(variant_id=variant_id, task_id="t", replicate=0)
    return factories.task_plan(key=key, task=task, load_error=None, lineage=lineage or {})


def row(
    task_id: str = "t",
    status: FinalStatus = FinalStatus.SUCCESS,
    *,
    weighted_score: float | None = None,
    reference_similarity: float | None = None,
    commands_efficiency: float | None = None,
    variant_id: str = "default",
    replicate: int = 0,
    **fields: Any,
) -> RowSummary:
    """One row. Scores are given as numbers or ``None`` and wrapped as the record wraps them."""
    defaults: dict[str, Any] = {
        "key": ReplicateKey(variant_id=variant_id, task_id=task_id, replicate=replicate),
        "category": report_bucket(status, boundary=fields.get("error_boundary")),
        "outcome": Outcome.COMPLETED,
        "task_id": task_id,
        "variant_id": variant_id,
        "replicate_index": replicate,
        "status": status,
        "weighted_score": as_score(weighted_score),
        "reference_similarity": as_score(reference_similarity),
        "commands_efficiency": as_score(commands_efficiency),
        "has_grade": status is not FinalStatus.NOT_GRADED,
    }
    return RowSummary(**(defaults | fields))


def turn(
    iteration: int = 1,
    *,
    duration_seconds: float | None = 1.0,
    assistant_turn_count: int | None = 1,
    crashed: bool = False,
    command_count: int = 0,
) -> IterationDigest:
    return IterationDigest(
        iteration=iteration,
        duration_seconds=duration_seconds,
        assistant_turn_count=assistant_turn_count,
        crashed=crashed,
        command_count=command_count,
    )


def index(
    rows: Sequence[RowSummary],
    *,
    run: Tally | None = None,
    by_variant: dict[str, Tally] | None = None,
    by_variant_suite: dict[str, Tally] | None = None,
    run_id: str = RUN_ID,
    experiment_id: str = "default",
    created_at: datetime | None = CREATED_AT,
) -> RunIndex:
    """An index over ``rows``: its tallies and experiment statistics as `reindex` builds them.

    ``run``, ``by_variant`` and ``by_variant_suite`` pin those tallies instead, for a case that
    needs counts or a stored suite verdict its rows cannot produce.
    """
    counted = tallies(rows).model_copy(update={"experiment": experiment_statistics(rows)})
    pinned = {"run": run, "by_variant": by_variant, "by_variant_suite": by_variant_suite}
    counted = counted.model_copy(update={name: value for name, value in pinned.items() if value is not None})
    return RunIndex(
        run_id=run_id,
        experiment_id=experiment_id,
        created_at=created_at,
        plan_digest="0" * 64,
        rows=list(rows),
        tallies=counted,
    )


def extract(
    key: ReplicateKey | None = None,
    calls: Sequence[views.ToolCallView] = (),
    *,
    grade: Grade | None = None,
    driver: str | None = "docker",
) -> ReplicateExtract:
    """One executed replicate's extract; ``driver=None`` is a replicate whose execution record was not read."""
    key = key or ReplicateKey(variant_id="default", task_id="t", replicate=0)
    return ReplicateExtract(
        key=key,
        href=task_link(f"{key.variant_id}/{key.task_id}/{key.replicate:02d}/task.html"),
        calls=tuple(calls),
        grade=grade,
        driver=driver,
    )


def refused_extract(key: ReplicateKey) -> ReplicateExtract:
    """The extract of a replicate that the plan refused, read from the record that the plan writes for it."""
    refused = factories.execution(outcome=Outcome.REFUSED)
    replicate = Replicate(task_plan=factories.task_plan(key=key), execution=refused, trajectory=None, grades=())
    return replicate_extract(replicate, "x")


def render(
    rows: Sequence[RowSummary],
    *,
    extracts: Sequence[ReplicateExtract] = (),
    run: Tally | None = None,
    plan: Plan = NO_EXPERIMENT,
    **index_fields: Any,
) -> str:
    """`run.md` for ``rows``, with the extracts' calls pooled into Command Telemetry."""
    return render_run_md(run_view(index(rows, run=run, **index_fields), extracts, plan=plan))


@pytest.fixture(autouse=True)
def _hermetic_settings_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """Clear every environment variable ``Settings`` reads, so a developer's shell (an exported
    ``API_BACKEND`` or ``EVALUATION_BACKEND``) cannot change what a test resolves; telemetry stays off."""
    clear_ambient_settings(monkeypatch)
    monkeypatch.setenv("TELEMETRY_ENABLED", "false")
