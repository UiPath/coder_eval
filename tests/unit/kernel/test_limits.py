"""``budget_breach``: which cap a run is over, in which order, and how a bucket is counted."""

from __future__ import annotations

from typing import get_args

import pytest
from pydantic import ValidationError

from coder_eval.kernel.limits import budget_breach
from coder_eval.schema.inputs.limits import RunLimits
from coder_eval.schema.records.common import Usage
from coder_eval.schema.records.execution import BudgetName


def _limits(**overrides: object) -> RunLimits:
    return RunLimits(**overrides)  # type: ignore[arg-type]


class TestEachBucket:
    def test_no_limits_never_breaches(self) -> None:
        assert budget_breach(None, Usage(uncached_input=10**9), 10**6) is None

    def test_a_limits_block_with_no_caps_never_breaches(self) -> None:
        assert budget_breach(_limits(), Usage(uncached_input=10**9), 10**6) is None

    def test_the_input_bucket_breaches(self) -> None:
        breach = budget_breach(_limits(max_input_tokens=100), Usage(uncached_input=101), None)
        assert breach == ("input_tokens", 101.0, 100.0)

    def test_the_output_bucket_breaches(self) -> None:
        breach = budget_breach(_limits(max_output_tokens=50), Usage(output=51), None)
        assert breach == ("output_tokens", 51.0, 50.0)

    def test_the_total_bucket_breaches(self) -> None:
        breach = budget_breach(_limits(max_total_tokens=100), Usage(uncached_input=60, output=41), None)
        assert breach == ("total_tokens", 101.0, 100.0)

    def test_the_usd_budget_breaches(self) -> None:
        breach = budget_breach(_limits(max_usd=1.0), Usage(), 1.5)
        assert breach == ("usd", 1.5, 1.0)

    def test_a_cap_is_exclusive(self) -> None:
        """A run exactly at the limit has not breached it."""
        assert budget_breach(_limits(max_input_tokens=100), Usage(uncached_input=100), None) is None
        assert budget_breach(_limits(max_usd=1.0), Usage(), 1.0) is None


class TestTheOrder:
    def test_input_is_reported_before_output(self) -> None:
        limits = _limits(max_input_tokens=10, max_output_tokens=10)
        assert budget_breach(limits, Usage(uncached_input=11, output=11), None).budget == "input_tokens"

    def test_output_is_reported_before_total(self) -> None:
        limits = _limits(max_output_tokens=10, max_total_tokens=10)
        assert budget_breach(limits, Usage(output=11), None).budget == "output_tokens"

    def test_a_token_breach_outranks_a_usd_one(self) -> None:
        limits = _limits(max_total_tokens=10, max_usd=1.0)
        assert budget_breach(limits, Usage(output=11), 99.0).budget == "total_tokens"


class TestTheCacheFlags:
    def test_a_cache_read_counts_toward_input_only_when_flagged(self) -> None:
        usage = Usage(uncached_input=60, cache_read=50)
        assert budget_breach(_limits(max_input_tokens=100, count_cached_input=False), usage, None) is None
        breach = budget_breach(_limits(max_input_tokens=100, count_cached_input=True), usage, None)
        assert breach == ("input_tokens", 110.0, 100.0)

    def test_a_cache_creation_counts_toward_input_only_when_flagged(self) -> None:
        usage = Usage(uncached_input=60, cache_creation=50)
        assert budget_breach(_limits(max_input_tokens=100, count_cache_creation=False), usage, None) is None
        breach = budget_breach(_limits(max_input_tokens=100, count_cache_creation=True), usage, None)
        assert breach == ("input_tokens", 110.0, 100.0)

    def test_a_flagged_cache_bucket_reaches_the_total_too(self) -> None:
        usage = Usage(uncached_input=10, output=10, cache_read=100)
        limits = _limits(max_total_tokens=100, count_cached_input=True)
        assert budget_breach(limits, usage, None) == ("total_tokens", 120.0, 100.0)


class TestUnreportedBuckets:
    def test_a_bucket_nobody_measured_counts_as_nothing(self) -> None:
        """A budget cannot be enforced on a number that was never reported."""
        assert budget_breach(_limits(max_input_tokens=1), Usage(output=99), None) is None

    def test_an_unpriced_run_never_breaches_the_usd_cap(self) -> None:
        """The monitor reports that as ``unenforceable``; it is not a breach."""
        assert budget_breach(_limits(max_usd=0.01), Usage(output=10**6), None) is None

    def test_a_measured_zero_spends_nothing_against_its_cap(self) -> None:
        assert budget_breach(_limits(max_output_tokens=1), Usage(output=0), None) is None

    def test_a_cap_of_zero_is_unrepresentable(self) -> None:
        """The schema refuses it, so no run can be capped at spending nothing."""
        with pytest.raises(ValidationError, match="greater than or equal to 1"):
            _limits(max_output_tokens=0)


_BREACHES: list[tuple[str, dict[str, object], Usage, float | None]] = [
    ("input_tokens", {"max_input_tokens": 1}, Usage(uncached_input=2), None),
    ("output_tokens", {"max_output_tokens": 1}, Usage(output=2), None),
    ("total_tokens", {"max_total_tokens": 1}, Usage(output=2), None),
    ("usd", {"max_usd": 1.0}, Usage(), 2.0),
]
"""One cap over its limit per budget name, driving the real producer."""


class TestTheBudgetNameIsAClosedSet:
    """Every name ``budget_breach`` can produce, and nothing else."""

    @pytest.mark.parametrize(("name", "caps", "usage", "cost"), _BREACHES, ids=str)
    def test_each_cap_reports_its_own_name(
        self, name: str, caps: dict[str, object], usage: Usage, cost: float | None
    ) -> None:
        breach = budget_breach(_limits(**caps), usage, cost)
        assert breach is not None
        assert breach.budget == name

    def test_the_producer_can_reach_every_name_the_type_allows(self) -> None:
        """Drives the real producer and compares what it emits against the alias — surjectivity,
        which the case-by-case test above does not check. A list, not a set: a duplicate name is
        the drift this exists to catch, and a set would absorb it."""
        produced = [budget_breach(_limits(**caps), usage, cost) for _name, caps, usage, cost in _BREACHES]
        names = [breach.budget for breach in produced if breach is not None]
        assert sorted(names) == sorted(get_args(BudgetName))
