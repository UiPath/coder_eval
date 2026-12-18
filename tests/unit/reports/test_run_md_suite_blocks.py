"""The criterion-aggregate blocks of a `## Suite Rollup`: thresholds, per-label, confusion, errors.

Typed fields with no 0.12.7 layout to match, so these cases are their gate. The
aggregates are pinned on the suite tally as `reindex` stores them.
"""

from __future__ import annotations

from coder_eval.schema.records.index import Tally
from coder_eval.schema.records.suite import (
    ClassLabelStats,
    ConfusionEntry,
    CriterionAggregate,
    SuiteVerdict,
    ThresholdCheck,
)
from coder_eval.schema.status import FinalStatus
from tests.unit.reports.conftest import render, row


def _md(
    *aggregates: CriterionAggregate, passed: bool = True, statuses: tuple[FinalStatus, ...] = (FinalStatus.SUCCESS,)
) -> str:
    rows = [row(f"s/r{n}", status, weighted_score=1.0, suite_id="s") for n, status in enumerate(statuses)]
    verdict = SuiteVerdict(criterion_aggregates=list(aggregates), passed=passed)
    succeeded = sum(1 for s in statuses if s is FinalStatus.SUCCESS)
    tally = Tally(
        rows=len(rows), succeeded=succeeded, failed=len(rows) - succeeded, graded=len(rows), measured=len(rows)
    )
    return render(rows, by_variant_suite={"default/s": tally.model_copy(update={"suite": verdict})})


def _aggregate(**fields: object) -> CriterionAggregate:
    defaults: dict[str, object] = {"criterion_type": "classification_match", "passed": True}
    return CriterionAggregate(**(defaults | fields))  # type: ignore[arg-type]


def test_the_threshold_table_shows_each_check() -> None:
    checks = [
        ThresholdCheck(metric="accuracy", min_value=0.9, actual_value=0.5, passed=False),
        ThresholdCheck(metric="macro_f1", min_value=0.5, actual_value=None, passed=False),
    ]
    md = _md(_aggregate(metrics={"accuracy": 0.5}, threshold_checks=checks, passed=False), passed=False)
    assert "#### Thresholds\n\n| metric | minimum | actual | passed |\n|---|---|---|---|" in md
    assert "| `accuracy` | 0.900 | 0.500 | ✗ |" in md
    assert "| `macro_f1` | 0.500 | — | ✗ |" in md
    assert "### Aggregate metrics — `classification_match` (FAILED)" in md


def test_the_per_label_table_and_the_confusion_matrix() -> None:
    aggregate = _aggregate(
        metrics={"accuracy": 0.5},
        per_label=[ClassLabelStats(label="pos", precision=1.0, recall=0.5, f1=0.667, support=2)],
        confusion=[
            ConfusionEntry(expected="pos", observed="pos", count=1),
            ConfusionEntry(expected="pos", observed="neg", count=1),
        ],
    )
    md = _md(aggregate)
    assert "| `pos` | 1.000 | 0.500 | 0.667 | 2 |" in md
    assert "| expected \\\\ observed | `neg` | `pos` |\n|---|---|---|" in md
    assert "| `neg` | 0 | 0 |\n| `pos` | 1 | 1 |" in md


def test_an_aggregate_with_an_error_and_no_metrics_shows_the_error_and_no_table() -> None:
    md = _md(_aggregate(error="no aggregate\n# injected", passed=False), passed=False)
    section = md.split("### Aggregate metrics", 1)[1]
    assert "_Error: no aggregate # injected_" in section
    assert "| metric | value |" not in section
    assert "\n# injected" not in md


def test_a_pipe_in_a_label_stays_inside_its_cell() -> None:
    aggregate = _aggregate(per_label=[ClassLabelStats(label="x|y", precision=1.0, recall=1.0, f1=1.0, support=1)])
    assert "| `x\\|y` | 1.000 | 1.000 | 1.000 | 1 |" in _md(aggregate)


def test_the_gate_line_is_the_stored_verdict_even_over_rows_that_all_pass() -> None:
    assert "**Suite gate**: FAILED" in _md(_aggregate(metrics={"mean": 1.0}), passed=False)
