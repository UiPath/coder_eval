"""`check_all`, its escalation rule and its log split.

Every checker is `async def check`, so `test_criteria_run_in_declaration_order` holds the dispatch.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Mapping, Sequence
from pathlib import PurePosixPath
from typing import Any

import pytest

from coder_eval.env.protocol import EnvError
from coder_eval.grading.checkers import (
    NO_DETAILS,
    NO_RECORDER_LINES,
    NO_TRAJECTORY,
    AnyChecker,
    CheckerMisuseError,
    Evidence,
    MissingEvidenceError,
    _log_outcome,
    check_all,
    check_one,
    result,
    scored_zero,
    short_failure_reason,
)
from coder_eval.grading.registry import checkers as registered
from coder_eval.kernel.errors import JudgeInfrastructureError
from coder_eval.schema.inputs.criteria import BaseSuccessCriterion, FileExistsCriterion
from coder_eval.schema.records.common import Cost, Measured, Unmeasured, Usage
from coder_eval.schema.records.execution import CommandResult
from coder_eval.schema.records.grade import CriterionResult
from tests.unit.grading.conftest import Plant


LOGGER = "coder_eval.grading.checkers"


class EmptyWorkspace:
    """A workspace with nothing in it, for the cases that never look at a file."""

    @property
    def root(self) -> PurePosixPath:
        return PurePosixPath("/workspace")

    async def read_text(self, path: str) -> str:
        raise FileNotFoundError(path)

    async def exists(self, path: str) -> bool:
        return False

    async def label(self, path: str) -> str:
        return path

    async def run(
        self, cmd: str, *, timeout_seconds: float, env: Mapping[str, str], path_prepend: Sequence[str] = ()
    ) -> CommandResult:
        return CommandResult(command=cmd, exit_code=0)


class Recording:
    """A checker that notes the order it was called in and scores what it was told to."""

    def __init__(self, seen: list[str], *, score: float = 1.0) -> None:
        self.seen = seen
        self.score = score

    async def check(self, criterion: BaseSuccessCriterion, ev: Evidence) -> CriterionResult:
        self.seen.append(f"{criterion.description}@{ev.criterion_index}")
        return result(criterion, score=self.score)


class Raising:
    """A checker that always raises what it was built with."""

    def __init__(self, error: Exception) -> None:
        self.error = error

    async def check(self, criterion: BaseSuccessCriterion, ev: Evidence) -> CriterionResult:
        raise self.error


def criterion(description: str, **overrides: object) -> FileExistsCriterion:
    return FileExistsCriterion(description=description, path="a.txt", **overrides)  # type: ignore[arg-type]


async def run_all(
    criteria: Sequence[BaseSuccessCriterion], checkers: Mapping[str, AnyChecker]
) -> list[CriterionResult]:
    return await check_all(criteria, Evidence(workspace=EmptyWorkspace()), checkers=checkers)


class TestMissingEvidence:
    """A checker that lacked its evidence raises it; `check_one` makes it unrunnable and never escalates."""

    async def test_check_one_turns_the_error_into_an_unrunnable_result(self) -> None:
        result = await check_one(
            criterion("lacks"),
            Evidence(workspace=EmptyWorkspace()),
            checkers={"file_exists": Raising(MissingEvidenceError("why"))},
        )
        assert (result.status, result.passed, result.score) == ("error", False, Unmeasured())
        assert result.details == result.error == "why"

    def test_require_trajectory_names_the_missing_trajectory(self) -> None:
        with pytest.raises(MissingEvidenceError) as caught:
            Evidence(workspace=EmptyWorkspace()).require_trajectory()
        assert caught.value.reason == NO_TRAJECTORY

    def test_require_recorder_lines_names_the_missing_stream(self) -> None:
        with pytest.raises(MissingEvidenceError) as caught:
            Evidence(workspace=EmptyWorkspace()).require_recorder_lines()
        assert caught.value.reason == NO_RECORDER_LINES

    def test_present_evidence_is_returned(self) -> None:
        assert Evidence(workspace=EmptyWorkspace(), recorder_lines=[]).require_recorder_lines() == []


class TestOrderAndIsolation:
    async def test_criteria_run_in_declaration_order(self) -> None:
        seen: list[str] = []
        criteria = [criterion("first"), criterion("second"), criterion("third")]
        results = await run_all(criteria, {"file_exists": Recording(seen)})
        assert seen == ["first@0", "second@1", "third@2"]
        assert [r.description for r in results] == ["first", "second", "third"]

    async def test_a_raising_checker_scores_error_and_the_others_still_run(self) -> None:
        seen: list[str] = []
        criteria = [criterion("boom"), criterion("fine")]
        checkers: dict[str, AnyChecker] = {"file_exists": Raising(RuntimeError("boom"))}
        first = await check_one(criteria[0], Evidence(workspace=EmptyWorkspace()), checkers=checkers)
        second = await check_one(
            criteria[1], Evidence(workspace=EmptyWorkspace()), checkers={"file_exists": Recording(seen)}
        )
        assert first.status == "error"
        assert first.score == Measured(value=0.0)
        assert first.passed is False
        assert first.error == "RuntimeError: boom"
        assert second.status == "evaluated"

    async def test_an_error_result_names_the_exception_in_its_details(self) -> None:
        checkers: dict[str, AnyChecker] = {"file_exists": Raising(ValueError("bad input"))}
        results = await run_all([criterion("x")], checkers)
        assert results[0].details == "Error during check: ValueError: bad input"

    async def test_a_checker_misuse_error_escalates_instead_of_scoring_zero(self) -> None:
        checkers: dict[str, AnyChecker] = {"file_exists": Raising(CheckerMisuseError("wrong"))}
        with pytest.raises(CheckerMisuseError, match="wrong"):
            await run_all([criterion("x")], checkers)

    async def test_a_judge_infrastructure_error_escalates_too(self) -> None:
        checkers: dict[str, AnyChecker] = {"file_exists": Raising(JudgeInfrastructureError("no route"))}
        with pytest.raises(JudgeInfrastructureError, match="no route"):
            await run_all([criterion("x")], checkers)

    async def test_an_environment_error_escalates_too(self) -> None:
        """A container read that did not run is no verdict about the agent."""
        checkers: dict[str, AnyChecker] = {"file_exists": Raising(EnvError("the grader could not read /w/a"))}
        with pytest.raises(EnvError, match="could not read"):
            await run_all([criterion("x")], checkers)

    async def test_a_type_with_no_checker_is_a_misuse_not_a_zero(self) -> None:
        with pytest.raises(CheckerMisuseError, match="no checker is registered"):
            await run_all([criterion("x")], {})

    async def test_an_empty_criteria_list_produces_no_results(self) -> None:
        assert await run_all([], registered()) == []

    async def test_the_checker_map_is_the_callers_so_a_test_may_pass_a_subset(self) -> None:
        results = await run_all([criterion("x")], {"file_exists": Recording([], score=0.25)})
        assert results[0].score == Measured(value=0.25)

    async def test_the_result_takes_its_gate_fields_off_the_criterion(self) -> None:
        results = await run_all([criterion("x", weight=2.5, pass_threshold=0.25)], {"file_exists": Recording([])})
        assert (results[0].weight, results[0].pass_threshold, results[0].gating) == (2.5, 0.25, True)

    async def test_a_zero_weight_criterion_is_not_gating(self) -> None:
        results = await run_all([criterion("x", weight=0.0)], {"file_exists": Recording([])})
        assert results[0].gating is False

    async def test_every_result_is_stamped_with_how_long_the_check_took(self) -> None:
        """The runner is the one writer of the duration: only it sees the whole check."""
        results = await run_all([criterion("x"), criterion("y")], {"file_exists": Recording([])})
        assert all(r.duration_ms is not None and r.duration_ms >= 0.0 for r in results)

    async def test_an_error_result_is_stamped_too(self) -> None:
        results = await run_all([criterion("x")], {"file_exists": Raising(RuntimeError("boom"))})
        assert results[0].duration_ms is not None

    async def test_a_checker_that_measures_nothing_leaves_passed_unset(self) -> None:
        unmeasured = result(criterion("x"), score=None, status="not_evaluated")
        assert unmeasured.score == Unmeasured()
        assert unmeasured.passed is None


class TestShortFailureReason:
    """`short_failure_reason`: the one line that a failed criterion logs."""

    def test_prefers_error_over_details(self) -> None:
        failed = result(criterion("x"), score=0.0, error="X", details="Y")
        assert short_failure_reason(failed) == "X"

    def test_extracts_stderr_line(self) -> None:
        failed = result(criterion("x"), score=0.0, details="stdout: ok\nstderr: boom")
        assert short_failure_reason(failed) == "boom"

    def test_truncation(self) -> None:
        failed = result(criterion("x"), score=0.0, details="a" * 1000)
        assert len(short_failure_reason(failed, max_len=50)) <= 50

    def test_newline_collapse(self) -> None:
        failed = result(criterion("x"), score=0.0, error="line1\nline2\nline3")
        assert short_failure_reason(failed) == "line1 | line2 | line3"

    def test_empty_returns_sentinel(self) -> None:
        assert short_failure_reason(result(criterion("x"), score=0.0)) == NO_DETAILS


class TestTheLogSplit:
    """The log levels of a pass and a failure, over the real file checker."""

    async def test_a_passing_criterion_logs_at_debug_only(
        self, workspace: object, plant: Plant, caplog: pytest.LogCaptureFixture
    ) -> None:
        plant(**{"hello.txt": "hi"})
        passing = FileExistsCriterion(description="hello exists", path="hello.txt")
        with caplog.at_level(logging.DEBUG, logger=LOGGER):
            await check_all([passing], Evidence(workspace=workspace), checkers=registered())  # type: ignore[arg-type]
        scores = [r for r in caplog.records if r.levelno == logging.DEBUG and "score:" in r.getMessage()]
        failures = [r for r in caplog.records if r.levelno == logging.INFO and "FAILED" in r.getMessage()]
        assert len(scores) == 1
        assert failures == []

    async def test_a_failing_criterion_logs_one_info_line_with_its_reason(
        self, workspace: object, caplog: pytest.LogCaptureFixture
    ) -> None:
        missing = FileExistsCriterion(description="missing", path="nope.txt")
        with caplog.at_level(logging.DEBUG, logger=LOGGER):
            await check_all([missing], Evidence(workspace=workspace), checkers=registered())  # type: ignore[arg-type]
        failures = [r for r in caplog.records if r.levelno == logging.INFO and "FAILED" in r.getMessage()]
        assert len(failures) == 1
        assert "file_exists" in failures[0].getMessage()
        assert "score=0.00" in failures[0].getMessage()
        assert not [r for r in caplog.records if "score:" in r.getMessage()], "no DEBUG copy (arch#run-log)"

    async def test_a_diagnostic_failure_says_so(self, workspace: object, caplog: pytest.LogCaptureFixture) -> None:
        missing = FileExistsCriterion(description="missing", path="nope.txt")
        with caplog.at_level(logging.DEBUG, logger=LOGGER):
            await check_all([missing], Evidence(workspace=workspace, diagnostic=True), checkers=registered())  # type: ignore[arg-type]
        (failure,) = [r.getMessage() for r in caplog.records if r.levelno == logging.INFO]
        assert failure.startswith("Criterion 'file_exists' FAILED (diagnostic) (score=0.00")

    async def test_a_normal_failure_is_not_called_diagnostic(
        self, workspace: object, caplog: pytest.LogCaptureFixture
    ) -> None:
        missing = FileExistsCriterion(description="missing", path="nope.txt")
        with caplog.at_level(logging.DEBUG, logger=LOGGER):
            await check_all([missing], Evidence(workspace=workspace), checkers=registered())  # type: ignore[arg-type]
        (failure,) = [r.getMessage() for r in caplog.records if r.levelno == logging.INFO]
        assert failure.startswith("Criterion 'file_exists' FAILED (score=0.00")

    async def test_a_diagnostic_informational_criterion_says_both(
        self, workspace: object, caplog: pytest.LogCaptureFixture
    ) -> None:
        informational = FileExistsCriterion(description="advisory", path="nope.txt", weight=0.0)
        with caplog.at_level(logging.DEBUG, logger=LOGGER):
            await check_all([informational], Evidence(workspace=workspace, diagnostic=True), checkers=registered())  # type: ignore[arg-type]
        (message,) = [r.getMessage() for r in caplog.records if r.levelno == logging.INFO]
        assert "below threshold (informational, diagnostic)" in message

    async def test_an_informational_criterion_is_not_logged_as_failed(
        self, workspace: object, caplog: pytest.LogCaptureFixture
    ) -> None:
        informational = FileExistsCriterion(description="advisory", path="nope.txt", weight=0.0)
        with caplog.at_level(logging.DEBUG, logger=LOGGER):
            await check_all([informational], Evidence(workspace=workspace), checkers=registered())  # type: ignore[arg-type]
        messages = [r.getMessage() for r in caplog.records if r.levelno == logging.INFO]
        assert len(messages) == 1
        assert "below threshold (informational)" in messages[0]

    async def test_the_exception_branch_logs_both_the_failure_and_the_traceback(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        checkers: dict[str, AnyChecker] = {"file_exists": Raising(RuntimeError("boom"))}
        with caplog.at_level(logging.DEBUG, logger=LOGGER):
            results = await run_all([criterion("x")], checkers)
        failures = [r for r in caplog.records if r.levelno == logging.INFO and "FAILED" in r.getMessage()]
        tracebacks = [r for r in caplog.records if r.levelno == logging.ERROR]
        assert results[0].score == Measured(value=0.0)
        assert len(failures) == 1
        assert len(tracebacks) == 1
        assert "boom" in failures[0].getMessage()


def test_scored_zero_never_passes_even_at_a_threshold_of_zero() -> None:
    zero = scored_zero(criterion("x", pass_threshold=0.0), details="no score line")
    assert (zero.score, zero.passed, zero.status) == (Measured(value=0.0), False, "evaluated")


def test_a_scored_zero_logs_as_failed_even_at_a_threshold_of_zero(caplog: pytest.LogCaptureFixture) -> None:
    """The log line agrees with the verdict: ``passed`` decides, not ``score >= threshold``."""
    zero = scored_zero(criterion("x", pass_threshold=0.0), error="no score line")
    with caplog.at_level(logging.INFO, logger="coder_eval.grading.checkers"):
        _log_outcome(criterion("x", pass_threshold=0.0), zero, diagnostic=False)
    assert "FAILED" in caplog.text


class Paying:
    """A checker whose own model call cost something."""

    async def check(self, criterion: BaseSuccessCriterion, ev: Evidence) -> CriterionResult:
        return result(criterion, score=1.0, usage=Usage(output=1), cost=Cost(usd=0.25, source="rate_card"))


@pytest.mark.parametrize(
    "spend",
    [{"usage": Usage(output=1)}, {"cost": Cost(usd=0.25, source="rate_card")}],
    ids=["usage", "cost"],
)
async def test_a_spend_from_a_criterion_that_declares_no_paid_call_is_a_misuse(spend: dict[str, Any]) -> None:
    """Between turns the undeclared spend would be lost, and the row would still call its total complete."""

    class Spending:
        async def check(self, criterion: BaseSuccessCriterion, ev: Evidence) -> CriterionResult:
            return result(criterion, score=1.0, **spend)

    with pytest.raises(CheckerMisuseError, match="makes_paid_calls"):
        await run_all([criterion("a")], {"file_exists": Spending()})


async def test_a_declared_cost_is_kept_on_the_result(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(FileExistsCriterion, "makes_paid_calls", True)
    (graded,) = await run_all([criterion("a")], {"file_exists": Paying()})
    assert (graded.usage, graded.cost) == (Usage(output=1), Cost(usd=0.25, source="rate_card"))


@pytest.mark.parametrize("paid", [True, False])
async def test_a_paid_check_that_crashes_leaves_its_cost_a_floor(monkeypatch: pytest.MonkeyPatch, paid: bool) -> None:
    monkeypatch.setattr(FileExistsCriterion, "makes_paid_calls", paid)
    (graded,) = await run_all([criterion("a")], {"file_exists": Raising(RuntimeError("fell over"))})
    assert (graded.status, graded.cost) == ("error", Cost(complete=False) if paid else None)


async def test_a_paid_check_with_no_evidence_spent_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(FileExistsCriterion, "makes_paid_calls", True)
    (graded,) = await run_all([criterion("a")], {"file_exists": Raising(MissingEvidenceError("why"))})
    assert (graded.status, graded.cost) == ("error", None)


class Returning:
    """A checker that returns what it was given."""

    def __init__(self, outcome: Any) -> None:
        self.outcome = outcome

    async def check(self, criterion: BaseSuccessCriterion, ev: Evidence) -> CriterionResult:
        return self.outcome


@pytest.mark.parametrize(
    ("told", "kept"), [(None, Cost(complete=False)), (Cost(), Cost())], ids=["says nothing", "says it spent nothing"]
)
async def test_a_paid_check_that_reports_no_spend_has_an_unknown_cost(
    monkeypatch: pytest.MonkeyPatch, told: Cost | None, kept: Cost
) -> None:
    monkeypatch.setattr(FileExistsCriterion, "makes_paid_calls", True)
    silent = Returning(result(criterion("a"), score=1.0, cost=told))
    (graded,) = await run_all([criterion("a")], {"file_exists": silent})
    assert graded.cost == kept


async def test_a_checker_that_returns_no_result_is_a_misuse_that_names_its_type() -> None:
    with pytest.raises(CheckerMisuseError, match="'file_exists' returned None, not a CriterionResult"):
        await run_all([criterion("a")], {"file_exists": Returning(None)})


class ReplacesTheCancel:
    """A checker whose cleanup raises its own error in place of the cancel."""

    def __init__(self, error: Exception) -> None:
        self.error = error
        self.started = asyncio.Event()

    async def check(self, criterion: BaseSuccessCriterion, ev: Evidence) -> CriterionResult:
        self.started.set()
        try:
            await asyncio.Event().wait()
        finally:
            raise self.error


@pytest.mark.parametrize(
    "error",
    [OSError("not empty"), MissingEvidenceError("why"), EnvError("gone"), JudgeInfrastructureError("login")],
    ids=["crash", "evidence", "environment", "judge"],
)
async def test_an_error_that_replaces_a_cancel_is_no_verdict(error: Exception) -> None:
    checker = ReplacesTheCancel(error)
    task = asyncio.create_task(run_all([criterion("a")], {"file_exists": checker}))
    await checker.started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError) as cancelled:
        await task
    assert cancelled.value.__cause__ is error


async def test_an_outer_timeout_still_reads_as_its_own_timeout() -> None:
    with pytest.raises(TimeoutError):
        async with asyncio.timeout(0):
            await run_all([criterion("a")], {"file_exists": ReplacesTheCancel(OSError("not empty"))})


async def test_a_timeout_inside_a_checker_is_recorded() -> None:
    class TimesOut:
        async def check(self, criterion: BaseSuccessCriterion, ev: Evidence) -> CriterionResult:
            async with asyncio.timeout(0):
                await asyncio.Event().wait()
            raise AssertionError("the timeout did not fire")

    (graded,) = await run_all([criterion("a")], {"file_exists": TimesOut()})
    assert (graded.status, graded.error) == ("error", "TimeoutError: ")
