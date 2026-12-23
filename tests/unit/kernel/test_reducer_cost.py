"""`TurnReducer(trust_reported_cost=)`: a gateway's reported cost never prices a turn as ``native``.

On a LiteLLM route the harness's own ``total_cost_usd`` is a list-rate guess, so the pipeline
builds the reducer with ``trust_reported_cost=False`` and the turn falls back to the rate card, or to
nothing when the card does not know the model.
"""

from __future__ import annotations

import pytest

from coder_eval.kernel.facts import CostReported, Fact, UsageTotal
from coder_eval.kernel.pricing import calculate_cost
from coder_eval.schema.inputs.harness_contract import Enforcement, HarnessContract, TimingBasis, UsageGranularity
from coder_eval.schema.records.atif import Trajectory
from coder_eval.schema.records.common import Cost, Outcome, Usage
from coder_eval.schema.records.extension import TurnEntry
from coder_eval.schema.records.views import trajectory_extension
from tests.unit.kernel.conftest import (
    CLAUDE_SPLIT,
    CODEX_MAIN,
    CODEX_SUB,
    HAIKU,
    SONNET,
    claude_two_models,
    codex_two_models,
    generation,
    reducer,
)


def _priced(*, model: str | None, trust: bool) -> Cost:
    fold, _ = reducer(model=model, trust_reported_cost=trust)
    fold.begin_turn(1, 1, "go")
    fold.apply(generation(uncached_input=1000, output=500))
    fold.apply(CostReported(0.75))
    return fold.end_turn(Outcome.COMPLETED).entry.cost


def test_a_reported_cost_is_native_when_the_harness_is_trusted() -> None:
    cost = _priced(model="claude-haiku-4-5", trust=True)
    assert (cost.source, cost.usd) == ("native", pytest.approx(0.75))


def test_a_gateway_turn_on_a_priced_model_is_priced_by_the_card() -> None:
    cost = _priced(model="claude-haiku-4-5", trust=False)
    assert cost.source == "rate_card"
    assert cost.usd is not None
    assert cost.usd != pytest.approx(0.75)


def test_a_gateway_turn_on_an_unpriced_model_is_unpriced() -> None:
    cost = _priced(model="nowhere/not-a-model", trust=False)
    assert (cost.source, cost.usd) == ("none", None)


def _card(model: str, usage: Usage) -> float:
    cost = calculate_cost(model, usage.uncached_input or 0, usage.output or 0)
    assert cost is not None
    return cost


def _entry(facts: list[Fact], *, model: str, trust: bool = True) -> TurnEntry:
    fold, _ = reducer(model=model, trust_reported_cost=trust)
    fold.begin_turn(1, 1, "go")
    for fact in facts:
        fold.apply(fact)
    return fold.end_turn(Outcome.COMPLETED).entry


def test_a_turn_with_no_output_folds_to_a_floor() -> None:
    """The attempt keeps the turn's flag, so the record says the price is a floor."""
    fold, _ = reducer(model=HAIKU, granularity=UsageGranularity.TURN)
    fold.begin_turn(1, 1, "go")
    fold.apply(generation(uncached_input=1000, output=None))
    cost = fold.end_turn(Outcome.COMPLETED).entry.cost
    assert cost is not None
    expected = _card(HAIKU, Usage(uncached_input=1000))
    assert (cost.usd, cost.source, cost.complete) == (pytest.approx(expected), "rate_card", False)


def _contract(*, hidden_model_calls: bool) -> HarnessContract:
    return HarnessContract(
        system_prompt=Enforcement.UNSUPPORTED,
        plugin_skills=Enforcement.UNSUPPORTED,
        permission_mode=Enforcement.UNSUPPORTED,
        allowed_tools=Enforcement.UNSUPPORTED,
        disallowed_tools=Enforcement.UNSUPPORTED,
        cooperative_stop=True,
        usage_granularity=UsageGranularity.STEP,
        timing_basis=TimingBasis.TURN_CLOCK,
        hidden_model_calls=hidden_model_calls,
    )


@pytest.mark.parametrize("hidden", [True, False])
def test_a_harness_with_hidden_model_calls_records_its_card_price_as_a_floor(hidden: bool) -> None:
    """The stream does not show every call the harness made, so the card price is not the bill."""
    fold, _ = reducer(model=HAIKU, contract=_contract(hidden_model_calls=hidden))
    fold.begin_turn(1, 1, "go")
    fold.apply(generation(uncached_input=1000, output=500))
    running = fold.open_cost()
    cost = fold.end_turn(Outcome.COMPLETED).entry.cost
    expected = _card(HAIKU, Usage(uncached_input=1000, output=500))
    assert running == cost
    assert cost is not None
    assert (cost.usd, cost.source, cost.complete) == (pytest.approx(expected), "rate_card", not hidden)


def test_a_turn_that_burned_nothing_is_no_floor_on_a_harness_with_hidden_model_calls() -> None:
    fold, _ = reducer(model=HAIKU, contract=_contract(hidden_model_calls=True))
    fold.begin_turn(1, 1, "go")
    cost = fold.end_turn(Outcome.CRASHED).entry.cost
    assert cost is not None
    assert (cost.usd, cost.source, cost.complete) == (None, "none", True)


class TestByModel:
    def test_a_codex_sub_agent_on_a_cheaper_model_is_priced_at_its_own_rate(self) -> None:
        entry = _entry(codex_two_models(), model=CODEX_MAIN)
        main, sub = Usage(uncached_input=1200, output=600), Usage(uncached_input=2000, output=1000)
        assert entry.by_model is not None
        assert {model: spend.usage for model, spend in entry.by_model.items()} == {CODEX_MAIN: main, CODEX_SUB: sub}
        assert entry.cost is not None
        assert (entry.cost.usd, entry.cost.source) == (
            pytest.approx(_card(CODEX_MAIN, main) + _card(CODEX_SUB, sub)),
            "rate_card",
        )
        assert entry.cost.usd < _card(CODEX_MAIN, entry.usage), "one rate for both models overprices the sub-agent"

    def test_a_claude_split_carries_the_native_costs(self) -> None:
        entry = _entry(claude_two_models(), model=HAIKU)
        assert entry.by_model is not None
        assert {model: spend.usage for model, spend in entry.by_model.items()} == CLAUDE_SPLIT
        assert {model: spend.cost for model, spend in entry.by_model.items()} == {
            HAIKU: Cost(usd=0.02, source="native"),
            SONNET: Cost(usd=0.07, source="native"),
        }
        assert entry.cost == Cost(usd=0.09, source="native")

    def test_a_gateway_claude_split_is_priced_by_the_card_per_model(self) -> None:
        entry = _entry(claude_two_models(), model=HAIKU, trust=False)
        assert entry.by_model is not None
        expected = {model: _card(model, usage) for model, usage in CLAUDE_SPLIT.items()}
        assert {model: spend.cost.usd for model, spend in entry.by_model.items() if spend.cost} == pytest.approx(
            expected
        )
        assert entry.cost is not None
        assert (entry.cost.usd, entry.cost.source) == (pytest.approx(sum(expected.values())), "rate_card")

    def test_a_single_model_turn_is_unchanged(self) -> None:
        usage = Usage(uncached_input=500, output=250)
        plain = _entry([generation(uncached_input=500, output=250), UsageTotal(usage), CostReported(0.3)], model=HAIKU)
        one_key = _entry(
            [
                generation(uncached_input=500, output=250),
                UsageTotal(usage, by_model={HAIKU: usage}),
                CostReported(0.3, by_model={HAIKU: 0.3}),
            ],
            model=HAIKU,
        )
        assert plain.by_model is None
        assert one_key.model_dump(exclude={"started_at", "ended_at"}) == plain.model_dump(
            exclude={"started_at", "ended_at"}
        )

    def test_a_generation_after_the_harness_split_leaves_the_turn_unsplit(self) -> None:
        """The split does not add up to the turn once work follows the total (``usage_after_total``)."""
        entry = _entry([*claude_two_models(), generation(uncached_input=7, output=3, model=HAIKU)], model=HAIKU)
        assert entry.by_model is None
        assert entry.cost == Cost(usd=0.09, source="native")


class TestFinalMetrics:
    """ATIF's ``final_metrics.total_cost_usd`` is the extension's cost, so an ATIF reader reads the bill."""

    @staticmethod
    def _closed(facts: list[Fact], *, model: str, granularity: UsageGranularity = UsageGranularity.STEP) -> Trajectory:
        fold, _ = reducer(model=model, granularity=granularity)
        fold.begin_turn(1, 1, "go")
        for fact in facts:
            fold.apply(fact)
        fold.end_turn(Outcome.COMPLETED)
        return fold.snapshot()

    @staticmethod
    def _costs(trajectory: Trajectory) -> tuple[float | None, Cost]:
        extension = trajectory_extension(trajectory)
        assert trajectory.final_metrics is not None
        assert extension is not None
        return trajectory.final_metrics.total_cost_usd, extension.cost

    def test_a_priced_turn_puts_the_extension_cost_in_the_final_metrics(self) -> None:
        final, extension = self._costs(self._closed([generation(uncached_input=1000, output=500)], model=HAIKU))
        assert extension.usd is not None
        assert final == extension.usd

    def test_a_floor_is_the_measured_part_and_the_extension_keeps_the_flag(self) -> None:
        trajectory = self._closed(
            [generation(uncached_input=1000, output=None)], model=HAIKU, granularity=UsageGranularity.TURN
        )
        final, extension = self._costs(trajectory)
        assert (final, extension.complete) == (extension.usd, False)
        assert final is not None

    def test_an_unpriced_turn_leaves_the_final_cost_unmeasured(self) -> None:
        final, extension = self._costs(self._closed([generation(uncached_input=1000, output=500)], model="nowhere/x"))
        assert (final, extension.source) == (None, "none")

    def test_a_snapshot_before_any_turn_closes_has_no_final_cost(self) -> None:
        fold, _ = reducer(model=HAIKU)
        fold.begin_turn(1, 1, "go")
        fold.apply(generation(uncached_input=1000, output=500))
        final, _ = self._costs(fold.snapshot())
        assert final is None
