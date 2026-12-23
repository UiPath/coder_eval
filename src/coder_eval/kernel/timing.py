"""Wall-clock arithmetic for a turn, defined once and shared.

The one place a duration is computed. Every other module in the package asks this one, so a
unit, a basis and a subtraction cannot disagree between two sites. No harness subtracts tool
execution from its own generation windows: each publishes the raw window it measured, and
:func:`subtract_tool_time` takes the union of the tool intervals back out once, for all of them.

``fixtures/timing_union_cases.json`` owns the union's numbers, not this module; the
suite replays that corpus against these functions.
"""

from __future__ import annotations

import math
import time
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol


class Clock(Protocol):
    """The source of every stamp the kernel writes."""

    def now(self) -> datetime: ...


def at_ms(origin: datetime, milliseconds: float) -> datetime:
    """``origin`` moved by ``milliseconds``. The one ``timedelta`` construction."""
    return origin + timedelta(milliseconds=milliseconds)


EPOCH = datetime(1970, 1, 1)  # noqa: DTZ001 — the UTC epoch, written naive like every recorded stamp
"""Where an epoch-millisecond stamp is measured from, in the basis the records are written in."""


SHARING_TRIES = 50
"""How many times the run store tries a Windows open or replace that another process refused."""

SHARING_PAUSE_SECONDS = 0.01
"""The pause between two of those tries, so the tries last about half a second."""


def utc_now() -> datetime:
    """This instant as the naive stamp every record carries: UTC, with the offset dropped.

    UTC and not local time, because a stored stream mixes two producers. The runner stamps each
    line here, and a `TimingBasis.CLI_EPOCH_MS` decoder converts the CLI's own epoch
    milliseconds through :func:`at_epoch_ms`; the two tile a turn only when they share a basis,
    and the only basis a stamp keeps on every machine that later replays it is UTC.
    """
    return datetime.now(UTC).replace(tzinfo=None)


def at_epoch_ms(milliseconds: float) -> datetime | None:
    """An epoch-millisecond stamp a harness embedded, as the naive stamp a record carries.

    Through UTC, which is the basis :func:`utc_now` writes every runner stamp in, so the stamp
    the CLI embedded and the ``t`` the runner wrote name one instant. A decoder under
    ``TimingBasis.CLI_EPOCH_MS`` converts here rather than scaling a unit of its own (R05).

    ``None`` where the value names no instant — a non-finite number, or a magnitude no
    ``datetime`` can hold. ``timedelta`` refuses both (``NaN`` raises ``ValueError``, an infinity
    and an over-large magnitude raise ``OverflowError``), and this is where that refusal becomes
    the unmeasured answer. ``json.loads`` reads ``NaN`` and ``Infinity`` by default, so a stream
    can carry one, and a decoder is pure: it reports an unmeasurable bound rather than raising
    and costing the whole turn a crash.
    """
    try:
        return at_ms(EPOCH, milliseconds)
    except (OverflowError, OSError, ValueError):
        return None


def epoch_stamp(value: Any) -> datetime | None:
    """One epoch-millisecond value a stored line carried, as :func:`at_epoch_ms` reads it.

    ``None`` for a value that is not a number, and for a ``bool``, which no CLI writes as a stamp.
    """
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return at_epoch_ms(value)


def elapsed_ms(start: datetime, end: datetime) -> float:
    """Milliseconds from ``start`` to ``end``, signed.

    The one ``datetime`` subtraction outside the union arithmetic. It does not clamp: an
    inversion is the caller's to interpret, because whether a negative interval is a measured
    zero or a defect depends on which two stamps were compared.

    Raises:
        TypeError: one stamp is timezone-aware and the other is naive.
    """
    _require_same_awareness(start, end, field="elapsed_ms")
    return (end - start).total_seconds() * 1000.0


class WallClock:
    """The wall clock, read fresh on every stamp.

    What a long-lived object takes when :class:`TurnClock` would be wrong: an environment
    outlives many turns, and a re-used ``TurnClock`` accumulates drift between its anchor pair
    and real wall time. Stamps are naive UTC, like every other stamp the kernel writes.
    """

    def now(self) -> datetime:
        return utc_now()


class TurnClock:
    """One ``(wall, monotonic)`` pair per turn; every later stamp derives from it.

    A turn's bounds and its durations must share a basis, or they disagree in a field measured
    in milliseconds. Stamps are naive UTC, matching the rest of the telemetry.

    One per turn, never module-level and never reused across turns: a long run accumulates drift
    between the pair and real wall time. Within a turn the derived stamp is monotonic-accurate
    and may drift from real wall time; each turn re-anchors.

    Not for deadlines. Those read the event loop's monotonic clock directly: a deadline must not
    move when the wall clock steps.
    """

    def __init__(self) -> None:
        self._wall0 = utc_now()
        self._mono0 = time.monotonic()

    def now(self) -> datetime:
        return at_ms(self._wall0, (time.monotonic() - self._mono0) * 1000.0)


def _require_same_awareness(a: datetime, b: datetime, *, field: str) -> None:
    """Raise if one stamp is timezone-aware and the other is naive.

    Only the mix raises: a harness consistently aware, or consistently naive, is not this
    function's problem. It turns a bare ``TypeError`` raised deep in the arithmetic into a
    statement of which pair disagreed and which side is aware.
    """
    if (a.tzinfo is None) == (b.tzinfo is None):
        return
    aware, naive = ("first", "second") if a.tzinfo is not None else ("second", "first")
    raise TypeError(
        f"{field}: one stamp is timezone-aware and the other is naive (the {aware} is aware, "
        + f"the {naive} is not), so the interval between them cannot be measured. Every stamp "
        + "this kernel records is a naive UTC `timing.utc_now()`; if you are writing a harness "
        + "package against the SPI, make its stamps naive UTC too rather than normalizing "
        + "here, so its tool spans and its window bounds keep one basis."
    )


def busy_ms(spans: list[tuple[datetime, datetime]], lo: datetime, hi: datetime) -> float:
    """Wall milliseconds inside ``[lo, hi]`` where at least one span was running.

    The union, not the sum: overlapping tool intervals would otherwise over-count the busy time
    by exactly the overlap and drive a generation window negative. Spans are clipped to
    ``[lo, hi]``, so a tool that opened earlier contributes only the part inside this window.

    An empty span list returns ``0.0`` and is not checked at all.

    Raises:
        TypeError: the bounds and the spans do not share a timezone awareness.
    """
    if not spans:
        return 0.0
    _require_same_awareness(lo, hi, field="busy_ms window")
    for span_start, span_end in spans:
        _require_same_awareness(lo, span_start, field="busy_ms window vs a tool span's start")
        _require_same_awareness(hi, span_end, field="busy_ms window vs a tool span's end")
    clipped = sorted((max(s, lo), min(e, hi)) for s, e in spans if min(e, hi) > max(s, lo))
    if not clipped:
        return 0.0
    total = 0.0
    open_start, open_end = clipped[0]
    for start, end in clipped[1:]:
        if start > open_end:  # disjoint — bank the run and start a new one
            total += (open_end - open_start).total_seconds() * 1000.0
            open_start, open_end = start, end
        else:  # overlapping or adjacent — extend the run
            open_end = max(open_end, end)
    return total + (open_end - open_start).total_seconds() * 1000.0


def union_ms(spans: list[tuple[datetime, datetime]]) -> float:
    """Wall milliseconds at least one span was running, over their full extent.

    :func:`busy_ms` with the window set to the spans' own bounds.

    It does not filter ``end < start``. Every caller reaches it through :func:`bounded_spans`,
    which drops those, so a new caller that skips the filter gets ``busy_ms``'s silent discard
    rather than this function's stated contract.
    """
    if not spans:
        return 0.0
    return busy_ms(spans, min(s for s, _ in spans), max(e for _, e in spans))


@dataclass(frozen=True, slots=True)
class Window:
    """One generation window: its two bounds, and nothing a caller could set apart from them."""

    started_at: datetime
    completed_at: datetime

    @property
    def duration_ms(self) -> float:
        """``completed_at - started_at``, clamped at ``0.0``: an inverted window is a measured zero."""
        return max(0.0, elapsed_ms(self.started_at, self.completed_at))


def close_window(*, mark: datetime, now: datetime) -> Window:
    """Open one generation window at ``mark`` and close it at ``now``.

    What it returns is the raw window — tool execution comes back out centrally, in
    :func:`subtract_tool_time`.

    ``mark`` is where the window opens: the previous close on this thread, which is what makes
    the windows tile the turn contiguously. It is keyword-only with no default so that no caller
    can open a window without stating what it tiles from, and it is the only opener: taking the
    earlier of ``mark`` and the emission's own stamp is what let a backwards harness stamp
    overlap the previous window and book the overlap twice.

    An inverted window keeps its bounds and its duration clamps to ``0.0``.
    """
    return Window(started_at=mark, completed_at=now)


def decompose_turn(
    *,
    first_started_at: datetime | None,
    last_completed_at: datetime | None,
    agent_started_at: datetime | None,
    agent_ended_at: datetime | None,
    tool_spans: list[tuple[datetime, datetime]],
) -> tuple[float | None, float | None]:
    """Wall ms before the first generation window opens, and after the last closes.

    The turn's two unexplained ends. Between them the windows tile and tool execution is already
    subtracted, so head + generation + union(tool) + tail is the whole turn (Identity 2).

    ``tool_spans`` keeps the four buckets disjoint: a tool is not confined to a generation
    window, so a span left inside the head or the tail is booked twice.

    ``None`` means never measured — never ``0.0``. A measured inversion is a real zero and
    clamps, because both ends were observed.

    Every stamp is keyword-only: four ``datetime | None`` positionals would let a swapped pair
    typecheck and quietly book the head as the tail.

    Raises:
        TypeError: a mixed naive/aware pair.
    """
    head = tail = None
    if first_started_at is not None and agent_started_at is not None:
        _require_same_awareness(agent_started_at, first_started_at, field="head_ms")
        elapsed = elapsed_ms(agent_started_at, first_started_at)
        head = max(elapsed - busy_ms(tool_spans, agent_started_at, first_started_at), 0.0)
    if last_completed_at is not None and agent_ended_at is not None:
        _require_same_awareness(last_completed_at, agent_ended_at, field="tail_ms")
        elapsed = elapsed_ms(last_completed_at, agent_ended_at)
        tail = max(elapsed - busy_ms(tool_spans, last_completed_at, agent_ended_at), 0.0)
    return head, tail


def clipped(moment: datetime, *, lo: datetime, hi: datetime) -> datetime:
    """``moment`` moved into ``[lo, hi]``: a harness stamp outside the host's bracket of the turn
    is container clock skew, not time the turn took.

    Raises:
        TypeError: one stamp is timezone-aware and the other is naive.
    """
    _require_same_awareness(lo, moment, field="clipped")
    return min(max(moment, lo), hi)


def bounded_spans(spans: Iterable[tuple[datetime | None, datetime | None]]) -> list[tuple[datetime, datetime]]:
    """The pairs that carry both bounds and do not run backwards.

    The policy half of the union: a call the harness timed but never bounded contributes nothing,
    because no interval of the turn's wall clock can be assigned to it. An inverted pair is
    dropped here, which is what keeps :func:`union_ms`'s "every caller filters" contract true.

    Selecting which calls are main-thread is the reducer's: it is the only thing that knows the
    threads.
    """
    return [
        (started, completed)
        for started, completed in spans
        if started is not None and completed is not None and completed >= started
    ]


_WINDOW_TOLERANCE_MS = 1.0
"""How far a published window may sit from the span its own bounds describe.

One millisecond — the coarsest unit a field named ``_ms`` can honestly be published in, so a
producer that rounds is admitted while the defect class (a reducer narrowing or widening a window
without moving its bounds) is tens to thousands of ms, orders of magnitude above it.
"""


def subtract_tool_time(
    published: Sequence[tuple[Window, float | None]], spans: list[tuple[datetime, datetime]]
) -> list[float | None]:
    """Take tool execution back out of the generation windows it overlapped.

    The one place this happens. A caller publishes raw windows and never subtracts.

    Windows group by identical bounds, so two sub-messages a harness splits one window into share
    a single subtraction. A raw duration of ``None`` passes through untouched — never coerced to
    ``0.0``. A window fully covered by tool execution reaches ``0.0``: a measurement.

    Returns the net durations, positionally aligned with ``published``.

    The caller passes MAIN-THREAD windows only, and the spans of main-thread calls only. A
    sub-agent's generation is already covered by the interval of the call that spawned it, and
    its bounds are a placeholder its duration cannot support — so passing one here both
    double-subtracts and trips the equality check below. Selecting the thread is the reducer's:
    it is the only thing that knows the threads.

    Raises:
        ValueError: a group's published total does not equal the span its bounds describe.
    """
    groups: dict[tuple[datetime, datetime], list[tuple[int, float]]] = {}
    for index, (window, raw) in enumerate(published):
        if raw is None:
            continue
        groups.setdefault((window.started_at, window.completed_at), []).append((index, raw))

    out: list[float | None] = [raw for _, raw in published]
    for (started, completed), members in groups.items():
        raw_total = sum(raw for _, raw in members)
        # ORDER IS LOAD-BEARING: this skip runs BEFORE the equality check below, because
        # `close_window` clamps an inverted window to 0.0 while its bounds still say
        # `completed_at < started_at` — a measured inversion the check would otherwise raise on.
        if raw_total <= 0:
            continue
        bounds_ms = elapsed_ms(started, completed)
        if not math.isclose(raw_total, bounds_ms, rel_tol=1e-9, abs_tol=_WINDOW_TOLERANCE_MS):
            raise ValueError(
                f"generation_duration_ms: a group of {len(members)} window(s) bounded "
                + f"{started} -> {completed} ({bounds_ms:.6f} ms) publishes {raw_total:.6f} ms of "
                + "generation. A reducer publishes the RAW window it measured, so its duration is "
                + "`completed_at - started_at` (or, across the sub-messages one window is split "
                + "into, sums to it) — tool execution comes back out HERE, once, for every harness. "
                + "A disagreement means the reducer narrowed or widened a window without moving its "
                + "bounds, which makes the duration and the bounds two answers to one question and "
                + "breaks the four-bucket identity. Build the window with `timing.close_window` "
                + "rather than adjusting its duration in place."
            )
        net = max(raw_total - busy_ms(spans, started, completed), 0.0)
        assigned = 0.0
        for n, (index, raw) in enumerate(members):
            # The last member takes the remainder so the parts reconstruct the group's net
            # exactly. NOT rounded: rounding an earlier share up could push `assigned` past
            # `net` and hand the last member a NEGATIVE duration.
            share = net - assigned if n == len(members) - 1 else net * (raw / raw_total)
            out[index] = share
            assigned += share
    return out


def unaccounted_ms(total_ms: float | None, buckets: Iterable[float | None]) -> float | None:
    """The wall clock the four buckets do not cover: ``total_ms`` minus their sum.

    ``None`` when the total was not measured. An unmeasured bucket counts as 0, so it shows up
    here rather than vanishing. Signed and never clamped: negative means two buckets overlapped.
    """
    if total_ms is None:
        return None
    return total_ms - sum(bucket for bucket in buckets if bucket is not None)
