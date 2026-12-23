"""``price_turn`` and ``total_cost``: one rule for a turn's cost, and one roll-up.

Every case asserts the ``source`` label as well as the number: the two travel together on one
:class:`Cost`, so no reader can pair a price with the wrong provenance. No card entry has a zero
rate, so a reported ``0.0`` on a model priced at nothing has no case here.
"""

from __future__ import annotations

from typing import get_args

import pytest
from pydantic import ValidationError

from coder_eval.kernel.pricing import (
    UNPRICED,
    calculate_cost,
    price_attempt,
    price_split,
    price_turn,
    split_by_model,
    total_cost,
)
from coder_eval.schema.records.common import Cost, CostSource, Usage, sum_usage


_HAIKU = "claude-haiku-4-5"
_USAGE = Usage(uncached_input=1000, output=500, cache_creation=10, cache_read=20)
_EMPTY = Usage()


def _rate(model: str, usage: Usage = _USAGE) -> float:
    cost = calculate_cost(
        model, usage.uncached_input or 0, usage.output or 0, usage.cache_creation or 0, usage.cache_read or 0
    )
    assert cost is not None
    return cost


class TestTheRule:
    def test_a_finite_non_zero_reported_cost_wins(self) -> None:
        assert price_turn(_USAGE, reported_usd=0.42, models=(_HAIKU,)) == Cost(usd=0.42, source="native", complete=True)

    @pytest.mark.parametrize("reported", [None, 0.0, 1.5])
    def test_empty_usage_returns_the_reported_cost_unchanged(self, reported: float | None) -> None:
        cost = price_turn(_EMPTY, reported_usd=reported, models=(_HAIKU,))
        assert cost.usd == reported
        assert cost.source == ("native" if reported is not None else "none")
        assert cost.complete, "nothing burned, so nothing is unpriced"

    def test_the_rate_card_prices_an_unreported_cost(self) -> None:
        cost = price_turn(_USAGE, reported_usd=None, models=(_HAIKU,))
        assert cost.usd == pytest.approx(_rate(_HAIKU))
        assert (cost.source, cost.complete) == ("rate_card", True)

    def test_a_bedrock_turn_with_no_reported_cost_is_priced_from_the_card(self) -> None:
        usage = Usage(uncached_input=1000, output=100, cache_creation=0, cache_read=0)
        cost = price_turn(usage, reported_usd=None, models=("us.anthropic.claude-haiku-4-5-20251001-v1:0",))
        assert cost.usd == pytest.approx(_rate("claude-haiku-4-5-20251001", usage))
        assert (cost.source, cost.complete) == ("rate_card", True)

    def test_a_reported_zero_on_a_priced_model_uses_the_rate_card(self, caplog: pytest.LogCaptureFixture) -> None:
        with caplog.at_level("DEBUG", logger="coder_eval.kernel.pricing"):
            cost = price_turn(_USAGE, reported_usd=0.0, models=(_HAIKU,))
        assert cost.usd == pytest.approx(_rate(_HAIKU))
        assert cost.source == "rate_card"
        assert "using the rate card" in caplog.text

    def test_a_reported_zero_that_no_model_prices_is_unmeasured(self) -> None:
        """A harness reports ``0`` for a model its provider has no price for."""
        cost = price_turn(_USAGE, reported_usd=0.0, models=("nowhere/not-a-model", None))
        assert cost == UNPRICED == Cost(usd=None, source="none", complete=False), "never a free $0"

    def test_nothing_reported_and_nothing_priced_is_an_incomplete_none(self) -> None:
        for models in (("nowhere/not-a-model", None), ()):
            assert price_turn(_USAGE, reported_usd=None, models=models) == Cost(usd=None, source="none", complete=False)

    @pytest.mark.parametrize("reported", [float("nan"), float("inf"), float("-inf"), -1.0, -0.01])
    def test_a_non_finite_or_negative_reported_cost_counts_as_unreported(self, reported: float) -> None:
        assert price_turn(_USAGE, reported_usd=reported, models=(_HAIKU,)).usd == pytest.approx(_rate(_HAIKU))
        assert price_turn(_USAGE, reported_usd=reported, models=("nowhere/not-a-model",)) == Cost(
            usd=None, source="none", complete=False
        )
        assert price_turn(_EMPTY, reported_usd=reported, models=(_HAIKU,)) == Cost(
            usd=None, source="none", complete=True
        )

    def test_the_first_priced_model_wins_and_none_is_skipped(self) -> None:
        models = (None, "", "nowhere/not-a-model", "claude-sonnet-4-6", _HAIKU)
        cost = price_turn(_USAGE, reported_usd=None, models=models)
        assert cost.usd == pytest.approx(_rate("claude-sonnet-4-6"))
        assert cost.source == "rate_card"

    def test_a_bedrock_prefixed_id_prices_like_the_bare_id(self) -> None:
        cost = price_turn(_USAGE, reported_usd=None, models=("eu.anthropic.claude-haiku-4-5",))
        assert cost.usd == pytest.approx(_rate(_HAIKU))
        assert cost.source == "rate_card"


class TestUnreportedBuckets:
    """A bucket nobody reported prices as nothing, and never as a guessed number."""

    def test_an_unreported_bucket_is_not_invented(self) -> None:
        cost = price_turn(Usage(output=500), reported_usd=None, models=(_HAIKU,))
        assert cost.usd == pytest.approx(_rate(_HAIKU, Usage(output=500)))

    def test_a_measured_zero_in_every_bucket_is_empty_usage(self) -> None:
        zeros = Usage(uncached_input=0, output=0, cache_creation=0, cache_read=0)
        assert price_turn(zeros, reported_usd=None, models=(_HAIKU,)) == Cost(usd=None, source="none", complete=True)

    def test_reasoning_alone_does_not_make_a_turn_burn(self) -> None:
        """``reasoning`` is a subset of ``output``, so it is never billed on its own."""
        assert price_turn(Usage(reasoning=50), reported_usd=None, models=(_HAIKU,)).complete


_ESTIMATE = "moonshotai/kimi-k3"


class TestTheMeasuredBuckets:
    """A rate-card price is a floor when the input or the output bucket is unmeasured."""

    @pytest.mark.parametrize(
        ("usage", "model", "complete"),
        [
            (_USAGE, _HAIKU, True),
            (Usage(uncached_input=1000, output=500, cache_read=20), _HAIKU, True),
            (Usage(uncached_input=1000, output=500), _HAIKU, True),
            (Usage(uncached_input=1000, cache_creation=10, cache_read=20), _HAIKU, False),
            (Usage(output=500, cache_creation=10, cache_read=20), _HAIKU, False),
            (Usage(cache_read=20), _HAIKU, False),
            (_USAGE, _ESTIMATE, False),
            (Usage(uncached_input=1000), _ESTIMATE, False),
        ],
        ids=[
            "all_four",
            "no_cache_write",
            "no_cache",
            "no_output",
            "no_input",
            "cache_read_only",
            "estimate",
            "estimate_no_output",
        ],
    )
    def test_the_rate_card_marks_a_floor(self, usage: Usage, model: str, complete: bool) -> None:
        cost = price_turn(usage, reported_usd=None, models=(model,))
        assert (cost.usd, cost.source, cost.complete) == (pytest.approx(_rate(model, usage)), "rate_card", complete)

    def test_a_native_cost_with_no_output_is_the_bill(self) -> None:
        cost = price_turn(Usage(uncached_input=1000), reported_usd=0.42, models=(_HAIKU,))
        assert cost == Cost(usd=0.42, source="native", complete=True)

    def test_an_unpriced_turn_with_no_output_is_unpriced(self) -> None:
        assert price_turn(Usage(uncached_input=1000), reported_usd=None, models=("nowhere/not-a-model",)) == UNPRICED

    def test_one_model_with_no_output_makes_the_split_total_a_floor(self) -> None:
        split = {_HAIKU: _USAGE, "claude-sonnet-5": Usage(uncached_input=300)}
        total, per_model = price_split(split, reported_usd=None, reported_by_model=None, main=None, ranked=())
        assert (per_model[_HAIKU].complete, per_model["claude-sonnet-5"].complete) == (True, False)
        assert (total.source, total.complete) == ("rate_card", False)


class TestTotalCost:
    """The roll-up keeps the weakest provenance and the weakest completeness."""

    def test_an_empty_roll_up_is_a_complete_nothing(self) -> None:
        assert total_cost([]) == Cost(usd=None, source="none", complete=True)

    def test_every_part_native_stays_native(self) -> None:
        parts = [Cost(usd=1.0, source="native"), Cost(usd=0.5, source="native")]
        assert total_cost(parts) == Cost(usd=1.5, source="native", complete=True)

    def test_one_rate_card_part_makes_the_total_rate_card(self) -> None:
        parts = [Cost(usd=1.0, source="native"), Cost(usd=0.5, source="rate_card")]
        assert total_cost(parts) == Cost(usd=1.5, source="rate_card", complete=True)

    def test_an_unpriced_part_carries_its_incompleteness_up(self) -> None:
        parts = [Cost(usd=None, source="none", complete=False), Cost(usd=1.0, source="native")]
        assert total_cost(parts) == Cost(usd=1.0, source="native", complete=False)

    def test_a_label_without_a_number_is_unrepresentable(self) -> None:
        """A source is about a number, so neither half of the pair can stand on its own.

        The plan's wording is "rate_card when any part is", which a part carrying a label and no
        number would relabel a wholly native total by. ``Cost`` now refuses that part outright,
        so the roll-up has nothing to read around.
        """
        with pytest.raises(ValidationError):
            Cost(usd=None, source="rate_card", complete=False)
        with pytest.raises(ValidationError):
            Cost(usd=1.0, source="none")

    def test_a_proxy_bill_is_not_relabelled_as_nowhere(self) -> None:
        """Every ``CostSource`` sits on the ladder, so a new one cannot fall into a wrong bucket."""
        assert total_cost([Cost(usd=1.5, source="proxy_actual")]) == Cost(usd=1.5, source="proxy_actual", complete=True)

    def test_a_proxy_part_beside_a_native_one_keeps_the_weaker_label(self) -> None:
        parts = [Cost(usd=1.5, source="proxy_actual"), Cost(usd=1.0, source="native")]
        assert total_cost(parts) == Cost(usd=2.5, source="proxy_actual", complete=True)

    def test_a_rate_card_estimate_is_the_weakest_of_the_three(self) -> None:
        parts = [Cost(usd=1.5, source="proxy_actual"), Cost(usd=0.5, source="rate_card")]
        assert total_cost(parts).source == "rate_card"

    def test_every_source_has_a_place_on_the_ladder(self) -> None:
        sources: tuple[CostSource, ...] = ("native", "rate_card", "proxy_actual", "none")
        assert set(sources) == set(get_args(CostSource)), "a new CostSource needs a rung"
        for source in sources:
            part = Cost() if source == "none" else Cost(usd=1.0, source=source)
            assert total_cost([part]).source == source

    def test_nothing_priced_at_all_is_source_none(self) -> None:
        parts = [Cost(usd=None, source="none", complete=False), Cost(usd=None, source="none", complete=True)]
        assert total_cost(parts) == Cost(usd=None, source="none", complete=False)

    def test_a_turn_with_tokens_and_no_price_makes_the_roll_up_incomplete(self) -> None:
        """The row's ``cost.complete`` is false exactly when some spend went unpriced."""
        burned = price_turn(_USAGE, reported_usd=None, models=("nowhere/not-a-model",))
        priced = price_turn(_USAGE, reported_usd=None, models=(_HAIKU,))
        assert not total_cost([burned, priced]).complete

    def test_every_burning_turn_priced_is_complete(self) -> None:
        priced = price_turn(_USAGE, reported_usd=None, models=(_HAIKU,))
        assert total_cost([priced, priced]).complete

    def test_nothing_burned_is_complete(self) -> None:
        nothing = price_turn(_EMPTY, reported_usd=None, models=())
        assert total_cost([nothing, nothing]) == Cost(usd=None, source="none", complete=True)


class TestTheTimeoutBackfill:
    """A crashed turn still prices from what it burned."""

    def test_a_timed_out_turn_is_priced_from_its_buckets(self) -> None:
        cost = price_turn(_USAGE, reported_usd=None, models=(_HAIKU,))
        assert cost.usd == pytest.approx(_rate(_HAIKU))
        assert cost.source == "rate_card"

    def test_a_reported_cost_is_never_overwritten_by_the_backfill(self) -> None:
        cost = price_turn(_USAGE, reported_usd=0.25, models=(_HAIKU,))
        assert cost == Cost(usd=0.25, source="native", complete=True)

    def test_the_backfill_does_nothing_for_an_unknown_model(self) -> None:
        assert price_turn(_USAGE, reported_usd=None, models=("nowhere/not-a-model",)).usd is None

    def test_the_backfill_does_nothing_with_no_model_at_all(self) -> None:
        assert price_turn(_USAGE, reported_usd=None, models=()).usd is None


class TestAggregation:
    """The turn usages roll up over ``sum_usage``."""

    def test_turn_usages_add_bucket_by_bucket(self) -> None:
        from coder_eval.schema.records.common import sum_usage

        total = sum_usage(
            Usage(uncached_input=100, output=20, cache_read=64),
            Usage(uncached_input=50, output=30, cache_creation=8),
        )
        assert (total.uncached_input, total.output) == (150, 50)
        assert (total.cache_read, total.cache_creation) == (64, 8)

    def test_a_bucket_no_turn_reported_stays_absent(self) -> None:
        from coder_eval.schema.records.common import sum_usage

        assert sum_usage(Usage(output=1), Usage(output=2)).cache_read is None

    def test_the_rolled_up_price_is_each_turn_priced_on_its_own(self) -> None:
        first = price_turn(_USAGE, reported_usd=None, models=(_HAIKU,))
        second = price_turn(_USAGE, reported_usd=0.5, models=(_HAIKU,))
        rolled = total_cost([first, second])
        assert rolled.usd == pytest.approx((first.usd or 0.0) + 0.5)
        assert rolled.source == "rate_card", "the weakest provenance any priced part carries"


_SONNET = "claude-sonnet-5"
_SPLIT = {_SONNET: _USAGE, _HAIKU: Usage(uncached_input=300, output=40)}


class TestPriceSplit:
    """``price_split``: each model at its own rate, and one total by ``price_turn``'s rules."""

    def test_each_model_is_priced_at_its_own_rate(self) -> None:
        total, per_model = price_split(
            _SPLIT, reported_usd=None, reported_by_model=None, main=_SONNET, ranked=(_SONNET,)
        )
        assert per_model[_SONNET].usd == pytest.approx(_rate(_SONNET))
        assert per_model[_HAIKU].usd == pytest.approx(_rate(_HAIKU, _SPLIT[_HAIKU]))
        assert (total.usd, total.source) == (pytest.approx(_rate(_SONNET) + _rate(_HAIKU, _SPLIT[_HAIKU])), "rate_card")
        assert total.usd < _rate(_SONNET, Usage(uncached_input=1300, output=540, cache_creation=10, cache_read=20))

    def test_a_native_total_wins_and_a_named_model_is_native(self) -> None:
        total, per_model = price_split(
            _SPLIT, reported_usd=0.5, reported_by_model={_HAIKU: 0.1}, main=_SONNET, ranked=(_SONNET,)
        )
        assert total == Cost(usd=0.5, source="native", complete=True)
        assert per_model[_HAIKU] == Cost(usd=0.1, source="native", complete=True)
        assert per_model[_SONNET].source == "rate_card"

    def test_a_model_the_card_does_not_know_leaves_its_share_unpriced(self) -> None:
        """ADR 0008#split-kept-only-adds: the requested model's rate never prices another model's share."""
        split = {"nowhere/not-a-model": _USAGE, _HAIKU: _USAGE}
        cost, by_model = price_attempt(
            sum_usage(*split.values()),
            total_by_model=split,
            deltas_by_model={},
            main=_SONNET,
            reported_usd=None,
            reported_by_model=None,
            ranked=(_SONNET,),
        )
        assert by_model is not None
        assert by_model["nowhere/not-a-model"].cost == UNPRICED
        assert by_model[_HAIKU].cost.usd == pytest.approx(_rate(_HAIKU))
        assert cost == UNPRICED, "never a priced total with complete=True"

    def test_the_main_thread_share_takes_the_requested_model_s_rate_as_one_model_does(self) -> None:
        """A main-thread id the card does not key (``[1m]``) prices as the single-model path does."""
        main = "claude-sonnet-5-5[1m]"
        split = {main: _USAGE, _HAIKU: _USAGE}
        ranked = ("claude-sonnet-5-5", main, main)
        cost, by_model = price_attempt(
            sum_usage(*split.values()),
            total_by_model=split,
            deltas_by_model={},
            main=main,
            reported_usd=None,
            reported_by_model=None,
            ranked=ranked,
        )
        single, _ = price_attempt(
            _USAGE,
            total_by_model=None,
            deltas_by_model={},
            main=main,
            reported_usd=None,
            reported_by_model=None,
            ranked=ranked,
        )
        assert by_model is not None
        assert by_model[main].cost == single
        assert (single.usd, single.source, single.complete) == (
            pytest.approx(_rate("claude-sonnet-5-5")),
            "rate_card",
            True,
        )
        assert (cost.usd, cost.complete) == (pytest.approx(_rate("claude-sonnet-5-5") + _rate(_HAIKU)), True)

    def test_an_unpriced_model_that_burned_tokens_leaves_the_total_unpriced(self) -> None:
        split = {"nowhere/a": _USAGE, _HAIKU: _USAGE}
        total, per_model = price_split(split, reported_usd=None, reported_by_model=None, main=_HAIKU, ranked=(_HAIKU,))
        assert per_model["nowhere/a"].usd is None
        assert total == Cost(usd=None, source="none", complete=False), "never a priced floor"

    def test_a_reported_zero_on_an_unpriced_model_leaves_it_and_the_total_unpriced(self) -> None:
        split = {"nowhere/a": _USAGE, _HAIKU: _USAGE}
        total, per_model = price_split(
            split, reported_usd=0.0, reported_by_model={"nowhere/a": 0.0}, main=None, ranked=()
        )
        assert per_model["nowhere/a"] == UNPRICED
        assert per_model[_HAIKU].source == "rate_card"
        assert total == UNPRICED

    def test_an_unpriced_model_with_no_tokens_does_not_unprice_the_total(self) -> None:
        split = {"nowhere/a": _EMPTY, _HAIKU: _USAGE}
        total, _ = price_split(split, reported_usd=None, reported_by_model=None, main=None, ranked=())
        assert (total.usd, total.source) == (pytest.approx(_rate(_HAIKU)), "rate_card")

    @pytest.mark.parametrize("bad", [-1.0, float("nan"), float("inf")])
    def test_an_invalid_model_cost_counts_as_unreported(self, bad: float) -> None:
        _, per_model = price_split(
            _SPLIT, reported_usd=None, reported_by_model={_HAIKU: bad}, main=_SONNET, ranked=(_SONNET,)
        )
        assert per_model[_HAIKU].source == "rate_card"

    def test_a_reported_model_the_split_does_not_have_is_ignored(self) -> None:
        total, per_model = price_split(
            _SPLIT, reported_usd=None, reported_by_model={"other": 9.0}, main=_SONNET, ranked=(_SONNET,)
        )
        assert set(per_model) == set(_SPLIT)
        assert total.source == "rate_card"


_MAIN = "gpt-5.4"
_SUB = "gpt-5.4-mini"


class TestSplitByModel:
    def test_the_harness_split_is_the_split_even_when_reasoning_differs(self) -> None:
        split = {
            _MAIN: Usage(uncached_input=10, output=4),
            _SUB: Usage(uncached_input=3, output=2, reasoning=1),
        }
        usage = Usage(uncached_input=13, output=6, reasoning=9)
        assert split_by_model(usage, total_by_model=split, deltas_by_model={}, main=_MAIN) == split

    def test_deltas_on_two_models_book_the_residual_on_the_main_model(self) -> None:
        deltas = {None: Usage(uncached_input=10, output=4), _SUB: Usage(uncached_input=3, output=2)}
        usage = Usage(uncached_input=20, output=6)
        assert split_by_model(usage, total_by_model=None, deltas_by_model=deltas, main=_MAIN) == {
            _MAIN: Usage(uncached_input=17, output=4),
            _SUB: Usage(uncached_input=3, output=2),
        }

    def test_one_model_is_no_split(self) -> None:
        usage = Usage(uncached_input=10, output=4)
        assert split_by_model(usage, total_by_model={_MAIN: usage}, deltas_by_model={}, main=_MAIN) is None
        assert split_by_model(usage, total_by_model=None, deltas_by_model={None: usage}, main=_MAIN) is None

    def test_a_model_that_burned_no_tokens_is_not_a_second_model(self) -> None:
        deltas = {None: Usage(), _SUB: Usage()}
        assert split_by_model(Usage(), total_by_model=None, deltas_by_model=deltas, main=_MAIN) is None
        split = {_MAIN: Usage(uncached_input=10, output=4), _SUB: Usage(uncached_input=0, output=0)}
        usage = Usage(uncached_input=10, output=4)
        assert split_by_model(usage, total_by_model=split, deltas_by_model={}, main=_MAIN) is None

    def test_a_negative_residual_the_main_model_absorbs_is_booked_on_it(self) -> None:
        """The total is the bill, and only the main thread's emissions repeat a count."""
        deltas = {_MAIN: Usage(uncached_input=10, output=4), _SUB: Usage(uncached_input=3, output=2)}
        usage = Usage(uncached_input=12, output=6)
        assert split_by_model(usage, total_by_model=None, deltas_by_model=deltas, main=_MAIN) == {
            _MAIN: Usage(uncached_input=9, output=4),
            _SUB: Usage(uncached_input=3, output=2),
        }

    def test_a_negative_residual_is_no_split_never_a_clamp(self) -> None:
        deltas = {_MAIN: Usage(uncached_input=10, output=4), _SUB: Usage(uncached_input=3, output=2)}
        usage = Usage(uncached_input=2, output=6)
        assert split_by_model(usage, total_by_model=None, deltas_by_model=deltas, main=_MAIN) is None

    def test_a_harness_split_that_does_not_add_up_is_no_split(self, caplog: pytest.LogCaptureFixture) -> None:
        split = {_MAIN: Usage(uncached_input=10, output=4), _SUB: Usage(uncached_input=3, output=2)}
        with caplog.at_level("DEBUG", logger="coder_eval.kernel.pricing"):
            result = split_by_model(
                Usage(uncached_input=14, output=6), total_by_model=split, deltas_by_model={}, main=_MAIN
            )
        assert result is None
        assert "uncached_input" in caplog.text

    @pytest.mark.parametrize(
        ("usage", "cache_read"),
        [(Usage(uncached_input=13, output=6), 5), (Usage(uncached_input=13, output=6, cache_read=5), None)],
    )
    def test_a_bucket_measured_on_one_side_only_is_no_split(self, usage: Usage, cache_read: int | None) -> None:
        split = {
            _MAIN: Usage(uncached_input=10, output=4, cache_read=cache_read),
            _SUB: Usage(uncached_input=3, output=2, cache_read=cache_read),
        }
        assert split_by_model(usage, total_by_model=split, deltas_by_model={}, main=_MAIN) is None

    def test_an_unnamed_delta_with_no_main_model_is_no_split(self) -> None:
        deltas = {None: Usage(uncached_input=10, output=4), _SUB: Usage(uncached_input=3, output=2)}
        usage = Usage(uncached_input=13, output=6)
        assert split_by_model(usage, total_by_model=None, deltas_by_model=deltas, main=None) is None

    def test_a_residual_with_no_main_model_is_no_split(self) -> None:
        deltas = {"a": Usage(uncached_input=10, output=4), _SUB: Usage(uncached_input=3, output=2)}
        usage = Usage(uncached_input=14, output=6)
        assert split_by_model(usage, total_by_model=None, deltas_by_model=deltas, main=None) is None
