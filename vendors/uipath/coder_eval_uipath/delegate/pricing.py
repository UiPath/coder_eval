"""The rates of the Delegate model ids, which the backend spells with underscores.

Every core key without a provider prefix has a Delegate alias, the key with ``-`` and ``.``
changed to ``_``, at the core rate itself: the two cannot drift, and a new core row needs no
change here. Only an id the core table has no row for keeps a rate of its own.
"""

from __future__ import annotations

from coder_eval.spi import ModelPricing, builtin_rates


EXPLICIT_ALIASES: dict[str, str] = {"kimi_k3": "moonshotai/kimi-k3"}
"""Delegate id -> core key, for the one id that `delegate_id` does not give: a provider-prefixed
key has no derived alias. ``kimi_k3`` inherits an estimate."""

OWN_RATES: dict[str, ModelPricing] = {
    "virtuoso_1_5": ModelPricing(0.95, 4.0, 0.0, 0.16),
    "virtuoso_2_0": ModelPricing(0.95, 4.0, 0.0, 0.19),
    "kimi_k2_7_code": ModelPricing(0.95, 4.0, 0.0, 0.19),
    "glm_5_3_flash": ModelPricing(0.15, 0.50, 0.0, 0.03),
}
"""The Delegate ids no core row prices, at 0.12.7's rates (PR #191)."""


def delegate_id(core_key: str) -> str:
    """The Delegate spelling of a core key: ``claude-opus-5-5`` is ``claude_opus_5_5``."""
    return core_key.replace("-", "_").replace(".", "_")


def rates() -> dict[str, ModelPricing]:
    """Every Delegate id with its rate.

    Raises:
        KeyError: a core key an explicit alias names is gone from the built-in table.
    """
    core = builtin_rates()
    return {
        **OWN_RATES,
        **{delegate_id(key): rate for key, rate in core.items() if "/" not in key},
        **{alias: core[key] for alias, key in EXPLICIT_ALIASES.items()},
    }
