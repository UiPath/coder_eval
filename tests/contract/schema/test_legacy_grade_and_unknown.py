"""The parts of a migrated replicate the projection never shows.

``Grade.grader``, ``Grade.gate`` and ``Grade.integrity`` have no ``task.json`` counterpart, so
the ``task.json`` comparison cannot reach them. Nor can it say anything about the replicate that failed
before its task resolved beyond the fields that record carries.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from coder_eval.pipeline.legacy.compat import task_json_view
from coder_eval.pipeline.legacy.reader import records_from_legacy
from coder_eval.schema.records.common import Measured, Outcome, ReplicateKey, Unmeasured


FIXTURE_RUNS = Path(__file__).resolve().parents[3] / "fixtures" / "legacy" / "runs"
UNKNOWN = FIXTURE_RUNS / "2026-02-27_20-16-41" / "default" / "byod_smoke_test" / "00"
EARLY_STOP = FIXTURE_RUNS / "2026-02-22_04-18-06" / "default" / "skill-flow-datafabric-smoke-activation-positive" / "00"
GRADED = FIXTURE_RUNS / "timing-cc-conc" / "default" / "timing-concurrent-sleep" / "00"


def _key(old: dict[str, Any]) -> ReplicateKey:
    return ReplicateKey(variant_id=old.get("variant_id") or "default", task_id=old["task_id"], replicate=0)


def _records(directory: Path, **overrides: Any):
    old = json.loads((directory / "task.json").read_text(encoding="utf-8"))
    merged = old | overrides
    return records_from_legacy(merged, row=None, run_id="r", key=_key(merged))


def test_a_migrated_grade_says_where_it_came_from() -> None:
    grade = _records(GRADED).grades[0]
    assert grade.grader.trigger == "migrate"
    assert grade.grader.where == "host"
    assert grade.grader.workspace == "path"


def test_a_migrated_grade_carries_no_integrity() -> None:
    """An old run has no ``docker diff``, so claiming one would be inventing evidence."""
    assert _records(GRADED).grades[0].integrity is None


def test_an_ordinary_grade_gates_on_every_criterion() -> None:
    grade = _records(GRADED).grades[0]
    assert grade.gate.kind == "all"
    assert grade.gate.threshold == 1.0


def test_an_early_stopped_grade_gates_on_the_armed_set() -> None:
    records = _records(EARLY_STOP)
    grade = records.grades[0]
    assert grade.gate.kind == "armed"
    assert records.execution.early_stop is not None
    assert grade.gate.threshold == records.execution.early_stop.gate_threshold


def test_an_early_stop_with_no_threshold_is_refused_rather_than_guessed() -> None:
    """The old field is non-nullable too, so a null is a malformed record: ``migrate``
    quarantines the replicate instead of inventing a gate nobody set."""
    old = json.loads((EARLY_STOP / "task.json").read_text(encoding="utf-8"))
    old["early_stop"] = {**old["early_stop"], "gate_threshold": None}
    with pytest.raises(ValidationError):
        records_from_legacy(old, row=None, run_id="r", key=_key(old))


def test_a_zero_gate_threshold_is_kept_not_defaulted() -> None:
    """``0.0`` is a measured threshold, not a missing one."""
    old = json.loads((EARLY_STOP / "task.json").read_text(encoding="utf-8"))
    old["early_stop"] = {**old["early_stop"], "gate_threshold": 0.0}
    grade = records_from_legacy(old, row=None, run_id="r", key=_key(old)).grades[0]
    assert grade.gate.threshold == 0.0


def test_a_run_that_did_not_stop_early_gets_the_full_gate() -> None:
    """The fallback the gate uses when there is no early stop to read a threshold from."""
    old = json.loads((EARLY_STOP / "task.json").read_text(encoding="utf-8"))
    grade = records_from_legacy(old | {"early_stop": None}, row=None, run_id="r", key=_key(old)).grades[0]
    assert (grade.gate.kind, grade.gate.threshold) == ("all", 1.0)


@pytest.mark.parametrize(
    ("status", "verdict"),
    [("SUCCESS", "PASS"), ("FAILURE", "FAIL"), ("ERROR", "FAIL"), ("TIMEOUT", "FAIL")],
    ids=str,
)
def test_the_verdict_is_pass_only_for_success(status: str, verdict: str) -> None:
    assert _records(GRADED, final_status=status).grades[0].verdict == verdict


def test_an_ungraded_replicate_gets_no_grade() -> None:
    assert _records(GRADED, final_status="NOT_GRADED").grades == ()


@pytest.mark.parametrize("results", ["success_criteria_results", "post_failure_criteria_results"])
def test_a_null_score_beside_an_evaluated_result_keeps_its_grade(results: str) -> None:
    """A criterion ran, so the result is a fact of the old run that the grade holds."""
    evaluated = json.loads((GRADED / "task.json").read_text(encoding="utf-8"))["success_criteria_results"]
    none = {"success_criteria_results": [], "post_failure_criteria_results": []}
    (grade,) = _records(GRADED, final_status="ERROR", weighted_score=None, **(none | {results: evaluated})).grades
    assert len(grade.criteria) + len(grade.diagnostics) == len(evaluated)
    assert grade.weighted_score == Unmeasured()


def test_an_unmeasured_weighted_score_stays_unmeasured() -> None:
    assert isinstance(_records(GRADED, weighted_score=None).grades[0].weighted_score, Unmeasured)
    assert isinstance(_records(GRADED).grades[0].weighted_score, Measured)


def test_the_replicate_that_failed_before_resolution_has_no_task() -> None:
    records = _records(UNKNOWN)
    assert records.task_plan.task is None
    assert records.task_plan.load_error is not None
    assert records.task_plan.harness.kind == "unknown"


def test_the_replicate_that_failed_before_resolution_crashed_and_ran_nothing() -> None:
    records = _records(UNKNOWN)
    assert records.execution.outcome is Outcome.CRASHED
    assert records.trajectory is None
    assert records.execution.workspace is None


def test_the_replicate_that_failed_before_resolution_has_no_grade() -> None:
    """Its old score is ``null`` and no criterion ran, so a FAIL would claim a grading that did not occur."""
    records = _records(UNKNOWN)
    assert records.grades == ()
    assert task_json_view(records)["weighted_score"] is None


def test_a_grade_with_no_completed_at_is_stamped_with_the_start() -> None:
    records = _records(GRADED, completed_at=None)
    assert records.execution.ended_at is None
    assert records.grades[0].graded_at == records.execution.started_at


def test_a_replicate_with_no_details_block_is_not_given_a_category() -> None:
    error = _records(UNKNOWN).execution.error
    assert error is not None
    assert error.message
    assert error.category is None


def test_a_proxy_priced_call_keeps_its_own_bill() -> None:
    """No captured replicate used a gateway backend, so the fixtures never exercise this."""
    old = json.loads((GRADED / "task.json").read_text(encoding="utf-8"))
    old["iterations"][0]["provider_call_costs"] = [
        {
            "call_id": "gen-1",
            "cost_usd": 0.25,
            "input_tokens": 10,
            "cache_read_tokens": 2,
            "cache_write_tokens": 3,
            "output_tokens": 4,
        }
    ]
    records = records_from_legacy(old, row=None, run_id="r", key=_key(old))
    assert records.trajectory is not None
    from coder_eval.schema.records.views import turn_entries

    call = turn_entries(records.trajectory)[0].provider_calls[0]
    assert call.call_id == "gen-1"
    assert call.cost.usd == 0.25
    assert call.cost.source == "proxy_actual"
    assert (call.usage.uncached_input, call.usage.output, call.usage.cache_read) == (10, 4, 2)


def test_a_migrated_crashed_iteration_is_a_crashed_attempt() -> None:
    old = json.loads((GRADED / "task.json").read_text(encoding="utf-8"))
    old["iterations"][0] |= {"crashed": True, "crash_reason": "the CLI exited 1"}
    records = records_from_legacy(old, row=None, run_id="r", key=_key(old))
    assert records.trajectory is not None
    from coder_eval.schema.records.views import turn_entries

    entry = turn_entries(records.trajectory)[0]
    assert (entry.outcome, entry.error) == (Outcome.CRASHED, "the CLI exited 1")
