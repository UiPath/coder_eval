"""The rate card: normalisation, the plugin overlay, and the anti-shadow rule."""

from __future__ import annotations

import pytest

from coder_eval.kernel import pricing
from coder_eval.kernel.pricing import (
    ModelPricing,
    bare_model_id,
    builtin_rates,
    calculate_cost,
    is_estimate,
    is_priced,
    model_family,
    price_split,
    price_turn,
    register_pricing,
)
from coder_eval.schema.records.common import Usage


@pytest.fixture(autouse=True)
def _isolated_registered_pricing(monkeypatch: pytest.MonkeyPatch) -> None:
    """Replace the overlay so no case leaks global state into another."""
    monkeypatch.setattr(pricing, "_REGISTERED_PRICING", {})


class TestRegisterPricing:
    def test_registered_rate_resolves_through_calculate_cost(self) -> None:
        register_pricing({"acme-1": ModelPricing(1.0, 2.0, 3.0, 4.0)})
        assert calculate_cost("acme-1", 1_000_000, 0) == 1.0

    def test_registered_bare_key_resolves_through_prefixed_lookup(self) -> None:
        """Registration stores a bare key; the lookup normalises. The two seams must not drift."""
        register_pricing({"acme-1": ModelPricing(1.0, 2.0, 3.0, 4.0)})
        assert calculate_cost("us.anthropic.acme-1", 1_000_000, 0) == 1.0
        assert calculate_cost("eu.acme-1", 1_000_000, 0) == 1.0

    def test_lookup_rate_overlay_precedes_builtins(self) -> None:
        """The anti-shadow rule forbids a differing value, so precedence is pinned by identity."""
        assert "acme-1" not in pricing._PRICING
        rate = ModelPricing(1.0, 2.0, 3.0, 4.0)
        register_pricing({"acme-1": rate})
        assert pricing._lookup_rate("acme-1") is rate

    def test_identical_reregistration_is_noop(self) -> None:
        register_pricing({"acme-1": ModelPricing(1.0, 2.0, 3.0, 4.0)})
        register_pricing({"acme-1": ModelPricing(1.0, 2.0, 3.0, 4.0)})
        assert calculate_cost("acme-1", 1_000_000, 0) == 1.0

    def test_conflicting_rate_for_registered_key_raises(self) -> None:
        register_pricing({"acme-1": ModelPricing(1.0, 2.0, 3.0, 4.0)})
        with pytest.raises(ValueError, match="already registered"):
            register_pricing({"acme-1": ModelPricing(9.0, 2.0, 3.0, 4.0)})

    def test_conflicting_rate_against_builtin_raises(self) -> None:
        builtin = pricing._PRICING["claude-opus-4-8"]
        different = ModelPricing(
            builtin.input_per_mtok + 1.0,
            builtin.output_per_mtok,
            builtin.cache_write_per_mtok,
            builtin.cache_read_per_mtok,
        )
        with pytest.raises(ValueError, match="already registered"):
            register_pricing({"claude-opus-4-8": different})

    def test_identical_rate_against_builtin_is_noop(self) -> None:
        builtin = pricing._PRICING["claude-opus-4-8"]
        register_pricing(
            {
                "claude-opus-4-8": ModelPricing(
                    builtin.input_per_mtok,
                    builtin.output_per_mtok,
                    builtin.cache_write_per_mtok,
                    builtin.cache_read_per_mtok,
                )
            }
        )
        assert calculate_cost("claude-opus-4-8", 1_000_000, 0) == builtin.input_per_mtok

    def test_batch_with_conflict_registers_nothing(self) -> None:
        """All-or-nothing: a conflict on a later key must not half-commit an earlier one."""
        register_pricing({"acme-1": ModelPricing(1.0, 2.0, 3.0, 4.0)})
        with pytest.raises(ValueError, match="already registered"):
            register_pricing(
                {
                    "acme-2": ModelPricing(5.0, 6.0, 7.0, 8.0),
                    "acme-1": ModelPricing(9.0, 2.0, 3.0, 4.0),
                }
            )
        assert calculate_cost("acme-2", 1_000_000, 0) is None

    def test_all_zero_rate_resolves_and_blocks_shadowing(self) -> None:
        """A free rate is a real entry: it prices at zero and still blocks a shadow."""
        register_pricing({"free-1": ModelPricing(0.0, 0.0, 0.0, 0.0)})
        assert calculate_cost("free-1", 1_000_000, 1_000_000) == 0.0
        with pytest.raises(ValueError, match="already registered"):
            register_pricing({"free-1": ModelPricing(1.0, 0.0, 0.0, 0.0)})

    def test_four_positional_args_still_construct_with_per_request_defaulted(self) -> None:
        assert ModelPricing(1.0, 2.0, 3.0, 4.0).per_request_billing is False

    def test_conflicting_per_request_billing_is_a_real_conflict(self) -> None:
        """Whether a model bills per request decides estimate versus actual bill downstream."""
        register_pricing({"acme-1": ModelPricing(1.0, 2.0, 3.0, 4.0)})
        with pytest.raises(ValueError, match="refusing to shadow"):
            register_pricing({"acme-1": ModelPricing(1.0, 2.0, 3.0, 4.0, per_request_billing=True)})


class TestNormalisationAndLookup:
    def test_openrouter_provider_prefix_normalizes_to_bare_key(self) -> None:
        """OpenCode reports the provider prefix; LiteLLM does not. Both must price alike."""
        assert is_priced("deepseek/deepseek-v4-pro")
        assert is_priced("openrouter/deepseek/deepseek-v4-pro")
        bare = calculate_cost("deepseek/deepseek-v4-pro", 1_000_000, 1_000_000)
        prefixed = calculate_cost("openrouter/deepseek/deepseek-v4-pro", 1_000_000, 1_000_000)
        assert bare == prefixed
        assert bare is not None
        assert bare > 0

    def test_unknown_model_still_returns_none(self) -> None:
        assert calculate_cost("not-a-real-model", 1_000_000, 0) is None

    def test_per_request_billing_model_is_still_priced_in_python(self) -> None:
        """The flag is metadata: the `max_usd` preflight still needs a figure."""
        assert is_priced("moonshotai/kimi-k3")
        assert calculate_cost("moonshotai/kimi-k3", 1_000_000, 0) == 3.0

    def test_a_bare_alias_is_priced(self) -> None:
        assert is_priced("claude-haiku-4-5-20251001")

    def test_an_eu_qualified_inference_profile_is_priced(self) -> None:
        assert is_priced("eu.anthropic.claude-sonnet-4-6")

    def test_a_bedrock_routing_prefix_is_stripped(self) -> None:
        assert is_priced("bedrock/converse/claude-sonnet-4-6")

    def test_an_unknown_model_is_not_priced(self) -> None:
        assert not is_priced("no-such-model-anywhere")

    def test_whitespace_is_stripped_before_the_lookup(self) -> None:
        assert is_priced("  claude-sonnet-4-6  ")

    def test_every_bucket_contributes_to_the_cost(self) -> None:
        register_pricing({"acme-1": ModelPricing(1.0, 2.0, 3.0, 4.0)})
        assert calculate_cost("acme-1", 1_000_000, 1_000_000, 1_000_000, 1_000_000) == 10.0

    def test_a_provider_prefix_falls_back_to_the_bare_rate(self) -> None:
        prefixed = calculate_cost("azure/gpt-5.6-luna", 1_000_000, 1_000_000)
        assert prefixed is not None
        assert prefixed == calculate_cost("gpt-5.6-luna", 1_000_000, 1_000_000)

    def test_every_leading_segment_may_fall_away(self) -> None:
        assert is_priced("a/b/gpt-5.6-luna")
        assert calculate_cost("a/b/gpt-5.6-luna", 1_000_000, 0) == calculate_cost("gpt-5.6-luna", 1_000_000, 0)

    def test_a_routing_prefix_and_a_region_qualifier_both_fall_away(self) -> None:
        assert calculate_cost("bedrock/converse/eu.anthropic.claude-sonnet-4-6", 1_000_000, 0) == calculate_cost(
            "claude-sonnet-4-6", 1_000_000, 0
        )

    def test_an_exact_provider_key_keeps_its_own_rate(self) -> None:
        register_pricing({"azure/acme-2": ModelPricing(9.0, 9.0, 9.0, 9.0), "acme-2": ModelPricing(1.0, 1.0, 1.0, 1.0)})
        assert calculate_cost("azure/acme-2", 1_000_000, 0) == 9.0
        assert calculate_cost("other/acme-2", 1_000_000, 0) == 1.0

    def test_a_registered_prefixed_rate_beats_the_built_in_bare_rate(self) -> None:
        register_pricing({"azure/gpt-5.6-luna": ModelPricing(7.0, 7.0, 7.0, 7.0)})
        assert calculate_cost("azure/gpt-5.6-luna", 1_000_000, 0) == 7.0
        assert calculate_cost("gpt-5.6-luna", 1_000_000, 0) != 7.0

    def test_the_estimate_flag_follows_the_fallback(self) -> None:
        assert is_estimate("openrouter/moonshotai/kimi-k3")

    def test_a_bare_provider_is_not_priced(self) -> None:
        assert not is_priced("azure/")
        assert not is_priced("nope/nope")

    def test_a_versioned_inference_profile_is_priced_as_its_bare_alias(self) -> None:
        bare = calculate_cost("claude-haiku-4-5-20251001", 1_000_000, 0)
        assert bare is not None
        assert calculate_cost("us.anthropic.claude-haiku-4-5-20251001-v1:0", 1_000_000, 0) == bare
        assert is_priced("us.anthropic.claude-haiku-4-5-20251001-v1:0")

    def test_a_versioned_vendor_id_without_a_region_is_priced(self) -> None:
        bare = calculate_cost("claude-sonnet-4-6", 1_000_000, 0)
        assert bare is not None
        assert calculate_cost("anthropic.claude-sonnet-4-6-v1:0", 1_000_000, 0) == bare

    def test_a_region_without_the_vendor_still_drops_the_version(self) -> None:
        bare = calculate_cost("claude-sonnet-4-6", 1_000_000, 0)
        assert bare is not None
        assert calculate_cost("eu.claude-sonnet-4-6-v2", 1_000_000, 0) == bare

    def test_a_routing_prefix_a_qualifier_and_a_version_all_fall_away(self) -> None:
        bare = calculate_cost("claude-haiku-4-5-20251001", 1_000_000, 0)
        assert bare is not None
        assert calculate_cost("bedrock/converse/us.anthropic.claude-haiku-4-5-20251001-v1:0", 1_000_000, 0) == bare

    @pytest.mark.parametrize(
        ("route", "key"),
        [
            ("us.moonshotai.kimi-k3.1-v1:0", "moonshotai.kimi-k3.1"),
            ("us.moonshotai.kimi-k3-v1:0", "moonshotai.kimi-k3"),
            ("us.zai.glm-5.3-v1:0", "zai.glm-5.3"),
            ("us.xai.grok-4.7-v1:0", "xai.grok-4.7"),
        ],
    )
    def test_a_bedrock_open_weight_route_is_priced_as_its_own_row(self, route: str, key: str) -> None:
        """The dot key is Bedrock's complete rate, not the OpenRouter estimate of the same model."""
        rate = builtin_rates()[key]
        assert calculate_cost(route, 0, 0, cache_creation_tokens=1_000_000) == rate.cache_write_per_mtok
        assert not is_estimate(route)

    def test_a_name_without_a_bedrock_qualifier_keeps_its_version_suffix(self) -> None:
        register_pricing({"acme-v3": ModelPricing(5.0, 5.0, 5.0, 5.0), "acme": ModelPricing(1.0, 1.0, 1.0, 1.0)})
        assert calculate_cost("acme-v3", 1_000_000, 0) == 5.0
        assert calculate_cost("azure/acme-v3", 1_000_000, 0) == 5.0


class TestARouterRouteIsAnEstimate:
    """OpenRouter bills per request whatever key priced the model, so its card price is a floor."""

    BARE = "gpt-5.5"
    ROUTED = "openrouter/openai/gpt-5.5"
    USAGE = Usage(uncached_input=1000, output=500)

    def test_the_bare_key_is_billed_by_its_own_rate(self) -> None:
        assert builtin_rates()[self.BARE].per_request_billing is False
        assert is_estimate(self.BARE) is False

    def test_a_routed_model_in_the_route_makes_the_bare_key_an_estimate(self) -> None:
        assert is_estimate(self.BARE, [self.ROUTED]) is True

    @pytest.mark.parametrize("models", [[ROUTED], [BARE, ROUTED]])
    def test_a_turn_on_a_router_route_is_a_floor(self, models: list[str]) -> None:
        cost = price_turn(self.USAGE, reported_usd=None, models=models)
        assert (cost.source, cost.complete) == ("rate_card", False)
        assert cost.usd == calculate_cost(self.BARE, 1000, 500)

    @pytest.mark.parametrize("model", [BARE, "azure/gpt-5.6-luna"])
    def test_a_turn_on_a_key_with_no_router_prefix_is_the_bill(self, model: str) -> None:
        assert price_turn(self.USAGE, reported_usd=None, models=[model]).complete is True

    def test_a_split_whose_main_share_rides_a_router_route_is_a_floor(self) -> None:
        sub = "gpt-5.4-mini"
        total, per_model = price_split(
            {self.BARE: self.USAGE, sub: self.USAGE},
            reported_usd=None,
            reported_by_model=None,
            main=self.BARE,
            ranked=(self.ROUTED, self.BARE, self.BARE),
        )
        assert (per_model[self.BARE].complete, per_model[sub].complete) == (False, True)
        assert (total.source, total.complete) == ("rate_card", False)


class TestTheModelFamily:
    @pytest.mark.parametrize(
        "key", ["claude-haiku-4-5-20251001", "claude-haiku-4-5", "us.anthropic.claude-haiku-4-5-20251001-v1:0"]
    )
    def test_a_snapshot_its_alias_and_its_bedrock_id_are_one_model(self, key: str) -> None:
        assert model_family(key) == "claude-haiku-4-5"

    def test_a_short_number_at_the_end_is_not_a_snapshot_date(self) -> None:
        assert model_family("model-2025") == "model-2025"


class TestBuiltinRates:
    def test_the_table_holds_every_priced_model(self) -> None:
        """A floor would let a whole vendor block vanish unnoticed."""
        assert len(builtin_rates()) == 85

    def test_it_is_read_only(self) -> None:
        with pytest.raises(TypeError):
            builtin_rates()["acme-1"] = ModelPricing(1.0, 2.0, 3.0, 4.0)  # type: ignore[index]

    def test_it_excludes_the_plugin_overlay(self) -> None:
        register_pricing({"acme-1": ModelPricing(1.0, 2.0, 3.0, 4.0)})
        assert "acme-1" not in builtin_rates()


class TestRateShapes:
    @pytest.mark.parametrize(
        ("model", "input_rate", "output_rate"),
        [
            ("claude-opus-5-6", 4.0, 20.0),
            ("claude-opus-5-5", 4.0, 20.0),
            ("global.anthropic.claude-sonnet-5-6", 2.0, 10.0),
            ("claude-sonnet-5-5", 2.0, 10.0),
        ],
    )
    def test_opus_and_sonnet_from_5_5_read_the_cache_at_five_percent_of_input(
        self, model: str, input_rate: float, output_rate: float
    ) -> None:
        rate = builtin_rates()[bare_model_id(model)]
        assert (rate.input_per_mtok, rate.output_per_mtok) == (input_rate, output_rate)
        assert rate.cache_write_per_mtok == pytest.approx(1.25 * input_rate)
        assert rate.cache_read_per_mtok == pytest.approx(0.05 * input_rate)

    def test_haiku_5_5_cache_read_is_a_tenth_of_input(self) -> None:
        rate = builtin_rates()["claude-haiku-5-5"]
        assert rate.cache_read_per_mtok == pytest.approx(0.1 * rate.input_per_mtok)

    def test_fable_5_2_cache_read_is_a_fortieth_of_input(self) -> None:
        rate = builtin_rates()["claude-fable-5-2"]
        assert rate.cache_read_per_mtok == pytest.approx(0.025 * rate.input_per_mtok)
        assert rate.cache_write_per_mtok == pytest.approx(1.25 * rate.input_per_mtok)

    @pytest.mark.parametrize(
        "model",
        [
            "gpt-5.6-sol",
            "gpt-5.6-terra",
            "gpt-5.6-luna",
            "gpt-6-astra",
            "gpt-6.1-sol",
            "gpt-6.1-terra",
            "gpt-6-sol",
            "gpt-6-luna",
            "gpt-6.2-astra",
            "gpt-6.2-sol",
        ],
    )
    def test_gpt_5_6_and_gpt_6_cache_writes_cost_a_quarter_more_than_input(self, model: str) -> None:
        rate = builtin_rates()[model]
        assert rate.cache_write_per_mtok == pytest.approx(1.25 * rate.input_per_mtok)

    @pytest.mark.parametrize("model", ["gpt-5.5-pro", "gpt-5.4-pro"])
    def test_pro_tiers_have_no_cache_discount(self, model: str) -> None:
        rate = builtin_rates()[model]
        assert rate.cache_read_per_mtok == rate.input_per_mtok

    def test_every_openrouter_row_is_an_estimate(self) -> None:
        assert all(rate.per_request_billing for key, rate in builtin_rates().items() if "/" in key)
