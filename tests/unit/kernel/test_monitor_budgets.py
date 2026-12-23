"""One budget test per bucket flag, driven through the monitor rather than the arithmetic.

``test_limits.py`` pins ``budget_breach``; these pin that the monitor's own usage reaches it, so
a flag cannot be honoured in one place and dropped in the other.
"""

from __future__ import annotations

from typing import get_args

import pytest

from coder_eval.kernel.facts import CostReported, Fact, GenerationEnded, UsageTotal
from coder_eval.kernel.pricing import calculate_cost
from coder_eval.schema.inputs.limits import RunLimits
from coder_eval.schema.records.common import BudgetOutcome, Outcome, StopOutcome, Usage
from coder_eval.schema.records.execution import BudgetName
from tests.unit.kernel.conftest import (
    CODEX_MAIN,
    CODEX_SUB,
    HAIKU,
    claude_two_models,
    codex_two_models,
    feed,
    generation,
    monitor,
    reducer,
)


def _limits(**overrides: object) -> RunLimits:
    return RunLimits(**overrides)  # type: ignore[arg-type]


def _stops(limits: RunLimits, usage: Usage) -> StopOutcome | None:
    watched, _ = monitor(limits=limits)
    feed(watched, [GenerationEnded(usage_delta=usage)])
    return watched.should_stop()


@pytest.mark.parametrize("counted", [True, False], ids=["counted", "not-counted"])
def test_count_cached_input_decides_whether_a_cache_read_breaches(counted: bool) -> None:
    limits = _limits(max_input_tokens=100, count_cached_input=counted)
    usage = Usage(uncached_input=60, cache_read=50)
    assert (_stops(limits, usage) is Outcome.TOKEN_BUDGET) is counted


@pytest.mark.parametrize("counted", [True, False], ids=["counted", "not-counted"])
def test_count_cache_creation_decides_whether_a_cache_write_breaches(counted: bool) -> None:
    limits = _limits(max_input_tokens=100, count_cache_creation=counted)
    usage = Usage(uncached_input=60, cache_creation=50)
    assert (_stops(limits, usage) is Outcome.TOKEN_BUDGET) is counted


def test_both_flags_off_is_the_default() -> None:
    """A cache-heavy run does not breach an input cap unless the task asked for it."""
    limits = _limits(max_input_tokens=100)
    assert not limits.count_cached_input
    assert not limits.count_cache_creation
    assert _stops(limits, Usage(uncached_input=10, cache_read=10**6, cache_creation=10**6)) is None


def test_a_flagged_cache_bucket_reaches_the_total_cap_too() -> None:
    limits = _limits(max_total_tokens=100, count_cached_input=True)
    assert _stops(limits, Usage(uncached_input=10, output=10, cache_read=100)) is Outcome.TOKEN_BUDGET


def test_the_output_cap_ignores_both_flags() -> None:
    limits = _limits(max_output_tokens=100, count_cached_input=True, count_cache_creation=True)
    assert _stops(limits, Usage(output=50, cache_read=10**6, cache_creation=10**6)) is None


def _card(model: str, uncached_input: int, output: int) -> float:
    cost = calculate_cost(model, uncached_input, output)
    assert cost is not None
    return cost


def test_a_cap_between_the_per_model_and_the_single_rate_price_does_not_latch() -> None:
    """A Codex sub-agent on a cheaper model counts at its own rate, in flight and at the end."""
    per_model = _card(CODEX_MAIN, 1200, 600) + _card(CODEX_SUB, 2000, 1000)
    single_rate = _card(CODEX_MAIN, 3200, 1600)
    limit = (per_model + single_rate) / 2
    assert per_model < limit < single_rate
    watched, _ = monitor(limits=_limits(max_usd=limit), model=CODEX_MAIN)
    feed(watched, codex_two_models())
    watched.end_attempt()
    assert watched.should_stop() is None
    assert watched.cost_usd() == pytest.approx(per_model)


@pytest.mark.parametrize(
    ("facts", "model", "trust"),
    [
        (codex_two_models(), CODEX_MAIN, True),
        (claude_two_models(), HAIKU, True),
        (claude_two_models(), HAIKU, False),
    ],
    ids=["codex", "claude", "claude-gateway"],
)
def test_the_monitor_and_the_reducer_price_one_attempt_alike(facts: list[Fact], model: str, trust: bool) -> None:
    watched, _ = monitor(model=model, trust_reported_cost=trust)
    fold, _ = reducer(model=model, trust_reported_cost=trust)
    fold.begin_turn(1, 1, "go")
    for fact in facts:
        fold.apply(fact)
        watched.observe(fact)
    watched.end_attempt()
    entry = fold.end_turn(Outcome.COMPLETED).entry
    assert entry.by_model is not None
    assert entry.cost is not None
    assert watched.cost_usd() == pytest.approx(entry.cost.usd)


def test_a_split_does_not_leak_into_the_next_attempt() -> None:
    watched, _ = monitor(model=HAIKU)
    fold, _ = reducer(model=HAIKU)
    costs = []
    for attempt, facts in enumerate(
        [claude_two_models(), [generation(uncached_input=300, output=100, model=HAIKU)]], 1
    ):
        watched.begin_attempt()
        fold.begin_turn(1, attempt, "go")
        for fact in facts:
            fold.apply(fact)
            watched.observe(fact)
        watched.end_attempt()
        entry_cost = fold.end_turn(Outcome.COMPLETED).entry.cost
        assert entry_cost is not None
        assert entry_cost.usd is not None
        costs.append(entry_cost.usd)
    assert watched.cost_usd() == pytest.approx(sum(costs))


def test_a_split_model_nothing_prices_makes_max_usd_unenforceable() -> None:
    split = {"nowhere/a": Usage(uncached_input=10, output=5), HAIKU: Usage(uncached_input=10, output=5)}
    watched, _ = monitor(limits=_limits(max_usd=1.0), model="nowhere/b")
    feed(watched, [UsageTotal(Usage(uncached_input=20, output=10), by_model=split)])
    watched.end_attempt()
    assert watched.unenforceable
    assert watched.cost_usd() is None


def test_an_unpriceable_generation_in_flight_is_unenforceable_and_latches_no_stop() -> None:
    """The runner kills on `unenforceable` itself; the monitor latches no `USD_BUDGET`."""
    watched, _ = monitor(limits=_limits(max_usd=1.0), model="nowhere/b")
    feed(watched, [GenerationEnded(usage_delta=Usage(uncached_input=10, output=5))])
    assert watched.unenforceable
    assert watched.should_stop() is None
    assert watched.breach is None


@pytest.mark.parametrize("kept", [True, False], ids=["kept", "not-kept"])
def test_a_kept_unenforceable_cap_outlives_a_priced_fact_until_the_next_attempt(kept: bool) -> None:
    """The kill on the cap keeps it; with no kill, a fact that prices the in-flight usage clears it."""
    watched, _ = monitor(limits=_limits(max_usd=1.0), model="nowhere/b")
    feed(watched, [GenerationEnded(usage_delta=Usage(uncached_input=10, output=5))])
    assert watched.unenforceable
    if kept:
        watched.monitor.keep_unenforceable()
    feed(watched, [CostReported(usd=0.01)])
    assert watched.unenforceable is kept
    watched.begin_attempt()
    assert not watched.unenforceable


_EXPECTED_STOP: dict[BudgetName, Outcome] = {
    "input_tokens": Outcome.TOKEN_BUDGET,
    "output_tokens": Outcome.TOKEN_BUDGET,
    "total_tokens": Outcome.TOKEN_BUDGET,
    "usd": Outcome.COST_BUDGET,
}
"""Written out here, not read from the monitor's own table, so the table is tested against something else."""

_LIMIT_FOR: dict[BudgetName, dict[str, float]] = {
    "input_tokens": {"max_input_tokens": 1},
    "output_tokens": {"max_output_tokens": 1},
    "total_tokens": {"max_total_tokens": 1},
    "usd": {"max_usd": 0.000001},
}


def test_the_expected_map_names_every_budget() -> None:
    assert set(_EXPECTED_STOP) == set(get_args(BudgetName))


@pytest.mark.parametrize("budget", get_args(BudgetName))
def test_each_budget_latches_its_own_outcome(budget: BudgetName) -> None:
    usage = Usage(uncached_input=1_000_000, output=1_000_000)
    assert _stops(_limits(**_LIMIT_FOR[budget]), usage) is _EXPECTED_STOP[budget]


def test_the_budget_outcomes_are_a_part_of_the_stop_outcomes() -> None:
    assert set(get_args(BudgetOutcome)) < set(get_args(StopOutcome))
