"""``fold_execution``: the execution record derived from the runner's own lines."""

from __future__ import annotations

from datetime import datetime

import pytest

from coder_eval.kernel.errors import execution_error
from coder_eval.pipeline.fold import TORN_STREAM_REASON, fold_execution
from coder_eval.schema.records.common import Cost, ErrorCategory, FailureBoundary, Outcome, ReplicateKey, Usage
from coder_eval.schema.records.execution import (
    CommandResult,
    EarlyStopInfo,
    EnvironmentInfo,
    Identity,
    PlanRef,
    WorkspaceInfo,
)
from coder_eval.schema.records.extension import HarnessInfo
from coder_eval.schema.records.stream import (
    AttemptEnded,
    AttemptStarted,
    EarlyStopFired,
    OutcomeEvent,
    PhaseEnded,
    PhaseStarted,
    RunnerLine,
)
from tests.unit.kernel.conftest import BASE, at


IDENTITY = Identity(run_id="r1", task_id="t1", variant_id="default", replicate=0)
PLAN_REF = PlanRef(task_key=ReplicateKey(variant_id="default", task_id="t1", replicate=0), plan_digest="sha256:abc")
ENVIRONMENT = EnvironmentInfo(kind="local", isolation="none")
HARNESS = HarnessInfo(kind="pi", version="1.0.0")


def _fold(lines: list[RunnerLine], **overrides: object):
    defaults: dict[str, object] = {
        "identity": IDENTITY,
        "plan_ref": PLAN_REF,
        "environment": ENVIRONMENT,
        "harness": HARNESS,
        "usage": Usage(uncached_input=10, output=5),
        "cost": Cost(usd=0.5, source="rate_card"),
    }
    return fold_execution(lines, **(defaults | overrides))  # type: ignore[arg-type]


def _info() -> EarlyStopInfo:
    return EarlyStopInfo(
        reason="criterion_passed",
        deciding_criterion_type="file_exists",
        deciding_criterion_description="the file is there",
        sdk_turn_index=2,
        tool_call_index=3,
        elapsed_seconds=4.5,
        gate_threshold=1.0,
    )


def _full_stream() -> list[RunnerLine]:
    return [
        PhaseStarted(t=BASE, turn=0, attempt=0, phase="build"),
        PhaseEnded(t=at(300), turn=0, attempt=0, phase="build"),
        PhaseStarted(t=at(300), turn=0, attempt=0, phase="pre_run"),
        PhaseEnded(
            t=at(500),
            turn=0,
            attempt=0,
            phase="pre_run",
            commands=[CommandResult(command="make setup", exit_code=0, duration_ms=200.0)],
        ),
        PhaseStarted(t=at(500), turn=0, attempt=0, phase="turns"),
        AttemptStarted(t=at(500), turn=1, attempt=1),
        AttemptEnded(t=at(2000), turn=1, attempt=1, outcome=Outcome.COMPLETED, tool_calls=3),
        PhaseEnded(t=at(2000), turn=0, attempt=0, phase="turns"),
        PhaseStarted(t=at(2000), turn=0, attempt=0, phase="post_run"),
        PhaseEnded(
            t=at(2400),
            turn=0,
            attempt=0,
            phase="post_run",
            commands=[CommandResult(command="make test", exit_code=0)],
        ),
        EarlyStopFired(t=at(2400), turn=1, attempt=1, info=_info()),
        OutcomeEvent(
            t=at(2500),
            turn=0,
            attempt=0,
            outcome=Outcome.COMPLETED,
            model_turns=4,
            workspace=WorkspaceInfo(path="/w"),
        ),
    ]


class TestAFullStream:
    def test_the_bracket_is_the_first_line_and_the_outcome(self) -> None:
        record = _fold(_full_stream())
        assert record.started_at == BASE
        assert record.ended_at == at(2500)
        assert record.timing.total_ms == pytest.approx(2500.0)

    def test_each_bucket_is_its_own_phases(self) -> None:
        timing = _fold(_full_stream()).timing
        assert timing.setup_ms == pytest.approx(500.0), "build plus pre_run"
        assert timing.agent_ms == pytest.approx(1500.0)
        assert timing.teardown_ms == pytest.approx(400.0)

    def test_the_commands_come_from_their_own_phase(self) -> None:
        record = _fold(_full_stream())
        assert [command.command for command in record.pre_run] == ["make setup"]
        assert [command.command for command in record.post_run] == ["make test"]

    def test_the_outcome_line_supplies_what_no_other_line_knows(self) -> None:
        record = _fold(_full_stream())
        assert record.outcome is Outcome.COMPLETED
        assert record.model_turns == 4
        assert record.workspace is not None
        assert record.workspace.path == "/w"
        assert record.error is None

    def test_the_early_stop_info_is_carried_through(self) -> None:
        assert _fold(_full_stream()).early_stop == _info()

    def test_the_usage_and_cost_come_from_the_trajectory(self) -> None:
        record = _fold(_full_stream())
        assert record.usage.uncached_input == 10
        assert record.cost.source == "rate_card"


class TestPhases:
    def test_a_phase_without_its_end_is_unmeasured(self) -> None:
        lines: list[RunnerLine] = [
            PhaseStarted(t=BASE, turn=0, attempt=0, phase="turns"),
            OutcomeEvent(t=at(900), turn=0, attempt=0, outcome=Outcome.CRASHED),
        ]
        assert _fold(lines).timing.agent_ms is None

    def test_two_brackets_of_one_phase_add(self) -> None:
        """A dialog runs the turns phase once per exchange."""
        lines: list[RunnerLine] = [
            PhaseStarted(t=BASE, turn=1, attempt=1, phase="turns"),
            PhaseEnded(t=at(100), turn=1, attempt=1, phase="turns"),
            PhaseStarted(t=at(200), turn=2, attempt=1, phase="turns"),
            PhaseEnded(t=at(500), turn=2, attempt=1, phase="turns"),
            OutcomeEvent(t=at(600), turn=0, attempt=0, outcome=Outcome.COMPLETED),
        ]
        assert _fold(lines).timing.agent_ms == pytest.approx(400.0)

    def test_the_grade_phase_is_in_no_execution_bucket(self) -> None:
        lines: list[RunnerLine] = [
            PhaseStarted(t=BASE, turn=0, attempt=0, phase="grade"),
            PhaseEnded(t=at(900), turn=0, attempt=0, phase="grade"),
            OutcomeEvent(t=at(900), turn=0, attempt=0, outcome=Outcome.COMPLETED),
        ]
        timing = _fold(lines).timing
        assert (timing.setup_ms, timing.agent_ms, timing.teardown_ms) == (None, None, None)


class TestATornStream:
    def test_no_outcome_line_folds_to_crashed(self) -> None:
        lines: list[RunnerLine] = [PhaseStarted(t=BASE, turn=0, attempt=0, phase="turns")]
        record = _fold(lines)
        assert record.outcome is Outcome.CRASHED
        assert record.error is not None
        assert record.error.message == TORN_STREAM_REASON
        assert record.error.category is ErrorCategory.AGENT_CRASH

    def test_a_torn_stream_is_the_framework(self) -> None:
        """The runner died before it said how the phase ended: coder-eval's fault, not the harness's."""
        record = _fold([PhaseStarted(t=BASE, turn=0, attempt=0, phase="turns")])
        assert record.error is not None
        assert record.error.boundary is FailureBoundary.FRAMEWORK

    def test_the_end_falls_back_to_the_last_line(self) -> None:
        lines: list[RunnerLine] = [
            PhaseStarted(t=BASE, turn=0, attempt=0, phase="turns"),
            AttemptStarted(t=at(700), turn=1, attempt=1),
        ]
        assert _fold(lines).ended_at == at(700)

    def test_an_empty_stream_measures_nothing(self) -> None:
        record = _fold([])
        assert (record.started_at, record.ended_at) == (None, None)
        assert record.timing.total_ms is None
        assert record.outcome is Outcome.CRASHED


def test_the_last_early_stop_wins() -> None:
    first = _info()
    second = _info().model_copy(update={"tool_call_index": 9})
    lines: list[RunnerLine] = [
        EarlyStopFired(t=BASE, turn=1, attempt=1, info=first),
        EarlyStopFired(t=at(10), turn=1, attempt=1, info=second),
        OutcomeEvent(t=at(20), turn=0, attempt=0, outcome=Outcome.STOPPED_EARLY),
    ]
    assert _fold(lines).early_stop == second


def test_the_record_is_valid_and_keyed_once() -> None:
    record = _fold(_full_stream())
    assert isinstance(record.started_at, datetime)
    assert record.identity.task_id == record.plan_ref.task_key.task_id


def _ended(outcome: Outcome) -> list[RunnerLine]:
    error = None if outcome is Outcome.COMPLETED else execution_error(outcome=outcome, message="slow")
    return [
        PhaseStarted(t=BASE, turn=0, attempt=0, phase="turns"),
        OutcomeEvent(t=at(10), turn=0, attempt=0, outcome=outcome, error=error),
    ]


class TestTheTimeoutFloor:
    """A timeout lost an in-flight turn, so what the record prices is a floor."""

    def test_a_timeout_makes_the_cost_a_floor(self) -> None:
        cost = _fold(_ended(Outcome.TIMEOUT)).cost
        assert (cost.complete, cost.usd, cost.source) == (False, 0.5, "rate_card")

    def test_a_completed_run_keeps_a_complete_cost(self) -> None:
        assert _fold(_ended(Outcome.COMPLETED)).cost.complete is True

    def test_an_already_incomplete_cost_stays_incomplete(self) -> None:
        cost = Cost(usd=0.5, source="rate_card", complete=False)
        assert _fold(_ended(Outcome.COMPLETED), cost=cost).cost.complete is False

    def test_a_torn_stream_keeps_the_cost_it_was_given(self) -> None:
        assert _fold([PhaseStarted(t=BASE, turn=0, attempt=0, phase="turns")]).cost.complete is True
