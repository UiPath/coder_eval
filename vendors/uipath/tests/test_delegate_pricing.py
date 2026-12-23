"""The Delegate rates: a derived alias of every core rate, one explicit alias, and four of their own."""

from __future__ import annotations

import pytest

from coder_eval.spi import builtin_rates, register_pricing
from coder_eval_uipath.delegate.pricing import EXPLICIT_ALIASES, OWN_RATES, delegate_id, rates


def _derived() -> dict[str, str]:
    """Delegate id -> the core key it is derived from, for every core key without a provider prefix."""
    return {delegate_id(key): key for key in builtin_rates() if "/" not in key}


def test_every_explicit_alias_names_a_core_rate() -> None:
    assert set(EXPLICIT_ALIASES.values()) <= set(builtin_rates())


def test_no_two_core_keys_give_the_same_derived_id() -> None:
    """``gpt-6.1`` and ``gpt-6-1`` would both be ``gpt_6_1``, and one rate would hide the other."""
    assert len(_derived()) == len([key for key in builtin_rates() if "/" not in key])


def test_every_core_key_without_a_provider_prefix_has_its_derived_id_at_the_same_rate() -> None:
    core, found = builtin_rates(), rates()
    assert {alias: found.get(alias) for alias in _derived()} == {alias: core[key] for alias, key in _derived().items()}


@pytest.mark.parametrize(
    ("alias", "key"),
    [
        ("claude_opus_5_5", "claude-opus-5-5"),
        ("gpt_6_1_sol", "gpt-6.1-sol"),
        ("gpt_6_1_terra", "gpt-6.1-terra"),
        ("claude_haiku_5_5", "claude-haiku-5-5"),
        ("gpt_5_6_luna", "gpt-5.6-luna"),
    ],
)
def test_a_derived_id_is_the_core_rate_itself(alias: str, key: str) -> None:
    assert rates()[alias] == builtin_rates()[key]


def test_kimi_k3_is_the_explicit_alias_of_its_provider_prefixed_core_rate() -> None:
    assert rates()["kimi_k3"] == builtin_rates()["moonshotai/kimi-k3"]


def test_no_derived_explicit_or_own_id_hides_another() -> None:
    assert not (set(_derived()) | set(EXPLICIT_ALIASES)) & set(OWN_RATES)
    assert not set(_derived()) & set(EXPLICIT_ALIASES)


def test_the_rates_are_exactly_the_derived_ids_the_explicit_aliases_and_the_own_rates() -> None:
    assert set(rates()) == set(_derived()) | set(EXPLICIT_ALIASES) | set(OWN_RATES)


def test_an_own_rate_is_kept() -> None:
    assert rates()["glm_5_3_flash"] == OWN_RATES["glm_5_3_flash"]


def test_every_id_is_spelled_with_underscores_as_the_backend_accepts() -> None:
    """A hyphen id fails with an ``error`` event."""
    assert not [key for key in rates() if "-" in key or "." in key]


def test_registering_the_rates_again_is_harmless() -> None:
    """The harness module registers them at import, so a second import path must not raise."""
    register_pricing(rates())
