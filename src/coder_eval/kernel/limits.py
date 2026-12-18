"""The budget arithmetic: which cap a run is over, and by how much.

The counting rules are ``RunLimits``' own — a cache bucket joins the input total only when its
flag is set — so nothing here re-implements them. A stop is the outcome it makes of the attempt:
``StopOutcome`` in ``schema/records/common.py`` names them.
"""

from __future__ import annotations

from typing import NamedTuple

from coder_eval.schema.inputs.limits import RunLimits
from coder_eval.schema.records.common import Usage
from coder_eval.schema.records.execution import BudgetName


class Breach(NamedTuple):
    """A budget the run is over, with the two numbers that say so."""

    budget: BudgetName
    actual: float
    limit: float


def breach_message(breach: Breach, *, turn: int) -> str:
    """0.12.7's words for a breached budget, so the record names the budget and its numbers."""
    return f"{breach.budget} budget exceeded: {breach.actual:g} > {breach.limit:g} (iteration {turn})"


def budget_breach(limits: RunLimits | None, usage: Usage, cost_usd: float | None) -> Breach | None:
    """The first budget over its cap, in the order input, output, total, USD.

    A cap is exclusive: a run exactly at the limit has not breached it. A bucket the harness
    never reported counts as nothing — a budget cannot be enforced on a number nobody measured,
    and inventing a zero would silently under-count instead.
    """
    if limits is None:
        return None
    input_tokens, output_tokens, total_tokens = limits.budgeted_tokens(
        uncached_input=usage.uncached_input or 0,
        output=usage.output or 0,
        cache_creation=usage.cache_creation or 0,
        cache_read=usage.cache_read or 0,
    )
    caps: tuple[tuple[BudgetName, int, int | None], ...] = (
        ("input_tokens", input_tokens, limits.max_input_tokens),
        ("output_tokens", output_tokens, limits.max_output_tokens),
        ("total_tokens", total_tokens, limits.max_total_tokens),
    )
    for name, actual, limit in caps:
        if limit is not None and actual > limit:
            return Breach(name, float(actual), float(limit))
    if limits.max_usd is not None and cost_usd is not None and cost_usd > limits.max_usd:
        return Breach("usd", cost_usd, limits.max_usd)
    return None
