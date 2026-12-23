"""``check_identities``: the two ways a trajectory's own numbers can disagree with themselves."""

from __future__ import annotations

from coder_eval.kernel.identities import check_identities
from coder_eval.schema.records.common import Reconciliation, Timing, Usage
from coder_eval.schema.records.extension import ModelSpend
from tests import factories


def _trajectory(*, steps=None, **extension):
    return factories.trajectory(steps, **extension)


def _entry(**overrides):
    """A turn entry whose tokens are vacuous unless a case says otherwise."""
    return factories.turn_entry(**({"usage": Usage()} | overrides))


def _tiling_timing() -> Timing:
    return Timing(head_ms=100.0, generation_ms=200.0, tool_ms=50.0, tail_ms=10.0)


class TestTokens:
    def test_a_trajectory_whose_parts_add_up_holds(self) -> None:
        steps = [factories.user_step(1, 1), factories.agent_step(2, 1, usage=Usage(uncached_input=10, output=5))]
        trajectory = _trajectory(
            steps=steps,
            usage=Usage(uncached_input=10, output=5),
            turns=[_entry(usage=Usage(uncached_input=10, output=5), duration_ms=360.0)],
        )
        assert check_identities(trajectory) == []

    def test_a_turn_bucket_off_by_one_is_named(self) -> None:
        steps = [factories.user_step(1, 1), factories.agent_step(2, 1, usage=Usage(uncached_input=9, output=5))]
        trajectory = _trajectory(
            steps=steps,
            usage=Usage(uncached_input=10, output=5),
            turns=[_entry(usage=Usage(uncached_input=10, output=5), duration_ms=360.0)],
        )
        problems = check_identities(trajectory)
        assert any("turn 1 attempt 1: uncached_input" in problem for problem in problems)

    def test_a_residual_closes_the_gap(self) -> None:
        steps = [factories.user_step(1, 1), factories.agent_step(2, 1, usage=Usage(uncached_input=9, output=5))]
        residual = Reconciliation(uncached_input=1, output=0, cache_creation=0, cache_read=0, note="n")
        trajectory = _trajectory(
            steps=steps,
            usage=Usage(uncached_input=10, output=5),
            turns=[_entry(usage=Usage(uncached_input=10, output=5), duration_ms=360.0, reconciliation=residual)],
        )
        assert check_identities(trajectory) == []

    def test_a_split_by_model_one_token_off_is_named(self) -> None:
        usage = Usage(uncached_input=10, output=5)
        steps = [factories.user_step(1, 1), factories.agent_step(2, 1, usage=usage)]
        split = {
            "a": ModelSpend(usage=Usage(uncached_input=6, output=3)),
            "b": ModelSpend(usage=Usage(uncached_input=3, output=2)),
        }
        trajectory = _trajectory(
            steps=steps, usage=usage, turns=[_entry(usage=usage, duration_ms=360.0, by_model=split)]
        )
        problems = check_identities(trajectory)
        assert len(problems) == 1
        assert problems[0].startswith("turn 1 attempt 1 by model: uncached_input reports 10 but its parts book 9")

    def test_a_split_by_model_that_adds_up_holds(self) -> None:
        usage = Usage(uncached_input=10, output=5)
        steps = [factories.user_step(1, 1), factories.agent_step(2, 1, usage=usage)]
        split = {
            "a": ModelSpend(usage=Usage(uncached_input=7, output=3)),
            "b": ModelSpend(usage=Usage(uncached_input=3, output=2)),
        }
        trajectory = _trajectory(
            steps=steps, usage=usage, turns=[_entry(usage=usage, duration_ms=360.0, by_model=split)]
        )
        assert check_identities(trajectory) == []

    def test_a_root_total_that_is_not_its_turns_is_named(self) -> None:
        steps = [factories.user_step(1, 1), factories.agent_step(2, 1, usage=Usage(uncached_input=10, output=5))]
        trajectory = _trajectory(
            steps=steps,
            usage=Usage(uncached_input=999, output=5),
            turns=[_entry(usage=Usage(uncached_input=10, output=5), duration_ms=360.0)],
        )
        assert any("the trajectory: uncached_input" in problem for problem in check_identities(trajectory))

    def test_a_bucket_nobody_totalled_is_not_checked(self) -> None:
        steps = [factories.user_step(1, 1), factories.agent_step(2, 1, usage=Usage(cache_read=42))]
        trajectory = _trajectory(steps=steps, usage=Usage(), turns=[_entry(duration_ms=360.0)])
        assert check_identities(trajectory) == []

    def test_a_sub_agent_step_counts_toward_its_turn(self) -> None:
        steps = [
            factories.user_step(1, 1),
            factories.agent_step(2, 1, usage=Usage(uncached_input=6, output=3)),
            factories.agent_step(3, 1, usage=Usage(uncached_input=4, output=2), thread_id="t1"),
        ]
        trajectory = _trajectory(
            steps=steps,
            usage=Usage(uncached_input=10, output=5),
            turns=[_entry(usage=Usage(uncached_input=10, output=5), duration_ms=360.0)],
        )
        assert check_identities(trajectory) == []


class TestTheClock:
    def test_the_four_buckets_tiling_the_turn_holds(self) -> None:
        turns = [_entry(timing=_tiling_timing(), duration_ms=360.0)]
        assert check_identities(_trajectory(usage=Usage(), turns=turns)) == []

    def test_a_sum_under_the_turn_says_booked_nowhere(self) -> None:
        turns = [_entry(timing=_tiling_timing(), duration_ms=500.0)]
        problems = check_identities(_trajectory(usage=Usage(), turns=turns))
        assert any("booked nowhere" in problem for problem in problems)

    def test_a_sum_over_the_turn_says_booked_twice(self) -> None:
        turns = [_entry(timing=_tiling_timing(), duration_ms=200.0)]
        problems = check_identities(_trajectory(usage=Usage(), turns=turns))
        assert any("booked twice" in problem for problem in problems)

    def test_a_turn_without_a_generation_cannot_be_tiled(self) -> None:
        turns = [_entry(timing=Timing(), duration_ms=500.0)]
        assert check_identities(_trajectory(usage=Usage(), turns=turns)) == []

    def test_an_unmeasured_generation_still_bounds_what_was_measured(self) -> None:
        """Where the stamps are least trustworthy, the weaker rule is the only one left.

        A tool span the harness stamped hours long inside a turn the kernel timed in
        milliseconds is not a tiling question: nothing inside a turn can outlast it.
        """
        timing = Timing(generation_ms=None, tool_ms=9_000_000.0)
        turns = [_entry(timing=timing, duration_ms=500.0)]
        problems = check_identities(_trajectory(usage=Usage(), turns=turns))
        assert any("booked twice" in problem for problem in problems)

    def test_measured_buckets_that_fit_inside_an_untiled_turn_hold(self) -> None:
        turns = [_entry(timing=Timing(generation_ms=None, tool_ms=50.0, head_ms=10.0), duration_ms=500.0)]
        assert check_identities(_trajectory(usage=Usage(), turns=turns)) == []

    def test_an_untiled_turn_with_no_duration_is_skipped(self) -> None:
        turns = [_entry(timing=Timing(generation_ms=None, tool_ms=50.0), duration_ms=None)]
        assert check_identities(_trajectory(usage=Usage(), turns=turns)) == []

    def test_a_measured_generation_with_an_unmeasured_end_is_named(self) -> None:
        turns = [_entry(timing=Timing(generation_ms=200.0), duration_ms=200.0)]
        problems = check_identities(_trajectory(usage=Usage(), turns=turns))
        assert any("cannot be checked" in problem for problem in problems)

    def test_an_unmeasured_tool_bucket_counts_as_nothing(self) -> None:
        timing = Timing(head_ms=100.0, generation_ms=200.0, tool_ms=None, tail_ms=10.0)
        turns = [_entry(timing=timing, duration_ms=310.0)]
        assert check_identities(_trajectory(usage=Usage(), turns=turns)) == []


def test_a_trajectory_with_no_extension_says_so() -> None:
    from coder_eval.schema.records.atif import AtifAgent, Step, Trajectory

    bare = Trajectory(agent=AtifAgent(name="pi", version="1"), steps=[Step(step_id=1, source="user", message="go")])
    assert check_identities(bare) == ["the trajectory carries no coder_eval extension, so nothing states its totals"]


class TestTheRoundedExtension:
    """The extension durations are rounded to the microsecond (arch#values-records), and the identities read them."""

    def test_microsecond_buckets_still_tile_the_turn_after_the_rounding(self) -> None:
        timing = Timing(head_ms=0.001 + 0.002, generation_ms=1.0 + 0.1 + 0.2, tool_ms=0.0, tail_ms=0.004)
        turn = (0.001 + 0.002) + (1.0 + 0.1 + 0.2) + 0.004
        assert check_identities(_trajectory(usage=Usage(), turns=[_entry(timing=timing, duration_ms=turn)])) == []

    def test_a_sub_microsecond_bucket_does_not_tile_after_the_rounding(self) -> None:
        """The invariant the rounding needs: the kernel stamps every bucket in whole microseconds."""
        timing = Timing(head_ms=0.0004, generation_ms=0.0004, tool_ms=None, tail_ms=0.0004)
        assert check_identities(_trajectory(usage=Usage(), turns=[_entry(timing=timing, duration_ms=0.0012)])) != []
