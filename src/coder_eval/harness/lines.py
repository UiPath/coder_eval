"""The one place a stream line is stamped and written, and the clock a fold then reads.

One clock reading per line, latched before the line is handed on, which is what makes a replay
of ``stream.jsonl`` reproduce the stored trajectory to the microsecond. `TurnRunner` owns the
writer and `TurnAttempt` writes through it, so nothing below either names a file (R02).
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
from typing import Any, cast

from coder_eval.kernel.timing import Clock, TurnClock, WallClock
from coder_eval.schema.records.stream import HarnessLine, HarnessSource, RunnerEvent, RunnerLine


type StreamSink = Callable[[HarnessLine | RunnerLine], None]
"""Where a line goes. The pipeline binds it to `RunStore.append_stream_line`, so nothing in
`harness/` names a file (R02)."""


class LatchedClock:
    """A `Clock` answering with the last reading a line was stamped with, so a fact folded while
    a line is written carries that line's own ``t`` rather than a second reading."""

    def __init__(self) -> None:
        self._at: datetime | None = None

    def set(self, at: datetime) -> None:
        self._at = at

    def now(self) -> datetime:
        if self._at is None:
            raise RuntimeError("the clock has not been latched: a line is stamped before a fact is folded")
        return self._at


class LineWriter:
    """The one place a stream line is stamped and written: one clock reading per line, latched
    before the line is handed on, which is what makes the replay gate meaningful. Outside a turn
    it reads the wall clock; inside one, that attempt's own `TurnClock`."""

    def __init__(self, stream: StreamSink) -> None:
        self.stream = stream
        self.latch = LatchedClock()
        self.clock: Clock = WallClock()
        self.turn = 0
        self.attempt = 0

    def open_attempt(self, turn: int, attempt: int) -> None:
        """Anchor one `TurnClock` for this attempt and number every line it writes."""
        self.clock = TurnClock()
        self.turn, self.attempt = turn, attempt

    def close_attempt(self) -> None:
        self.clock = WallClock()
        self.turn, self.attempt = 0, 0

    def stamp(self) -> datetime:
        """Read the clock once and latch it. Everything the line implies runs after this."""
        now = self.clock.now()
        self.latch.set(now)
        return now

    def write(self, line: HarnessLine | RunnerLine) -> None:
        self.stream(line)

    def emit[T: RunnerEvent](self, event: type[T], *, at: datetime | None = None, **fields: Any) -> T:
        """Write one runner line, stamped now, or with ``at`` stamped ``at``: the clock is neither read nor latched."""
        now = self.stamp() if at is None else at
        line = event(t=now, turn=self.turn, attempt=self.attempt, **fields)
        self.write(cast(RunnerLine, line))
        return line

    def harness_line(
        self, src: HarnessSource, text: str, *, recorded_at: datetime | None = None, stream: str | None = None
    ) -> HarnessLine:
        line = HarnessLine(
            t=self.stamp(),
            turn=self.turn,
            attempt=self.attempt,
            src=src,
            line=text,
            recorded_at=recorded_at,
            stream=stream,
        )
        self.write(line)
        return line

    def outside_line(self, src: HarnessSource, text: str) -> None:
        """Store a line that belongs to no turn, at turn 0 and attempt 0 whatever attempt is open."""
        self.write(HarnessLine(t=self.stamp(), turn=0, attempt=0, src=src, line=text))
