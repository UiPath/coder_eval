"""``TurnMonitor`` on facts: the caps, the budgets, the precedence and the fail-open rule.

Every case runs over facts that the reducer has already folded. The rule that a recovered
Codex sub-agent tool does not reach the cap is ``TestSubAgents``.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

import pytest

from coder_eval.grading.live import CommandExecutedVerdict
from coder_eval.kernel.facts import (
    CostReported,
    Fact,
    GenerationEnded,
    ModelTurnStarted,
    SubagentStarted,
    ToolEnded,
    ToolStarted,
    TurnEnded,
    UsageTotal,
)
from coder_eval.kernel.reducer import TurnReducer
from coder_eval.schema.inputs.criteria import CommandExecutedCriterion
from coder_eval.schema.inputs.limits import RunLimits
from coder_eval.schema.records import extension as step_extension
from coder_eval.schema.records.common import Outcome, Part, Usage
from coder_eval.schema.records.extension import extension_of
from tests.unit.kernel.conftest import (
    BASE,
    CODEX_MAIN,
    codex_two_models,
    criterion,
    feed,
    generation,
    monitor,
    reducer,
    tool_end,
)


def _limits(**overrides: object) -> RunLimits:
    return RunLimits(**overrides)  # type: ignore[arg-type]


def _delta(**buckets: int) -> GenerationEnded:
    return GenerationEnded(usage_delta=Usage(**buckets))


def _main_thread_resolved(fold: TurnReducer) -> int:
    """The cap's filter (resolved main-thread calls), rebuilt over the reducer's closed calls.

    Not read from the snapshot: the snapshot puts a sub-agent call with no step of its own on a
    main-thread step, so the snapshot cannot say which thread the call is on.
    """
    closed = fold._current.closed_calls.values()
    return sum(1 for call in closed if call.opened.thread is None and call.status != "unknown")


def _drive(facts: Sequence[Fact], *, model: str | None = "claude-haiku-4-5", limits: RunLimits | None = None):
    """One fact stream through both writers, in the order the runner feeds them."""
    fold, _ = reducer(model=model)
    watched, _ = monitor(limits=limits if limits is not None else _limits(max_usd=1000.0), model=model)
    fold.begin_turn(1, 1, "go")
    for fact in facts:
        fold.apply(fact)
        watched.observe(fact)
    resolved = _main_thread_resolved(fold)
    entry = fold.end_turn(Outcome.COMPLETED).entry
    watched.end_attempt()
    return entry, watched, resolved


def _both(facts: Sequence[Fact], *, model: str | None = "claude-haiku-4-5") -> tuple[float | None, float | None]:
    """What the record books for a fact stream, and what the cap enforces for the same one."""
    entry, watched, _ = _drive(facts, model=model)
    return entry.cost.usd, watched.cost_usd()


class TestTheToolCallCap:
    def test_it_latches_on_the_call_that_reaches_it(self) -> None:
        watched, _ = monitor(limits=_limits(max_tool_calls=2))
        feed(watched, [tool_end("c1")])
        assert watched.should_stop() is None
        feed(watched, [tool_end("c2")])
        assert watched.should_stop() is Outcome.TOOL_CALL_CAP

    def test_an_unknown_end_is_not_counted(self) -> None:
        watched, _ = monitor(limits=_limits(max_tool_calls=1))
        feed(watched, [tool_end("c1", "unknown")])
        assert (watched.tool_calls, watched.should_stop()) == (0, None)

    def test_a_repeated_end_for_one_id_is_not_counted_twice(self) -> None:
        watched, _ = monitor(limits=_limits(max_tool_calls=2))
        feed(watched, [tool_end("c1"), tool_end("c1")])
        assert (watched.tool_calls, watched.should_stop()) == (1, None)

    def test_the_count_is_cumulative_across_attempts(self) -> None:
        watched, _ = monitor(limits=_limits(max_tool_calls=2))
        feed(watched, [tool_end("c1")])
        watched.end_attempt()
        watched.begin_attempt()
        feed(watched, [tool_end("c2")])
        assert watched.should_stop() is Outcome.TOOL_CALL_CAP

    def test_a_latched_cap_stops_the_next_attempt_at_its_first_poll(self) -> None:
        watched, _ = monitor(limits=_limits(max_tool_calls=1))
        feed(watched, [tool_end("c1")])
        watched.end_attempt()
        watched.begin_attempt()
        assert watched.should_stop() is Outcome.TOOL_CALL_CAP

    def test_no_cap_never_stops(self) -> None:
        watched, _ = monitor(limits=_limits())
        feed(watched, [tool_end(f"c{index}") for index in range(50)])
        assert watched.should_stop() is None

    def test_an_unarmed_monitor_still_caps(self) -> None:
        watched, _ = monitor(limits=_limits(max_tool_calls=1), armed=())
        feed(watched, [tool_end("c1")])
        assert not watched.armed
        assert watched.should_stop() is Outcome.TOOL_CALL_CAP


class TestTheModelTurnCap:
    def test_it_latches_when_the_turn_past_the_cap_starts(self) -> None:
        watched, _ = monitor(limits=_limits(max_turns=2))
        feed(watched, [ModelTurnStarted(turn_id="t1"), ModelTurnStarted(turn_id="t2")])
        assert watched.should_stop() is None, "exactly the cap never latches"
        feed(watched, [ModelTurnStarted(turn_id="t3")])
        assert watched.should_stop() is Outcome.MODEL_TURN_CAP

    def test_a_repeated_turn_id_in_one_attempt_counts_once(self) -> None:
        watched, _ = monitor(limits=_limits(max_turns=1))
        feed(watched, [ModelTurnStarted(turn_id="t1"), ModelTurnStarted(turn_id="t1")])
        assert (watched.model_turns, watched.should_stop()) == (1, None)

    def test_the_same_id_in_a_new_attempt_counts_again(self) -> None:
        """Per task: a retry does not reset the allowance (old `main` after PR 194 does)."""
        watched, _ = monitor(limits=_limits(max_turns=1))
        feed(watched, [ModelTurnStarted(turn_id="t1")])
        watched.end_attempt()
        watched.begin_attempt()
        feed(watched, [ModelTurnStarted(turn_id="t1")])
        assert (watched.model_turns, watched.should_stop()) == (2, Outcome.MODEL_TURN_CAP)

    def test_a_nested_turn_is_not_counted(self) -> None:
        watched, _ = monitor(limits=_limits(max_turns=1))
        feed(watched, [ModelTurnStarted(turn_id="t1"), ModelTurnStarted(turn_id="child", thread="t1")])
        assert (watched.model_turns, watched.should_stop()) == (1, None)

    def test_no_cap_never_stops(self) -> None:
        watched, _ = monitor(limits=_limits())
        feed(watched, [ModelTurnStarted(turn_id=f"t{index}") for index in range(50)])
        assert watched.should_stop() is None


class TestTokenBudgets:
    def test_an_in_flight_delta_latches_mid_turn(self) -> None:
        watched, _ = monitor(limits=_limits(max_output_tokens=10))
        feed(watched, [_delta(output=11)])
        assert watched.should_stop() is Outcome.TOKEN_BUDGET

    def test_a_latched_breach_keeps_its_own_figures(self) -> None:
        """Even when the committed totals later land under the cap."""
        watched, _ = monitor(limits=_limits(max_output_tokens=10))
        feed(watched, [_delta(output=99), UsageTotal(Usage(output=1))])
        watched.end_attempt()
        assert watched.breach == ("output_tokens", 99.0, 10.0)
        assert watched.should_stop() is Outcome.TOKEN_BUDGET

    def test_a_breach_seen_only_at_the_total_is_reported(self) -> None:
        watched, _ = monitor(limits=_limits(max_output_tokens=10))
        feed(watched, [UsageTotal(Usage(output=50))])
        assert watched.breach == ("output_tokens", 50.0, 10.0)

    def test_the_usage_is_the_committed_plus_the_in_flight(self) -> None:
        watched, _ = monitor(limits=_limits())
        feed(watched, [_delta(output=3)])
        watched.end_attempt()
        watched.begin_attempt()
        feed(watched, [_delta(output=4)])
        assert watched.usage.output == 7

    def test_a_sub_agents_tokens_count_toward_the_budget(self) -> None:
        """The harness billed them."""
        watched, _ = monitor(limits=_limits(max_output_tokens=10))
        feed(watched, [GenerationEnded(usage_delta=Usage(output=11), thread="t1")])
        assert watched.should_stop() is Outcome.TOKEN_BUDGET

    def test_no_budget_never_latches(self) -> None:
        watched, _ = monitor(limits=_limits())
        feed(watched, [_delta(output=10**6)])
        assert watched.should_stop() is None


class TestUsdBudget:
    def test_the_rate_card_prices_an_unreported_cost(self) -> None:
        watched, _ = monitor(limits=_limits(max_usd=0.000001))
        feed(watched, [_delta(uncached_input=1000, output=500)])
        assert watched.should_stop() is Outcome.COST_BUDGET
        assert watched.breach is not None
        assert watched.breach.budget == "usd"

    def test_a_priced_run_under_the_cap_never_latches(self) -> None:
        watched, _ = monitor(limits=_limits(max_usd=1000.0))
        feed(watched, [_delta(uncached_input=1000, output=500)])
        watched.end_attempt()
        assert watched.should_stop() is None
        assert not watched.unenforceable

    def test_an_unpriceable_turn_makes_max_usd_unenforceable(self) -> None:
        watched, _ = monitor(limits=_limits(max_usd=1.0), model="nowhere/not-a-model", reports_cost=True)
        feed(watched, [_delta(uncached_input=1000, output=500)])
        watched.end_attempt()
        assert watched.unenforceable
        assert watched.cost_usd() is None

    def test_a_reported_zero_on_an_unpriceable_turn_makes_max_usd_unenforceable(self) -> None:
        """A ``$0`` report on tokens no rate prices is unmeasured, not a free turn."""
        watched, _ = monitor(limits=_limits(max_usd=1.0), model="nowhere/not-a-model", reports_cost=True)
        feed(watched, [_delta(uncached_input=1000, output=500), CostReported(0.0)])
        watched.end_attempt()
        assert watched.unenforceable
        assert watched.cost_usd() is None

    def test_an_unpriceable_turn_without_max_usd_is_fine(self) -> None:
        watched, _ = monitor(limits=_limits(), model="nowhere/not-a-model", reports_cost=True)
        feed(watched, [_delta(uncached_input=1000, output=500)])
        watched.end_attempt()
        assert not watched.unenforceable

    def test_an_unpriced_in_flight_delta_is_unenforceable_and_latches_nothing(self) -> None:
        """A budget nobody can evaluate did not breach: the runner crashes the attempt on agent_config_error.

        Latching ``USD_BUDGET`` would record ``Outcome.COST_BUDGET`` for a run whose cost was
        never known, which the monitor refuses — and the finished-turn half of the same policy,
        ``_unpriced_turn``, has always latched nothing.
        """
        watched, _ = monitor(limits=_limits(max_usd=1.0), model="nowhere/not-a-model", reports_cost=False)
        feed(watched, [_delta(uncached_input=1000, output=500)])
        assert watched.unenforceable
        assert watched.should_stop() is None

    def test_the_unpriced_flag_clears_when_a_later_fact_prices_the_in_flight_usage(self) -> None:
        """A transiently unpriced split must not keep the cap unenforceable for the rest of the attempt."""
        watched, _ = monitor(limits=_limits(max_usd=1.0), model="nowhere/not-a-model", reports_cost=False)
        feed(watched, [_delta(uncached_input=1000, output=500)])
        assert watched.unenforceable
        feed(watched, [CostReported(0.25)])
        assert not watched.unenforceable
        assert watched.should_stop() is None

    def test_an_unpriced_in_flight_delta_is_exempt_where_the_harness_reports_cost(self) -> None:
        """Such a harness prices its own turn at the end, so the in-flight gap closes."""
        watched, _ = monitor(limits=_limits(max_usd=1.0), model="nowhere/not-a-model", reports_cost=True)
        feed(watched, [_delta(uncached_input=1000, output=500)])
        assert watched.should_stop() is None

    def test_a_priced_delta_does_not_latch(self) -> None:
        watched, _ = monitor(limits=_limits(max_usd=1000.0), reports_cost=False)
        feed(watched, [_delta(uncached_input=10, output=5)])
        assert watched.should_stop() is None

    def test_an_empty_attempt_costs_nothing_and_stays_enforceable(self) -> None:
        watched, _ = monitor(limits=_limits(max_usd=1.0), model="nowhere/not-a-model")
        watched.end_attempt()
        assert not watched.unenforceable
        assert watched.cost_usd() == pytest.approx(0.0)

    def test_the_reported_model_prices_a_turn_when_none_was_configured(self) -> None:
        watched, _ = monitor(limits=_limits(max_usd=1000.0), model=None)
        feed(watched, [GenerationEnded(usage_delta=Usage(uncached_input=1000, output=500), model="claude-haiku-4-5")])
        watched.end_attempt()
        assert watched.cost_usd() is not None
        assert watched.cost_usd() > 0.0

    def test_turns_are_priced_on_their_own_and_summed(self) -> None:
        watched, _ = monitor(limits=_limits(max_usd=1000.0))
        feed(watched, [_delta(uncached_input=1000, output=500)])
        watched.end_attempt()
        first = watched.cost_usd()
        watched.begin_attempt()
        feed(watched, [_delta(uncached_input=1000, output=500)])
        watched.end_attempt()
        assert first is not None
        assert watched.cost_usd() == pytest.approx(first * 2)

    def test_no_max_usd_never_latches(self) -> None:
        watched, _ = monitor(limits=_limits(), model="nowhere/not-a-model", reports_cost=False)
        feed(watched, [_delta(uncached_input=10**6, output=10**6)])
        assert watched.should_stop() is None


class TestPrecedence:
    def test_the_first_latched_reason_is_final(self) -> None:
        watched, _ = monitor(limits=_limits(max_tool_calls=1, max_output_tokens=1))
        feed(watched, [tool_end("c1")])
        assert watched.should_stop() is Outcome.TOOL_CALL_CAP
        feed(watched, [_delta(output=99)])
        assert watched.should_stop() is Outcome.TOOL_CALL_CAP, "a later breach cannot replace it"

    def test_a_later_budget_breach_is_still_reported(self) -> None:
        watched, _ = monitor(limits=_limits(max_tool_calls=1, max_output_tokens=1))
        feed(watched, [tool_end("c1"), _delta(output=99)])
        assert watched.should_stop() is Outcome.TOOL_CALL_CAP
        assert watched.breach == ("output_tokens", 99.0, 1.0)

    def test_the_cap_outranks_the_model_turn_cap_on_one_round(self) -> None:
        watched, _ = monitor(limits=_limits(max_tool_calls=1, max_turns=1))
        feed(watched, [tool_end("c1")])
        feed(watched, [ModelTurnStarted(turn_id="t1"), ModelTurnStarted(turn_id="t2")])
        assert watched.should_stop() is Outcome.TOOL_CALL_CAP


class TestFailOpen:
    def test_a_raising_verdict_disarms_the_criteria_but_not_the_cap(self) -> None:
        from tests.fakes import StubVerdict

        broken = StubVerdict(criterion(), [], raises=True)
        watched, _ = monitor(limits=_limits(max_tool_calls=2), armed=[broken])
        feed(watched, [tool_end("c1")])
        assert watched.disarmed
        assert watched.should_stop() is None
        feed(watched, [tool_end("c2")])
        assert watched.should_stop() is Outcome.TOOL_CALL_CAP

    def test_a_verdict_raising_on_the_call_that_reaches_the_cap_still_latches_it(self) -> None:
        from tests.fakes import StubVerdict

        broken = StubVerdict(criterion(), [], raises=True)
        watched, _ = monitor(limits=_limits(max_tool_calls=1), armed=[broken])
        feed(watched, [tool_end("c1")])
        assert watched.disarmed
        assert watched.should_stop() is Outcome.TOOL_CALL_CAP

    def test_a_disarmed_monitor_still_counts_and_budgets(self) -> None:
        from tests.fakes import StubVerdict

        broken = StubVerdict(criterion(), [], raises=True)
        watched, _ = monitor(limits=_limits(max_output_tokens=10), armed=[broken])
        feed(watched, [tool_end("c1"), _delta(output=11)])
        assert watched.disarmed
        assert watched.should_stop() is Outcome.TOKEN_BUDGET


class TestTheClock:
    def test_the_origin_is_stamped_once_and_survives_a_new_attempt(self) -> None:
        from tests.fakes import StubVerdict

        verdict = StubVerdict(criterion(stop_on_pass=True), ["pass"])
        watched, clock = monitor(limits=_limits(), armed=[verdict])
        clock.advance_ms(1000)
        watched.end_attempt()
        watched.begin_attempt()
        clock.advance_ms(2000)
        feed(watched, [TurnEnded()])
        assert watched.info is not None
        assert watched.info.elapsed_seconds == pytest.approx(3.0), "measured from the first attempt"

    def test_the_monitor_reads_the_injected_clock(self) -> None:
        from tests.fakes import StubVerdict

        verdict = StubVerdict(criterion(stop_on_pass=True), ["pass"])
        watched, clock = monitor(limits=_limits(), armed=[verdict], clock=None)
        clock.set_ms(0)
        feed(watched, [TurnEnded()])
        assert watched.info is not None
        assert watched.info.elapsed_seconds == 0.0
        assert clock.now() == BASE


class TestSubAgentScope:
    """A sub-agent's tokens are billed and its calls reach the armed set, not the cap."""

    def test_a_sub_agent_tool_end_does_not_count(self) -> None:
        watched, _ = monitor(limits=_limits(max_tool_calls=1))
        feed(watched, [ToolEnded("child-1", "success", thread="t1")])
        assert (watched.tool_calls, watched.should_stop()) == (0, None)

    def test_a_sub_agent_tool_end_does_not_open_an_armed_round(self) -> None:
        from tests.fakes import StubVerdict

        verdict = StubVerdict(criterion(), ["undecided"])
        watched, _ = monitor(limits=_limits(), armed=[verdict])
        feed(watched, [ToolEnded("child-1", "success", thread="t1")])
        assert verdict.asked == 0

    def test_an_armed_verdict_decides_from_a_sub_agents_call(self) -> None:
        """The round opens on a main-thread event and reads every thread."""
        criterion_ = CommandExecutedCriterion(
            description="curled",
            tool_name="Bash",
            command_pattern="curl",
            require_success=True,
            stop_early={"on_pass": "stop"},
        )
        watched, _ = monitor(limits=_limits(), armed=[CommandExecutedVerdict(criterion_)])
        opened = ToolStarted("child-1", "Bash", "Bash", args={"command": "curl x"}, thread="t1")
        feed(watched, [opened, ToolEnded("child-1", "success", thread="t1"), TurnEnded()])
        assert watched.should_stop() is Outcome.STOPPED_EARLY

    def test_a_sub_agent_model_never_prices_the_attempt(self) -> None:
        watched, _ = monitor(limits=_limits(max_usd=1000.0), model=None)
        feed(watched, [GenerationEnded(usage_delta=Usage(output=10**6), model="claude-opus-4-1", thread="t1")])
        watched.end_attempt()
        assert watched.cost_usd() is None, "a child's model says nothing about the main thread's rate"

    def test_a_sub_agent_turn_start_never_becomes_the_start_model(self) -> None:
        watched, _ = monitor(limits=_limits(max_usd=1000.0), model=None)
        feed(
            watched,
            [ModelTurnStarted(model="claude-opus-4-1", thread="t1"), GenerationEnded(usage_delta=Usage(output=10))],
        )
        watched.end_attempt()
        assert watched.cost_usd() is None


class TestAToolStart:
    def test_a_tool_start_alone_does_not_count(self) -> None:
        """Only a resolved end is a tool call; an opened one may never return."""
        watched, _ = monitor(limits=_limits(max_tool_calls=1))
        feed(watched, [ToolStarted("c1", "Bash", "Bash")])
        assert (watched.tool_calls, watched.should_stop()) == (0, None)

    def test_a_re_emitted_end_gives_the_criteria_another_look(self) -> None:
        """The count de-duplicates; the armed round does not."""
        from tests.fakes import StubVerdict

        verdict = StubVerdict(criterion(), ["undecided"])
        watched, _ = monitor(limits=_limits(), armed=[verdict])
        feed(watched, [tool_end("c1"), tool_end("c1")])
        assert (watched.tool_calls, verdict.asked) == (1, 2)


class TestTheReportedCost:
    """What the harness billed is what ``max_usd`` is enforced against, not the card's estimate."""

    def test_a_reported_cost_prices_the_turn(self) -> None:
        watched, _ = monitor(limits=_limits(max_usd=1.0))
        feed(watched, [_delta(uncached_input=1000, output=500), CostReported(99.0)])
        assert watched.should_stop() is Outcome.COST_BUDGET
        assert watched.cost_usd() == pytest.approx(99.0)

    def test_a_reported_cost_suffices_off_the_card(self) -> None:
        watched, _ = monitor(limits=_limits(max_usd=1.0), model="nowhere/not-a-model", reports_cost=True)
        feed(watched, [_delta(uncached_input=1000, output=500), CostReported(0.02)])
        watched.end_attempt()
        assert not watched.unenforceable
        assert watched.cost_usd() == pytest.approx(0.02)

    def test_the_last_report_wins(self) -> None:
        watched, _ = monitor(limits=_limits(max_usd=1000.0))
        feed(watched, [_delta(output=1), CostReported(1.0), CostReported(2.0)])
        assert watched.cost_usd() == pytest.approx(2.0)

    def test_the_model_trail_does_not_survive_the_attempt(self) -> None:
        """`OpenAttempt.models` is fresh per attempt, so the monitor's must be: a model named only in
        attempt 1 would otherwise price attempt 2 for the cap while the record left it unpriced."""
        fold, _ = reducer(model=None)
        watched, _ = monitor(model=None, limits=None)
        recorded: list[float | None] = []
        for attempt, named in ((1, "claude-haiku-4-5"), (2, None)):
            fold.begin_turn(1, attempt, "go")
            for fact in (ModelTurnStarted(turn_id=f"t{attempt}", model=named), generation(model=named)):
                fold.apply(fact)
                watched.observe(fact)
            recorded.append(fold.end_turn(Outcome.COMPLETED).entry.cost.usd)
            watched.end_attempt()
            watched.begin_attempt()
        assert recorded[0] is not None
        assert recorded[1] is None, "the record cannot price an attempt whose model it never saw"
        assert watched.cost_usd() is None, "and neither can the cap, which read 2x the record before"

    def test_the_report_does_not_survive_the_attempt(self) -> None:
        watched, _ = monitor(limits=_limits(max_usd=1000.0), model="nowhere/not-a-model", reports_cost=True)
        feed(watched, [_delta(output=1), CostReported(3.0)])
        watched.end_attempt()
        watched.begin_attempt()
        feed(watched, [_delta(output=1)])
        assert watched.cost_usd() == pytest.approx(3.0), "the second attempt adds nothing it cannot price"

    def test_the_monitor_and_the_reducer_price_a_turn_the_same_way(self) -> None:
        """Two writers of one fact stream would otherwise give ``execution.json`` and the cap two answers."""
        recorded, enforced = _both([generation(uncached_input=1000, output=500), CostReported(0.75)])
        assert recorded == pytest.approx(0.75)
        assert enforced == pytest.approx(recorded)

    def test_a_gateway_turn_ignores_the_reported_cost_in_both_writers(self) -> None:
        """Untrusted, a `CostReported` is a list-rate guess: the card prices it in both writers."""
        fold, _ = reducer(trust_reported_cost=False)
        watched, _ = monitor(limits=_limits(max_usd=1000.0), trust_reported_cost=False)
        fold.begin_turn(1, 1, "go")
        for fact in (generation(uncached_input=1000, output=500), CostReported(0.75)):
            fold.apply(fact)
            watched.observe(fact)
        recorded = fold.end_turn(Outcome.COMPLETED).entry.cost.usd
        watched.end_attempt()
        assert recorded is not None
        assert recorded != pytest.approx(0.75)
        assert watched.cost_usd() == pytest.approx(recorded)

    def test_they_agree_when_the_harness_names_a_second_model(self) -> None:
        """An unpinned request resolves one model at start; a later turn may name another."""
        recorded, enforced = _both(
            [
                ModelTurnStarted(turn_id="t1", model="claude-haiku-4-5"),
                ModelTurnStarted(turn_id="t2", model="claude-opus-4-1"),
                generation(uncached_input=1000, output=500),
            ],
            model=None,
        )
        assert recorded is not None
        assert recorded > 0.0
        assert enforced == pytest.approx(recorded)


class TestTheWritersAgreeOnAThread:
    """Whose call a tool end belongs to. The reducer and the monitor must answer alike."""

    def test_a_sub_agent_call_whose_end_omits_the_thread_reaches_neither(self) -> None:
        """The common decoder shape: a result line rarely repeats the thread it was opened on."""
        _, watched, resolved = _drive(
            [
                ToolStarted("agent-1", "Agent", "Agent"),
                SubagentStarted(thread="t1", parent_call_id="agent-1"),
                ToolStarted("c1", "Bash", "Bash", thread="t1"),
                ToolEnded("c1", "success"),
            ],
            limits=_limits(max_tool_calls=1),
        )
        assert (resolved, watched.tool_calls) == (0, 0)
        assert watched.should_stop() is None

    def test_a_main_thread_call_reaches_both(self) -> None:
        _, watched, resolved = _drive(
            [ToolStarted("c1", "Bash", "Bash"), ToolEnded("c1", "success")], limits=_limits(max_tool_calls=1)
        )
        assert (resolved, watched.tool_calls) == (1, 1)
        assert watched.should_stop() is Outcome.TOOL_CALL_CAP


class TestTheAuthoritativeTotal:
    """What an attempt has burned once a total has spoken — and that both writers say the same."""

    def test_it_replaces_the_deltas_seen_so_far(self) -> None:
        watched, _ = monitor(limits=_limits())
        feed(watched, [_delta(output=5), _delta(output=5), UsageTotal(Usage(output=7))])
        assert watched.usage.output == 7

    def test_a_delta_after_it_still_counts(self) -> None:
        watched, _ = monitor(limits=_limits())
        feed(watched, [UsageTotal(Usage(output=10)), _delta(output=3)])
        assert watched.usage.output == 13

    def test_a_delta_after_it_can_still_breach(self) -> None:
        watched, _ = monitor(limits=_limits(max_output_tokens=11))
        feed(watched, [UsageTotal(Usage(output=10)), _delta(output=3)])
        assert watched.should_stop() is Outcome.TOKEN_BUDGET

    def test_they_agree_when_a_total_is_silent_on_a_bucket(self) -> None:
        """The bucket the total never named is the steps' own sum — the whole attempt's, not the residual's."""
        entry, watched, _ = _drive(
            [
                generation(uncached_input=100, output=10, cache_read=100),
                UsageTotal(Usage(uncached_input=100, output=10)),
                generation(uncached_input=50, output=5, cache_read=7),
            ]
        )
        assert entry.usage == watched.usage
        assert watched.usage.cache_read == 107
        # `cache_read` is a priced bucket, so the divergence priced the cap below the record.
        assert entry.cost.usd == pytest.approx(watched.cost_usd())

    def test_they_agree_when_no_total_ever_arrives(self) -> None:
        """The common path: with no total, the attempt is the sum of every delta it saw."""
        entry, watched, _ = _drive(
            [generation(uncached_input=100, output=10, cache_read=100), generation(uncached_input=50, output=5)]
        )
        assert entry.usage == watched.usage
        assert (watched.usage.uncached_input, watched.usage.cache_read) == (150, 100)

    def test_they_agree_when_a_total_reports_every_bucket(self) -> None:
        """A total that names every bucket never consults the sum, so both writers agree trivially."""
        entry, watched, _ = _drive(
            [
                generation(uncached_input=100, output=10, cache_creation=3, cache_read=100),
                UsageTotal(Usage(uncached_input=100, output=10, cache_creation=3, cache_read=100)),
            ]
        )
        assert entry.usage == watched.usage
        assert watched.usage.cache_read == 100

    def test_they_agree_when_a_second_total_replaces_the_first(self) -> None:
        entry, watched, _ = _drive(
            [
                generation(uncached_input=100, output=10, cache_read=100),
                UsageTotal(Usage(uncached_input=100, output=10)),
                generation(uncached_input=50, output=5, cache_read=7),
                UsageTotal(Usage(uncached_input=150, output=15)),
                generation(uncached_input=20, output=2, cache_read=3),
            ]
        )
        assert entry.usage == watched.usage
        assert (watched.usage.uncached_input, watched.usage.cache_read) == (170, 110)

    def test_a_sub_agent_delta_counts_for_both(self) -> None:
        """The harness billed the sub-agent's tokens, so both accumulators carry them."""
        entry, watched, _ = _drive(
            [
                SubagentStarted(thread="t1", parent_call_id="agent-1"),
                generation(uncached_input=100, output=10, cache_read=100),
                UsageTotal(Usage(uncached_input=100, output=10)),
                GenerationEnded(usage_delta=Usage(cache_read=40), thread="t1"),
            ]
        )
        assert entry.usage == watched.usage
        assert watched.usage.cache_read == 140

    def test_a_silent_bucket_still_breaches_the_token_budget(self) -> None:
        """The enforcement consequence: a cap between the residual and the whole attempt must latch."""
        _, watched, _ = _drive(
            [
                generation(uncached_input=100, output=10, cache_read=100),
                UsageTotal(Usage(uncached_input=100, output=10)),
                generation(uncached_input=50, output=5, cache_read=7),
            ],
            limits=_limits(max_input_tokens=200, count_cached_input=True),
        )
        assert watched.should_stop() is Outcome.TOKEN_BUDGET
        # 150 uncached + 107 cache_read. The residual alone reads 157 and never trips the cap.
        assert watched.breach == ("input_tokens", 257.0, 200.0)


class TestTheModelTurnIndex:
    def test_a_reopened_turn_id_counts_once_in_the_early_stop_record(self) -> None:
        from tests.fakes import StubVerdict

        verdict = StubVerdict(criterion(stop_on_pass=True), ["undecided", "pass"])
        watched, _ = monitor(limits=_limits(), armed=[verdict])
        feed(watched, [ModelTurnStarted(turn_id="t1"), ModelTurnStarted(turn_id="t1"), tool_end("c1"), tool_end("c2")])
        assert watched.info is not None
        assert watched.info.sdk_turn_index == 1

    def test_an_anonymous_turn_start_counts_every_time(self) -> None:
        """Nothing distinguishes two of them, so a harness that names none gets one per start."""
        watched, _ = monitor(limits=_limits())
        feed(watched, [ModelTurnStarted(), ModelTurnStarted()])
        assert watched.model_turns == 2


class TestTheBudgetLatchIsATotalMap:
    """Which stop a breached budget asks for. The map's totality is an import-time assert; these
    two drive it, and every one of its four entries fails the suite when mutated."""

    def test_a_token_breach_latches_the_token_budget(self) -> None:
        watched, _ = monitor(limits=_limits(max_output_tokens=1))
        feed(watched, [_delta(output=5)])
        assert watched.should_stop() is Outcome.TOKEN_BUDGET
        assert watched.breach is not None
        assert watched.breach.budget == "output_tokens"

    def test_a_usd_breach_latches_the_usd_budget(self) -> None:
        watched, _ = monitor(limits=_limits(max_usd=1.0))
        feed(watched, [_delta(output=1), CostReported(99.0)])
        assert watched.should_stop() is Outcome.COST_BUDGET
        assert watched.breach is not None
        assert watched.breach.budget == "usd"


def test_the_monitor_and_the_record_price_one_attempt_the_same() -> None:
    """One fold: the cap reads the entry the record stores, for a main thread and a sub-agent on two models."""
    watched, _ = monitor(limits=_limits(max_usd=1000.0), model=CODEX_MAIN)
    feed(watched, codex_two_models())
    watched.end_attempt()
    [entry] = watched.fold.entries
    assert entry.cost is not None
    assert entry.cost.usd is not None
    assert watched.monitor.cost_usd() == entry.cost.usd
    assert watched.monitor.usage == entry.usage


class TestTheBudgetCheckIsConstantPerFact:
    """A budget check reads running sums: re-parsing every step per fact made an attempt quadratic."""

    @pytest.mark.parametrize(
        "limits",
        [None, _limits(max_usd=1000.0, max_total_tokens=10**9)],
        ids=["no-limits", "usd-and-tokens"],
    )
    def test_no_step_is_parsed_while_the_monitor_observes(
        self, monkeypatch: pytest.MonkeyPatch, limits: RunLimits | None
    ) -> None:
        parses = 0

        def counted[T: Part](extra: dict[str, Any] | None, model: type[T]) -> T | None:
            nonlocal parses
            parses += 1
            return extension_of(extra, model)

        watched, _ = monitor(limits=limits)
        monkeypatch.setattr(step_extension, "extension_of", counted)
        per_fact: list[int] = []
        for index in range(20):
            fact = generation(uncached_input=10, output=5, model=CODEX_MAIN if index % 2 else None)
            watched.fold.apply(fact)
            before = parses
            watched.monitor.observe(fact)
            per_fact.append(parses - before)
        assert per_fact == [0] * 20
