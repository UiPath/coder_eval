"""``kernel/timing.py`` — the one generation-window arithmetic every harness shares.

It is the sensor for the arithmetic itself, as distinct
from the reducer tests, which pin that the reducer feeds it the right bounds and spans.
"""

from __future__ import annotations

import inspect
import math
import os
import time
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from coder_eval.kernel.timing import (
    Clock,
    TurnClock,
    WallClock,
    Window,
    at_epoch_ms,
    at_ms,
    bounded_spans,
    busy_ms,
    clipped,
    close_window,
    decompose_turn,
    elapsed_ms,
    epoch_stamp,
    subtract_tool_time,
    unaccounted_ms,
    union_ms,
)
from tests.unit.kernel.conftest import BASE, at


class TestAtMsAndElapsedMs:
    """The two primitives every other duration in the package is built from."""

    def test_at_ms_round_trips_with_elapsed_ms(self) -> None:
        assert elapsed_ms(BASE, at_ms(BASE, 1234.5)) == pytest.approx(1234.5)

    def test_elapsed_ms_is_signed_not_clamped(self) -> None:
        """A caller that wants a measured zero clamps at its own site, as ``Window`` does."""
        assert elapsed_ms(at(1000), BASE) == pytest.approx(-1000.0)

    def test_a_mixed_pair_names_the_function(self) -> None:
        with pytest.raises(TypeError, match="elapsed_ms"):
            elapsed_ms(BASE, BASE.replace(tzinfo=UTC))


class TestAtEpochMs:
    """The seam every ``CLI_EPOCH_MS`` decoder converts a harness-embedded stamp through."""

    def test_a_stamp_is_the_naive_utc_instant_it_names(self) -> None:
        assert at_epoch_ms(1_800_000_000_000) == datetime(2027, 1, 15, 8, 0)  # noqa: DTZ001 — naive, like every recorded stamp

    @pytest.mark.parametrize(
        "value",
        [float("nan"), float("inf"), float("-inf"), 1e15, -1e15],
        ids=["nan", "inf", "-inf", "too-large", "too-small"],
    )
    def test_a_value_no_datetime_can_hold_names_no_instant(self, value: float) -> None:
        """``json.loads`` reads ``NaN`` and ``Infinity``, so a real stream can carry one.

        A decoder is pure and total: an unconvertible stamp is one unmeasured bound, not an
        exception that costs the turn a crash and kills the child.
        """
        assert at_epoch_ms(value) is None


class TestEpochStamp:
    """One stamp a decoder read off a stored line, whatever JSON value the line carried there."""

    STAMP_MS = 1770679016802
    STAMP = datetime(2026, 2, 9, 23, 16, 56, 802000)  # noqa: DTZ001 — naive UTC, the basis every record stamp shares

    def test_an_epoch_stamp_is_the_naive_utc_instant_it_names(self) -> None:
        assert epoch_stamp(self.STAMP_MS) == self.STAMP

    def test_a_float_stamp_is_the_same_instant(self) -> None:
        assert epoch_stamp(float(self.STAMP_MS)) == self.STAMP

    @pytest.mark.parametrize("value", [None, "1770679016802", True, False, [1], {"ms": 1}])
    def test_a_stamp_that_is_not_a_number_is_no_stamp(self, value: Any) -> None:
        """A ``bool`` is an ``int`` to Python and never a stamp."""
        assert epoch_stamp(value) is None

    @pytest.mark.parametrize(
        "value",
        [math.nan, math.inf, -math.inf, 1e15, -1e15, 10**400],
        ids=["nan", "inf", "-inf", "too-large", "too-small", "huge-int"],
    )
    def test_a_stamp_no_datetime_can_hold_is_no_stamp(self, value: float) -> None:
        """``json.loads`` reads ``NaN`` and ``Infinity`` by default, so a stream can carry one.

        A decoder that raised on one would cost the whole turn a ``agent_crash`` and kill the child,
        where an unmeasurable bound is worth exactly one ``None``.
        """
        assert epoch_stamp(value) is None


class TestTheOneStampBasis:
    """The clock the runner stamps with and `at_epoch_ms` must name the same instant.

    A ``CLI_EPOCH_MS`` turn tiles only when they do: the turn bracket comes from the stamps
    `WallClock` and `TurnClock` write, and the generation windows come from the epoch stamps the
    CLI embedded. The host's timezone is forced away from UTC here because that is the only
    place the defect this pins was visible — the exported fixtures derive their own ``t`` from
    the embedded stamp, so only a real CLI on a real runner could ever disagree (arch#values-records).
    """

    @pytest.fixture
    def off_utc(self) -> Iterator[None]:
        """This process, for the length of one case, on a timezone that is not UTC."""
        original = os.environ.get("TZ")
        os.environ["TZ"] = "America/Los_Angeles"
        time.tzset()
        try:
            yield
        finally:
            if original is None:
                del os.environ["TZ"]
            else:
                os.environ["TZ"] = original
            time.tzset()

    @pytest.mark.skipif(not hasattr(time, "tzset"), reason="time.tzset is POSIX only")
    @pytest.mark.parametrize("clock", [WallClock, TurnClock], ids=["wall", "turn"])
    def test_a_clock_stamp_brackets_an_embedded_epoch_stamp(self, clock: type[Clock], off_utc: None) -> None:
        before = clock().now()
        embedded = at_epoch_ms(time.time() * 1000.0)
        after = clock().now()
        assert embedded is not None
        assert before <= embedded <= after, (before, embedded, after)


class TestCloseWindow:
    """The raw window: where it opens, where it ends, and the clamp.

    The tool subtraction lives in ``subtract_tool_time``, where it happens once for every
    harness instead of once per reducer. What is left here is the part that is genuinely
    per-reducer: the mark.
    """

    def test_the_window_is_the_whole_span_from_the_mark(self) -> None:
        window = close_window(mark=BASE, now=at(1000))
        assert window == Window(started_at=BASE, completed_at=at(1000))
        assert window.duration_ms == pytest.approx(1000.0)

    def test_the_mark_is_the_only_opener(self) -> None:
        """A harness stamp cannot move the start back over the previous window.

        An opener at the emission's own first stamp would let a stamp that goes backwards
        overlap the window before it, and book the overlap in both. No argument can do it.
        """
        assert "item_start" not in inspect.signature(close_window).parameters

    def test_an_inverted_window_clamps_to_zero_rather_than_going_negative(self) -> None:
        window = close_window(mark=at(1000), now=BASE)
        assert (window.started_at, window.completed_at) == (at(1000), BASE)
        assert window.duration_ms == 0.0

    def test_a_window_is_frozen(self) -> None:
        window = close_window(mark=BASE, now=at(1000))
        with pytest.raises(AttributeError):
            window.started_at = at(5)  # type: ignore[misc]

    def test_mark_is_keyword_only_and_has_no_default(self) -> None:
        # A reducer cannot open a window without STATING what it tiles from.
        with pytest.raises(TypeError):
            close_window(BASE, at(1000))  # type: ignore[misc]
        with pytest.raises(TypeError):
            close_window(now=at(1000))  # type: ignore[call-arg]

    def test_it_takes_no_span_arguments(self) -> None:
        """The subtraction is central, so a window cannot be handed spans to take out itself.

        A reducer passing ``closed_spans=`` would otherwise keep compiling while its tool time
        was silently subtracted a second time in ``subtract_tool_time``.
        """
        with pytest.raises(TypeError):
            close_window(mark=BASE, now=at(1000), closed_spans=[])  # type: ignore[call-arg]
        with pytest.raises(TypeError):
            close_window(mark=BASE, now=at(1000), open_started_ats=[])  # type: ignore[call-arg]


class TestNaiveAwareMix:
    """A mixed naive/aware pair fails loudly at the seam, not cryptically inside it.

    Bare arithmetic raises ``TypeError: can't subtract offset-naive and offset-aware datetimes``,
    which names neither the field nor the harness. Unreachable from this repository — every
    stamp the kernel writes is naive UTC. The exposure is a harness package registered through
    the SPI, which a lint rule scoped to this tree could never see. That is why this is a guard
    and not a rule.
    """

    AWARE = BASE.replace(tzinfo=UTC)

    def test_a_mixed_head_names_the_field(self) -> None:
        with pytest.raises(TypeError, match="head_ms"):
            decompose_turn(
                first_started_at=self.AWARE,
                last_completed_at=None,
                agent_started_at=BASE,
                agent_ended_at=None,
                tool_spans=[],
            )

    def test_a_mixed_tail_names_the_field(self) -> None:
        with pytest.raises(TypeError, match="tail_ms"):
            decompose_turn(
                first_started_at=None,
                last_completed_at=self.AWARE,
                agent_started_at=None,
                agent_ended_at=BASE,
                tool_spans=[],
            )

    def test_a_mixed_busy_ms_window_names_the_field(self) -> None:
        with pytest.raises(TypeError, match="busy_ms window"):
            busy_ms([(BASE, at(500))], BASE, self.AWARE)

    def test_a_mixed_span_start_is_caught_too_and_not_by_the_bare_comparison(self) -> None:
        """The clipping compares each span against the window.

        Left unguarded that raises "can't compare offset-naive and offset-aware datetimes" — the
        exact message this replaces — so checking only the bounds would leave the guard not
        covering its own function.
        """
        with pytest.raises(TypeError, match="tool span's start"):
            busy_ms([(self.AWARE, self.AWARE)], BASE, at(1000))

    def test_a_mixed_span_end_is_caught_by_its_own_branch(self) -> None:
        """A span whose start matches the window and whose end does not must still raise,
        otherwise that branch is live, reachable and unexercised."""
        with pytest.raises(TypeError, match="tool span's end"):
            busy_ms([(BASE, self.AWARE)], BASE, at(1000))

    def test_one_wording_for_every_call_site(self) -> None:
        """One helper, so one template — checked across every call site.

        Two inline guards would drift, and a test asserting the text would then pin only
        whichever one it happened to call. What varies between sites is deliberate and only
        that: the field name, and which side is aware.
        """
        advice: set[str] = set()
        for call in (
            lambda: decompose_turn(
                first_started_at=self.AWARE,
                last_completed_at=None,
                agent_started_at=BASE,
                agent_ended_at=None,
                tool_spans=[],
            ),  # head
            lambda: decompose_turn(
                first_started_at=None,
                last_completed_at=self.AWARE,
                agent_started_at=None,
                agent_ended_at=BASE,
                tool_spans=[],
            ),  # tail
            lambda: busy_ms([(BASE, at(500))], BASE, self.AWARE),  # window bounds
            lambda: busy_ms([(self.AWARE, self.AWARE)], BASE, at(1000)),  # span start
            lambda: busy_ms([(BASE, self.AWARE)], BASE, at(1000)),  # span end
            lambda: elapsed_ms(BASE, self.AWARE),  # the seam's own subtraction
        ):
            with pytest.raises(TypeError) as excinfo:
                call()
            message = str(excinfo.value)
            assert "is timezone-aware and the other is naive" in message
            advice.add(message.split("), ", 1)[1])
        assert len(advice) == 1, advice

    def test_all_naive_is_unchanged(self) -> None:
        assert decompose_turn(
            first_started_at=at(1000),
            last_completed_at=at(2000),
            agent_started_at=BASE,
            agent_ended_at=at(3000),
            tool_spans=[],
        ) == (1000.0, 1000.0)

    def test_all_aware_works_because_the_guard_is_about_the_mix(self) -> None:
        def aware(milliseconds: int) -> datetime:
            return at(milliseconds).replace(tzinfo=UTC)

        assert decompose_turn(
            first_started_at=aware(1000),
            last_completed_at=aware(2000),
            agent_started_at=self.AWARE,
            agent_ended_at=aware(3000),
            tool_spans=[],
        ) == (1000.0, 1000.0)

    def test_an_empty_span_list_is_not_checked_at_all(self) -> None:
        """Not even the bounds, and the mixed case is the one that proves it.

        With no spans the comprehension never runs: nothing is compared and nothing is
        subtracted, so there is no pair for the guard to be about. The naive case would pass
        either way and so could not tell the two behaviours apart.
        """
        assert busy_ms([], BASE, at(1000)) == 0.0
        assert busy_ms([], BASE, self.AWARE) == 0.0


class TestClipped:
    LO, HI = datetime(2026, 1, 1, 0, 0, 1), datetime(2026, 1, 1, 0, 0, 2)  # noqa: DTZ001 — naive UTC, the one stamp basis

    @pytest.mark.parametrize(
        ("moment", "expected"),
        [
            (datetime(2026, 1, 1, 0, 0, 1, 500_000), datetime(2026, 1, 1, 0, 0, 1, 500_000)),  # noqa: DTZ001
            (datetime(2026, 1, 1, 0, 0, 0), datetime(2026, 1, 1, 0, 0, 1)),  # noqa: DTZ001
            (datetime(2026, 1, 1, 0, 0, 3), datetime(2026, 1, 1, 0, 0, 2)),  # noqa: DTZ001
        ],
        ids=["inside", "before", "after"],
    )
    def test_a_moment_moves_into_the_bracket(self, moment: datetime, expected: datetime) -> None:
        assert clipped(moment, lo=self.LO, hi=self.HI) == expected

    def test_a_window_entirely_outside_becomes_zero_length_at_the_nearer_bound(self) -> None:
        late = (datetime(2026, 1, 1, 0, 0, 5), datetime(2026, 1, 1, 0, 0, 6))  # noqa: DTZ001
        assert {clipped(moment, lo=self.LO, hi=self.HI) for moment in late} == {self.HI}

    def test_a_naive_aware_mix_is_refused(self) -> None:
        with pytest.raises(TypeError, match="one stamp is timezone-aware and the other is naive"):
            clipped(self.LO.replace(tzinfo=UTC), lo=self.LO, hi=self.HI)


class TestUnionMs:
    """``union_ms`` is ``busy_ms`` over the spans' own extent."""

    def test_no_spans_is_zero_not_a_min_of_an_empty_sequence(self) -> None:
        assert union_ms([]) == 0.0

    def test_overlapping_spans_are_the_union_not_the_sum(self) -> None:
        # Two 500 ms calls overlapping by 400 ms occupy 600 ms of wall clock.
        assert union_ms([(at(100), at(600)), (at(200), at(700))]) == pytest.approx(600.0)

    def test_disjoint_spans_add(self) -> None:
        assert union_ms([(at(100), at(200)), (at(400), at(900))]) == pytest.approx(600.0)

    def test_the_extent_is_the_spans_own_bounds(self) -> None:
        # No window is passed, so nothing clips: a span far from the origin is measured in full
        # rather than dropped as out of range.
        assert union_ms([(at(10_000), at(10_250))]) == pytest.approx(250.0)


class TestBoundedSpans:
    """The policy half of the union: which calls can contribute an interval at all."""

    def test_a_pair_missing_a_bound_is_dropped(self) -> None:
        assert bounded_spans([(at(100), None), (None, at(200)), (None, None)]) == []

    def test_an_inverted_pair_is_dropped(self) -> None:
        """Which is what keeps ``union_ms``'s "every caller filters" contract true."""
        assert bounded_spans([(at(900), at(800))]) == []

    def test_a_zero_length_pair_is_kept_because_it_was_measured(self) -> None:
        assert bounded_spans([(at(500), at(500))]) == [(at(500), at(500))]

    def test_a_bounded_pair_survives_in_order(self) -> None:
        spans = [(at(400), at(900)), (at(100), at(200))]
        assert bounded_spans(spans) == spans


class TestTurnClock:
    """One ``(wall, monotonic)`` pair per turn, every later stamp derived from it."""

    def test_a_turn_clock_satisfies_the_clock_protocol(self) -> None:
        """The protocol the kernel injects everywhere; its one implementation must fit it."""
        clock: Clock = TurnClock()
        assert isinstance(clock.now(), datetime)

    def test_successive_reads_never_go_backwards(self) -> None:
        clock = TurnClock()
        stamps = [clock.now() for _ in range(50)]
        assert stamps == sorted(stamps)

    def test_a_derived_stamp_advances_by_the_monotonic_delta(self) -> None:
        import time as _time

        clock = TurnClock()
        before = clock.now()
        mono_before = _time.monotonic()
        while _time.monotonic() - mono_before < 0.01:
            pass
        expected_ms = (_time.monotonic() - mono_before) * 1000.0
        assert elapsed_ms(before, clock.now()) == pytest.approx(expected_ms, abs=5.0)

    def test_a_fresh_clock_anchors_on_its_own_pair(self) -> None:
        """Each clock holds its own origin — the per-turn part.

        Note what this deliberately does not assert: that two clocks report different times.
        They should agree, and closely, because both derive from the same monotonic source.
        Re-anchoring exists to correct drift against real wall time, not to introduce an offset.
        """
        import time as _time

        first = TurnClock()
        mono = _time.monotonic()
        while _time.monotonic() - mono < 0.005:
            pass
        second = TurnClock()

        assert second._mono0 > first._mono0
        assert second._wall0 >= first._wall0


class TestWallClock:
    """The clock a long-lived object takes, because `TurnClock` may not be reused (arch#environment)."""

    def test_it_satisfies_the_clock_protocol(self) -> None:
        clock: Clock = WallClock()
        assert isinstance(clock.now(), datetime)

    def test_its_stamps_are_naive_utc_like_every_other_kernel_stamp(self) -> None:
        assert WallClock().now().tzinfo is None

    def test_successive_reads_never_go_backwards(self) -> None:
        clock = WallClock()
        stamps = [clock.now() for _ in range(50)]
        assert stamps == sorted(stamps)

    def test_it_holds_no_anchor_to_drift_from(self) -> None:
        """Unlike `TurnClock`, it re-reads the wall each time, so it is safe across many turns."""
        assert not hasattr(WallClock(), "_mono0")


def _window(lo: float, hi: float) -> Window:
    return Window(started_at=at(lo), completed_at=at(hi))


class TestSubtractToolTime:
    """The one tool subtraction, taken out of every reducer.

    Four harnesses did it inside their own window close; one did it at finalization. Head and
    tail were already computed centrally — that asymmetry was the complexity, and every timing
    defect it produced lived in the per-reducer bookkeeping around the subtraction rather than
    in the subtraction itself.
    """

    def test_a_contained_tool_is_subtracted_exactly_once(self) -> None:
        assert subtract_tool_time([(_window(0, 1000), 1000.0)], [(at(200), at(700))]) == [pytest.approx(500.0)]

    def test_the_input_pairs_are_not_mutated(self) -> None:
        """The result is a new list; the caller's own sequence is never written through."""
        published = [(_window(0, 1000), 1000.0)]
        subtract_tool_time(published, [(at(200), at(700))])
        assert published == [(_window(0, 1000), 1000.0)]

    def test_a_group_sharing_bounds_is_subtracted_once_and_the_parts_still_sum(self) -> None:
        """One harness splits a window across two sub-messages by output share.

        Subtracting the group's overlap from each part separately would take it twice and stop
        the parts summing to the window.
        """
        # A 1000 ms window split 25/75, with a 250 ms tool inside it.
        out = subtract_tool_time([(_window(0, 1000), 250.0), (_window(0, 1000), 750.0)], [(at(300), at(550))])
        assert out == [pytest.approx(187.5), pytest.approx(562.5)]
        assert sum(value or 0.0 for value in out) == pytest.approx(750.0)

    def test_grouping_is_on_the_bounds_so_a_different_window_is_a_different_group(self) -> None:
        out = subtract_tool_time(
            [(_window(0, 1000), 500.0), (_window(0, 1000), 500.0), (_window(2000, 3000), 1000.0)],
            [(at(200), at(400))],
        )
        assert sum(value or 0.0 for value in out[:2]) == pytest.approx(800.0)
        assert out[2] == pytest.approx(1000.0)

    def test_concurrent_tools_subtract_their_union_not_their_sum(self) -> None:
        """Summing would clamp a real generation to zero.

        The expectation is derived from ``union_ms`` rather than written as a literal, so it
        cannot drift from the rule the rest of the package applies — and the sum is asserted
        separately to be the wrong answer.
        """
        spans = [(at(100), at(500)), (at(150), at(550)), (at(200), at(600)), (at(250), at(650))]
        out = subtract_tool_time([(_window(0, 1000), 1000.0)], spans)
        assert out[0] == pytest.approx(1000.0 - union_ms(spans))
        assert sum(elapsed_ms(start, end) for start, end in spans) > 1000.0, (
            "the fixture must actually over-subtract when summed, or this proves nothing"
        )
        assert (out[0] or 0.0) > 0.0

    def test_a_window_entirely_covered_by_tools_is_a_measured_zero(self) -> None:
        out = subtract_tool_time([(_window(0, 1000), 1000.0)], [(at(0), at(1000))])
        assert out == [0.0], "a measurement, not an absence"

    def test_a_none_duration_stays_none(self) -> None:
        """``None`` means no window was ever measured, and R04 keeps it distinct."""
        assert subtract_tool_time([(_window(0, 1000), None)], [(at(0), at(500))]) == [None]

    def test_a_zero_group_does_not_divide_by_zero(self) -> None:
        assert subtract_tool_time([(_window(0, 1000), 0.0)], [(at(0), at(500))]) == [0.0]

    def test_a_crash_partial_with_no_windows_and_live_spans_is_safe(self) -> None:
        """The shape a crashed turn produces: resolved tool calls and no generation.

        Nothing to group, nothing to subtract — and no ZeroDivisionError, no IndexError, and no
        invented entry.
        """
        assert subtract_tool_time([], [(at(0), at(500))]) == []


class TestAPublishedWindowMustMatchItsOwnBounds:
    """The seam assertion: a group's raw total is the span its bounds describe.

    That equality is what lets the generation duration stay a published field instead of one the
    kernel derives from the bounds. It is largely true by construction, because the reducer
    builds every window with ``close_window``; what it catches is a harness package registered
    through the SPI, which no lint rule scoped to this tree can see.
    """

    def test_a_narrowed_window_raises_and_names_both_numbers(self) -> None:
        with pytest.raises(ValueError, match="generation_duration_ms") as excinfo:
            subtract_tool_time([(_window(0, 1000), 400.0)], [])
        message = str(excinfo.value)
        assert "400.000000" in message
        assert "1000.000000" in message

    def test_a_widened_window_raises_too(self) -> None:
        with pytest.raises(ValueError, match="generation_duration_ms"):
            subtract_tool_time([(_window(0, 1000), 1600.0)], [])

    def test_a_window_that_matches_its_bounds_passes(self) -> None:
        assert subtract_tool_time([(_window(0, 1000), 1000.0)], []) == [pytest.approx(1000.0)]

    def test_a_split_passes_when_the_parts_sum_to_the_window(self) -> None:
        """Built with a real reducer's idiom, not a hand-picked pair.

        A harness that divides one window across two sub-messages by output-token share rounds
        every share but the last to 6 places and gives the last the remainder — so the tolerance
        is exercised against the real rounding rather than against exact halves.
        """
        window_ms = 1000.0
        first = round(window_ms * (1.0 / 3.0), 6)
        out = subtract_tool_time([(_window(0, 1000), part) for part in (first, window_ms - first)], [])
        assert sum(value or 0.0 for value in out) == pytest.approx(window_ms)

    def test_a_split_whose_parts_sum_to_the_wrong_total_raises(self) -> None:
        with pytest.raises(ValueError, match="a group of 2 window"):
            subtract_tool_time([(_window(0, 1000), 400.0), (_window(0, 1000), 400.0)], [])

    def test_a_clamped_inversion_is_skipped_before_the_check_runs(self) -> None:
        """The ``raw_total <= 0`` skip runs first, and that order is load-bearing.

        ``close_window`` clamps an inverted window — ``now`` before ``mark``, two clocks
        disagreeing — to ``0.0`` while the bounds it writes still say ``completed_at <
        started_at``. The bounds span is then negative and the equality fails, so checking first
        would kill the turn on exactly the measured inversion ``decompose_turn`` clamps because
        both ends were observed.
        """
        assert subtract_tool_time([(_window(500, 0), 0.0)], []) == [0.0]

    def test_a_duration_rounded_to_whole_milliseconds_is_admitted(self) -> None:
        """The tolerance has to fit the producer it exists for.

        A harness package registered through the SPI is the exposure, and is the producer most
        likely to record microsecond bounds while publishing a duration rounded to whole
        milliseconds. Crashing its turns over 0.4 ms would relocate a defect rather than remove
        one.
        """
        window = Window(started_at=at(0), completed_at=at(0) + timedelta(microseconds=1000 * 1000 + 400))
        assert subtract_tool_time([(window, 1000.0)], []) == [pytest.approx(1000.0)]

    def test_a_narrowing_larger_than_the_tolerance_still_raises(self) -> None:
        """The control: widening for rounding must not admit the defect class.

        A reducer subtracting its own tool time narrows a window by tens to thousands of
        milliseconds, orders of magnitude past the tolerance.
        """
        with pytest.raises(ValueError, match="generation_duration_ms"):
            subtract_tool_time([(_window(0, 1000), 998.0)], [])

    def test_an_unmeasured_window_never_reaches_the_check(self) -> None:
        assert subtract_tool_time([(_window(0, 5000), None)], []) == [None]


class TestDecomposeTurn:
    """The head and the tail, with the tool spans that overlap them removed."""

    def test_a_turn_without_a_generation_measures_neither_end(self) -> None:
        assert decompose_turn(
            first_started_at=None, last_completed_at=None, agent_started_at=BASE, agent_ended_at=at(3000), tool_spans=[]
        ) == (None, None)

    def test_a_tool_inside_the_head_shrinks_it(self) -> None:
        head, _ = decompose_turn(
            first_started_at=at(500),
            last_completed_at=at(1000),
            agent_started_at=BASE,
            agent_ended_at=at(1500),
            tool_spans=[(at(100), at(400))],
        )
        assert head == pytest.approx(200.0), "500 ms of head minus a 300 ms tool"

    def test_a_tool_inside_the_tail_shrinks_it(self) -> None:
        _, tail = decompose_turn(
            first_started_at=at(0),
            last_completed_at=at(500),
            agent_started_at=BASE,
            agent_ended_at=at(1500),
            tool_spans=[(at(700), at(900))],
        )
        assert tail == pytest.approx(800.0), "1000 ms of tail minus a 200 ms tool"

    def test_a_measured_inversion_clamps_to_a_real_zero(self) -> None:
        head, tail = decompose_turn(
            first_started_at=at(-100),
            last_completed_at=at(2000),
            agent_started_at=BASE,
            agent_ended_at=at(1000),
            tool_spans=[],
        )
        assert (head, tail) == (0.0, 0.0)


class TestUnaccounted:
    def test_an_unmeasured_total_has_no_residual(self) -> None:
        assert unaccounted_ms(None, (1.0, 2.0, 3.0, 4.0)) is None

    def test_an_unmeasured_bucket_counts_as_zero(self) -> None:
        assert unaccounted_ms(100.0, (None, None, None, None)) == 100.0
        assert unaccounted_ms(100.0, (10.0, None, 30.0, None)) == 60.0

    def test_a_negative_residual_is_signed_not_clamped(self) -> None:
        assert unaccounted_ms(10.0, (8.0, 8.0, 0.0, 0.0)) == -6.0
