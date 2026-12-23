"""The row facts: the mean turn latency, the expectations a row ran over, the token counts, the driver label."""

from __future__ import annotations

import pytest

from coder_eval.grading.checkers import result
from coder_eval.reports.row_facts import (
    TOKEN_COUNTS,
    CriterionMark,
    criterion_mark,
    driver_label,
    driver_summary,
    overages,
    turn_latency_avg,
)
from coder_eval.schema.inputs.criteria import FileExistsCriterion
from coder_eval.schema.records.execution import EnvironmentInfo
from coder_eval.schema.records.grade import CriterionResult
from tests.unit.reports.conftest import row, turn


def test_the_mean_turn_latency_skips_an_unmeasured_turn() -> None:
    timed = row(
        iterations=[turn(1, duration_seconds=1.0), turn(2, duration_seconds=None), turn(3, duration_seconds=3.0)]
    )
    assert turn_latency_avg(timed) == 2.0


def test_no_measured_turn_has_no_mean() -> None:
    assert turn_latency_avg(row()) is None
    assert turn_latency_avg(row(iterations=[turn(duration_seconds=None)])) is None


def test_every_overage_is_named_with_its_unit() -> None:
    over = row(expected_tool_calls_overage=[7, 5], expected_turns_overage=[4, 3])
    assert overages(over) == [
        ("expected_tool_calls", "cumulative visible tool calls", (7, 5)),
        ("expected_turns", "cumulative model turns", (4, 3)),
    ]


def test_a_row_within_its_expectations_has_no_overage() -> None:
    assert overages(row()) == []
    assert overages(row(expected_turns_overage=[4, 3])) == [("expected_turns", "cumulative model turns", (4, 3))]


def test_the_token_counts_are_labelled_and_read_off_the_row() -> None:
    counted = row(
        input_tokens=1, output_tokens=2, cache_creation_input_tokens=3, cache_read_input_tokens=4, total_tokens=10
    )
    assert [(label, count(counted)) for label, count in TOKEN_COUNTS] == [
        ("Input (uncached)", 1),
        ("Output", 2),
        ("Cache Write", 3),
        ("Cache Read", 4),
        ("Total", 10),
    ]


def test_an_unmeasured_token_count_stays_none() -> None:
    unmeasured = row(input_tokens=None, output_tokens=None, total_tokens=None)
    assert [count(unmeasured) for label, count in TOKEN_COUNTS if label in ("Input (uncached)", "Output", "Total")] == [
        None,
        None,
        None,
    ]


GATING = FileExistsCriterion(description="c", path="a.txt")
ADVISORY = FileExistsCriterion(description="c", path="a.txt", weight=0.0)


class TestCriterionMark:
    @pytest.mark.parametrize(
        ("outcome", "diagnostic", "mark"),
        [
            (result(GATING, score=1.0), False, "PASS"),
            (result(GATING, score=0.0), False, "FAIL"),
            (result(GATING, score=None, status="error", error="boom"), False, "FAIL"),
            (result(ADVISORY, score=0.0), False, "INFO"),
            (result(GATING, score=None, status="not_evaluated"), False, "NOT EVALUATED"),
            (result(ADVISORY, score=None, status="not_evaluated"), False, "NOT EVALUATED"),
            (result(GATING, score=1.0), True, "DIAGNOSTIC PASS"),
            (result(GATING, score=0.0), True, "DIAGNOSTIC FAIL"),
            (result(GATING, score=None, status="not_evaluated"), True, "NOT EVALUATED"),
        ],
        ids=[
            "pass",
            "fail",
            "unrunnable-fails",
            "advisory",
            "not-evaluated",
            "advisory-not-evaluated",
            "diagnostic-pass",
            "diagnostic-fail",
            "diagnostic-not-evaluated",
        ],
    )
    def test_each_mark(self, outcome: CriterionResult, diagnostic: bool, mark: CriterionMark) -> None:
        assert criterion_mark(outcome, diagnostic=diagnostic) == mark


@pytest.mark.parametrize(
    ("environment", "label"),
    [
        (EnvironmentInfo(kind="docker", isolation="container"), "docker"),
        (EnvironmentInfo(kind="harbor", isolation="container"), "harbor"),
        (EnvironmentInfo(kind="local", isolation="none"), "tempdir (no isolation)"),
    ],
    ids=["docker", "harbor", "tempdir"],
)
def test_the_driver_label_names_the_container_kind_or_no_isolation(environment: EnvironmentInfo, label: str) -> None:
    assert driver_label(environment) == label


@pytest.mark.parametrize(
    ("labels", "summary"),
    [
        ([], None),
        (["docker", "docker"], "docker"),
        (["docker", "tempdir (no isolation)", "docker"], "mixed: docker 2, tempdir (no isolation) 1"),
    ],
    ids=["no-row", "one-label", "mixed"],
)
def test_the_driver_summary_is_one_label_or_the_counted_mix(labels: list[str], summary: str | None) -> None:
    assert driver_summary(labels) == summary
