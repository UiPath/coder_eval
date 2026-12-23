"""Shared stamps for the kernel suites: one naive-UTC base, and the CLI-epoch pair."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from typing import Any, Literal

from coder_eval.harness.replay import ScriptedClock
from coder_eval.kernel.facts import (
    CostReported,
    Fact,
    FactBlock,
    GenerationEnded,
    SubagentStarted,
    ToolEnded,
    UsageTotal,
)
from coder_eval.kernel.limits import Breach
from coder_eval.kernel.monitor import TurnMonitor
from coder_eval.kernel.ports import LiveVerdict
from coder_eval.kernel.reducer import Projection, Sink, TurnReducer
from coder_eval.kernel.timing import EPOCH, at_ms
from coder_eval.schema.inputs.criteria.base import LiveSuccessCriterion, StopEarlyPolicy
from coder_eval.schema.inputs.criteria.trajectory import CommandExecutedCriterion
from coder_eval.schema.inputs.harness_contract import HarnessContract, TimingBasis, UsageGranularity
from coder_eval.schema.inputs.limits import RunLimits
from coder_eval.schema.records.common import Outcome, StopOutcome, Usage
from coder_eval.schema.records.execution import EarlyStopInfo
from coder_eval.schema.records.extension import Block, HarnessRef, ObservationStatus, Requested


BASE = datetime(2026, 2, 27, 12, 0, 0)  # noqa: DTZ001 — naive UTC, the one stamp basis
"""The naive-UTC origin every scripted kernel stamp is offset from, like the runner's own."""

EPOCH_MS = 1_800_000_000_000
"""A plausible ``cli_epoch_ms`` stamp: what a harness that reports epoch milliseconds sends."""

EPOCH_BASE = at_ms(EPOCH, EPOCH_MS)
"""``EPOCH_MS`` as the naive-UTC stamp `coder_eval.spi.at_epoch_ms` turns it into.

Derived through the kernel's own seam rather than spelled: a scripted clock that did not share
the basis a decoder converts in is the defect arch#values-records records, and it must not be written
into the fixture a reducer test runs on.
"""


def at(milliseconds: float) -> datetime:
    """``BASE`` moved by ``milliseconds``, through the one timing seam."""
    return at_ms(BASE, milliseconds)


def reducer(
    *,
    basis: TimingBasis = TimingBasis.TURN_CLOCK,
    granularity: UsageGranularity = UsageGranularity.STEP,
    model: str | None = "claude-haiku-4-5",
    kind: str = "pi",
    version: str | None = "1.0.0",
    empty_turn_exempt: bool = False,
    sinks: Sequence[Sink] = (),
    clock: ScriptedClock | None = None,
    trust_reported_cost: bool = True,
    contract: HarnessContract | None = None,
) -> tuple[TurnReducer, ScriptedClock]:
    """A reducer on a clock the test drives, and that clock."""
    driven = clock if clock is not None else ScriptedClock(BASE if basis is TimingBasis.TURN_CLOCK else EPOCH_BASE)
    return (
        TurnReducer(
            harness=HarnessRef(kind=kind, version=version, contract=contract),
            requested=Requested(model=model),
            basis=basis,
            granularity=granularity,
            clock=driven,
            empty_turn_exempt=empty_turn_exempt,
            sinks=sinks,
            trust_reported_cost=trust_reported_cost,
        ),
        driven,
    )


def text_block(text: str, sequence: int = 0) -> FactBlock:
    return FactBlock(Block(kind="text", sequence=sequence), text)


def thinking_block(text: str, sequence: int = 0, signature: str | None = None) -> FactBlock:
    return FactBlock(Block(kind="thinking", sequence=sequence, signature=signature), text)


def tool_block(call_id: str, sequence: int = 1) -> FactBlock:
    return FactBlock(Block(kind="tool_use", sequence=sequence, tool_use_id=call_id), None)


def generation(
    *blocks: FactBlock,
    output: int | None = 5,
    uncached_input: int | None = 10,
    cache_creation: int | None = None,
    cache_read: int | None = None,
    **kwargs: Any,
) -> GenerationEnded:
    """One generation with a complete-enough delta for a ``STEP`` contract."""
    return GenerationEnded(
        blocks=blocks,
        usage_delta=Usage(
            uncached_input=uncached_input, output=output, cache_creation=cache_creation, cache_read=cache_read
        ),
        **kwargs,
    )


CODEX_MAIN, CODEX_SUB = "gpt-5.4", "gpt-5.4-mini"
HAIKU, SONNET = "claude-haiku-4-5-20251001", "claude-sonnet-5"
CLAUDE_SPLIT = {HAIKU: Usage(uncached_input=100, output=50), SONNET: Usage(uncached_input=400, output=200)}


def codex_two_models() -> list[Fact]:
    """A main thread on the requested model, its total, then a sub-agent's generations after it."""
    return [
        generation(uncached_input=1000, output=500),
        UsageTotal(Usage(uncached_input=1200, output=600)),
        SubagentStarted(thread="t1", parent_call_id="call-1"),
        generation(uncached_input=2000, output=1000, model=CODEX_SUB, thread="t1"),
    ]


def claude_two_models() -> list[Fact]:
    """A Haiku main thread and the result line's ``modelUsage`` split, with its own costs."""
    return [
        generation(uncached_input=100, output=50, model=HAIKU),
        UsageTotal(Usage(uncached_input=500, output=250), by_model=CLAUDE_SPLIT),
        CostReported(0.09, by_model={HAIKU: 0.02, SONNET: 0.07}),
    ]


class Recorder:
    """A sink that keeps every projection it is told about."""

    def __init__(self) -> None:
        self.projections: list[Projection] = []

    def on_projection(self, projection: Projection) -> None:
        self.projections.append(projection)


class RaisingSink:
    """A sink that always raises, to prove a bad sink cannot break a turn (ruff BLE001)."""

    def on_projection(self, projection: Projection) -> None:
        raise RuntimeError("this sink is broken")


_CONTINUE: Literal["continue"] = "continue"
"""``StopEarlyPolicy.on_pass``'s default: a live pass latches and the run goes on."""

_STOP_ON_PASS: Literal["stop"] = "stop"  # noqa: S105 — a policy value, not a credential
"""``on_pass: stop``: a live pass ends the run, subject to the weighted floor."""


def criterion(
    *,
    description: str = "ran ls",
    weight: float = 1.0,
    stop_on_pass: bool = False,
    decide_within: int | None = None,
    armed: bool = True,
    max_count: int | None = None,
) -> LiveSuccessCriterion:
    """One armed ``command_executed`` criterion. ``max_count`` is what makes it live-failable."""
    on_pass: Literal["stop", "continue"] = _STOP_ON_PASS if stop_on_pass else _CONTINUE
    policy = StopEarlyPolicy(on_pass=on_pass, decide_within=decide_within) if armed else None
    return CommandExecutedCriterion(
        description=description,
        command_pattern="ls",
        weight=weight,
        max_count=max_count,
        require_success=True,
        stop_early=policy,
    )


SUB_AGENT = "t1"
"""The sub-agent thread every monitor fold registers, so a test can file a fact under it."""


class Watched:
    """A monitor over its own reducer: each fact folds into the reducer first, as the runner feeds them."""

    def __init__(self, fold: TurnReducer, watched: TurnMonitor) -> None:
        self.fold = fold
        self.monitor = watched
        self._attempt = 1

    def observe(self, fact: Fact) -> None:
        self.fold.apply(fact)
        self.monitor.observe(fact)

    def begin_attempt(self) -> None:
        if not self.fold.turn_open:
            self._attempt += 1
            _open(self.fold, self._attempt)
        self.monitor.begin_attempt()

    def end_attempt(self) -> None:
        if self.fold.turn_open:
            self.fold.end_turn(Outcome.COMPLETED)
        self.monitor.end_attempt()

    def should_stop(self) -> StopOutcome | None:
        return self.monitor.should_stop()

    def cost_usd(self) -> float | None:
        return self.monitor.cost_usd()

    @property
    def usage(self) -> Usage:
        return self.monitor.usage

    @property
    def tool_calls(self) -> int:
        return self.monitor.tool_calls

    @property
    def model_turns(self) -> int:
        return self.monitor.model_turns

    @property
    def breach(self) -> Breach | None:
        return self.monitor.breach

    @property
    def info(self) -> EarlyStopInfo | None:
        return self.monitor.info

    @property
    def unenforceable(self) -> bool:
        return self.monitor.unenforceable

    @property
    def armed(self) -> bool:
        return self.monitor.armed

    @property
    def disarmed(self) -> bool:
        return self.monitor.disarmed


def _open(fold: TurnReducer, attempt: int) -> None:
    fold.begin_turn(1, attempt, "go")
    fold.apply(SubagentStarted(thread=SUB_AGENT, parent_call_id=f"spawn-{SUB_AGENT}"))


def monitor(
    *,
    limits: RunLimits | None = None,
    armed: Sequence[LiveVerdict] = (),
    fold: TurnReducer | None = None,
    model: str | None = "claude-haiku-4-5",
    reports_cost: bool = False,
    gate_threshold: float = 1.0,
    clock: ScriptedClock | None = None,
    trust_reported_cost: bool = True,
) -> tuple[Watched, ScriptedClock]:
    """A monitor on a clock the test drives, and that clock.

    ``fold`` is a reducer the test has opened itself; without one the monitor gets its own, with
    attempt 1 open and the sub-agent thread registered.
    """
    driven = clock if clock is not None else ScriptedClock(BASE)
    if fold is None:
        fold, _ = reducer(
            granularity=UsageGranularity.TURN, model=model, clock=driven, trust_reported_cost=trust_reported_cost
        )
        _open(fold, 1)
    watched = TurnMonitor(
        limits=limits,
        armed=armed,
        reducer=fold,
        reports_cost=reports_cost,
        clock=driven,
        gate_threshold=gate_threshold,
    )
    watched.begin_attempt()
    return Watched(fold, watched), driven


def feed(watched: Watched, facts: Sequence[Fact]) -> None:
    for fact in facts:
        watched.observe(fact)


def tool_end(call_id: str, status: ObservationStatus = "success") -> ToolEnded:
    return ToolEnded(call_id, status)
