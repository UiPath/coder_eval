"""``schema/status.py``: every ``(outcome, verdict)`` pair, and a report bucket for every status."""

from __future__ import annotations

from typing import get_args

import pytest

from coder_eval.kernel.errors import execution_error
from coder_eval.schema.records.common import INFRA_BOUNDARIES, FailureBoundary, Measured, Outcome, Unmeasured
from coder_eval.schema.records.grade import Gate
from coder_eval.schema.status import (
    FAILED_BUCKETS,
    UNMEASURED_BUCKETS,
    FinalStatus,
    ReportBucket,
    report_bucket,
    status,
)
from tests import factories


_EXPECTED: dict[tuple[Outcome, str], FinalStatus] = {
    (Outcome.COMPLETED, "none"): FinalStatus.NOT_GRADED,
    (Outcome.COMPLETED, "PASS"): FinalStatus.SUCCESS,
    (Outcome.COMPLETED, "FAIL"): FinalStatus.FAILURE,
    (Outcome.TIMEOUT, "none"): FinalStatus.TIMEOUT,
    (Outcome.TIMEOUT, "PASS"): FinalStatus.TIMEOUT,
    (Outcome.TIMEOUT, "FAIL"): FinalStatus.TIMEOUT,
    (Outcome.CRASHED, "none"): FinalStatus.ERROR,
    (Outcome.CRASHED, "PASS"): FinalStatus.ERROR,
    (Outcome.CRASHED, "FAIL"): FinalStatus.ERROR,
    (Outcome.BUILD_FAILED, "none"): FinalStatus.BUILD_FAILED,
    (Outcome.BUILD_FAILED, "PASS"): FinalStatus.BUILD_FAILED,
    (Outcome.BUILD_FAILED, "FAIL"): FinalStatus.BUILD_FAILED,
    (Outcome.TOKEN_BUDGET, "none"): FinalStatus.TOKEN_BUDGET_EXCEEDED,
    (Outcome.TOKEN_BUDGET, "PASS"): FinalStatus.TOKEN_BUDGET_EXCEEDED,
    (Outcome.TOKEN_BUDGET, "FAIL"): FinalStatus.TOKEN_BUDGET_EXCEEDED,
    (Outcome.COST_BUDGET, "none"): FinalStatus.COST_BUDGET_EXCEEDED,
    (Outcome.COST_BUDGET, "PASS"): FinalStatus.COST_BUDGET_EXCEEDED,
    (Outcome.COST_BUDGET, "FAIL"): FinalStatus.COST_BUDGET_EXCEEDED,
    (Outcome.TOOL_CALL_CAP, "none"): FinalStatus.NOT_GRADED,
    (Outcome.TOOL_CALL_CAP, "PASS"): FinalStatus.SUCCESS,
    (Outcome.TOOL_CALL_CAP, "FAIL"): FinalStatus.TOOL_CALLS_EXHAUSTED,
    (Outcome.MODEL_TURN_CAP, "none"): FinalStatus.NOT_GRADED,
    (Outcome.MODEL_TURN_CAP, "PASS"): FinalStatus.SUCCESS,
    (Outcome.MODEL_TURN_CAP, "FAIL"): FinalStatus.MODEL_TURNS_EXHAUSTED,
    (Outcome.STOPPED_EARLY, "none"): FinalStatus.NOT_GRADED,
    (Outcome.STOPPED_EARLY, "PASS"): FinalStatus.SUCCESS,
    (Outcome.STOPPED_EARLY, "FAIL"): FinalStatus.FAILURE,
    (Outcome.ENDED_BEFORE_FIRST_TURN, "none"): FinalStatus.NOT_GRADED,
    (Outcome.ENDED_BEFORE_FIRST_TURN, "PASS"): FinalStatus.NOT_GRADED,
    (Outcome.ENDED_BEFORE_FIRST_TURN, "FAIL"): FinalStatus.NOT_GRADED,
    (Outcome.REFUSED, "none"): FinalStatus.ERROR,
    (Outcome.REFUSED, "PASS"): FinalStatus.ERROR,
    (Outcome.REFUSED, "FAIL"): FinalStatus.ERROR,
}

_BUCKETS: dict[FinalStatus, ReportBucket] = {
    FinalStatus.SUCCESS: "succeeded",
    FinalStatus.FAILURE: "failed",
    FinalStatus.ERROR: "error",
    FinalStatus.BUILD_FAILED: "error",
    FinalStatus.TIMEOUT: "failed",
    FinalStatus.TOOL_CALLS_EXHAUSTED: "failed",
    FinalStatus.MODEL_TURNS_EXHAUSTED: "failed",
    FinalStatus.TOKEN_BUDGET_EXCEEDED: "failed",
    FinalStatus.COST_BUDGET_EXCEEDED: "failed",
    FinalStatus.NOT_GRADED: "ungraded",
}


def _grades(verdict: str) -> list:
    if verdict == "none":
        return []
    passed = verdict == "PASS"
    return [
        factories.grade(
            verdict=verdict,
            weighted_score=Measured(value=1.0) if passed else Unmeasured(),
            gate=Gate(kind="all", passed=passed, threshold=1.0),
        )
    ]


def test_the_table_covers_every_pair() -> None:
    assert len(_EXPECTED) == len(Outcome) * 3 == 33


@pytest.mark.parametrize(("pair", "expected"), sorted(_EXPECTED.items()), ids=str)
def test_status_of_every_outcome_and_verdict(pair: tuple[Outcome, str], expected: FinalStatus) -> None:
    outcome, verdict = pair
    assert status(factories.execution(outcome=outcome), _grades(verdict)) is expected


def test_the_last_grade_is_the_current_verdict() -> None:
    grades = [*_grades("FAIL"), *_grades("PASS")]
    assert status(factories.execution(), grades) is FinalStatus.SUCCESS


@pytest.mark.parametrize("value", list(FinalStatus), ids=[member.value for member in FinalStatus])
def test_every_status_has_the_expected_report_bucket(value: FinalStatus) -> None:
    assert report_bucket(value, boundary=None) == _BUCKETS[value]


@pytest.mark.parametrize("value", list(FinalStatus), ids=[member.value for member in FinalStatus])
@pytest.mark.parametrize("boundary", [*FailureBoundary, None], ids=[*(b.value for b in FailureBoundary), "none"])
def test_only_an_error_on_infrastructure_is_an_infra_error(
    value: FinalStatus, boundary: FailureBoundary | None
) -> None:
    """A provider, sandbox or framework error leaves the rates; nothing else moves."""
    infra = _BUCKETS[value] == "error" and boundary in INFRA_BOUNDARIES
    assert report_bucket(value, boundary=boundary) == ("infra_error" if infra else _BUCKETS[value])


def test_a_refused_row_counts_against_the_pass_rate() -> None:
    """A plan refusal is on the task boundary, so its row is an ``error``, not an ``infra_error``."""
    boundary = execution_error(outcome=Outcome.REFUSED, message="x").boundary
    assert report_bucket(status(factories.execution(outcome=Outcome.REFUSED), []), boundary=boundary) == "error"


def test_the_report_bucket_table_is_total() -> None:
    assert set(_BUCKETS) == set(FinalStatus)


def test_the_failed_and_unmeasured_sets_partition_the_buckets_with_succeeded() -> None:
    assert FAILED_BUCKETS.isdisjoint(UNMEASURED_BUCKETS)
    assert set(get_args(ReportBucket)) - {"succeeded"} == FAILED_BUCKETS | UNMEASURED_BUCKETS


def test_the_final_status_values_are_the_ones_every_reader_reads() -> None:
    """`task.json`, `rows.jsonl`, `run.json` and the Evalboard read these strings."""
    assert {value.value for value in FinalStatus} == {
        "SUCCESS",
        "FAILURE",
        "ERROR",
        "BUILD_FAILED",
        "TIMEOUT",
        "TOOL_CALLS_EXHAUSTED",
        "MODEL_TURNS_EXHAUSTED",
        "TOKEN_BUDGET_EXCEEDED",
        "COST_BUDGET_EXCEEDED",
        "NOT_GRADED",
    }
