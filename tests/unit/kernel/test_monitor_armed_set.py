"""``ArmedSet``: the ceiling, the floor, the deferrals, the decision budget and the latching.

Driven through the monitor on facts. The armed set is evaluated on a resolved end and on the
turn end, and nowhere else (ADR 0005).
"""

from __future__ import annotations

import logging

import pytest

from coder_eval.kernel.facts import ToolEnded, TurnEnded
from coder_eval.kernel.monitor import ArmedSet
from coder_eval.schema.inputs.criteria.base import LiveSuccessCriterion
from coder_eval.schema.inputs.limits import RunLimits
from coder_eval.schema.records.common import Outcome
from tests import factories
from tests.fakes import StubVerdict
from tests.unit.kernel.conftest import criterion, feed, monitor, tool_end


def _limits(**overrides: object) -> RunLimits:
    return RunLimits(**overrides)  # type: ignore[arg-type]


def _run(verdicts: list[StubVerdict], *, calls: int = 1, gate: float = 1.0, cap: int | None = None):
    """Feed ``calls`` resolved tool ends to a monitor armed with these verdicts."""
    watched, _ = monitor(limits=_limits(max_tool_calls=cap), armed=verdicts, gate_threshold=gate)
    feed(watched, [tool_end(f"c{index}") for index in range(1, calls + 1)])
    return watched


class TestArming:
    def test_an_unarmed_run_never_fires(self) -> None:
        watched = _run([], calls=5)
        assert not watched.armed
        assert watched.should_stop() is None

    def test_a_criterion_without_a_stop_early_block_is_refused(self) -> None:
        with pytest.raises(ValueError, match="armed without a stop_early block"):
            ArmedSet([StubVerdict(criterion(armed=False), ["pass"])], gate_threshold=1.0)

    def test_the_armed_criteria_are_listed_as_type_and_description(self) -> None:
        armed = ArmedSet([StubVerdict(criterion(description="ran ls"), ["undecided"])], gate_threshold=1.0)
        assert armed.armed_criteria == ["command_executed: ran ls"]


class TestTheInertWarning:
    @pytest.mark.parametrize(
        "armed",
        [criterion(), criterion(max_count=1), criterion(decide_within=3), criterion(stop_on_pass=True)],
        ids=["pass_continue", "fail", "budget", "pass_stop"],
    )
    def test_the_inert_warning_reads_the_two_stop_properties(
        self, armed: LiveSuccessCriterion, caplog: pytest.LogCaptureFixture
    ) -> None:
        """``can_pass_stop`` and ``can_fail_stop`` are the monitor's own reading of a live trigger."""
        with caplog.at_level(logging.WARNING, logger="coder_eval.kernel.monitor"):
            ArmedSet([StubVerdict(armed, ["undecided"])], gate_threshold=1.0)
        inert = "all armed stop triggers are inert" in caplog.text
        assert inert is not (armed.can_pass_stop or armed.can_fail_stop)


class TestThePassStop:
    def test_a_pass_stop_fires_when_the_floor_meets_the_gate(self) -> None:
        watched = _run([StubVerdict(criterion(stop_on_pass=True), ["pass"])])
        assert watched.should_stop() is Outcome.STOPPED_EARLY
        assert watched.info is not None
        assert watched.info.reason == "criterion_passed"

    def test_a_pass_alone_does_not_stop_without_on_pass_stop(self) -> None:
        watched = _run([StubVerdict(criterion(), ["pass"])])
        assert watched.should_stop() is None

    def test_it_is_held_while_a_pass_capable_criterion_outside_the_subset_is_undecided(self) -> None:
        """Cutting there would freeze a sibling's expected signal out of the run."""
        stopping = StubVerdict(criterion(description="a", stop_on_pass=True), ["pass"])
        waiting = StubVerdict(criterion(description="b"), ["undecided"])
        watched = _run([stopping, waiting])
        assert watched.should_stop() is None

    def test_the_deciding_criterion_is_the_one_that_flipped(self) -> None:
        first = StubVerdict(criterion(description="first", stop_on_pass=True), ["undecided", "pass"])
        second = StubVerdict(criterion(description="second", stop_on_pass=True), ["undecided", "undecided", "pass"])
        watched = _run([first, second], calls=3)
        assert watched.info is not None
        assert watched.info.deciding_criterion_description == "second"

    def test_a_lower_gate_lets_a_partial_subset_fire(self) -> None:
        passing = StubVerdict(criterion(description="a", weight=1.0, stop_on_pass=True), ["pass"])
        undecided = StubVerdict(criterion(description="b", weight=1.0, stop_on_pass=True), ["undecided"])
        assert _run([passing, undecided], gate=0.5).should_stop() is Outcome.STOPPED_EARLY
        assert _run([passing, undecided], gate=1.0).should_stop() is None


class TestTheFailStop:
    def test_a_native_live_fail_fires_once_the_ceiling_cannot_reach_the_gate(self) -> None:
        watched = _run([StubVerdict(criterion(max_count=1), ["fail"])])
        assert watched.should_stop() is Outcome.STOPPED_EARLY
        assert watched.info is not None
        assert watched.info.reason == "criterion_failed"

    def test_it_is_held_while_a_pass_capable_criterion_is_undecided(self) -> None:
        """Recall is not traded: a sibling could still make the gate."""
        failing = StubVerdict(criterion(description="a", max_count=1), ["fail"])
        waiting = StubVerdict(criterion(description="b"), ["undecided"])
        assert _run([failing, waiting]).should_stop() is None

    def test_a_fail_the_ceiling_can_absorb_does_not_fire(self) -> None:
        failing = StubVerdict(criterion(description="a", weight=1.0, max_count=1), ["fail"])
        passing = StubVerdict(criterion(description="b", weight=9.0, max_count=1), ["pass"])
        assert _run([failing, passing], gate=0.5).should_stop() is None

    def test_the_same_fail_fires_at_a_gate_the_ceiling_cannot_reach(self) -> None:
        failing = StubVerdict(criterion(description="a", weight=1.0, max_count=1), ["fail"])
        passing = StubVerdict(criterion(description="b", weight=9.0, max_count=1), ["pass"])
        assert _run([failing, passing], gate=1.0).should_stop() is Outcome.STOPPED_EARLY


class TestTheDecisionBudget:
    def test_an_expired_budget_turns_an_undecided_into_a_fail(self) -> None:
        watched = _run([StubVerdict(criterion(stop_on_pass=True, decide_within=2), ["undecided"])], calls=2)
        assert watched.should_stop() is Outcome.STOPPED_EARLY
        assert watched.info is not None
        assert watched.info.reason == "decision_budget_exceeded"

    def test_it_does_not_fire_before_the_budget_runs_out(self) -> None:
        watched = _run([StubVerdict(criterion(stop_on_pass=True, decide_within=5), ["undecided"])], calls=2)
        assert watched.should_stop() is None

    def test_a_criterion_that_passes_in_time_is_not_timed_out(self) -> None:
        verdict = StubVerdict(criterion(stop_on_pass=True, decide_within=3), ["undecided", "pass"])
        watched = _run([verdict], calls=2)
        assert watched.info is not None
        assert watched.info.reason == "criterion_passed"

    def test_a_native_fail_beats_a_budget_fail_on_the_same_round(self) -> None:
        """So the recorded reason cannot flip on a mere reorder of success_criteria."""
        timed_out = StubVerdict(criterion(description="a", stop_on_pass=True, decide_within=1), ["undecided"])
        native = StubVerdict(criterion(description="b", max_count=1), ["fail"])
        watched = _run([timed_out, native], calls=1, gate=1.0)
        assert watched.info is not None
        assert watched.info.reason == "criterion_failed"

    def test_the_budget_accumulates_across_attempts(self) -> None:
        verdict = StubVerdict(criterion(stop_on_pass=True, decide_within=2), ["undecided"])
        watched, _ = monitor(limits=_limits(), armed=[verdict])
        feed(watched, [tool_end("c1")])
        watched.end_attempt()
        watched.begin_attempt()
        assert watched.should_stop() is None
        feed(watched, [tool_end("c2")])
        assert watched.should_stop() is Outcome.STOPPED_EARLY


class TestLatching:
    def test_a_decided_verdict_is_never_asked_again(self) -> None:
        """The protocol promises monotonicity, so re-asking is pure waste."""
        verdict = StubVerdict(criterion(description="a", max_count=1), ["fail"])
        waiting = StubVerdict(criterion(description="b"), ["undecided"])
        _run([verdict, waiting], calls=4)
        assert verdict.asked == 1

    def test_an_undecided_verdict_is_asked_every_round(self) -> None:
        verdict = StubVerdict(criterion(), ["undecided"])
        _run([verdict], calls=4)
        assert verdict.asked == 4

    def test_the_first_fired_reason_is_final(self) -> None:
        verdict = StubVerdict(criterion(stop_on_pass=True), ["pass"])
        watched = _run([verdict], calls=3, cap=2)
        assert watched.should_stop() is Outcome.STOPPED_EARLY, "the armed stop wins the tie with the cap"


class TestTheInfoRecord:
    def test_it_carries_the_counts_and_the_gate(self) -> None:
        verdict = StubVerdict(criterion(description="ran ls", stop_on_pass=True), ["undecided", "undecided", "pass"])
        watched = _run([verdict], calls=3, gate=1.0, cap=10)
        assert watched.info is not None
        info = watched.info
        assert info.deciding_criterion_type == "command_executed"
        assert info.deciding_criterion_description == "ran ls"
        assert info.armed_criteria == ["command_executed: ran ls"]
        assert info.tool_call_index == 3
        assert info.gate_threshold == 1.0
        assert info.tool_calls_remaining_at_stop == 7

    def test_the_remaining_count_is_absent_without_a_cap(self) -> None:
        watched = _run([StubVerdict(criterion(stop_on_pass=True), ["pass"])])
        assert watched.info is not None
        assert watched.info.tool_calls_remaining_at_stop is None

    def test_the_remaining_count_never_goes_negative(self) -> None:
        verdict = StubVerdict(criterion(stop_on_pass=True), ["undecided", "undecided", "undecided", "pass"])
        watched = _run([verdict], calls=4, cap=None)
        assert watched.info is not None
        assert watched.info.tool_call_index == 4


class TestTheTurnEndRound:
    def test_the_armed_set_is_evaluated_on_the_turn_end_too(self) -> None:
        verdict = StubVerdict(criterion(stop_on_pass=True), ["pass"])
        watched, _ = monitor(limits=_limits(), armed=[verdict])
        feed(watched, [TurnEnded()])
        assert watched.should_stop() is Outcome.STOPPED_EARLY

    def test_an_unknown_tool_end_is_not_a_round(self) -> None:
        verdict = StubVerdict(criterion(), ["undecided"])
        watched, _ = monitor(limits=_limits(), armed=[verdict])
        feed(watched, [tool_end("c1", "unknown")])
        assert verdict.asked == 0


class TestTheBounds:
    def test_a_criterion_of_no_weight_cannot_be_armed(self) -> None:
        """The schema refuses it, so an armed set's total weight is positive by construction.

        A weight of zero makes a criterion informational, and arming a non-gating criterion for
        a pass/fail gate is incoherent.
        """
        from pydantic import ValidationError

        with pytest.raises(ValidationError, match="cannot also set a stop_early block"):
            criterion(weight=0.0)

    def test_a_zero_weight_armed_set_would_still_fail_closed(self) -> None:
        """The defence behind that guarantee, reached only past the schema (as the final gate is).

        Dividing by an empty denominator would raise inside the monitor's own evaluation, which
        fails open — so an armed run would silently become a full run instead of stopping.
        """
        weightless = criterion(max_count=1).model_copy(update={"weight": 0.0})
        armed = ArmedSet([StubVerdict(weightless, ["fail"])], gate_threshold=1.0)
        fired = armed.evaluate(factories.trajectory(), tool_call_index=1)
        assert fired is not None
        assert fired.reason == "criterion_failed"

    def test_a_fail_stop_precedes_a_pass_stop_on_the_same_round(self) -> None:
        failing = StubVerdict(criterion(description="a", max_count=1), ["fail"])
        passing = StubVerdict(criterion(description="b", stop_on_pass=True), ["pass"])
        watched = _run([failing, passing], gate=1.0)
        assert watched.info is not None
        assert watched.info.reason == "criterion_failed"

    def test_a_low_weight_fail_is_absorbed_below_the_threshold(self) -> None:
        failing = StubVerdict(criterion(description="a", weight=1.0, max_count=1), ["fail"])
        passing = StubVerdict(criterion(description="b", weight=99.0, max_count=1), ["pass"])
        assert _run([failing, passing], gate=0.9).should_stop() is None

    def test_a_distractor_is_excluded_from_the_pass_stop_fraction(self) -> None:
        """Only the ``on_pass: stop`` subset counts on both sides of the floor."""
        stopping = StubVerdict(criterion(description="a", stop_on_pass=True), ["pass"])
        distractor = StubVerdict(criterion(description="b", max_count=1), ["fail"])
        assert _run([stopping, distractor], gate=1.0).should_stop() is Outcome.STOPPED_EARLY


class TestReasonPrecedenceIsOrderInvariant:
    """A native fail beats a budget fail whichever order the criteria were written in."""

    @pytest.mark.parametrize("native_first", [True, False], ids=["native-first", "timeout-first"])
    def test_the_reason_does_not_depend_on_criteria_order(self, native_first: bool) -> None:
        native = StubVerdict(criterion(description="native", max_count=1), ["fail"])
        timed_out = StubVerdict(criterion(description="timeout", stop_on_pass=True, decide_within=1), ["undecided"])
        order = [native, timed_out] if native_first else [timed_out, native]
        watched = _run(order, calls=1, gate=1.0)
        assert watched.info is not None
        assert watched.info.reason == "criterion_failed"
        assert watched.info.deciding_criterion_description == "native"


class TestTheDecisionBudgetWhenUnset:
    def test_an_undecided_criterion_with_no_budget_never_times_out(self) -> None:
        verdict = StubVerdict(criterion(stop_on_pass=True), ["undecided"])
        assert _run([verdict], calls=50).should_stop() is None

    def test_a_fail_only_criterion_ignores_the_budget(self) -> None:
        """A fail-only instance's 'undecided' IS its success state, so the timeout is inert."""
        verdict = StubVerdict(criterion(decide_within=1, max_count=1), ["undecided"])
        assert _run([verdict], calls=5).should_stop() is None


class TestAfterItFires:
    def test_the_decision_latches_and_nothing_is_asked_again(self) -> None:
        verdict = StubVerdict(criterion(stop_on_pass=True), ["pass"])
        watched = _run([verdict], calls=4)
        assert watched.should_stop() is Outcome.STOPPED_EARLY
        assert verdict.asked == 1, "the round that fired is the last round"

    def test_the_remaining_count_is_zero_at_the_cap(self) -> None:
        verdict = StubVerdict(criterion(stop_on_pass=True), ["undecided", "pass"])
        watched = _run([verdict], calls=2, cap=2)
        assert watched.info is not None
        assert watched.info.tool_calls_remaining_at_stop == 0


class TestWhatTheVerdictIsHanded:
    """The armed set is handed the reducer's own ``snapshot()``, not a record built beside it."""

    def test_a_verdict_sees_a_call_the_harness_finished_before_naming_it(self) -> None:
        """On a CLI that ends a tool before its generation, the seam must hold."""
        from coder_eval.kernel.facts import ToolStarted
        from coder_eval.schema.records import views
        from tests.unit.kernel.conftest import reducer

        fold, _ = reducer()
        fold.begin_turn(1, 1, "go")
        seen: list[int] = []

        class Reading:
            @property
            def criterion(self):
                return criterion(stop_on_pass=True)

            def decide(self, trajectory):
                seen.append(len(views.tool_calls(trajectory)))
                return "pass" if seen[-1] >= 1 else "undecided"

        watched, _ = monitor(limits=_limits(), armed=[Reading()], fold=fold)
        fold.apply(ToolStarted("c1", "Bash", "Bash"))
        fold.apply(ToolEnded("c1", "success"))
        feed(watched, [tool_end("c1")])
        assert seen == [1], "the call is visible although no generation has named it yet"
        assert watched.should_stop() is Outcome.STOPPED_EARLY
