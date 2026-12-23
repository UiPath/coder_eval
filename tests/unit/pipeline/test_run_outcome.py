"""`RunResult.exit_code()`: the 0.12.7 outcome gate, read off the index, and `exit_reasons()`, why.

Exit 1 on a failed, errored or
infra-errored row; when grading was asked, also on a failed suite gate or an ungraded row; exit 2
on Ctrl-C. Under ``run`` a suite gate that did not pass with no graded row is "not evaluated", and
still exits 1; under ``execute`` no gate is a reason, because nothing was graded (ADR 0016#one-epilogue-names-why).
"""

from __future__ import annotations

import pytest

from coder_eval.pipeline.options import EXECUTE_AND_GRADE, EXECUTE_ONLY, GRADE_ONLY, RunPhase
from coder_eval.pipeline.run import GradedKey, RunResult
from coder_eval.schema.records.common import ReplicateKey
from coder_eval.schema.records.index import RunIndex, Tallies, Tally
from coder_eval.schema.records.suite import CriterionAggregate, SuiteVerdict, ThresholdCheck
from coder_eval.schema.records.tally import rollup
from coder_eval.schema.status import FinalStatus
from tests import factories
from tests.unit.reports.conftest import row


KEY = ReplicateKey(variant_id="default", task_id="t", replicate=0)


def _tally(**counts: int) -> Tally:
    """A run tally whose derived ``graded`` agrees with the counts, as the model requires."""
    return Tally(**counts, graded=counts.get("rows", 0) - counts.get("ungraded", 0) - counts.get("infra_error", 0))


def _suite(*, passed: bool, graded: bool = True, gated: bool = True) -> Tally:
    """One suite's tally: one graded row, or one infra-errored row when ``graded`` is false. A gated
    verdict has one threshold check that agrees with ``passed``."""
    counts = {"rows": 1, "succeeded": 1} if graded else {"rows": 1, "infra_error": 1}
    check = ThresholdCheck(metric="mean", min_value=0.5, actual_value=1.0 if passed else 0.0, passed=passed)
    aggregate = CriterionAggregate(criterion_type="file_exists", passed=passed, threshold_checks=[check])
    verdict = SuiteVerdict(passed=passed, criterion_aggregates=[aggregate] if gated else [])
    return _tally(**counts).model_copy(update={"suite": verdict})


def _outcome(
    *,
    phases: frozenset[RunPhase] = EXECUTE_AND_GRADE,
    interrupted: bool = False,
    suite: Tally | None = None,
    graded: tuple[GradedKey, ...] = (),
    **counts: int,
) -> RunResult:
    index = RunIndex(
        run_id="r",
        experiment_id="default",
        plan_digest="0" * 64,
        tallies=Tallies(run=_tally(**counts), by_variant_suite={} if suite is None else {"default/s": suite}),
    )
    return RunResult(index=index, reported=index, phases=phases, interrupted=interrupted, graded=graded)


def _suites(suites: dict[str, Tally]) -> RunResult:
    index = RunIndex(
        run_id="r", experiment_id="default", plan_digest="0" * 64, tallies=Tallies(by_variant_suite=suites)
    )
    return RunResult(index=index, reported=index, phases=EXECUTE_AND_GRADE)


@pytest.mark.parametrize(
    ("outcome", "code", "reasons"),
    [
        (_outcome(rows=2, succeeded=2), 0, ()),
        (_outcome(rows=2, succeeded=1, failed=1), 1, ("1 row(s) failed",)),
        (_outcome(rows=2, succeeded=1, error=1), 1, ("1 row(s) error",)),
        (_outcome(rows=1, infra_error=1), 1, ("1 row(s) infra_error",)),
        (_outcome(rows=1, ungraded=1, phases=EXECUTE_ONLY), 0, ()),
        (_outcome(rows=1, ungraded=1), 1, ("1 row(s) not graded",)),
        (_outcome(rows=1, succeeded=1, suite=_suite(passed=False)), 1, ("1 suite gate(s) failed",)),
        (_outcome(rows=1, succeeded=1, suite=_suite(passed=True)), 0, ()),
        (
            _outcome(rows=1, infra_error=1, suite=_suite(passed=False, graded=False)),
            1,
            ("1 row(s) infra_error", "1 suite gate(s) not evaluated"),
        ),
        (
            _outcome(rows=4, failed=1, error=1, infra_error=1, ungraded=1, suite=_suite(passed=False)),
            1,
            (
                "1 row(s) failed",
                "1 row(s) error",
                "1 row(s) infra_error",
                "1 suite gate(s) failed",
                "1 row(s) not graded",
            ),
        ),
        (
            _outcome(rows=1, ungraded=1, phases=EXECUTE_ONLY, suite=_suite(passed=False, graded=False)),
            0,
            (),
        ),
        (
            _outcome(rows=2, error=1, ungraded=1, phases=EXECUTE_ONLY, suite=_suite(passed=False)),
            1,
            ("1 row(s) error",),
        ),
        (_outcome(rows=1, succeeded=1, suite=_suite(passed=True, gated=False)), 0, ()),
        (_outcome(rows=2, failed=2, interrupted=True), 2, ("2 row(s) failed",)),
        (_outcome(interrupted=True), 2, ()),
        (
            _outcome(
                rows=1,
                succeeded=1,
                phases=GRADE_ONLY,
                suite=_suite(passed=False),
                graded=(GradedKey(KEY, factories.grade()),),
            ),
            0,
            (),
        ),
    ],
    ids=[
        "all-succeeded",
        "one-failed",
        "one-error",
        "one-infra-error-alone",
        "ungraded-under-execute",
        "ungraded-under-run",
        "failed-suite-gate",
        "passed-suite-gate",
        "unevaluated-suite-gate",
        "every-reason-in-order",
        "unevaluated-suite-gate-under-execute",
        "failed-suite-gate-under-execute",
        "ungated-suite",
        "interrupted-wins-over-failures",
        "interrupted-empty",
        "grade-only-reads-no-gate",
    ],
)
def test_the_exit_table(outcome: RunResult, code: int, reasons: tuple[str, ...]) -> None:
    assert outcome.exit_code() == code
    assert outcome.exit_reasons() == reasons


def test_failed_gates_are_counted_and_a_passed_one_is_not() -> None:
    outcome = _suites({"b/s": _suite(passed=False), "a/s": _suite(passed=False), "c/s": _suite(passed=True)})
    assert outcome.exit_reasons() == ("2 suite gate(s) failed",)
    assert outcome.exit_code() == 1


def test_a_gate_with_no_graded_row_is_not_evaluated_and_not_failed() -> None:
    outcome = _suites({"a/s": _suite(passed=False, graded=False), "b/s": _suite(passed=True)})
    assert outcome.exit_reasons() == ("1 suite gate(s) not evaluated",)
    assert outcome.exit_code() == 1


def test_grade_only_counts_a_key_it_could_not_grade_once() -> None:
    """``a`` was refused and its row stays ungraded; ``b`` was graded and its row is still ungraded
    (a row that ended before its first turn): only ``b`` is a row not graded."""
    rows = [row("a", FinalStatus.NOT_GRADED), row("b", FinalStatus.NOT_GRADED)]
    index = RunIndex(
        run_id="r", experiment_id="default", plan_digest="0" * 64, rows=rows, tallies=Tallies(run=rollup(rows))
    )
    graded = (GradedKey(rows[0].key, None, "refused"), GradedKey(rows[1].key, factories.grade()))
    outcome = RunResult(index=index, reported=index, phases=GRADE_ONLY, graded=graded)
    assert outcome.exit_reasons() == ("1 row(s) not graded", "1 grade(s) did not finish")
