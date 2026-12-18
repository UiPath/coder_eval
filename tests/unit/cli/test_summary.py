"""`cli/summary.py`: the tally and totals lines, the error groups, the suite lines, the task.log paths and the
exit line a finished run prints (ADR 0016#one-epilogue-names-why)."""

from __future__ import annotations

from pathlib import Path

import pytest
import typer

import coder_eval.cli.summary as summary_module
from coder_eval.cli.summary import (
    INTERRUPTED_MESSAGE,
    TASK_LOG_LINES,
    error_lines,
    exit_line,
    finish,
    reach_lines,
    start_line,
    suite_lines,
    tally_line,
    task_log_lines,
    totals_line,
)
from coder_eval.grading.suite import NO_MEASURED_ROW, with_verdicts
from coder_eval.kernel.errors import error_tip
from coder_eval.pipeline.options import EXECUTE_AND_GRADE, GRADE_ONLY, RunPhase
from coder_eval.pipeline.redact import Redactor
from coder_eval.pipeline.run import GradedKey, RunResult
from coder_eval.pipeline.run_layout import RUN_MD
from coder_eval.pipeline.run_store import RunStore
from coder_eval.reports.publish import Published
from coder_eval.schema.inputs.task import TaskDefinition
from coder_eval.schema.records.common import (
    ErrorCategory,
    FailureBoundary,
    Measured,
    Outcome,
    ReplicateKey,
    Unmeasured,
)
from coder_eval.schema.records.index import RowSummary, RunIndex, Tallies, Tally
from coder_eval.schema.records.suite import CriterionAggregate, SuiteVerdict, ThresholdCheck
from coder_eval.schema.records.tally import tallies
from coder_eval.schema.status import FinalStatus
from tests import factories
from tests.unit.reports.conftest import row


def test_the_line_names_every_bucket_in_order() -> None:
    tally = Tally(rows=4, succeeded=1, failed=1, error=1, infra_error=1, graded=3)
    index = RunIndex(run_id="r", experiment_id="default", plan_digest="0" * 64, tallies=Tallies(run=tally))
    assert tally_line(index) == "rows 4  succeeded 1  failed 1  error 1  infra_error 1  ungraded 0  quarantined 0"


def _index(*rows: RowSummary) -> RunIndex:
    return RunIndex(run_id="r", experiment_id="default", plan_digest="0" * 64, tallies=Tallies(), rows=list(rows))


def _errored(message: str | None, category: ErrorCategory | None = ErrorCategory.AGENT_CRASH) -> RowSummary:
    return row(
        "t", FinalStatus.ERROR, error_category=category, error_message=message, error_boundary=FailureBoundary.AGENT
    )


def test_no_error_rows_give_no_lines() -> None:
    assert error_lines(_index(row("t", FinalStatus.SUCCESS), row("u", FinalStatus.FAILURE))) == []


def test_errored_rows_group_by_category_and_message() -> None:
    lines = error_lines(_index(_errored("boom"), _errored("bang"), _errored("boom")))
    assert lines[:2] == ["2 row(s) agent_crash: boom", "1 row(s) agent_crash: bang"]


def test_one_tip_per_category() -> None:
    billing = row(
        "b",
        FinalStatus.ERROR,
        error_category=ErrorCategory.AGENT_BILLING_ERROR,
        error_message="Credit balance is too low",
        error_boundary=FailureBoundary.PROVIDER,
    )
    lines = error_lines(_index(_errored("boom"), billing, _errored("bang")))
    assert lines[-2:] == [
        f"tip (agent_crash): {error_tip(ErrorCategory.AGENT_CRASH)}",
        f"tip (agent_billing_error): {error_tip(ErrorCategory.AGENT_BILLING_ERROR)}",
    ]


def test_a_row_without_category_or_message() -> None:
    assert error_lines(_index(_errored(None, category=None))) == ["1 row(s) no category: no error text"]


def test_a_row_that_ended_before_the_first_turn_says_why_it_is_ungraded() -> None:
    """arch#dialog: the row is ungraded with no error, so the error groups alone would say nothing."""
    ended = row("t", FinalStatus.NOT_GRADED, outcome=Outcome.ENDED_BEFORE_FIRST_TURN)
    assert error_lines(_index(ended, ended, row("u", FinalStatus.NOT_GRADED))) == [
        "2 row(s) ended before the agent's first turn: the user simulator's opener carried its stop token "
        + "(check the persona and the task)"
    ]


def _refused(variant_id: str) -> RowSummary:
    return row(
        "bad-1a2b3c4d",
        FinalStatus.ERROR,
        variant_id=variant_id,
        outcome=Outcome.REFUSED,
        task_path="/t/bad.yaml",
        error_category=ErrorCategory.TASK_INVALID,
        error_message="/t/bad.yaml TaskDefinitionError: no",
        error_boundary=FailureBoundary.TASK,
    )


def test_the_refused_rows_are_counted_by_file_after_the_tips() -> None:
    lines = error_lines(_index(_refused("a"), _refused("b"), _errored("boom")))
    assert lines[-3:] == [
        f"tip (task_invalid): {error_tip(ErrorCategory.TASK_INVALID)}",
        f"tip (agent_crash): {error_tip(ErrorCategory.AGENT_CRASH)}",
        "1 task file(s) refused at plan; their 2 row(s) are errors",
    ]


def test_no_refused_row_gives_no_refused_line() -> None:
    assert not any("refused at plan" in line for line in error_lines(_index(_errored("boom"), _errored("boom"))))


SENTIMENT = "default/sentiment-classification"

MIXED = "the graded rows of a/s ran different criteria; re-grade every row of the suite with one task file"


def _suites(suites: dict[str, Tally]) -> RunIndex:
    return RunIndex(run_id="r", experiment_id="default", plan_digest="0" * 64, tallies=Tallies(by_variant_suite=suites))


def _gated(*, passed: bool, checks: int = 1) -> SuiteVerdict:
    """A verdict with ``checks`` threshold checks that agree with ``passed``; ``checks=0`` is ungated."""
    threshold = [
        ThresholdCheck(metric=f"m{n}", min_value=0.5, actual_value=1.0 if passed else 0.0, passed=passed)
        for n in range(checks)
    ]
    aggregate = CriterionAggregate(criterion_type="file_exists", passed=passed, threshold_checks=threshold)
    return SuiteVerdict(passed=passed, criterion_aggregates=[aggregate])


def _gate(
    *,
    passed: bool,
    succeeded: int = 1,
    failed: int = 0,
    infra_error: int = 0,
    rate: float | None = 1.0,
    checks: int = 1,
) -> Tally:
    return Tally(
        rows=succeeded + failed + infra_error,
        succeeded=succeeded,
        failed=failed,
        infra_error=infra_error,
        graded=succeeded + failed,
        pass_rate=Measured(value=rate) if rate is not None else Unmeasured(),
        suite=_gated(passed=passed, checks=checks),
    )


class TestTheSuiteLines:
    def test_a_passed_and_a_failed_gate_in_key_order(self) -> None:
        index = _suites({"b/s": _gate(passed=False, succeeded=1, failed=1, rate=0.5), "a/s": _gate(passed=True)})
        assert suite_lines(index) == [
            "suite a/s: 1/1 passed (100.0%), gate PASSED",
            "suite b/s: 1/2 passed (50.0%), gate FAILED",
        ]

    def test_a_gate_with_no_graded_row_is_not_evaluated(self) -> None:
        index = _suites({"a/s": _gate(passed=False, succeeded=0, infra_error=3, rate=None)})
        assert suite_lines(index) == ["suite a/s: gate not evaluated (0 measured rows)"]

    def test_a_suite_graded_with_different_criteria_names_why_it_is_not_evaluated(self) -> None:
        mixed = SuiteVerdict(passed=False, not_evaluated_reason=MIXED)
        index = _suites({"a/s": Tally(rows=2, succeeded=2, graded=2, suite=mixed)})
        assert suite_lines(index) == [f"suite a/s: gate not evaluated ({MIXED})"]

    def test_an_ungated_suite_prints_no_gate_word(self) -> None:
        assert suite_lines(_suites({"a/s": _gate(passed=True, checks=0)})) == ["suite a/s: 1/1 passed (100.0%)"]

    def test_a_suite_with_no_verdict_prints_nothing(self) -> None:
        assert suite_lines(_suites({"a/s": Tally(rows=1, succeeded=1, graded=1)})) == []

    def test_no_suite_prints_nothing(self) -> None:
        assert suite_lines(_index()) == []

    def test_an_unmeasured_pass_rate_says_so(self) -> None:
        index = _suites({"a/s": _gate(passed=False, succeeded=0, failed=1, rate=None)})
        assert suite_lines(index) == ["suite a/s: 0/1 passed (unmeasured), gate FAILED"]


def _totals(run: Tally, *rows: RowSummary) -> str:
    return totals_line(
        RunIndex(run_id="r", experiment_id="default", plan_digest="0" * 64, tallies=Tallies(run=run), rows=list(rows))
    )


class TestTheTotalsLine:
    RUN = Tally(rows=2, succeeded=1, failed=1, graded=2, pass_rate=Measured(value=0.5), total_cost_usd=0.5)

    def test_a_complete_cost_and_counted_tokens(self) -> None:
        line = _totals(self.RUN, row("t", total_tokens=1200), row("u", total_tokens=None))
        assert line == "pass rate 50.0% (1/2 graded)  cost $0.5000  tokens 1,200"

    def test_an_incomplete_cost_is_a_floor(self) -> None:
        run = self.RUN.model_copy(update={"cost_complete": False, "cost_incomplete": 1})
        assert "  cost ≥$0.5000 (incomplete)  " in _totals(run, row("t", total_tokens=1))

    def test_no_cost_and_no_tokens_are_unmeasured(self) -> None:
        run = self.RUN.model_copy(update={"total_cost_usd": None})
        assert _totals(run, row("t")) == "pass rate 50.0% (1/2 graded)  cost unmeasured  tokens unmeasured"

    def test_a_measured_zero_cost_prints_zero(self) -> None:
        run = self.RUN.model_copy(update={"total_cost_usd": 0.0})
        assert "  cost $0.0000  " in _totals(run, row("t", total_tokens=0))

    def test_no_graded_row_has_an_unmeasured_rate(self) -> None:
        run = Tally(rows=3, infra_error=3, graded=0)
        assert _totals(run).startswith("pass rate unmeasured (0/0 graded)  ")


class TestTheTwoRealShapes:
    """The totals of two real runs, rebuilt by hand because git keeps no run directory."""

    def test_the_two_of_three_run(self) -> None:
        run = Tally(rows=3, succeeded=2, failed=1, graded=3, pass_rate=Measured(value=2 / 3), total_cost_usd=0.0247326)
        suite = run.model_copy(update={"suite": _gated(passed=True, checks=3)})
        rows = [
            row("a", total_tokens=7000),
            row("b", total_tokens=7000),
            row("c", FinalStatus.FAILURE, total_tokens=7308),
        ]
        index = RunIndex(
            run_id="r",
            experiment_id="default",
            plan_digest="0" * 64,
            tallies=Tallies(run=run, by_variant_suite={SENTIMENT: suite}),
            rows=rows,
        )
        assert suite_lines(index) == [f"suite {SENTIMENT}: 2/3 passed (66.7%), gate PASSED"]
        assert totals_line(index) == "pass rate 66.7% (2/3 graded)  cost $0.0247  tokens 21,308"

    def test_the_billing_run(self) -> None:
        run = Tally(rows=3, infra_error=3, graded=0)
        suite = run.model_copy(update={"suite": SuiteVerdict(passed=False)})
        index = RunIndex(
            run_id="r",
            experiment_id="default",
            plan_digest="0" * 64,
            tallies=Tallies(run=run, by_variant_suite={SENTIMENT: suite}),
        )
        assert suite_lines(index) == [f"suite {SENTIMENT}: gate not evaluated (0 measured rows)"]


class TestTheExitLine:
    def test_a_pass_has_no_line(self) -> None:
        assert exit_line(0, ()) is None

    def test_an_interrupt_has_no_line(self) -> None:
        assert exit_line(2, ("1 row(s) failed",)) is None

    def test_a_failure_names_its_reasons(self) -> None:
        reasons = ("3 row(s) infra_error", "1 suite gate(s) not evaluated")
        assert exit_line(1, reasons) == "exit 1: 3 row(s) infra_error, 1 suite gate(s) not evaluated"


def _logged(store: RunStore, *rows: RowSummary) -> RunIndex:
    for each in rows:
        path = store.task_log_path(each.key)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("log\n", encoding="utf-8")
    return _index(*rows)


def _errored_at(replicate: int) -> RowSummary:
    return row(
        "t",
        FinalStatus.ERROR,
        replicate=replicate,
        error_category=ErrorCategory.AGENT_CRASH,
        error_boundary=FailureBoundary.AGENT,
    )


def test_no_errored_row_lists_no_task_log(tmp_path: Path) -> None:
    store = RunStore(tmp_path / "run", redactor=Redactor())
    assert task_log_lines(_logged(store, row("t", FinalStatus.SUCCESS), row("u", FinalStatus.FAILURE)), store) == []


def test_each_errored_row_lists_its_task_log(tmp_path: Path) -> None:
    store = RunStore(tmp_path / "run", redactor=Redactor())
    errored = [_errored_at(r) for r in range(TASK_LOG_LINES)]
    lines = task_log_lines(_logged(store, row("u", FinalStatus.SUCCESS), *errored), store)
    assert lines == [f"task.log: {store.task_log_path(each.key)}" for each in errored]


def test_more_errored_rows_than_the_cap_are_counted(tmp_path: Path) -> None:
    store = RunStore(tmp_path / "run", redactor=Redactor())
    errored = [_errored_at(r) for r in range(TASK_LOG_LINES + 2)]
    lines = task_log_lines(_logged(store, *errored), store)
    assert lines == [f"task.log: {store.task_log_path(each.key)}" for each in errored[:TASK_LOG_LINES]] + [
        "… and 2 more"
    ]


def test_an_errored_row_without_a_task_log_is_skipped(tmp_path: Path) -> None:
    store = RunStore(tmp_path / "run", redactor=Redactor())
    logged = _errored_at(0)
    index = _logged(store, logged)
    index = _index(*index.rows, _errored_at(1))
    assert task_log_lines(index, store) == [f"task.log: {store.task_log_path(logged.key)}"]


def test_the_start_line_counts_what_runs() -> None:
    assert start_line(["execute", "execute"], max_parallel=2) == "Running 2 replicate(s), 2 at a time"


def test_the_start_line_counts_a_grade_as_running_and_names_what_is_done() -> None:
    assert (
        start_line(["grade", "skip", "skip"], max_parallel=1) == "Running 1 replicate(s), 1 at a time (2 already done)"
    )


def test_the_start_line_says_when_nothing_runs() -> None:
    assert start_line(["skip", "skip"], max_parallel=4) == "Nothing to run: all 2 replicate(s) are done"


def test_an_entry_whose_status_could_not_be_read_counts_as_running() -> None:
    assert start_line([None, "skip"], max_parallel=1) == "Running 1 replicate(s), 1 at a time (1 already done)"


def test_finish_prints_in_rule_7_order_and_exits_with_the_outcome_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    store = RunStore(tmp_path / "run", redactor=Redactor())
    index = _logged(store, _errored_at(0))
    published = Published(run_md="# run", written=(), failures=("could not write run.html: OSError: full",))
    monkeypatch.setattr(summary_module, "publish", lambda *_args, **_kwargs: published)
    with pytest.raises(typer.Exit) as exited:
        finish(
            RunResult(index=index, reported=index, phases=EXECUTE_AND_GRADE, interrupted=True),
            store,
            plan=factories.plan(),
        )
    assert exited.value.exit_code == 2
    out, err = capsys.readouterr()
    assert out.splitlines() == [tally_line(index), f"report: {store.run_dir / RUN_MD}", str(store.run_dir)]
    assert err.splitlines() == [
        totals_line(index),
        *error_lines(index),
        f"task.log: {store.task_log_path(index.rows[0].key)}",
        "could not write run.html: OSError: full",
        INTERRUPTED_MESSAGE,
    ]


@pytest.mark.parametrize(("phases", "printed"), [(EXECUTE_AND_GRADE, True), (GRADE_ONLY, False)])
def test_finish_prints_suite_lines_only_when_the_exit_reads_the_gates(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    phases: frozenset[RunPhase],
    printed: bool,
) -> None:
    store = RunStore(tmp_path / "run", redactor=Redactor())
    index = _suites({"a/s": _gate(passed=False, succeeded=0, failed=1, rate=0.0)})
    monkeypatch.setattr(
        summary_module, "publish", lambda *_args, **_kwargs: Published(run_md=None, written=(), failures=())
    )
    graded = (GradedKey(ReplicateKey(variant_id="a", task_id="t", replicate=0), factories.grade()),)
    with pytest.raises(typer.Exit):
        finish(RunResult(index=index, reported=index, phases=phases, graded=graded), store, plan=factories.plan())
    assert ("suite a/s: 0/1 passed (0.0%), gate FAILED" in capsys.readouterr().err) is printed


@pytest.mark.parametrize(
    ("status", "printed"), [(FinalStatus.FAILURE, True), (FinalStatus.SUCCESS, False), (FinalStatus.ERROR, False)]
)
def test_a_reaching_task_repeats_its_warning_only_for_a_failed_row(
    tmp_path: Path, status: FinalStatus, printed: bool
) -> None:
    plan = factories.plan(tasks=[factories.reaching_entry(tmp_path)])
    lines = reach_lines(_index(row("smoke", status)), plan)
    assert len(lines) == int(printed)
    assert all(line.startswith("warning: smoke: success_criteria[0] runs check.py, ") for line in lines)


def test_two_failed_replicates_of_a_reaching_task_give_one_line(tmp_path: Path) -> None:
    plan = factories.plan(tasks=[factories.reaching_entry(tmp_path, 0), factories.reaching_entry(tmp_path, 1)])
    failed = [row("smoke", FinalStatus.FAILURE, replicate=n) for n in (0, 1)]
    assert len(reach_lines(_index(*failed), plan)) == 1


def test_finish_prints_the_reach_line_after_the_error_groups(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    store = RunStore(tmp_path / "run", redactor=Redactor())
    plan = factories.plan(tasks=[factories.reaching_entry(tmp_path)])
    index = _index(_errored("boom"), row("smoke", FinalStatus.FAILURE))
    monkeypatch.setattr(
        summary_module, "publish", lambda *_args, **_kwargs: Published(run_md=None, written=(), failures=())
    )
    with pytest.raises(typer.Exit):
        finish(RunResult(index=index, reported=index, phases=EXECUTE_AND_GRADE), store, plan=plan)
    err = capsys.readouterr().err.splitlines()
    assert err[: len(error_lines(index)) + 2] == [totals_line(index), *error_lines(index), *reach_lines(index, plan)]


@pytest.mark.parametrize("mixed", [True, False], ids=["mixed", "computed"])
def test_a_grade_only_run_prints_only_an_unevaluated_suite_of_the_whole_index(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], mixed: bool
) -> None:
    """The line reads ``index``, not ``reported``: a grade-only run reports only the keys it tried."""
    store = RunStore(tmp_path / "run", redactor=Redactor())
    verdict = SuiteVerdict(passed=False, not_evaluated_reason=MIXED) if mixed else _gated(passed=False)
    index = _suites({"a/s": Tally(rows=2, succeeded=2, graded=2, suite=verdict), "b/s": _gate(passed=False)})
    reported = _suites({"a/s": _gate(passed=True)})
    monkeypatch.setattr(
        summary_module, "publish", lambda *_args, **_kwargs: Published(run_md=None, written=(), failures=())
    )
    graded = (GradedKey(ReplicateKey(variant_id="a", task_id="t", replicate=0), factories.grade()),)
    with pytest.raises(typer.Exit) as exited:
        finish(
            RunResult(index=index, reported=reported, phases=GRADE_ONLY, graded=graded), store, plan=factories.plan()
        )
    assert exited.value.exit_code == 0
    suites = [line for line in capsys.readouterr().err.splitlines() if line.startswith("suite ")]
    assert suites == ([f"suite a/s: gate not evaluated ({MIXED})"] if mixed else [])


def test_a_grade_only_run_prints_a_gated_suite_with_no_measured_row(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    store = RunStore(tmp_path / "run", redactor=Redactor())
    criterion = {"type": "file_exists", "description": "c", "path": "a.txt", "suite_thresholds": {"mean": 0.5}}
    task = TaskDefinition(
        task_id="s/r", description="d", initial_prompt="go", suite_id="s", success_criteria=[criterion]
    )
    ungraded = row("s/r", FinalStatus.NOT_GRADED, variant_id="a", suite_id="s")
    plan = factories.plan(tasks=[factories.task_plan(key=ungraded.key, task=task, load_error=None)])
    index = RunIndex(
        run_id="r",
        experiment_id="default",
        plan_digest="0" * 64,
        tallies=with_verdicts(tallies([ungraded]), [(ungraded, None)], plan),
        rows=[ungraded],
    )
    monkeypatch.setattr(
        summary_module, "publish", lambda *_args, **_kwargs: Published(run_md=None, written=(), failures=())
    )
    graded = (GradedKey(ungraded.key, factories.grade()),)
    with pytest.raises(typer.Exit):
        finish(RunResult(index=index, reported=index, phases=GRADE_ONLY, graded=graded), store, plan=plan)
    suites = [line for line in capsys.readouterr().err.splitlines() if line.startswith("suite ")]
    assert suites == [f"suite a/s: gate not evaluated ({NO_MEASURED_ROW})"]
