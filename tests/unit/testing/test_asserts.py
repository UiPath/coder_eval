"""The kit's assertions: what a harness package checks its decoder with, without reaching past it."""

from __future__ import annotations

import pytest

from coder_eval.schema.records.common import Outcome, Timing, Usage
from coder_eval.schema.records.stream import HarnessLine
from coder_eval.testing import assert_buckets, assert_followed, assert_identities, assert_turn_outcomes, harness_line
from tests import factories


def _trajectory(steps=None, **extension):
    return factories.trajectory(steps, **extension)


def _tiling() -> Timing:
    return Timing(head_ms=100.0, generation_ms=200.0, tool_ms=50.0, tail_ms=10.0)


class TestAssertIdentities:
    def test_a_trajectory_that_holds_passes(self) -> None:
        steps = [factories.user_step(1, 1), factories.agent_step(2, 1, usage=Usage(uncached_input=10, output=5))]
        entry = factories.turn_entry(usage=Usage(uncached_input=10, output=5), timing=_tiling(), duration_ms=360.0)
        assert_identities(_trajectory(steps, usage=Usage(uncached_input=10, output=5), turns=[entry]))

    def test_a_bucket_off_by_one_raises_and_names_it(self) -> None:
        steps = [factories.user_step(1, 1), factories.agent_step(2, 1, usage=Usage(uncached_input=9, output=5))]
        entry = factories.turn_entry(usage=Usage(uncached_input=10, output=5), timing=_tiling(), duration_ms=360.0)
        with pytest.raises(AssertionError, match="uncached_input"):
            assert_identities(_trajectory(steps, usage=Usage(uncached_input=10, output=5), turns=[entry]))

    def test_an_untiled_turn_says_booked_nowhere(self) -> None:
        entry = factories.turn_entry(usage=Usage(), timing=_tiling(), duration_ms=999.0)
        with pytest.raises(AssertionError, match="booked nowhere"):
            assert_identities(_trajectory(usage=Usage(), turns=[entry]))

    def test_an_over_tiled_turn_says_booked_twice(self) -> None:
        entry = factories.turn_entry(usage=Usage(), timing=_tiling(), duration_ms=100.0)
        with pytest.raises(AssertionError, match="booked twice"):
            assert_identities(_trajectory(usage=Usage(), turns=[entry]))

    def test_every_problem_is_listed_at_once(self) -> None:
        steps = [factories.user_step(1, 1), factories.agent_step(2, 1, usage=Usage(uncached_input=9, output=4))]
        entry = factories.turn_entry(usage=Usage(uncached_input=10, output=5), timing=_tiling(), duration_ms=999.0)
        with pytest.raises(AssertionError) as raised:
            assert_identities(_trajectory(steps, usage=Usage(uncached_input=10, output=5), turns=[entry]))
        assert str(raised.value).count("\n") >= 3, "a reader fixes every problem in one pass"


class TestAssertBuckets:
    def _with(self, **buckets: int | None):
        steps = [factories.user_step(1, 1), factories.agent_step(2, 1, usage=Usage(**buckets))]
        return _trajectory(steps, usage=Usage(), turns=[])

    def test_a_reported_bucket_passes(self) -> None:
        assert_buckets(self._with(output=5), {"output": "reported"})

    def test_a_bucket_the_decoder_stopped_reading_is_caught(self) -> None:
        """The totals move together, so no identity can see this."""
        with pytest.raises(AssertionError, match="reports no cache_read"):
            assert_buckets(self._with(output=5), {"cache_read": "reported"})

    def test_an_absent_bucket_passes(self) -> None:
        assert_buckets(self._with(output=5), {"cache_read": "absent"})

    def test_a_bucket_that_should_be_absent_and_is_not_is_caught(self) -> None:
        with pytest.raises(AssertionError, match="reports cache_read=7"):
            assert_buckets(self._with(output=5, cache_read=7), {"cache_read": "absent"})

    def test_a_measured_zero_counts_as_reported(self) -> None:
        assert_buckets(self._with(output=0), {"output": "reported"})

    def test_several_buckets_are_checked_at_once(self) -> None:
        assert_buckets(self._with(output=5, cache_read=1), {"output": "reported", "cache_creation": "absent"})

    def test_an_unknown_bucket_name_raises(self) -> None:
        with pytest.raises(ValueError, match="unknown token bucket"):
            assert_buckets(self._with(output=5), {"tokens": "reported"})  # type: ignore[dict-item]

    def test_a_trajectory_with_no_agent_step_passes_absent_vacuously(self) -> None:
        empty = _trajectory([factories.user_step(1, 1)], usage=Usage(), turns=[])
        assert_buckets(empty, {"output": "absent"})

    def test_a_trajectory_with_no_agent_step_fails_reported(self) -> None:
        """The one shape where a decoder produced nothing at all, and nothing else would say so."""
        empty = _trajectory([factories.user_step(1, 1)], usage=Usage(), turns=[])
        with pytest.raises(AssertionError, match="no generation at all"):
            assert_buckets(empty, {"output": "reported"})

    def test_a_failure_names_the_step_by_its_own_id(self) -> None:
        steps = [factories.user_step(1, 1), factories.agent_step(2, 1, usage=Usage(output=5))]
        with pytest.raises(AssertionError, match="step 2 reports no cache_read"):
            assert_buckets(_trajectory(steps, usage=Usage(), turns=[]), {"cache_read": "reported"})

    def test_a_sub_agent_step_is_not_checked(self) -> None:
        """A harness reports its own buckets; a child's are the child's."""
        steps = [
            factories.user_step(1, 1),
            factories.agent_step(2, 1, usage=Usage(output=5)),
            factories.agent_step(3, 1, usage=Usage(), thread_id="t1"),
        ]
        assert_buckets(_trajectory(steps, usage=Usage(), turns=[]), {"output": "reported"})


class TestAssertTurnOutcomes:
    """A replay's usual assertion, so a plugin's own suite never imports `records.views`."""

    def test_the_turns_it_names_in_order_pass(self) -> None:
        turns = [factories.turn_entry(1), factories.turn_entry(2, outcome=Outcome.CRASHED)]
        assert_turn_outcomes(_trajectory(turns=turns), [Outcome.COMPLETED, Outcome.CRASHED])

    def test_a_different_outcome_is_named_in_the_failure(self) -> None:
        turns = [factories.turn_entry(1, outcome=Outcome.TIMEOUT)]
        with pytest.raises(AssertionError, match=r"\['TIMEOUT'\], not \['COMPLETED'\]"):
            assert_turn_outcomes(_trajectory(turns=turns), [Outcome.COMPLETED])

    def test_a_turn_count_that_differs_fails(self) -> None:
        with pytest.raises(AssertionError, match=r"\[\], not \['COMPLETED'\]"):
            assert_turn_outcomes(_trajectory(turns=[]), [Outcome.COMPLETED])


def _followed(*texts: str, stream: str = "journal") -> list[HarnessLine]:
    return [harness_line(text, src="follow", stream=stream) for text in texts]


class TestAssertFollowed:
    """What a following harness checks of the stored ``follow`` lines; the other lines are not its."""

    def test_the_lines_of_its_stream_in_order_pass(self) -> None:
        lines = [harness_line("a"), *_followed("a", "b"), *_followed("c", stream="other")]
        assert_followed(lines, "journal", ["a", "b"])

    @pytest.mark.parametrize(
        ("lines", "found"),
        [
            pytest.param(_followed("a", "a", "b"), ["a", "a", "b"], id="a duplicated line"),
            pytest.param(_followed("a"), ["a"], id="a missing line"),
            pytest.param(_followed("b", "a"), ["b", "a"], id="the wrong order"),
            pytest.param([*_followed("a"), *_followed("b", stream="other")], ["a"], id="a line of another stream"),
            pytest.param([*_followed("a"), harness_line("b")], ["a"], id="a stdout line with the same text"),
        ],
    )
    def test_lines_that_differ_fail_and_name_both_lists(self, lines: list[HarnessLine], found: list[str]) -> None:
        with pytest.raises(AssertionError) as raised:
            assert_followed(lines, "journal", ["a", "b"])
        assert str(raised.value) == f"the 'journal' follow lines are {found!r}, not ['a', 'b']"
