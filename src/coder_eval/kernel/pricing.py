"""The model rate card, and the one rule that prices a turn.

:func:`price_turn` answers "what did this turn cost, and where did the number come from" once,
for every harness and for the monitor; :func:`total_cost` rolls the turns up, and
:func:`split_by_model` divides a turn's usage over the models that served it. The table and the
lookup are here because ``run_limits.max_usd`` is refused at ``plan`` for a model nothing prices.
"""

from __future__ import annotations

import logging
import math
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from types import MappingProxyType
from typing import get_args

from coder_eval.schema.inputs.routing import BEDROCK_REGION_PREFIXES, BEDROCK_VERSION_SUFFIX, SNAPSHOT_DATE_SUFFIX
from coder_eval.schema.records.common import (
    PRICED_BUCKETS,
    Cost,
    CostSource,
    Usage,
    reports_tokens,
    sum_costs,
    sum_usage,
)
from coder_eval.schema.records.extension import ModelSpend


logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ModelPricing:
    """One model's rates, per million tokens.

    ``per_request_billing`` marks a provider that bills per request, so the static rate is a
    last-resort estimate kept for the ``max_usd`` preflight. A price built from one is never
    ``complete``: the real bill depends on the provider a call lands on, and the LiteLLM cost join
    puts the proxy's own per-call figures onto it.
    """

    input_per_mtok: float
    output_per_mtok: float
    cache_write_per_mtok: float
    cache_read_per_mtok: float
    per_request_billing: bool = False


_PRICING: dict[str, ModelPricing] = {
    # Fable 5.1 and 5.2 (and Mythos 5.1) price cache hits at 0.025x input, not the 0.1x
    # every other Claude model uses. Fable 5 pays $1 on Fable 5.1's identical $10 base.
    "claude-fable-5-2": ModelPricing(8.0, 40.0, 10.0, 0.20),
    "claude-fable-5-1": ModelPricing(10.0, 50.0, 12.50, 0.25),
    "claude-fable-5": ModelPricing(10.0, 50.0, 12.50, 1.0),
    # Opus 5.5 and 5.6 are $4/$20 and price cache hits at 0.05x input, not the usual 0.1x.
    "claude-opus-5-6": ModelPricing(4.0, 20.0, 5.0, 0.20),
    "claude-opus-5-5": ModelPricing(4.0, 20.0, 5.0, 0.20),
    # Opus 4.5 to 5 dropped to $5/$25; 4.1 and 4 keep the old $15/$75. The
    # version boundary is the price boundary: a newer Opus is not the dearer one.
    "claude-opus-5": ModelPricing(5.0, 25.0, 6.25, 0.50),
    "claude-opus-4-8": ModelPricing(5.0, 25.0, 6.25, 0.50),
    "claude-opus-4-7": ModelPricing(5.0, 25.0, 6.25, 0.50),
    "claude-opus-4-6": ModelPricing(5.0, 25.0, 6.25, 0.50),
    "claude-opus-4-5": ModelPricing(5.0, 25.0, 6.25, 0.50),
    "claude-opus-4-5-20251101": ModelPricing(5.0, 25.0, 6.25, 0.50),
    "claude-opus-4-1": ModelPricing(15.0, 75.0, 18.75, 1.50),
    "claude-opus-4": ModelPricing(15.0, 75.0, 18.75, 1.50),
    "claude-opus-4-20250514": ModelPricing(15.0, 75.0, 18.75, 1.50),
    # $2/$10, NOT Sonnet 4.6's $3/$15. The cache hits of 5.5 and 5.6 are 0.05x input.
    "claude-sonnet-5-6": ModelPricing(2.0, 10.0, 2.50, 0.10),
    "claude-sonnet-5-5": ModelPricing(2.0, 10.0, 2.50, 0.10),
    "claude-sonnet-5": ModelPricing(2.0, 10.0, 2.50, 0.20),
    "claude-sonnet-4-6": ModelPricing(3.0, 15.0, 3.75, 0.30),
    "claude-sonnet-4-5": ModelPricing(3.0, 15.0, 3.75, 0.30),
    "claude-sonnet-4-5-20250929": ModelPricing(3.0, 15.0, 3.75, 0.30),
    "claude-sonnet-4-20250514": ModelPricing(3.0, 15.0, 3.75, 0.30),
    # CAVEAT: the <=100K-prompt tier; a prompt over 100K bills every bucket at 5x, so long contexts read low.
    "claude-haiku-5-5": ModelPricing(0.10, 0.50, 0.125, 0.01),
    # $1/$5. Not $0.80/$4 — those are Haiku 3.5's rates.
    "claude-haiku-4-5": ModelPricing(1.0, 5.0, 1.25, 0.10),
    "claude-haiku-4-5-20251001": ModelPricing(1.0, 5.0, 1.25, 0.10),
    "claude-haiku-3-5": ModelPricing(0.80, 4.0, 1.0, 0.08),
    "claude-3-7-sonnet-20250219": ModelPricing(3.0, 15.0, 3.75, 0.30),
    "claude-3-5-sonnet-20241022": ModelPricing(3.0, 15.0, 3.75, 0.30),
    "claude-3-5-sonnet-20240620": ModelPricing(3.0, 15.0, 3.75, 0.30),
    "claude-3-opus-20240229": ModelPricing(15.0, 75.0, 18.75, 1.50),
    "claude-3-sonnet-20240229": ModelPricing(3.0, 15.0, 3.75, 0.30),
    "claude-3-haiku-20240307": ModelPricing(0.25, 1.25, 0.30, 0.03),
    # OpenAI (direct or Azure). Cache writes cost the input rate before GPT-5.6, 1.25x input from 5.6 on.
    "gpt-5-codex": ModelPricing(1.25, 10.0, 1.25, 0.125),
    "gpt-5": ModelPricing(1.25, 10.0, 1.25, 0.125),
    "gpt-5.1-codex-max": ModelPricing(1.25, 10.0, 1.25, 0.125),
    "gpt-5.1-codex": ModelPricing(1.25, 10.0, 1.25, 0.125),
    "gpt-5.1-codex-mini": ModelPricing(0.25, 2.0, 0.25, 0.025),
    # The one OpenAI entry whose cached rate is 25% of input, not 10%.
    "codex-mini-latest": ModelPricing(1.50, 6.0, 1.50, 0.375),
    "gpt-5.3-codex": ModelPricing(1.75, 14.0, 1.75, 0.175),
    "gpt-5.2-codex": ModelPricing(1.75, 14.0, 1.75, 0.175),
    "gpt-5.4": ModelPricing(2.5, 15.0, 2.5, 0.25),
    # CAVEAT: flat rate, so gpt-5.5's long-context surcharge (2x input / 1.5x
    # output past 272K input tokens) is not modelled and reads low.
    "gpt-5.5": ModelPricing(5.0, 30.0, 5.0, 0.50),
    # Pro tiers have no cached-input discount, so cache_read == input.
    "gpt-5.5-pro": ModelPricing(30.0, 180.0, 30.0, 30.0),
    "gpt-5.4-pro": ModelPricing(30.0, 180.0, 30.0, 30.0),
    "gpt-5.4-mini": ModelPricing(0.75, 4.5, 0.75, 0.075),
    "gpt-5.4-nano": ModelPricing(0.20, 1.25, 0.20, 0.02),
    # HAZARD: a single CURRENT-rate card with no effective date, so a repriced
    # model makes historical runs re-price at today's rate.
    # CAVEAT: an OpenAI judge reports no cache-write bucket, so its turn on gpt-5.6 or
    # gpt-6 prices its cache writes at the input rate and reads low.
    "gpt-5.6-sol": ModelPricing(5.0, 30.0, 6.25, 0.50),
    "gpt-5.6-terra": ModelPricing(2.0, 12.0, 2.50, 0.20),
    "gpt-5.6-luna": ModelPricing(0.20, 1.20, 0.25, 0.02),
    # CAVEAT: flat rate; GPT-6/6.1/6.2's >272K-input tier (2x input / 1.5x output) is not modelled and reads low.
    "gpt-6-astra": ModelPricing(10.0, 50.0, 12.50, 1.00),
    "gpt-6.1-sol": ModelPricing(2.0, 10.0, 2.50, 0.10),
    "gpt-6.1-terra": ModelPricing(1.0, 5.0, 1.25, 0.05),
    "gpt-6.2-astra": ModelPricing(8.0, 40.0, 10.0, 0.40),
    "gpt-6.2-sol": ModelPricing(2.0, 10.0, 2.50, 0.10),
    "gpt-6-sol": ModelPricing(2.0, 10.0, 2.50, 0.20),
    "gpt-6-luna": ModelPricing(0.10, 0.50, 0.125, 0.01),
    # Keyed on the literal ids ListModels returns. No cache-write fee, so
    # cache_write == input (unused). CAVEAT: Pro's >200K-token tier costs more, so
    # a very-large-context run reads LOW. List rates; 3.6-3.8 Flash are discounted
    # by half (a promotional rate). Argon is deprecated and bills as Carbon.
    "gemini-4-carbon": ModelPricing(4.0, 20.0, 4.0, 0.20),
    "gemini-4-argon": ModelPricing(4.0, 20.0, 4.0, 0.20),
    "gemini-4-neon": ModelPricing(3.0, 15.0, 3.0, 0.15),
    "gemini-4-hydrogen": ModelPricing(1.5, 7.5, 1.5, 0.075),
    "gemini-3.8-flash": ModelPricing(1.5, 7.5, 1.5, 0.15),
    "gemini-3.7-flash": ModelPricing(1.5, 7.5, 1.5, 0.15),
    "gemini-3.6-flash": ModelPricing(1.5, 7.5, 1.5, 0.15),
    "gemini-3.5-flash": ModelPricing(1.5, 9.0, 1.5, 0.15),
    "gemini-3.5-flash-lite": ModelPricing(0.30, 2.5, 0.30, 0.03),
    "gemini-3.1-pro-preview": ModelPricing(2.0, 12.0, 2.0, 0.20),
    "gemini-3.1-pro-preview-customtools": ModelPricing(2.0, 12.0, 2.0, 0.20),
    "gemini-3.1-flash-lite": ModelPricing(0.25, 1.5, 0.25, 0.025),
    "gemini-3.1-flash-lite-preview": ModelPricing(0.25, 1.5, 0.25, 0.025),
    "gemini-3-flash-preview": ModelPricing(0.50, 3.0, 0.50, 0.05),
    # Off the public card; the last published rate keeps historical runs priced.
    "gemini-3-pro-preview": ModelPricing(2.0, 12.0, 2.0, 0.20),
    # HAZARD: eu-north-1 rates, a ~20% premium over us-east-1 -- do NOT "correct"
    # them against the US column. No published prompt-cache rate, so cache-creation
    # is priced at input and cache-read at 0.
    "deepseek.v3.2": ModelPricing(0.74, 2.22, 0.74, 0.0),
    "zai.glm-5": ModelPricing(1.2, 3.84, 1.2, 0.0),
    "moonshotai.kimi-k2.5": ModelPricing(0.72, 3.6, 0.72, 0.0),
    # us-east-2 Bedrock rates (the `us.` profile), unlike the eu-north-1 block above.
    "moonshotai.kimi-k3.1": ModelPricing(4.0, 20.0, 5.0, 0.20),
    "moonshotai.kimi-k3": ModelPricing(3.0, 15.0, 3.75, 0.30),
    "zai.glm-5.3": ModelPricing(1.68, 5.28, 2.10, 0.312),
    "xai.grok-4.7": ModelPricing(2.0, 6.0, 2.0, 0.50),
    # The Azure AI Foundry global rate; Azure lists no cached-input rate for it.
    "grok-4-1-fast-reasoning": ModelPricing(0.20, 0.50, 0.20, 0.20),
    # These providers cache prefixes implicitly, so cache-creation is priced at
    # input (unused). HEADLINE rates only: OpenRouter routes per request, so the
    # real bill depends on the provider a call lands on -- which is why the litellm
    # path captures actual per-call cost and overrides these. Static fallback, and
    # why these carry per_request_billing.
    "moonshotai/kimi-k3.1-pro": ModelPricing(2.0, 10.0, 2.0, 0.20, per_request_billing=True),
    "moonshotai/kimi-k3": ModelPricing(3.0, 15.0, 3.0, 0.30, per_request_billing=True),
    "z-ai/glm-5.3": ModelPricing(1.4, 4.4, 1.4, 0.26, per_request_billing=True),
    "z-ai/glm-5.3-flash": ModelPricing(0.15, 0.50, 0.15, 0.03, per_request_billing=True),
    "z-ai/glm-5.2": ModelPricing(1.4, 4.4, 1.4, 0.26, per_request_billing=True),
    "deepseek/deepseek-v4.1-flash": ModelPricing(0.05, 0.48, 0.05, 0.018, per_request_billing=True),
    "deepseek/deepseek-v4-pro": ModelPricing(0.951432, 1.902864, 0.951432, 0.079286, per_request_billing=True),
}


_REGISTERED_PRICING: dict[str, ModelPricing] = {}
"""Rates a plugin contributed. Checked before the built-ins, so a plugin may price a model the
table does not — but never shadow one it does."""


def builtin_rates() -> Mapping[str, ModelPricing]:
    """The built-in rate card, read-only.

    Plugin rates are excluded: they are not resolvable outside a running process.
    """
    return MappingProxyType(_PRICING)


def _lookup_rate(key: str) -> ModelPricing | None:
    """Resolve one exact key: the plugin overlay first, then the built-ins.

    ``is not None`` rather than truthiness, so a later ``__bool__`` on
    :class:`ModelPricing` cannot make a present-but-falsy rate fall through.
    """
    registered = _REGISTERED_PRICING.get(key)
    return registered if registered is not None else _PRICING.get(key)


def register_pricing(rates: dict[str, ModelPricing]) -> None:
    """Merge plugin rates into the table.

    Re-registering an identical rate is idempotent; a conflicting one raises, so load order
    cannot change a model's price. All-or-nothing: every key is checked before any is committed.

    Raises:
        ValueError: a key already has a different rate.
    """
    for key, rate in rates.items():
        existing = _lookup_rate(key)
        if existing is not None and existing != rate:
            raise ValueError(
                f"pricing for {key!r} already registered as {existing}; refusing to shadow with {rate}. "
                + "A built-in or another plugin already prices this model — check plugin load order "
                + "(two plugins must not register conflicting rates for the same model id)."
            )
    _REGISTERED_PRICING.update(rates)


def bare_model_id(key: str) -> str:
    """``us.anthropic.claude-haiku-4-5-20251001-v1:0`` -> ``claude-haiku-4-5-20251001``; a bare alias is unchanged.

    A Bedrock route qualifies a bare alias, and the table is keyed on the bare alias. The version
    suffix goes only from an id that carried a qualifier, so a bare name ending in ``-v3`` keeps it.
    """
    stripped = next((key[len(prefix) :] for prefix in BEDROCK_REGION_PREFIXES if key.startswith(prefix)), key)
    stripped = stripped.removeprefix("anthropic.")
    return BEDROCK_VERSION_SUFFIX.sub("", stripped) if stripped != key else key


def model_family(key: str) -> str:
    """The model ``key`` names, for comparing two rows: its `bare_model_id` without a snapshot date.

    A row that replied records the dated snapshot, and a row that crashed before init keeps the alias;
    both are one model. Of the bare id, only eight trailing digits after a dash go, so an id with a
    provider prefix (``anthropic/...``), a Vertex ``@date`` id and an OpenAI ``-YYYY-MM-DD`` id each
    stay apart from their bare alias. Not a rate key: the card has dated keys, so pricing uses
    `bare_model_id`.
    """
    return SNAPSHOT_DATE_SUFFIX.sub("", bare_model_id(key))


def _candidate_keys(model: str) -> Iterator[str]:
    """The pricing keys for ``model``, most specific first: ``a/b/c``, then ``b/c``, then ``c``."""
    key = model.strip()
    while True:
        yield bare_model_id(key)
        _provider, slash, rest = key.partition("/")
        if not slash or not rest:
            return
        key = rest


def _rate_for(model: str) -> ModelPricing | None:
    """The rate of the most specific candidate key that has one; a provider-prefixed key wins over its bare key."""
    return next((rate for key in _candidate_keys(model) if (rate := _lookup_rate(key)) is not None), None)


ROUTER_PREFIXES: tuple[str, ...] = ("openrouter/",)
"""The model id prefixes of a router: a router bills per request whatever the vendor key."""


def is_estimate(model: str, route_models: Sequence[str | None] = ()) -> bool:
    """Whether a rate-card price of ``model`` is a routing-dependent estimate rather than its bill.

    A provider that bills per request routes each call, so the static rate is a last-resort
    figure kept for the ``max_usd`` preflight. A price built from it is a floor, not the bill.
    That is so when the rate of ``model`` bills per request, or when ``model`` or a non-empty entry
    of ``route_models`` (the other ids of the same call) starts with a `ROUTER_PREFIXES` prefix.
    """
    rate = _rate_for(model)
    if rate is not None and rate.per_request_billing:
        return True
    return any(name and name.strip().startswith(ROUTER_PREFIXES) for name in (model, *route_models))


def is_priced(model: str) -> bool:
    """Whether the rate card can price this model, by its own key or a shorter provider suffix."""
    return _rate_for(model) is not None


TOKENS_PER_RATE_UNIT = 1_000_000
"""Every rate in the table is quoted per million tokens, so a bill divides by this."""

UNPRICED = Cost(usd=None, source="none", complete=False)
"""Tokens burned that no rate prices: unmeasured, whatever the harness reported (R04)."""


def calculate_cost(
    model: str,
    uncached_input_tokens: int,
    output_tokens: int,
    cache_creation_tokens: int = 0,
    cache_read_tokens: int = 0,
) -> float | None:
    """The USD cost of one usage report, or ``None`` when the model has no rate.

    ``uncached_input_tokens`` is the fresh slice billed at the input rate, never the derived
    total — that already includes the cache buckets and would double-count them.
    """
    pricing = _rate_for(model)
    if pricing is None:
        return None

    return (
        uncached_input_tokens * pricing.input_per_mtok
        + output_tokens * pricing.output_per_mtok
        + cache_creation_tokens * pricing.cache_write_per_mtok
        + cache_read_tokens * pricing.cache_read_per_mtok
    ) / TOKENS_PER_RATE_UNIT


def price_turn(usage: Usage, *, reported_usd: float | None, models: Sequence[str | None]) -> Cost:
    """What one turn cost, and where the number came from.

    In order: a finite, non-zero reported cost wins as ``native``; usage with nothing billed
    returns the reported cost unchanged; else the rate card for the first model in ``models`` it
    prices, with an unreported bucket priced as nothing; else :data:`UNPRICED`, even over a
    reported ``0.0``, because tokens burned that nobody priced. A rate-card price is a floor
    (``complete=False``) when ``uncached_input`` or ``output`` is unreported, or when it is an
    estimate (`is_estimate` of the model that priced it, over every entry of ``models``); an
    unreported cache bucket does not make it one.

    A ``reported_usd`` that is not a finite, non-negative number counts as unreported: a bill
    cannot be negative, and one that is says the harness miscounted rather than that it earned.
    """
    reported = _valid_usd(reported_usd)
    if reported:
        return Cost(usd=reported, source="native", complete=True)
    if not reports_tokens(usage):
        return Cost(usd=reported, source="native" if reported is not None else "none", complete=True)
    for model in models:
        if not model:
            continue
        cost = calculate_cost(
            model, usage.uncached_input or 0, usage.output or 0, usage.cache_creation or 0, usage.cache_read or 0
        )
        if cost is not None:
            if reported == 0.0 and cost:
                logger.debug(
                    "a turn reported $0 that the rate card prices at $%.6f for %r; using the rate card", cost, model
                )
            measured = usage.uncached_input is not None and usage.output is not None
            return Cost(usd=cost, source="rate_card", complete=measured and not is_estimate(model, models))
    return UNPRICED


def price_split(
    split: Mapping[str, Usage],
    *,
    reported_usd: float | None,
    reported_by_model: Mapping[str, float] | None,
    main: str | None,
    ranked: Sequence[str | None],
) -> tuple[Cost, dict[str, Cost]]:
    """What a turn that ran several models cost in total, and what each model cost.

    Each model is priced by :func:`price_turn` with its own reported cost. Only the share whose key
    equals ``main``, the main thread's model, takes the card's rate for its key and then
    ``ranked``, as one model does. Every other key is priced by its own id only, so a key that the
    card does not know leaves its share unpriced; this includes a main-thread key that is not equal
    to ``main`` (ADR 0008#split-kept-only-adds). The total is, in order: a finite, non-zero
    ``reported_usd`` as ``native``; unpriced, as :func:`price_turn` would leave it, when a model
    that burned tokens has no price; else the roll-up of the models' prices.
    """
    native = reported_by_model or {}
    per_model = {
        model: price_turn(usage, reported_usd=native.get(model), models=(model, *ranked) if model == main else (model,))
        for model, usage in split.items()
    }
    reported = _valid_usd(reported_usd)
    if reported:
        return Cost(usd=reported, source="native", complete=True), per_model
    if any(cost.usd is None and reports_tokens(split[model]) for model, cost in per_model.items()):
        return UNPRICED, per_model
    return total_cost(per_model.values()), per_model


def price_attempt(
    usage: Usage,
    *,
    total_by_model: Mapping[str, Usage] | None,
    deltas_by_model: Mapping[str | None, Usage],
    main: str | None,
    reported_usd: float | None,
    reported_by_model: Mapping[str, float] | None,
    ranked: Sequence[str | None],
) -> tuple[Cost, dict[str, ModelSpend] | None]:
    """What an attempt cost, and its split by model when it ran two or more.

    The one rule the record and the ``max_usd`` cap both price by: :func:`price_split` over
    ``split_by_model``'s split, else :func:`price_turn` as for one model.
    """
    split = split_by_model(usage, total_by_model=total_by_model, deltas_by_model=deltas_by_model, main=main)
    if split is None:
        return price_turn(usage, reported_usd=reported_usd, models=ranked), None
    cost, per_model = price_split(
        split, reported_usd=reported_usd, reported_by_model=reported_by_model, main=main, ranked=ranked
    )
    return cost, {model: ModelSpend(usage=spent, cost=per_model[model]) for model, spent in split.items()}


def split_by_model(
    usage: Usage,
    *,
    total_by_model: Mapping[str, Usage] | None,
    deltas_by_model: Mapping[str | None, Usage],
    main: str | None,
) -> dict[str, Usage] | None:
    """The turn's ``usage`` by model, or ``None`` when the turn ran one model or the split is unsound.

    The harness's own ``total_by_model`` wins. Else the deltas are grouped by model, with the
    ``None`` key and the residual ``usage - sum(deltas)`` on ``main``. A model that burned no
    tokens is left out. A split is kept only when two or more models remain, no bucket is
    negative, and it adds up to ``usage`` exactly in the four priced buckets. ``reasoning`` is
    not compared.
    """
    grouped = dict(total_by_model) if total_by_model else _split_from_deltas(usage, deltas_by_model, main)
    split = {model: spent for model, spent in (grouped or {}).items() if reports_tokens(spent)}
    if len(split) < 2:
        return None
    summed = sum_usage(*split.values())
    unequal = [bucket for bucket in PRICED_BUCKETS if getattr(summed, bucket) != getattr(usage, bucket)]
    if unequal:
        logger.debug("no per-model split: the models do not add up to the turn in %s", ", ".join(unequal))
        return None
    return split


def _split_from_deltas(
    usage: Usage, deltas_by_model: Mapping[str | None, Usage], main: str | None
) -> dict[str, Usage] | None:
    """The deltas by model, with the unnamed deltas and the residual booked on ``main``."""
    grouped: dict[str, Usage] = {}
    for model, delta in deltas_by_model.items():
        key = model if model is not None else main
        if key is None:
            logger.debug("no per-model split: a generation names no model and the turn has no main model")
            return None
        grouped[key] = sum_usage(grouped.get(key, Usage()), delta)
    if len(grouped) < 2:
        return grouped
    summed = sum_usage(*grouped.values())
    residuals = {
        bucket: getattr(usage, bucket) - (getattr(summed, bucket) or 0)
        for bucket in PRICED_BUCKETS
        if getattr(usage, bucket) is not None
    }
    if not any(residuals.values()):
        return grouped
    if main is None:
        logger.debug("no per-model split: the turn has a residual and no main model to book it on")
        return None
    base = grouped.get(main, Usage())
    booked = {bucket: (getattr(base, bucket) or 0) + value for bucket, value in residuals.items() if value}
    negative = [bucket for bucket, value in booked.items() if value < 0]
    if negative:
        logger.debug("no per-model split: the residual makes %s negative on %s", ", ".join(negative), main)
        return None
    grouped[main] = base.model_copy(update=booked)
    return grouped


def _valid_usd(usd: float | None) -> float | None:
    """A reported cost, or ``None`` when it is not a finite, non-negative number."""
    return usd if usd is not None and math.isfinite(usd) and usd >= 0 else None


_SOURCE_STRENGTH: tuple[CostSource, ...] = ("none", "rate_card", "proxy_actual", "native")
"""Provenance from weakest to strongest: nowhere, an estimate, a proxy's bill, the harness's own.

A roll-up takes the weakest source any part contributed a number under, so the label can only
overstate a total's provenance if every part deserves it. Ordered rather than matched pair by
pair, so a fifth source joins the ladder instead of falling into whichever bucket is last.
"""

assert set(_SOURCE_STRENGTH) == set(get_args(CostSource)), "Missing strength for a CostSource"  # noqa: S101 — totality, checked at import


def total_cost(costs: Iterable[Cost]) -> Cost:
    """Roll per-turn prices into one, keeping the weakest provenance and the weakest completeness.

    A part that carries no number carries no provenance either, so its label cannot weaken the
    total. ``complete`` is true only when every part is. An empty roll-up is unpriced and
    complete: nothing burned, so nothing went unpriced.
    """
    parts = list(costs)
    priced = {cost.source for cost in parts if cost.usd is not None}
    ranked: list[CostSource] = [source for source in _SOURCE_STRENGTH if source in priced]
    weakest: CostSource = ranked[0] if ranked else "none"
    return Cost(
        usd=sum_costs(*[cost.usd for cost in parts]),
        source=weakest,
        complete=all(cost.complete for cost in parts),
    )
