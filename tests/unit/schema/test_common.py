"""The summing helpers every surface adds with, and the one place they live."""

from __future__ import annotations

import math

import pytest

from coder_eval.schema.records.common import (
    ReplicateKey,
    Usage,
    sum_costs,
    sum_int_measured,
    sum_measured,
    sum_usage,
)


class TestSumIntMeasured:
    def test_nothing_measured_is_none(self) -> None:
        assert sum_int_measured([None, None]) is None

    def test_an_empty_sequence_is_none(self) -> None:
        assert sum_int_measured([]) is None

    def test_a_measured_zero_is_a_zero(self) -> None:
        assert sum_int_measured([0, None]) == 0

    def test_measured_values_add_and_absences_are_skipped(self) -> None:
        assert sum_int_measured([3, None, 4]) == 7


class TestSumMeasured:
    def test_nothing_measured_is_none(self) -> None:
        assert sum_measured([None]) is None

    def test_a_measured_zero_is_a_zero(self) -> None:
        assert sum_measured([0.0]) == 0.0

    def test_a_non_finite_value_is_not_a_measurement(self) -> None:
        """One ``nan`` bucket would otherwise make a whole record's total ``nan``."""
        assert sum_measured([1.5, math.nan, math.inf]) == pytest.approx(1.5)

    def test_only_non_finite_values_measure_nothing(self) -> None:
        assert sum_measured([math.nan]) is None


class TestSumUsage:
    def test_a_bucket_nobody_measured_stays_none(self) -> None:
        total = sum_usage(Usage(output=3), Usage(output=4))
        assert total.output == 7
        assert total.uncached_input is None
        assert total.cache_read is None

    def test_a_measured_zero_stays_a_zero(self) -> None:
        assert sum_usage(Usage(cache_creation=0), Usage(output=1)).cache_creation == 0

    def test_it_adds_bucket_by_bucket_not_report_by_report(self) -> None:
        """A harness that counts output and never mentions the cache keeps its cache absent."""
        total = sum_usage(Usage(uncached_input=10, output=2), Usage(output=3, cache_read=40))
        assert (total.uncached_input, total.output, total.cache_read) == (10, 5, 40)
        assert total.cache_creation is None

    def test_reasoning_is_summed_too(self) -> None:
        assert sum_usage(Usage(reasoning=5), Usage(reasoning=6)).reasoning == 11

    def test_no_reports_at_all_measures_nothing(self) -> None:
        assert sum_usage() == Usage()


def test_sum_costs_never_invents_a_zero() -> None:
    assert sum_costs(None, None) is None
    assert sum_costs(None, 1.5) == pytest.approx(1.5)


def test_views_still_re_exports_the_two_helpers_it_moved() -> None:
    """``views`` kept its names, so no caller had to change when they moved here."""
    from coder_eval.schema.records import views

    assert views.sum_int_measured is sum_int_measured
    assert views.sum_measured is sum_measured


def test_a_replicate_label_is_variant_task_and_two_digit_index() -> None:
    key = ReplicateKey(variant_id="default", task_id="a/b", replicate=3)
    assert key.label == "default/a/b/03"
    assert "label" not in key.model_dump()


def test_a_replicate_key_prints_as_its_label() -> None:
    key = ReplicateKey(variant_id="default", task_id="t", replicate=0)
    assert (str(key), f"{key}") == ("default/t/00", "default/t/00")
