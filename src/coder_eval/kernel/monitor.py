"""The run's one ``should_stop`` answerer: the armed criteria, the caps and the budgets (arch#turnmonitor).

One monitor per replicate. The runner hands it every fact the reducer has already folded, polls
``should_stop()`` at its own safe boundaries, and afterwards reads ``breach``, ``unenforceable``
and ``info``. Usage and cost are read from that reducer, so the cap and the record cannot differ.
Nothing here raises: a failure to observe or to evaluate disarms the criteria and the run
degrades to a full run, while the caps and the budgets read counters and never disarm.

`ArmedSet` asks each armed `LiveVerdict` on a resolved main-thread tool end and on the turn end,
over the reducer's ``snapshot()``, so the kernel depends on no criterion implementation.

Precedence: ``STOPPED_EARLY``, ``TOOL_CALL_CAP``, ``MODEL_TURN_CAP``, ``TOKEN_BUDGET``,
``COST_BUDGET`` — and the first stop latched is final.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import get_args

from coder_eval.kernel.facts import (
    CostReported,
    Fact,
    GenerationEnded,
    ModelTurnStarted,
    ToolEnded,
    TurnEnded,
    UsageTotal,
)
from coder_eval.kernel.limits import Breach, budget_breach
from coder_eval.kernel.ports import LiveVerdict, Verdict
from coder_eval.kernel.reducer import TurnReducer
from coder_eval.kernel.timing import Clock, elapsed_ms
from coder_eval.schema.inputs.criteria.base import LivePolarity, LiveSuccessCriterion
from coder_eval.schema.inputs.limits import DEFAULT_STOP_EARLY_GATE_THRESHOLD, RunLimits
from coder_eval.schema.records.atif import Trajectory
from coder_eval.schema.records.common import (
    BudgetOutcome,
    Cost,
    Outcome,
    StopOutcome,
    Usage,
    reports_tokens,
    seconds,
    sum_usage,
)
from coder_eval.schema.records.execution import BudgetName, EarlyStopInfo, EarlyStopReason


logger = logging.getLogger(__name__)

_DISARMED = "armed criteria disarmed, run degrades to a full run"

_STOP_FOR_BUDGET: dict[BudgetName, BudgetOutcome] = {
    "input_tokens": Outcome.TOKEN_BUDGET,
    "output_tokens": Outcome.TOKEN_BUDGET,
    "total_tokens": Outcome.TOKEN_BUDGET,
    "usd": Outcome.COST_BUDGET,
}
"""Which stop a breached budget asks for. Total over :class:`BudgetName` at import."""

assert set(_STOP_FOR_BUDGET) == set(get_args(BudgetName)), "Missing stop outcome for a BudgetName"  # noqa: S101 — totality, checked at import


@dataclass(frozen=True, slots=True)
class Fired:
    """An armed criterion decided the run, and which one it was."""

    reason: EarlyStopReason
    criterion: LiveSuccessCriterion


class ArmedSet:
    """The criteria a run armed, their latched verdicts, and the two bounds that gate a stop.

    The ceiling is the best the weighted gate could still reach; a fail-stop fires only once it
    cannot reach the threshold. The floor is the worst the ``on_pass: stop`` subset could
    still score; a pass-stop fires once it already meets the threshold.
    """

    def __init__(self, verdicts: Sequence[LiveVerdict], *, gate_threshold: float) -> None:
        self._verdicts = list(verdicts)
        self._criteria = [verdict.criterion for verdict in self._verdicts]
        self._gate_threshold = gate_threshold
        self._weight = sum(criterion.weight for criterion in self._criteria)
        self._decidable: list[frozenset[LivePolarity]] = [
            criterion.live_decidable_polarities() for criterion in self._criteria
        ]
        blocks = []
        for criterion in self._criteria:
            if criterion.stop_early is None:
                raise ValueError(f"criterion {criterion.type!r} was armed without a stop_early block")
            blocks.append(criterion.stop_early)
        # A trigger whose polarity this instance cannot decide is inert by design: one
        # dataset-fanned line serves a positive row and a distractor row alike.
        self._pass_trigger = [criterion.can_pass_stop for criterion in self._criteria]
        self._fail_trigger = ["fail" in polarity for polarity in self._decidable]
        self._budget: list[int | None] = [
            block.decide_within if "pass" in polarity else None
            for block, polarity in zip(blocks, self._decidable, strict=True)
        ]
        inert = not any(self._pass_trigger) and not any(self._fail_trigger) and all(b is None for b in self._budget)
        if self._verdicts and inert:
            logger.warning("all armed stop triggers are inert for this row; the run cannot stop early")
        self._latched: list[Verdict] = ["undecided"] * len(self._verdicts)
        self._budget_expired = [False] * len(self._verdicts)
        self._previous: list[Verdict] = ["undecided"] * len(self._verdicts)

    @property
    def armed(self) -> bool:
        return bool(self._verdicts)

    @property
    def weight(self) -> float:
        return self._weight

    @property
    def armed_criteria(self) -> list[str]:
        """``"type: description"`` per armed criterion, as the record lists them."""
        return [f"{criterion.type}: {criterion.description}" for criterion in self._criteria]

    def evaluate(self, trajectory: Trajectory, *, tool_call_index: int) -> Fired | None:
        """One round: collect the verdicts, then ask both bounds. ``None`` when nothing fires."""
        if not self._verdicts:
            return None
        verdicts = self._collect(trajectory, tool_call_index)
        fired = self._fail_stop(verdicts) or self._pass_stop(verdicts)
        if fired is None:
            self._previous = verdicts
        return fired

    def _collect(self, trajectory: Trajectory, tool_call_index: int) -> list[Verdict]:
        """This round's effective verdicts, latching each one the moment it decides.

        A latched verdict is returned as-is: the protocol promises monotonicity, so re-asking is
        pure waste. A still-undecided criterion whose ``decide_within`` budget has run out
        becomes an effective ``fail``, marked so the reason can say which kind it was.
        """
        out: list[Verdict] = []
        for index, verdict in enumerate(self._verdicts):
            if self._latched[index] != "undecided":
                out.append(self._latched[index])
                continue
            try:
                answer = verdict.decide(trajectory)
            except Exception:
                logger.exception("early-stop decide() raised for criterion %r", self._criteria[index].type)
                raise
            budget = self._budget[index]
            expired = answer == "undecided" and budget is not None and tool_call_index >= budget
            if expired:
                answer = "fail"
            if answer != "undecided":
                self._latched[index] = answer
                self._budget_expired[index] = expired
            out.append(answer)
        return out

    def _fail_stop(self, verdicts: list[Verdict]) -> Fired | None:
        """A definitive fail ends the run once the ceiling cannot reach the threshold.

        Held while any pass-capable criterion is still undecided: recall is not traded. A native
        live-fail beats a budget-driven one, so reordering ``success_criteria`` cannot flip the
        recorded reason when both resolve on the same round.
        """
        if any(
            answer == "undecided" and "pass" in polarity
            for answer, polarity in zip(verdicts, self._decidable, strict=True)
        ):
            return None
        native = [
            index
            for index, answer in enumerate(verdicts)
            if answer == "fail" and self._fail_trigger[index] and not self._budget_drove(index)
        ]
        timed_out = [index for index, answer in enumerate(verdicts) if answer == "fail" and self._budget_drove(index)]
        candidate = native[0] if native else (timed_out[0] if timed_out else None)
        if candidate is None or self._ceiling(verdicts) >= self._gate_threshold:
            return None
        reason: EarlyStopReason = "criterion_failed" if native else "decision_budget_exceeded"
        return Fired(reason=reason, criterion=self._criteria[candidate])

    def _pass_stop(self, verdicts: list[Verdict]) -> Fired | None:
        """The ``on_pass: stop`` subset's floor already meets the threshold.

        Held while a pass-capable criterion OUTSIDE the subset is undecided: cutting there would
        freeze a sibling's expected signal out of the run. Distractors are excluded from both
        sides of the fraction.
        """
        subset = [index for index, armed in enumerate(self._pass_trigger) if armed]
        if any(
            answer == "undecided" and "pass" in polarity and not armed
            for answer, polarity, armed in zip(verdicts, self._decidable, self._pass_trigger, strict=True)
        ):
            return None
        floor = self._floor(verdicts, subset)
        if floor is None or floor < self._gate_threshold:
            return None
        deciding = self._criteria[subset[-1]]
        for index in subset:
            if verdicts[index] != self._previous[index]:
                deciding = self._criteria[index]
        return Fired(reason="criterion_passed", criterion=deciding)

    def _ceiling(self, verdicts: list[Verdict]) -> float:
        """The best the weighted gate could still reach: every non-failed criterion credited whole.

        An armed set of zero total weight fails closed, as the final gate does for the same case.
        """
        if self._weight <= 0.0:
            return 0.0
        kept = sum(
            criterion.weight for criterion, answer in zip(self._criteria, verdicts, strict=True) if answer != "fail"
        )
        return kept / self._weight

    def _floor(self, verdicts: list[Verdict], indices: list[int]) -> float | None:
        """The worst this subset could still score: only an already-passed criterion counts.

        ``None`` when the subset weighs nothing — there is no bound to state, not a bound of zero.
        """
        weight = sum(self._criteria[index].weight for index in indices)
        if weight <= 0.0:
            return None
        return sum(self._criteria[index].weight for index in indices if verdicts[index] == "pass") / weight

    def _budget_drove(self, index: int) -> bool:
        """Whether this fail came from the timeout rather than from a native live-fail.

        Every decided verdict latches in ``_collect``, so the latch is the whole answer.
        """
        return self._budget_expired[index]


class TurnMonitor:
    """Observes facts, counts what the caps and budgets read, and latches the first stop."""

    def __init__(
        self,
        *,
        limits: RunLimits | None,
        armed: Sequence[LiveVerdict],
        reducer: TurnReducer,
        reports_cost: bool,
        clock: Clock,
        gate_threshold: float = DEFAULT_STOP_EARLY_GATE_THRESHOLD,
    ) -> None:
        self._limits = limits
        self._reducer = reducer
        self._reports_cost = reports_cost
        self._clock = clock
        self._set = ArmedSet(armed, gate_threshold=gate_threshold)
        self._gate_threshold = gate_threshold
        self._origin: datetime | None = None
        self._turn_ids: set[str] = set()
        self._resolved: set[str] = set()
        self._tool_calls = 0
        self._model_turns = 0
        self._committed = 0
        self._unpriced_in_flight = False
        self._unenforceable_kept = False
        self._breach: Breach | None = None
        self._latched_stop: StopOutcome | None = None
        self._info: EarlyStopInfo | None = None
        self._disarmed = False

    def begin_attempt(self) -> None:
        """Open one attempt: its turn ids and resolved calls reset, the origin does not.

        The elapsed time an early stop records is measured from the FIRST attempt, because that
        is when the run started paying. The attempt's usage is the reducer's open attempt.
        """
        if self._origin is None:
            self._origin = self._clock.now()
        self._turn_ids = set()
        # Per attempt, like the turn ids: a harness that numbers its calls from one each turn
        # makes a new call with an id the last attempt already used.
        self._resolved = set()
        self._unenforceable_kept = False

    def keep_unenforceable(self) -> None:
        """The runner killed on the unenforceable cap: the cap stays unenforceable until the next attempt, so a
        fact that prices the spend later does not undo the kill's record."""
        self._unenforceable_kept = True

    def observe(self, fact: Fact) -> None:
        """Fold one fact the reducer has already applied.

        An exception disarms the armed criteria and is logged; it never stops the counters, and
        it never reaches the runner.
        """
        try:
            self._observe(fact)
        except Exception:
            self._disarmed = True
            logger.exception("turn monitor fact handling raised; %s", _DISARMED)

    def end_attempt(self) -> None:
        """Commit every attempt the reducer has closed, and re-check the budgets.

        Called after the reducer's ``end_turn``. Only a committed attempt can make the cost cap
        unenforceable, so the attempt that just closed keeps the kind it recorded.
        """
        self._committed = len(self._reducer.entries)
        self._evaluate_budgets()

    def should_stop(self) -> StopOutcome | None:
        """The cooperative poll the runner makes at each safe boundary."""
        return self._latched_stop

    @property
    def info(self) -> EarlyStopInfo | None:
        """The early-stop record; set only when the latched stop is ``STOPPED_EARLY``."""
        return self._info

    @property
    def breach(self) -> Breach | None:
        """The budget the run is over, with the figures from the moment it latched."""
        return self._breach if self._breach is not None else self._current_breach(self._usd_open_cost())

    @property
    def unenforceable(self) -> bool:
        """``max_usd`` is set and some spend has no price, so the cap cannot be honoured.

        The runner kills the attempt at the first poll that reads it, and ends it ``CRASHED``
        with kind ``AGENT_CONFIG_ERROR``, not a decoded kind: the kill makes the child write interrupt
        lines that a decoder can read as a retryable crash. It is never a skip: a run that silently
        ignored its cost cap would spend without saying so. A kill on it keeps it until the next
        `begin_attempt`.
        """
        if self._limits is None or self._limits.max_usd is None:
            return False
        return self._unenforceable_kept or self._unpriced_turn() or self._unpriced_in_flight

    @property
    def armed(self) -> bool:
        return self._set.armed

    @property
    def disarmed(self) -> bool:
        return self._disarmed

    @property
    def tool_calls(self) -> int:
        """Resolved main-thread tool calls across the whole replicate, cumulative.

        Distinct within an attempt: a re-emitted end is the same call. Across attempts an id
        says nothing, because a harness may number its calls from one again.
        """
        return self._tool_calls

    @property
    def model_turns(self) -> int:
        """Main-thread model turns started across the replicate, each turn id once per attempt."""
        return self._model_turns

    @property
    def usage(self) -> Usage:
        """Every closed attempt's usage, plus the attempt in flight, as the reducer folds them.

        A ``UsageTotal`` counts the moment it is folded, not at ``end_attempt``: a budget that
        waited would let a turn finish over its cap before anybody looked.
        """
        return sum_usage(*(entry.usage for entry in self._reducer.entries), self._reducer.open_usage)

    def cost_usd(self) -> float | None:
        """Cumulative USD, or ``None`` once a committed attempt could not be priced at all."""
        return self._cost_usd(self._reducer.open_cost())

    def _cost_usd(self, open_cost: Cost | None) -> float | None:
        if self._unpriced_turn():
            return None
        closed = sum((entry.cost.usd or 0.0) for entry in self._reducer.entries if entry.cost is not None)
        return closed + ((open_cost.usd if open_cost is not None else None) or 0.0)

    def _usd_open_cost(self) -> Cost | None:
        """The open attempt's cost, priced only when ``max_usd`` will read it."""
        if self._limits is None or self._limits.max_usd is None:
            return None
        return self._reducer.open_cost()

    def _unpriced_turn(self) -> bool:
        """A committed attempt burned tokens that nothing could price."""
        return any(
            (entry.cost is None or entry.cost.usd is None) and reports_tokens(entry.usage)
            for entry in self._reducer.entries[: self._committed]
        )

    def _observe(self, fact: Fact) -> None:
        """Count what this fact moves, then re-check whatever it could have tripped.

        A sub-agent's tokens count toward the budgets — the harness billed them. Its model prices
        nothing and its calls do not count toward the cap: the reducer files a call
        under the thread it opened on. An armed verdict reads every thread's calls from
        the snapshot.
        """
        match fact:
            case ModelTurnStarted(thread=None):
                if fact.turn_id is None or fact.turn_id not in self._turn_ids:
                    if fact.turn_id is not None:
                        self._turn_ids.add(fact.turn_id)
                    self._model_turns += 1
                    self._evaluate_model_turn_cap()
            case GenerationEnded() | UsageTotal() | CostReported():
                self._evaluate_budgets()
            case ToolEnded() if fact.status != "unknown" and self._reducer.call_thread(fact.call_id) is None:
                # A set, so a re-emitted end does not count twice — but it still gives the armed
                # criteria another look, as 0.12.7's every-resolved-end round did.
                if fact.call_id not in self._resolved:
                    self._resolved.add(fact.call_id)
                    self._tool_calls += 1
                self._evaluate_armed()
                self._evaluate_tool_call_cap()
            case TurnEnded():
                self._evaluate_armed()
            case _:
                return

    def _evaluate_budgets(self) -> None:
        if self._latched_stop is not None or self._limits is None:
            return
        open_cost = self._usd_open_cost()
        found = self._current_breach(open_cost)
        if found is None:
            self._evaluate_in_flight_priceable(open_cost)
            return
        self._breach = found
        logger.info("%s budget reached: %g > %g", found.budget, found.actual, found.limit)
        self._latch(_STOP_FOR_BUDGET[found.budget])

    def _current_breach(self, open_cost: Cost | None) -> Breach | None:
        if self._limits is None:
            return None
        cost_usd = self._cost_usd(open_cost) if self._limits.max_usd is not None else None
        return budget_breach(self._limits, self.usage, cost_usd)

    def _evaluate_in_flight_priceable(self, open_cost: Cost | None) -> None:
        """A harness that reports no cost must have its in-flight usage priceable, or the cap is blind.

        It raises ``unenforceable`` and latches nothing. A ``max_usd`` nobody can evaluate did not
        breach, and latching ``Outcome.COST_BUDGET`` would record that outcome for a run whose
        cost was never known. The runner kills on ``unenforceable`` at once and ends the attempt
        ``CRASHED`` with kind ``AGENT_CONFIG_ERROR``. The finished-turn half of the same policy,
        ``_unpriced_turn``, already says so this way. The flag follows each evaluation, so a later
        fact that makes the in-flight usage priceable clears it; a kill the runner already made keeps
        it (`keep_unenforceable`).
        """
        if self._limits is None or self._limits.max_usd is None or self._reports_cost:
            return
        unpriced = reports_tokens(self._reducer.open_usage) and (open_cost is None or open_cost.usd is None)
        if unpriced and not self._unpriced_in_flight:
            logger.error("the usd budget cannot be enforced: the in-flight usage has no price")
        self._unpriced_in_flight = unpriced

    def _evaluate_tool_call_cap(self) -> None:
        cap = self._limits.max_tool_calls if self._limits is not None else None
        if cap is not None and self.tool_calls >= cap:
            if self._latched_stop is None:
                logger.info("tool-call cap reached: %d resolved calls (cap %d)", self.tool_calls, cap)
            self._latch(Outcome.TOOL_CALL_CAP)

    def _evaluate_model_turn_cap(self) -> None:
        cap = self._limits.max_turns if self._limits is not None else None
        if cap is not None and self._model_turns > cap:
            if self._latched_stop is None:
                logger.info("model-turn cap reached: turn %d started (cap %d)", self._model_turns, cap)
            self._latch(Outcome.MODEL_TURN_CAP)

    def _evaluate_armed(self) -> None:
        if not self._set.armed or self._disarmed or self._latched_stop is not None:
            return
        try:
            fired = self._set.evaluate(self._reducer.snapshot(), tool_call_index=self.tool_calls)
        except Exception:
            self._disarmed = True
            logger.exception("early-stop evaluation raised; %s", _DISARMED)
            return
        if fired is not None:
            self._fire(fired)

    def _fire(self, fired: Fired) -> None:
        cap = self._limits.max_tool_calls if self._limits is not None else None
        self._info = EarlyStopInfo(
            reason=fired.reason,
            deciding_criterion_type=fired.criterion.type,
            deciding_criterion_description=fired.criterion.description,
            armed_criteria=self._set.armed_criteria,
            sdk_turn_index=self._model_turns,
            tool_call_index=self.tool_calls,
            elapsed_seconds=self._elapsed_seconds(),
            tool_calls_remaining_at_stop=None if cap is None else max(cap - self.tool_calls, 0),
            gate_threshold=self._gate_threshold,
        )
        self._latch(Outcome.STOPPED_EARLY)
        logger.info(
            "early-stop fired: reason=%s deciding=%s model_turn=%d tool_call=%d",
            fired.reason,
            fired.criterion.type,
            self._model_turns,
            self.tool_calls,
        )

    def _elapsed_seconds(self) -> float:
        """Wall clock from the first attempt, through the injected clock rather than a counter."""
        if self._origin is None:
            return 0.0
        return max(seconds(elapsed_ms(self._origin, self._clock.now())) or 0.0, 0.0)

    def _latch(self, outcome: StopOutcome) -> None:
        if self._latched_stop is None:
            self._latched_stop = outcome
