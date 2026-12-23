"""``RunLimits``: bounds, defaults, the round trip and the token budgeting arithmetic."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from coder_eval.schema.inputs.limits import DEFAULT_STOP_EARLY_GATE_THRESHOLD, RunLimits


def test_an_empty_block_is_valid() -> None:
    limits = RunLimits()
    assert limits.max_tool_calls is None
    assert limits.max_turns is None
    assert limits.max_usd is None
    assert limits.task_timeout is None
    assert limits.turn_timeout is None
    assert limits.max_turn_retries is None


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("max_input_tokens", 1000),
        ("max_output_tokens", 1000),
        ("max_total_tokens", 1000),
        ("max_usd", 1.5),
        ("max_tool_calls", 10),
        ("max_turns", 10),
        ("expected_tool_calls", 10),
        ("expected_turns", 10),
        ("task_timeout", 600),
        ("turn_timeout", 60),
        ("max_turn_retries", 0),
        ("max_turn_retries", 3),
    ],
)
def test_one_field_alone_is_valid(field: str, value: float) -> None:
    assert getattr(RunLimits(**{field: value}), field) == value


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("max_tool_calls", 0),
        ("max_tool_calls", -1),
        ("max_turns", 0),
        ("max_turns", -1),
        ("expected_tool_calls", 0),
        ("expected_turns", 0),
        ("max_input_tokens", 0),
        ("max_output_tokens", 0),
        ("max_total_tokens", 0),
        ("max_usd", 0.0),
        ("max_usd", -1.0),
        ("task_timeout", 29),
        ("turn_timeout", 9),
        ("stop_early_gate_threshold", -0.1),
        ("stop_early_gate_threshold", 1.1),
        ("max_turn_retries", -1),
    ],
)
def test_a_value_outside_the_bound_is_rejected(field: str, value: float) -> None:
    with pytest.raises(ValidationError):
        RunLimits(**{field: value})


@pytest.mark.parametrize(("field", "value"), [("task_timeout", 30), ("turn_timeout", 10)])
def test_a_value_at_the_bound_is_accepted(field: str, value: int) -> None:
    assert getattr(RunLimits(**{field: value}), field) == value


def test_the_cache_flags_default_off() -> None:
    limits = RunLimits()
    assert limits.count_cached_input is False
    assert limits.count_cache_creation is False


def test_the_gate_threshold_defaults_to_strict_and() -> None:
    assert RunLimits().stop_early_gate_threshold == DEFAULT_STOP_EARLY_GATE_THRESHOLD == 1.0


def test_an_unknown_field_is_rejected() -> None:
    with pytest.raises(ValidationError, match="max_iterations"):
        RunLimits(max_iterations=3)


def test_every_field_round_trips() -> None:
    limits = RunLimits(
        max_tool_calls=5,
        max_turns=4,
        expected_tool_calls=3,
        expected_turns=2,
        task_timeout=900,
        turn_timeout=120,
        max_turn_retries=0,
        max_input_tokens=1,
        max_output_tokens=2,
        max_total_tokens=3,
        max_usd=4.0,
        count_cached_input=True,
        count_cache_creation=True,
        stop_early=False,
        stop_early_gate_threshold=0.5,
    )
    assert RunLimits.model_validate(limits.model_dump()) == limits


def test_an_expected_target_above_the_hard_cap_is_allowed() -> None:
    assert RunLimits(max_tool_calls=5, expected_tool_calls=50).expected_tool_calls == 50


BUCKETS = {"uncached_input": 100, "output": 20, "cache_creation": 7, "cache_read": 3}


def test_budgeted_tokens_counts_neither_cache_bucket_by_default() -> None:
    assert RunLimits().budgeted_tokens(**BUCKETS) == (100, 20, 120)


def test_budgeted_tokens_counts_cache_creation_when_flagged() -> None:
    assert RunLimits(count_cache_creation=True).budgeted_tokens(**BUCKETS) == (107, 20, 127)


def test_budgeted_tokens_counts_cached_reads_when_flagged() -> None:
    assert RunLimits(count_cached_input=True).budgeted_tokens(**BUCKETS) == (103, 20, 123)


def test_budgeted_tokens_counts_both_when_both_are_flagged() -> None:
    limits = RunLimits(count_cache_creation=True, count_cached_input=True)
    assert limits.budgeted_tokens(**BUCKETS) == (110, 20, 130)


def test_budgeted_tokens_of_nothing_is_zero() -> None:
    zero = dict.fromkeys(BUCKETS, 0)
    assert RunLimits().budgeted_tokens(**zero) == (0, 0, 0)
