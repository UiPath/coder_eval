"""Re-derive a trajectory from a recorded ``stream.jsonl``, through a harness's own decoder.

The runner's lines open and close each turn; the harness's lines are decoded into facts the
reducer folds, on a clock driven by each line's own ``t``. A stored run is re-derived with it,
and `coder_eval.testing` re-exports it for a harness package's suite.
"""

from __future__ import annotations

import importlib.metadata
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import ClassVar, NamedTuple, Protocol

from coder_eval.kernel.facts import TurnDecoder
from coder_eval.kernel.reducer import TurnReducer
from coder_eval.kernel.timing import at_ms, elapsed_ms
from coder_eval.schema.inputs.harness_contract import HarnessContract
from coder_eval.schema.records.atif import Trajectory
from coder_eval.schema.records.common import Outcome, StopOutcome
from coder_eval.schema.records.extension import HarnessRef, Requested, UserStepExtension
from coder_eval.schema.records.stream import (
    AttemptEnded,
    AttemptStarted,
    HarnessLine,
    RunnerLine,
    StopRequested,
    StreamOpened,
    parse_stream_line,
)


TORN_STREAM_REASON = "the stream ended mid-turn"
"""What a turn left open by a torn stream is recorded as."""

PREEMPTED_REASON = "another turn began before this one ended"
"""What a turn is recorded as when the stream opens the next one without closing it."""


class UserTurn(NamedTuple):
    """What opened one turn of a dialog: the prompt, and the user step's own extension.

    A user utterance is never on the stream — no line carries it — so a replay of a dialog is
    told, turn by turn, what the driver put there. A single-shot replay passes
    ``prompt`` instead and needs none of this.
    """

    prompt: str
    user: UserStepExtension | None = None


class ReplayError(RuntimeError):
    """A stream cannot be replayed: a missing header, or an SDK the recording needs."""


class ScriptedClock:
    """A :class:`~coder_eval.kernel.timing.Clock` the test moves, never the wall clock.

    Every stamp is an offset from one origin, so a scripted sequence produces the same durations
    everywhere. It never advances on its own: a test that wants time to pass says so.
    """

    def __init__(self, origin: datetime) -> None:
        self._origin = origin
        self._ms = 0.0

    def now(self) -> datetime:
        return at_ms(self._origin, self._ms)

    def set_ms(self, milliseconds: float) -> None:
        """Move to an absolute offset from the origin."""
        self._ms = milliseconds

    def advance_ms(self, milliseconds: float) -> None:
        """Move forward by ``milliseconds``."""
        self._ms += milliseconds


class Replayable(TurnDecoder, Protocol):
    """What a replay needs of a harness: its decoder, its kind, its contract and `prepare_decoding`."""

    kind: ClassVar[str]
    contract: ClassVar[HarnessContract]

    def prepare_decoding(self, requested: Requested) -> None: ...


def replay(
    stream: Path | Iterable[str],
    harness: Replayable,
    *,
    contract: HarnessContract | None = None,
    requested: Requested | None = None,
    prompt: str = "go",
    user_turns: Sequence[UserTurn] = (),
    trust_reported_cost: bool = True,
) -> Trajectory:
    """Re-derive a trajectory from a recorded ``stream.jsonl``, through ``harness``'s decoder.

    The record names the version the header names and ``contract``, whose ``empty_turn_exempt``
    the fold applies. ``contract`` is the one the run recorded; with none, the harness's class
    constant, for a stream replayed with no plan (a decoder test). The clock follows each line's own ``t``, and a turn
    opens where the runner's ``attempt_started`` says it did, so a replay measures the intervals
    the run measured.

    ``harness.finish`` is called just before each turn closes, with the value the runner used:
    the line's ``finish_outcome`` when it has one, else ``TurnReducer.closing_outcome`` of the
    recorded outcome.

    ``user_turns`` is what opened each turn of a dialog, in order; past its end a turn takes
    ``prompt``. ``trust_reported_cost`` is ``False`` on a gateway, as the run's reducer had it.
    A stream that ends with a turn still open ends it ``CRASHED``.

    Raises:
        ReplayError: the stream is empty or its first line is not ``stream_opened``; the header
            names another kind than ``harness.kind``; the recording needs an SDK that is not
            installed at the recorded version; the stream names no turn at all; or an
            ``attempt_ended`` names a turn that is not the open one.
    """
    contract = contract if contract is not None else harness.contract
    lines = [parse_stream_line(text) for text in _texts(stream) if text.strip()]
    header = lines[0] if lines else None
    if not isinstance(header, StreamOpened):
        raise ReplayError(f"the first line must be stream_opened, not {_describe(header)}")
    if header.harness_kind != harness.kind:
        raise ReplayError(
            f"the stream was recorded by harness kind {header.harness_kind!r}, but replayed through "
            + f"{harness.kind!r}; replay it through the harness that recorded it"
        )
    _require_sdk(header)

    requested = requested if requested is not None else Requested()
    harness.prepare_decoding(requested)
    clock = ScriptedClock(header.t)
    fold = TurnReducer(
        harness=HarnessRef(kind=harness.kind, version=header.harness_version, contract=contract),
        requested=requested,
        basis=contract.timing_basis,
        granularity=contract.usage_granularity,
        clock=clock,
        empty_turn_exempt=contract.empty_turn_exempt,
        trust_reported_cost=trust_reported_cost,
    )
    state = _Turns(fold=fold, decoder=harness, prompt=prompt, user_turns=tuple(user_turns))
    for line in lines:
        clock.set_ms(elapsed_ms(header.t, line.t))
        state.apply(line)
    state.close_open(TORN_STREAM_REASON)
    if state.opened == 0:
        raise ReplayError("the stream holds no turn at all: nothing named a turn to replay")
    return fold.snapshot()


def _texts(stream: Path | Iterable[str]) -> list[str]:
    if isinstance(stream, Path):
        return stream.read_text(encoding="utf-8").splitlines()
    return list(stream)


def _describe(line: HarnessLine | RunnerLine | None) -> str:
    if line is None:
        return "an empty stream"
    return f"a {line.src} line" if isinstance(line, HarnessLine) else f"a {line.event} event"


def _require_sdk(header: StreamOpened) -> None:
    """A recording of SDK objects can only be replayed by the SDK that produced them."""
    if header.raw_kind != "sdk_message" or header.sdk_package is None:
        return
    try:
        installed = importlib.metadata.version(header.sdk_package)
    except importlib.metadata.PackageNotFoundError as missing:
        raise ReplayError(
            f"this stream records {header.sdk_package} {header.sdk_version} messages, and that "
            + "package is not installed"
        ) from missing
    if installed != header.sdk_version:
        raise ReplayError(
            f"this stream records {header.sdk_package} {header.sdk_version} messages, but "
            + f"{installed} is installed; a replay would decode a different shape"
        )


@dataclass
class _Turns:
    """The replay's turn bookkeeping: which attempt is open, and which have already closed."""

    fold: TurnReducer
    decoder: TurnDecoder
    prompt: str
    user_turns: tuple[UserTurn, ...] = ()
    open_turn: tuple[int, int] | None = None
    latched_stop: StopOutcome | None = None
    closed: set[tuple[int, int]] = field(default_factory=set)
    opened: int = 0

    def apply(self, line: HarnessLine | RunnerLine) -> None:
        """Fold one line, opening and closing turns as the runner's own lines say to."""
        if isinstance(line, AttemptStarted):
            self._open(line.turn, line.attempt)
        elif isinstance(line, HarnessLine):
            self._harness_line(line)
        elif isinstance(line, StopRequested):
            self._stop_requested(line)
        elif isinstance(line, AttemptEnded):
            self._attempt_ended(line)

    def close_open(self, reason: str) -> None:
        if self.open_turn is None:
            return
        self.closed.add(self.open_turn)
        self.open_turn = None
        self.fold.end_turn(Outcome.CRASHED, error=reason)

    def _stop_requested(self, line: StopRequested) -> None:
        """Latch the stop the monitor asked for in this attempt, which the runner latched the same way.

        The ``attempt_ended`` line carries the stop only when it ended the attempt, so a cap that
        latched on a turn a deadline, an unenforceable cost cap or the harness's own end then
        closed is readable here and nowhere else.
        """
        if self.open_turn == (line.turn, line.attempt):
            self.latched_stop = line.outcome

    def _harness_line(self, line: HarnessLine) -> None:
        """Decode one line into the turn it belongs to.

        A line outside a turn belongs to no attempt, and a ``recorder`` line is the CLI recorder
        shim's rather than the harness's. A line for an attempt that has already closed is
        dropped: a runner draining a pipe after it wrote ``attempt_ended`` produces exactly that,
        and re-opening the turn would file a second, empty entry for it.
        """
        key = (line.turn, line.attempt)
        if line.turn < 1 or line.src == "recorder" or key in self.closed:
            return
        if self.open_turn != key:
            self._open(line.turn, line.attempt)
        for fact in self.decoder.decode(line):
            self.fold.apply(fact)

    def _attempt_ended(self, line: AttemptEnded) -> None:
        """Close the attempt this line names, unless it has already closed.

        A repeated ``attempt_ended`` for one attempt — a re-drained buffer, a retried append — would
        otherwise open the attempt again and file a second, empty entry for it, which every turn
        count then reads as a real turn. ``_harness_line`` drops a late line for the same reason.
        """
        key = (line.turn, line.attempt)
        if key in self.closed:
            return
        if self.open_turn is None:
            self._open(line.turn, line.attempt)
        elif self.open_turn != key:
            raise ReplayError(
                f"attempt_ended names turn {key}, but turn {self.open_turn} is open: a runner closes "
                + "the attempt it opened, so the stream is out of order"
            )
        told = line.finish_outcome if line.finish_outcome is not None else self.fold.closing_outcome(line.outcome)
        for fact in self.decoder.finish(told):
            self.fold.apply_closing(fact)
        self.closed.add(key)
        self.open_turn = None
        # `stop_reason` on the entry is the harness's own word, which the decoder's TurnEnded
        # carries; what the runner's latch adds is whether the tool-call cap latched in this attempt.
        self.fold.end_turn(
            line.outcome,
            error=line.error,
            hit_tool_call_cap=Outcome.TOOL_CALL_CAP in (self.latched_stop, line.outcome),
        )

    def _open(self, turn: int, attempt: int) -> None:
        if self.open_turn == (turn, attempt):
            return
        self.close_open(PREEMPTED_REASON)
        opened = self.user_turns[turn - 1] if 0 < turn <= len(self.user_turns) else UserTurn(self.prompt)
        self.fold.begin_turn(turn, attempt, opened.prompt, user=opened.user)
        self.open_turn = (turn, attempt)
        self.latched_stop = None
        self.opened += 1
