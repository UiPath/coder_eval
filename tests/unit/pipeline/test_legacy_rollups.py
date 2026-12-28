"""``legacy_rollups``: the edges of the 0.12.7 roll-ups that the fixture and golden gates do not reach.

The values are written out from the 0.12.7 formulas; `tests/contract/schema/test_legacy_rollups_parity.py`
checks the common paths against 0.12.7's and 0.12.16's own files.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

import pytest

from coder_eval.grading.checkers import result
from coder_eval.grading.grade import build_grade
from coder_eval.grading.suite import NO_MEASURED_ROW, with_verdicts
from coder_eval.pipeline.legacy.bridge import legacy_row, legacy_tally
from coder_eval.pipeline.legacy.compat import task_json_view
from coder_eval.pipeline.legacy.reader import records_from_legacy
from coder_eval.pipeline.legacy.rollups import (
    FAILED_SAMPLE_LIMIT,
    FAILURE_REASON_MAX_LEN,
    LegacyRollups,
    legacy_rollups,
)
from coder_eval.schema.inputs.criteria import ReferenceComparisonCriterion
from coder_eval.schema.inputs.task import TaskDefinition
from coder_eval.schema.records.common import ErrorCategory, Measured, ReplicateKey, Unmeasured
from coder_eval.schema.records.execution import ExecutionError, Outcome
from coder_eval.schema.records.grade import CriterionResult, CriterionStatus, Grade, Grader
from coder_eval.schema.records.index import RowSummary, RunIndex, not_started_row, row_summary
from coder_eval.schema.records.replicate import Replicate
from coder_eval.schema.records.suite import ClassLabelStats, ConfusionEntry, CriterionAggregate, SuiteVerdict
from coder_eval.schema.records.tally import tallies
from coder_eval.schema.status import FinalStatus, report_bucket
from tests import factories
from tests.factories import T0
from tests.unit.schema.test_compat_view import graded_after


type Pair = tuple[RowSummary, Grade | None]

RUNS = Path(__file__).resolve().parents[3] / "fixtures" / "legacy" / "runs"
CRASHED_0_12_7 = RUNS / "timing-cc-orph2/default/timing-orphan-sleep/00/task.json"


def _row(
    status: FinalStatus,
    weighted: float | None,
    *,
    task: str = "t",
    variant: str = "v",
    replicate: int = 0,
    suite_id: str | None = None,
    **overrides: Any,
) -> RowSummary:
    fields: dict[str, Any] = {
        "key": ReplicateKey(variant_id=variant, task_id=task, replicate=replicate),
        "suite_id": suite_id,
        "category": report_bucket(status, boundary=None),
        "task_id": task,
        "variant_id": variant,
        "status": status,
        "weighted_score": Measured(value=weighted) if weighted is not None else Unmeasured(),
    }
    return RowSummary(**(fields | overrides))


def _result(
    type_: str,
    score: float | None,
    *,
    status: CriterionStatus = "evaluated",
    error: str | None = None,
    details: str | None = None,
    gating: bool = True,
) -> CriterionResult:
    return CriterionResult(
        type=type_,
        description=type_,
        weight=1.0 if gating else 0.0,
        pass_threshold=0.5,
        gating=gating,
        score=Measured(value=score) if score is not None else Unmeasured(),
        status=status,
        details=details,
        error=error,
    )


def _graded(*results: CriterionResult) -> Grade:
    return factories.grade(criteria=list(results))


def _relpath(key: ReplicateKey) -> str:
    return f"rel:{key.variant_id}/{key.task_id}/{key.replicate}"


def _index(rows: Sequence[RowSummary]) -> RunIndex:
    return RunIndex(
        run_id="r", experiment_id="default", created_at=T0, plan_digest="d", rows=list(rows), tallies=tallies(rows)
    )


def _rollups(pairs: Sequence[Pair]) -> LegacyRollups:
    rows = [row.model_copy(update={"has_grade": grade is not None}) for row, grade in pairs]
    plan = factories.plan(tasks=[factories.task_plan(key=row.key) for row in rows])
    return legacy_rollups(_index(rows), plan, [grade for _, grade in pairs], _relpath)


def _entry(rollups: LegacyRollups, task_id: str, variant_id: str = "v") -> dict[str, Any]:
    (summary,) = [summary for summary in rollups.experiment["task_summaries"] if summary["task_id"] == task_id]
    (entry,) = [entry for entry in summary["variant_results"] if entry["variant_id"] == variant_id]
    return entry


def _suite(rollups: LegacyRollups) -> dict[str, Any]:
    ((_, _, view),) = rollups.suites
    return view


def test_reference_similarity_is_the_mean_of_every_reference_comparison_result() -> None:
    """An unrunnable comparison reads as 0.12.7's 0.0; any other criterion is not a comparison."""
    first = _graded(
        _result("reference_comparison", 0.5), _result("reference_comparison", 1.0), _result("file_exists", 0.0)
    )
    second = _graded(_result("reference_comparison", None, status="error", error="no reference"))
    rollups = _rollups(
        [
            (_row(FinalStatus.SUCCESS, 1.0), first),
            (_row(FinalStatus.SUCCESS, 1.0, replicate=1), second),
            (_row(FinalStatus.SUCCESS, 1.0, task="u"), _graded(_result("file_exists", 1.0))),
        ]
    )
    assert _entry(rollups, "t")["reference_similarity"] == 0.5
    assert _entry(rollups, "u")["reference_similarity"] is None


def test_an_ungraded_replicate_leaves_the_scores_but_counts_in_the_replicates() -> None:
    rollups = _rollups(
        [(_row(FinalStatus.SUCCESS, 1.0), factories.grade()), (_row(FinalStatus.NOT_GRADED, None, replicate=1), None)]
    )
    entry = _entry(rollups, "t")
    assert (entry["weighted_score"], entry["replicate_count"], entry["final_status"]) == (1.0, 2, "SUCCESS")
    assert rollups.experiment["per_replicate_scores"] == {"v": {"t": [1.0]}}
    assert rollups.experiment["description"] == ""


def test_an_errored_replicate_scores_zero_and_an_infra_error_counts_as_an_error() -> None:
    """0.12.7 had no ``infra_error``: an ``ERROR`` row is an error, a measured 0.0, and adds no duration."""
    infra = _row(FinalStatus.ERROR, None, task="u", category="infra_error", error_boundary="provider", duration=3.0)
    ran = {"outcome": Outcome.COMPLETED}
    rollups = _rollups(
        [
            (
                _row(FinalStatus.SUCCESS, 1.0, duration=2.0, iteration_count=3, **ran),
                factories.grade(duration_ms=500.0),
            ),
            (_row(FinalStatus.ERROR, None, replicate=1, duration=5.0, iteration_count=1, **ran), None),
            (infra, None),
        ]
    )
    assert _entry(rollups, "t") == {
        "variant_id": "v",
        "task_id": "t",
        "weighted_score": 0.5,
        "final_status": "ERROR",
        "duration_seconds": 2.5,
        "total_tokens": None,
        "iteration_count": 2,
        "total_assistant_turns": None,
        "reference_similarity": None,
        "replicate_index": 0,
        "replicate_count": 2,
    }
    assert (_entry(rollups, "u")["weighted_score"], _entry(rollups, "u")["duration_seconds"]) == (0.0, 0.0)
    aggregate = rollups.experiment["variant_aggregates"]["v"]
    assert (aggregate["tasks_run"], aggregate["tasks_error"], aggregate["tasks_graded"]) == (2, 2, 2)
    assert (aggregate["average_score"], aggregate["pass_rate"], aggregate["average_duration"]) == (0.25, 0.0, 0.625)
    assert rollups.experiment["per_replicate_scores"] == {"v": {"t": [1.0, 0.0], "u": [0.0]}}


def test_a_variant_aggregate_reads_its_entries_in_task_summary_order() -> None:
    """A migrated run's rows can interleave the variants; 0.12.7 read each variant in task order."""
    rollups = _rollups(
        [
            (_row(FinalStatus.SUCCESS, 1.0, task="t2", variant="a"), None),
            (_row(FinalStatus.SUCCESS, 1.0, task="t1", variant="b"), None),
            (_row(FinalStatus.SUCCESS, 1.0, task="t1", variant="b", replicate=1), None),
            (_row(FinalStatus.SUCCESS, 1.0, task="t2", variant="b"), None),
        ]
    )
    assert [summary["task_id"] for summary in rollups.experiment["task_summaries"]] == ["t2", "t1"]
    assert rollups.experiment["variant_aggregates"]["b"]["replicate_count"] == 1


def test_a_not_started_row_counts_as_not_graded() -> None:
    ran = _row(FinalStatus.SUCCESS, 1.0, suite_id="s", outcome=Outcome.COMPLETED, iteration_count=4)
    not_started = not_started_row(factories.task_plan(key=ran.key.model_copy(update={"replicate": 1})))
    other_task = not_started_row(factories.task_plan(key=ReplicateKey(variant_id="v", task_id="u", replicate=0)))
    rollups = _rollups(
        [(ran, factories.grade()), (not_started.model_copy(update={"suite_id": "s"}), None), (other_task, None)]
    )
    assert _entry(rollups, "t")["iteration_count"] == 4
    assert _entry(rollups, "u")["iteration_count"] is None
    aggregate = rollups.experiment["variant_aggregates"]["v"]
    assert (aggregate["tasks_run"], aggregate["tasks_not_graded"], aggregate["tasks_graded"]) == (2, 1, 1)
    suite = _suite(rollups)
    assert (suite["rows_total"], suite["rows_not_graded"], suite["rows_graded"], suite["pass_rate"]) == (2, 1, 1, 1.0)


def test_pass_rate_is_none_when_nothing_was_measured() -> None:
    rollups = _rollups(
        [
            (_row(FinalStatus.NOT_GRADED, None, task="s/r1", suite_id="s"), None),
            (_row(FinalStatus.NOT_GRADED, None, task="s/r2", suite_id="s"), None),
        ]
    )
    aggregate = rollups.experiment["variant_aggregates"]["v"]
    assert (aggregate["pass_rate"], aggregate["average_score"], aggregate["tasks_graded"]) == (None, None, 0)
    suite = _suite(rollups)
    assert (suite["pass_rate"], suite["average_weighted_score"], suite["rows_graded"]) == (None, None, 0)


def test_a_suite_counts_a_timed_out_row_as_the_baseline_s_zero() -> None:
    """0.12.7 wrote 0.0 for the timed-out row, so its suite mean holds it."""
    timed_out = factories.grade(weighted_score=Unmeasured(), verdict="FAIL")
    suite = _suite(
        _rollups(
            [
                (_row(FinalStatus.SUCCESS, 1.0, task="s/r1", suite_id="s"), factories.grade()),
                (_row(FinalStatus.TIMEOUT, None, task="s/r2", suite_id="s", row_id="r2"), timed_out),
            ]
        )
    )
    assert suite["average_weighted_score"] == 0.5
    assert [(sample["row_id"], sample["weighted_score"]) for sample in suite["failed_samples"]] == [("r2", 0.0)]


def test_a_migrated_row_keeps_its_old_null_out_of_the_suite_mean() -> None:
    migrated = factories.grade(
        weighted_score=Unmeasured(), verdict="FAIL", grader=Grader(where="host", trigger="migrate", workspace="path")
    )
    suite = _suite(
        _rollups(
            [
                (_row(FinalStatus.SUCCESS, 1.0, task="s/r1", suite_id="s"), None),
                (_row(FinalStatus.TIMEOUT, None, task="s/r2", suite_id="s"), migrated),
            ]
        )
    )
    assert suite["average_weighted_score"] == 1.0
    assert [sample["weighted_score"] for sample in suite["failed_samples"]] == [None]


def test_a_row_with_no_grade_reads_as_zero_in_every_bridge_view() -> None:
    """0.12.7 wrote ``0.0`` for a build failure in a graded run, so every view and mean counts it."""
    error = ExecutionError(category=ErrorCategory.SANDBOX_SETUP_ERROR, message="no image")
    failed = factories.execution(outcome=Outcome.BUILD_FAILED, error=error)
    replicate = Replicate(factories.task_plan(key=failed.plan_ref.task_key), failed, None, ())
    row = row_summary(replicate).model_copy(update={"suite_id": "s", "row_id": "r2"})
    variant = row.key.variant_id
    passed = _row(FinalStatus.SUCCESS, 1.0, task="s/r1", variant=variant, suite_id="s")
    rollups = _rollups([(passed, factories.grade()), (row, None)])
    suite = _suite(rollups)
    assert task_json_view(replicate)["weighted_score"] == 0.0
    assert legacy_row(row, None)["weighted_score"] == 0.0
    assert _entry(rollups, row.task_id, variant)["weighted_score"] == 0.0
    assert rollups.experiment["variant_aggregates"][variant]["average_score"] == 0.5
    assert suite["average_weighted_score"] == 0.5
    assert [(sample["row_id"], sample["weighted_score"]) for sample in suite["failed_samples"]] == [("r2", 0.0)]


def test_a_suite_of_an_ungraded_row_and_a_graded_timeout_has_a_measured_pass_rate() -> None:
    """The timed-out row is the baseline's measured 0.0, so the rate is 0.12.7's 0.0, not ``None``."""
    suite = _suite(
        _rollups(
            [
                (_row(FinalStatus.NOT_GRADED, None, task="s/r1", suite_id="s"), None),
                (
                    _row(FinalStatus.TIMEOUT, None, task="s/r2", suite_id="s"),
                    factories.grade(weighted_score=Unmeasured(), verdict="FAIL"),
                ),
            ]
        )
    )
    assert (suite["pass_rate"], suite["average_weighted_score"], suite["rows_graded"]) == (0.0, 0.0, 1)


def test_a_live_timed_out_row_reads_as_zero_in_every_bridge_view() -> None:
    """``task.json``, ``task_results``, ``suite.json`` and ``experiment.json`` agree with 0.12.7."""
    replicate = graded_after(Outcome.TIMEOUT)
    row, grade = row_summary(replicate).model_copy(update={"suite_id": "s"}), replicate.last_grade
    rollups = _rollups([(row, grade)])
    assert row.weighted_score == Unmeasured()
    assert task_json_view(replicate)["weighted_score"] == 0.0
    assert legacy_row(row, grade)["weighted_score"] == 0.0
    assert _suite(rollups)["average_weighted_score"] == 0.0
    assert _entry(rollups, row.task_id, row.key.variant_id)["weighted_score"] == 0.0


def test_no_variant_scored_picks_the_lowest_variant_id() -> None:
    rollups = _rollups(
        [
            (_row(FinalStatus.NOT_GRADED, None, variant="b"), None),
            (_row(FinalStatus.NOT_GRADED, None, variant="a"), None),
        ]
    )
    (summary,) = rollups.experiment["task_summaries"]
    assert (summary["best_variant"], summary["is_tie"], summary["score_spread"]) == ("a", True, 0.0)
    assert rollups.experiment["variant_ids"] == ["b", "a"]


@pytest.mark.parametrize("status", [FinalStatus.ERROR, FinalStatus.TIMEOUT])
def test_a_gradeless_row_beside_an_ungraded_row_measures_nothing_as_in_run_json(status: FinalStatus) -> None:
    """The bridge writes 0.0 for the row with no grade, but that is no evidence, so no rate and no mean."""
    rows = [
        _row(status, None, task="s/r1", suite_id="s"),
        _row(FinalStatus.NOT_GRADED, None, task="s/r2", suite_id="s"),
    ]
    rollups = _rollups([(row, None) for row in rows])
    assert isinstance(_index(rows).tallies.run.pass_rate, Unmeasured)
    aggregate = rollups.experiment["variant_aggregates"]["v"]
    assert (aggregate["tasks_measured"], aggregate["pass_rate"], aggregate["average_score"]) == (0, None, None)
    assert rollups.experiment["per_replicate_scores"] == {"v": {"s/r1": [], "s/r2": []}}
    suite = _suite(rollups)
    assert (suite["pass_rate"], suite["average_weighted_score"], suite["rows_graded"]) == (None, None, 1)


def test_a_variant_with_no_graded_row_wins_no_task() -> None:
    """Variant a's crashes are its only rows outside ungraded, so their 0.0 does not beat b's ungraded row
    on t0 and does not set a spread beside b's success on t2."""
    rollups = _rollups(
        [
            (_row(FinalStatus.ERROR, None, task="t0", variant="a"), None),
            (_row(FinalStatus.NOT_GRADED, None, task="t0", variant="b"), None),
            (_row(FinalStatus.NOT_GRADED, None, task="t1", variant="a"), None),
            (_row(FinalStatus.SUCCESS, 1.0, task="t1", variant="b"), factories.grade()),
            (_row(FinalStatus.ERROR, None, task="t2", variant="a"), None),
            (_row(FinalStatus.SUCCESS, 1.0, task="t2", variant="b"), factories.grade()),
        ]
    )
    t0, t1, t2 = rollups.experiment["task_summaries"]
    assert (t0["best_variant"], t0["is_tie"], t0["score_spread"]) == ("a", True, 0.0)
    assert _entry(rollups, "t0", "a")["weighted_score"] is None
    assert (t1["best_variant"], t1["is_tie"], t1["score_spread"]) == ("b", False, 0.0)
    assert (t2["best_variant"], t2["is_tie"], t2["score_spread"]) == ("b", False, 0.0)
    aggregates = rollups.experiment["variant_aggregates"]
    assert (aggregates["a"]["pass_rate"], aggregates["a"]["average_score"]) == (None, None)
    assert (aggregates["b"]["pass_rate"], aggregates["b"]["average_score"]) == (1.0, 1.0)


@pytest.mark.parametrize(
    ("other", "elsewhere"),
    [(FinalStatus.ERROR, FinalStatus.NOT_GRADED), (FinalStatus.NOT_GRADED, FinalStatus.SUCCESS)],
    ids=["two crashes, b ungraded elsewhere", "a crash and an ungraded row, both graded elsewhere"],
)
def test_a_task_with_no_graded_row_is_a_tie(other: FinalStatus, elsewhere: FinalStatus) -> None:
    """Variant a is graded on t1, so its crash on t0 keeps the 0.0, but that 0.0 does not win t0."""
    graded = elsewhere is FinalStatus.SUCCESS
    rollups = _rollups(
        [
            (_row(FinalStatus.ERROR, None, task="t0", variant="a"), None),
            (_row(other, None, task="t0", variant="b"), None),
            (_row(FinalStatus.SUCCESS, 1.0, task="t1", variant="a"), factories.grade()),
            (_row(elsewhere, 1.0 if graded else None, task="t1", variant="b"), factories.grade() if graded else None),
        ]
    )
    summary = rollups.experiment["task_summaries"][0]
    assert (summary["best_variant"], summary["is_tie"], summary["score_spread"]) == ("a", True, 0.0)
    assert _entry(rollups, "t0", "a")["weighted_score"] == 0.0


def test_crashes_with_no_ungraded_row_keep_their_zero() -> None:
    """With no ungraded row the 0.0 stands, as in the bridge ``run.json``, though no task is measured."""
    rows = [_row(FinalStatus.ERROR, None, task=f"s/r{n}", suite_id="s") for n in (1, 2)]
    rollups = _rollups([(row, None) for row in rows])
    assert legacy_tally(rows, [None, None]).pass_rate == Measured(value=0.0)
    aggregate = rollups.experiment["variant_aggregates"]["v"]
    assert (aggregate["tasks_measured"], aggregate["pass_rate"], aggregate["average_score"]) == (0, 0.0, 0.0)
    suite = _suite(rollups)
    assert (suite["pass_rate"], suite["average_weighted_score"]) == (0.0, 0.0)
    summary = rollups.experiment["task_summaries"][0]
    assert (summary["best_variant"], summary["is_tie"]) == ("v", False), "a task of one variant is no tie"


def test_a_grade_on_an_ungraded_row_is_no_evidence() -> None:
    """A dialog that ended before its first turn has a diagnostic grade and stays ungraded."""
    rollups = _rollups(
        [
            (_row(FinalStatus.ERROR, None, task="s/r1", suite_id="s"), None),
            (_row(FinalStatus.NOT_GRADED, None, task="s/r2", suite_id="s"), factories.grade()),
        ]
    )
    aggregate = rollups.experiment["variant_aggregates"]["v"]
    assert (aggregate["tasks_measured"], aggregate["pass_rate"], aggregate["average_score"]) == (0, None, None)
    assert _suite(rollups)["pass_rate"] is None


def test_one_graded_replicate_measures_its_task() -> None:
    """The fold picks the crash, but the other replicate's grade is evidence."""
    rollups = _rollups(
        [(_row(FinalStatus.SUCCESS, 1.0), factories.grade()), (_row(FinalStatus.ERROR, None, replicate=1), None)]
    )
    assert _entry(rollups, "t")["final_status"] == "ERROR"
    aggregate = rollups.experiment["variant_aggregates"]["v"]
    assert (aggregate["tasks_measured"], aggregate["average_score"]) == (1, 0.5)


def test_a_task_of_a_crashed_and_an_ungraded_replicate_measures_nothing_as_in_run_json() -> None:
    """The fold picks the crash, so the variant has no ungraded entry, but none of its rows is evidence."""
    rows = [_row(FinalStatus.ERROR, None), _row(FinalStatus.NOT_GRADED, None, replicate=1)]
    rollups = _rollups([(row, None) for row in rows])
    assert isinstance(_index(rows).tallies.by_variant["v"].pass_rate, Unmeasured)
    entry = _entry(rollups, "t")
    assert (entry["final_status"], entry["weighted_score"]) == ("ERROR", None)
    aggregate = rollups.experiment["variant_aggregates"]["v"]
    assert (aggregate["tasks_not_graded"], aggregate["tasks_measured"]) == (0, 0)
    assert (aggregate["pass_rate"], aggregate["average_score"]) == (None, None)


def test_a_migrated_grade_with_no_score_is_no_evidence() -> None:
    """``migrate`` gives a crash of a 0.12 ``execute`` run a grade, but its old ``null`` score measured nothing."""
    migrated = factories.grade(
        weighted_score=Unmeasured(), verdict="FAIL", grader=Grader(where="host", trigger="migrate", workspace="path")
    )
    rollups = _rollups(
        [
            (_row(FinalStatus.ERROR, None, task="s/r1", suite_id="s"), migrated),
            (_row(FinalStatus.NOT_GRADED, None, task="s/r2", suite_id="s"), None),
        ]
    )
    aggregate = rollups.experiment["variant_aggregates"]["v"]
    assert (aggregate["tasks_measured"], aggregate["pass_rate"], aggregate["average_score"]) == (0, None, None)
    suite = _suite(rollups)
    assert (suite["pass_rate"], suite["average_weighted_score"]) == (None, None)


def test_a_suite_takes_the_evidence_of_its_own_rows() -> None:
    """The variant is graded outside the suite, so the variant has numbers and the suite has none."""
    rollups = _rollups(
        [
            (_row(FinalStatus.ERROR, None, task="s/r1", suite_id="s"), None),
            (_row(FinalStatus.NOT_GRADED, None, task="s/r2", suite_id="s"), None),
            (_row(FinalStatus.SUCCESS, 1.0, task="t"), factories.grade()),
        ]
    )
    suite, aggregate = _suite(rollups), rollups.experiment["variant_aggregates"]["v"]
    assert (suite["pass_rate"], suite["average_weighted_score"]) == (None, None)
    assert (suite["rows_total"], suite["rows_error"], suite["rows_not_graded"]) == (2, 1, 1)
    assert (aggregate["pass_rate"], aggregate["average_score"]) == (0.5, 0.5)


def test_a_suite_of_crashes_keeps_its_zero_in_a_variant_with_no_evidence() -> None:
    """The ungraded row is outside the suite, so the variant has no rate and the suite has 0.0."""
    rollups = _rollups(
        [
            (_row(FinalStatus.ERROR, None, task="s/r1", suite_id="s"), None),
            (_row(FinalStatus.NOT_GRADED, None, task="t"), None),
        ]
    )
    suite, aggregate = _suite(rollups), rollups.experiment["variant_aggregates"]["v"]
    assert (suite["pass_rate"], suite["average_weighted_score"]) == (0.0, 0.0)
    assert (aggregate["pass_rate"], aggregate["average_score"]) == (None, None)


def test_a_graded_crash_beside_an_ungraded_row_is_measured() -> None:
    """Also an ``infra_error``, which is an ``error`` under the 0.12.7 categories."""
    crash = _row(FinalStatus.ERROR, None, task="s/r1", suite_id="s", category="infra_error")
    rollups = _rollups(
        [
            (crash, factories.grade(weighted_score=Unmeasured())),
            (_row(FinalStatus.NOT_GRADED, None, task="s/r2", suite_id="s"), None),
        ]
    )
    aggregate = rollups.experiment["variant_aggregates"]["v"]
    assert (aggregate["tasks_measured"], aggregate["pass_rate"], aggregate["average_score"]) == (1, 0.0, 0.0)


def test_a_plan_variant_with_no_rows_is_the_0_12_7_empty_aggregate() -> None:
    row = _row(FinalStatus.SUCCESS, 1.0, variant="a")
    keys = [row.key, row.key.model_copy(update={"variant_id": "b"})]
    plan = factories.plan(tasks=[factories.task_plan(key=key) for key in keys])
    rollups = legacy_rollups(_index([row]), plan, [None], _relpath)
    assert rollups.experiment["variant_aggregates"]["b"] == {
        "variant_id": "b",
        "tasks_run": 0,
        "tasks_succeeded": 0,
        "tasks_failed": 0,
        "tasks_error": 0,
        "tasks_not_graded": 0,
        "average_score": None,
        "average_duration": 0.0,
        "total_tokens": None,
        "replicate_count": 1,
        "tasks_token_budget_exceeded": 0,
        "tasks_cost_budget_exceeded": 0,
        "tasks_measured": 0,
        "tasks_graded": 0,
        "pass_rate": None,
    }


def test_a_suite_without_a_stored_verdict_passes_with_no_aggregates() -> None:
    row = _row(FinalStatus.FAILURE, 0.0, task="s/r1", suite_id="s")
    assert _index([row]).tallies.by_variant_suite["v/s"].suite is None
    suite = _suite(_rollups([(row, None)]))
    assert (suite["criterion_aggregates"], suite["passed"]) == ([], True)


def test_a_gated_suite_with_no_measured_row_writes_passed_false() -> None:
    """ADR 0030#bridge-writes-0-12-rollups: ``suite.json`` has ``passed: false``, as 0.12 wrote it."""
    criterion = {"type": "file_exists", "description": "c", "path": "a.txt", "suite_thresholds": {"mean": 0.5}}
    task = TaskDefinition(
        task_id="s/r1", description="d", initial_prompt="go", suite_id="s", success_criteria=[criterion]
    )
    row = _row(FinalStatus.NOT_GRADED, None, task="s/r1", suite_id="s")
    plan = factories.plan(tasks=[factories.task_plan(key=row.key, task=task, load_error=None)])
    index = _index([row])
    index = index.model_copy(update={"tallies": with_verdicts(index.tallies, [(row, None)], plan)})
    stored = index.tallies.by_variant_suite["v/s"].suite
    assert stored is not None
    assert stored.not_evaluated_reason == NO_MEASURED_ROW
    suite = _suite(legacy_rollups(index, plan, [None], _relpath))
    assert suite["passed"] is False


def test_the_stored_aggregates_take_the_0_12_7_details() -> None:
    """A classification's ``per_label`` and ``confusion`` move under ``details``; any other's ``details`` is empty."""
    labels = [ClassLabelStats(label=label, precision=1.0, recall=0.5, f1=0.6, support=2) for label in ("neg", "pos")]
    confusion = [
        ConfusionEntry(expected="pos", observed="neg", count=1),
        ConfusionEntry(expected="neg", observed="neg", count=2),
    ]
    classification = CriterionAggregate(
        criterion_type="classification_match",
        rows_total=3,
        metrics={"recall.pos": 0.5},
        per_label=labels,
        confusion=confusion,
        passed=False,
    )
    other = CriterionAggregate(criterion_type="file_exists", rows_total=3, metrics={"mean": 1.0}, passed=True)
    row = _row(FinalStatus.SUCCESS, 1.0, task="s/r1", suite_id="s")
    index = _index([row])
    verdict = SuiteVerdict(criterion_aggregates=[classification, other], passed=False)
    pinned = {"v/s": index.tallies.by_variant_suite["v/s"].model_copy(update={"suite": verdict})}
    index = index.model_copy(update={"tallies": index.tallies.model_copy(update={"by_variant_suite": pinned})})
    rollups = legacy_rollups(index, factories.plan(tasks=[factories.task_plan(key=row.key)]), [None], _relpath)
    suite = _suite(rollups)
    first, second = suite["criterion_aggregates"]
    assert not {"per_label", "confusion"} & first.keys()
    assert first["details"] == {
        "labels": ["neg", "pos"],
        "per_label": [stats.model_dump(mode="json") for stats in labels],
        "confusion": [entry.model_dump(mode="json") for entry in confusion],
        "total_pairs": 3,
    }
    assert first["metrics"] == {"recall.pos": 0.5}
    assert (second["details"], second["metrics"], suite["passed"]) == ({}, {"mean": 1.0}, False)


def test_criterion_stats_count_errors_and_average_is_none_with_no_numeric_score() -> None:
    rollups = _rollups(
        [
            (
                _row(FinalStatus.FAILURE, 0.5, task="s/r1", suite_id="s"),
                _graded(_result("file_exists", 1.0), _result("command_executed", 0.0, status="error", error="boom")),
            ),
            (
                _row(FinalStatus.FAILURE, 0.0, task="s/r2", suite_id="s"),
                _graded(_result("file_exists", 0.0), _result("skill_triggered", None, status="not_evaluated")),
            ),
            (_row(FinalStatus.ERROR, None, task="s/r3", suite_id="s"), None),
        ]
    )
    assert _suite(rollups)["criterion_stats"] == [
        {"criterion_type": "command_executed", "rows_evaluated": 1, "average_score": 0.0, "error_count": 1},
        {"criterion_type": "file_exists", "rows_evaluated": 2, "average_score": 0.5, "error_count": 0},
        {"criterion_type": "skill_triggered", "rows_evaluated": 1, "average_score": None, "error_count": 0},
    ]


def test_failed_samples_take_gating_reasons_in_order_and_cap_them() -> None:
    capped = _graded(
        _result("file_exists", 0.0, gating=False, details="informational"),
        _result("file_exists", 0.0, status="error", error="e1"),
        _result("file_exists", 0.2, details="d2"),
        _result("file_exists", 0.1),
        _result("file_exists", 0.0, error="a fourth reason"),
    )
    long = _graded(
        _result("file_exists", None, status="not_evaluated"),
        _result("file_exists", 1.0),
        _result("file_exists", 0.0, error="x" * (FAILURE_REASON_MAX_LEN + 60)),
    )
    failed = [
        (_row(status, 0.0, task=f"s/r{n:02d}", suite_id="s", row_id=f"r{n:02d}"), grade)
        for n, (status, grade) in enumerate(
            [(FinalStatus.FAILURE, capped), (FinalStatus.ERROR, long)] + [(FinalStatus.FAILURE, None)] * 20
        )
    ]
    passed = (_row(FinalStatus.SUCCESS, 1.0, task="s/ok", suite_id="s"), _graded(_result("file_exists", 0.0)))
    samples = _suite(_rollups([passed, *failed]))["failed_samples"]
    assert len(samples) == FAILED_SAMPLE_LIMIT
    assert [sample["row_id"] for sample in samples] == [f"r{n:02d}" for n in range(FAILED_SAMPLE_LIMIT)]
    assert samples[0] == {
        "row_id": "r00",
        "task_id": "s/r00",
        "final_status": "FAILURE",
        "weighted_score": 0.0,
        "failure_reasons": ["e1", "d2", "file_exists: score=0.10"],
        "error_message": None,
        "task_json_relpath": "rel:v/s/r00/0",
        "replicate_index": 0,
    }
    assert samples[1]["failure_reasons"] == ["x" * FAILURE_REASON_MAX_LEN]
    assert (samples[1]["final_status"], samples[2]["failure_reasons"]) == ("ERROR", [])


def test_total_duration_is_none_when_no_row_ended() -> None:
    assert _rollups([(_row(FinalStatus.SUCCESS, 1.0), None)]).experiment["total_duration_seconds"] is None


def test_a_grades_length_mismatch_is_refused() -> None:
    rows = [_row(FinalStatus.SUCCESS, 1.0), _row(FinalStatus.SUCCESS, 1.0, replicate=1)]
    with pytest.raises(ValueError, match="1 grades for 2 rows"):
        legacy_rollups(_index(rows), factories.plan(), [None], _relpath)


def _ended_live(outcome: Outcome, error: ExecutionError | None = None) -> Pair:
    reference = ReferenceComparisonCriterion(description="ref", agent_file="a.py", reference_file="a.py")
    execution = factories.execution(outcome=outcome, error=error)
    grade = build_grade(
        criteria=[reference],
        results=[result(reference, score=0.3)],
        execution=execution,
        grader=Grader(where="host", trigger="run", workspace="path"),
        graded_at=T0,
    )
    task_plan = factories.task_plan(key=execution.plan_ref.task_key)
    replicate = Replicate(task_plan=task_plan, execution=execution, trajectory=None, grades=(grade,))
    return row_summary(replicate), grade


def _crashed_live() -> Pair:
    return _ended_live(Outcome.CRASHED, ExecutionError(category=ErrorCategory.AGENT_CRASH, message="it died"))


def _token_budget_live() -> Pair:
    return _ended_live(Outcome.TOKEN_BUDGET)


def _crashed_migrated() -> Pair:
    old = json.loads(CRASHED_0_12_7.read_text(encoding="utf-8"))
    old["post_failure_criteria_results"].append(
        {
            "result_kind": "basic",
            "criterion_type": "reference_comparison",
            "description": "close to the reference",
            "score": 0.3,
            "details": None,
            "error": None,
            "evaluation_status": "evaluated",
            "pass_threshold": 0.5,
            "gating": False,
        }
    )
    key = ReplicateKey(variant_id="v", task_id="t", replicate=0)
    replicate = records_from_legacy(old, row=None, run_id="run", key=key)
    return row_summary(replicate), replicate.last_grade


@pytest.mark.parametrize(
    "pair",
    [_crashed_live, _token_budget_live, _crashed_migrated],
    ids=["live crash", "live token budget", "migrated crash"],
)
def test_a_row_after_an_execution_fact_has_no_reference_similarity_on_any_path(pair: Callable[[], Pair]) -> None:
    row, grade = pair()
    assert row.status is not FinalStatus.SUCCESS
    assert grade is not None
    assert [result.type for result in grade.diagnostics][-1] == "reference_comparison"
    assert row.reference_similarity == Unmeasured()
    assert legacy_row(row, grade)["reference_similarity"] is None
    assert _entry(_rollups([(row, grade)]), row.task_id, row.key.variant_id or "v")["reference_similarity"] is None
