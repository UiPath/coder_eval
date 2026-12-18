"""What a Codex generation cost: one ``TokenUsageBreakdown`` read into the five record buckets.

The whole token-bucket mapping for this kind lives here — the fresh-input arithmetic, the bucket
names, what an absent count means and what an unbilled cut books — so a reader auditing Codex
token accounting has one file to read rather than three.

``cache_creation`` is the ``cache_write_input_tokens`` that Codex reports from 0.156.1 on: a part of
``input_tokens``, like the cached prefix, so the fresh slice excludes it. A breakdown without the
count (an older app-server) books ``cache_creation`` ``None`` and the fresh slice as before.

Pure: plain data in, a `Usage` out (R10).
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from coder_eval.spi import BucketExpectation, Usage, token_count


REPORTED_BUCKETS: Mapping[str, BucketExpectation] = {
    "uncached_input": "reported",
    "output": "reported",
    "cache_read": "reported",
    "cache_creation": "reported",
    "reasoning": "reported",
}
"""What `breakdown` fills on every billed generation, in `coder_eval.testing.assert_buckets` terms.

All five on the pinned app-server. The recorded-stream replay and the live suite both assert it,
so the outcome of the mapping is stated once, beside the mapping."""

TRAFFIC_BUCKETS = ("input_tokens", "output_tokens", "cached_input_tokens")
"""The counts that say a cut carried traffic. ``reasoning_output_tokens`` is a subset of output."""

UNBILLED = Usage()
"""What a cut no ``thread/tokenUsage/updated`` closed cost: nothing measured it, so nothing is
booked. Unmeasured is ``None``, never ``0`` (R04) — a fabricated ``{0,0,0,0}`` would read as a
free generation and dilute every per-turn aggregate that averages over steps."""


def fresh_input(raw_input: int | None, cached: int | None, cache_write: int | None = None) -> int | None:
    """The fresh prompt slice: neither read from the cache nor written to it.

    OpenAI's ``input_tokens`` is the FULL prompt count, the cached prefix and the cache write
    included, so the fresh slice is the difference and never a negative. An unreported cache
    write takes nothing away. One definition, so the per-generation and the per-thread paths
    cannot drift.
    """
    if raw_input is None or cached is None:
        return None
    return max(raw_input - cached - (cache_write or 0), 0)


def breakdown(usage: Any) -> Usage:
    """One `TokenUsageBreakdown` as the buckets a record holds.

    A bucket the object does not carry stays ``None``: the SDK spells every count it billed, so
    an absent one is a count nobody made rather than a measured zero.
    """
    found = usage if isinstance(usage, dict) else {}
    cached = token_count(found.get("cached_input_tokens"), absent=None)
    cache_write = token_count(found.get("cache_write_input_tokens"), absent=None)
    return Usage(
        uncached_input=fresh_input(token_count(found.get("input_tokens"), absent=None), cached, cache_write),
        output=token_count(found.get("output_tokens"), absent=None),
        cache_creation=cache_write,
        cache_read=cached,
        reasoning=token_count(found.get("reasoning_output_tokens"), absent=None),
    )


def names_traffic(usage: dict[str, Any]) -> bool:
    """Whether a `TokenUsageBreakdown` reports any traffic at all.

    An all-zero ``last`` is the SDK saying this cut cost nothing, which needs no step of its own.
    """
    return any(token_count(usage.get(name), absent=None) for name in TRAFFIC_BUCKETS)
