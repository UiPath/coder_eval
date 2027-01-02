"""The closed set of things a harness can tell the kernel (arch#harness-what-plugin-implements).

A decoder turns one raw line into zero or more facts and nothing else: no clock, no cost, no I/O
handle rides on a fact, which is what lets a replay of the stored bytes reproduce the trajectory
exactly (R10). Every fact that a sub-agent can produce carries ``thread``; ``None`` is the main
thread. `JsonLineDecoder` is the frame every JSON-lines decoder shares; a plugin writes its hooks.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Protocol, get_args

from coder_eval.kernel.stored_line import json_object
from coder_eval.schema.records.common import AgentErrorCategory, AttemptOutcome, Usage
from coder_eval.schema.records.extension import Applied, Block, ObservationStatus, ProviderRetry
from coder_eval.schema.records.stream import HarnessLine


@dataclass(frozen=True, slots=True)
class FactBlock:
    """One content block, with the text ATIF has no field for beside it."""

    block: Block
    text: str | None = None


def sequenced(blocks: Sequence[FactBlock]) -> tuple[FactBlock, ...]:
    """The blocks, numbered from 0 in the order given."""
    return tuple(
        FactBlock(item.block.model_copy(update={"sequence": index}), item.text) for index, item in enumerate(blocks)
    )


def text_then_tool_blocks(text: Sequence[str], tools: Sequence[str]) -> tuple[FactBlock, ...]:
    """A step's own blocks: its joined text first, then one ``tool_use`` block per call id it named."""
    blocks: list[FactBlock] = []
    joined = "".join(text)
    if joined:
        blocks.append(FactBlock(Block(kind="text", sequence=0), joined))
    blocks += [
        FactBlock(Block(kind="tool_use", sequence=len(blocks) + offset, tool_use_id=call_id), None)
        for offset, call_id in enumerate(tools)
    ]
    return tuple(blocks)


@dataclass(frozen=True, slots=True)
class ModelTurnStarted:
    """The harness opened an inner turn. On the main thread it counts as a model turn."""

    turn_id: str | None = None
    model: str | None = None
    thread: str | None = None


@dataclass(frozen=True, slots=True)
class GenerationStarted:
    """A generation window opened. ``mark`` is the harness's own stamp under ``CLI_EPOCH_MS``."""

    mark: datetime | None = None
    thread: str | None = None


@dataclass(frozen=True, slots=True)
class RequestStarted:
    """The main thread sent a model request; a later one replaces it.

    ``mark`` is the harness's own stamp under ``CLI_EPOCH_MS``. The next main-thread `GenerationEnded`
    takes the request, and its step records the wait until `FirstOutputSeen`.
    """

    mark: datetime | None = None


@dataclass(frozen=True, slots=True)
class FirstOutputSeen:
    """An output item of the main thread's open generation started.

    The first one counts, so a decoder can say it for every item. A main-thread `GenerationStarted`
    forgets it, so it comes after that fact. ``mark`` is the harness's own stamp under
    ``CLI_EPOCH_MS``; a first output with no stamp leaves the request unmeasured.
    """

    mark: datetime | None = None


@dataclass(frozen=True, slots=True)
class GenerationEnded:
    """One model generation arrived, with this emission's own token delta.

    A generation with no open window on its thread is unmeasured: equal bounds at the stamp and
    no duration, never a zero.
    """

    message_id: str | None = None
    blocks: tuple[FactBlock, ...] = ()
    usage_delta: Usage = field(default_factory=Usage)
    stop_reason: str | None = None
    model: str | None = None
    completed_at: datetime | None = None
    thread: str | None = None


@dataclass(frozen=True, slots=True)
class ToolStarted:
    """A tool call began. ``generation_completed`` marks that the model finished emitting it."""

    call_id: str
    canonical: str
    native: str
    args: dict[str, Any] = field(default_factory=dict)
    thread: str | None = None
    started_at: datetime | None = None
    generation_completed: bool = False


@dataclass(frozen=True, slots=True)
class ToolEnded:
    """A tool call finished.

    ``started_at`` is a start stamp that arrived only with the result; it fills a call opened
    without one and never replaces one. ``reported_duration_ms`` is a duration a CLI gave for a
    call it never bounded, used only when the stamps measure none.

    ``thread`` says whose call this was when no ``ToolStarted`` opened it; otherwise the reducer
    files the call under the thread it opened on, and a sub-agent's call must not reach the cap or
    the armed set.
    """

    call_id: str
    status: ObservationStatus
    output: str | None = None
    result_data: dict[str, Any] | list[Any] | None = None
    error: str | None = None
    completed_at: datetime | None = None
    started_at: datetime | None = None
    reported_duration_ms: float | None = None
    args: dict[str, Any] | None = None
    thread: str | None = None


@dataclass(frozen=True, slots=True)
class UsageTotal:
    """The attempt's authoritative token total, which the deltas are reconciled against.

    ``by_model`` is the harness's own split of that total by model, when it gives one.
    """

    usage: Usage
    by_model: Mapping[str, Usage] | None = None


@dataclass(frozen=True, slots=True)
class CostReported:
    """What the harness said the attempt cost. The last one wins.

    ``by_model`` is the harness's own cost of each model, when it gives one.
    """

    usd: float
    by_model: Mapping[str, float] | None = None


@dataclass(frozen=True, slots=True)
class SubagentStarted:
    """A sub-agent thread opened, and the tool call that spawned it."""

    thread: str
    parent_call_id: str


@dataclass(frozen=True, slots=True)
class ContextCompacted:
    """The harness compacted the context of a thread; ``None`` for a count it did not report."""

    trigger: str | None = None
    pre_tokens: int | None = None
    post_tokens: int | None = None
    thread: str | None = None


@dataclass(frozen=True, slots=True)
class HarnessApplied:
    """What the harness reported it actually used. Merged field by field; the last non-None wins.

    ``applied.model`` is the main thread's model: the reducer names and prices main-thread turns
    with it, so a decoder never sends a sub-agent's model here.
    """

    applied: Applied


@dataclass(frozen=True, slots=True)
class SessionId:
    """The harness's own identifier for the conversation."""

    id: str


_AGENT_CATEGORIES: frozenset[AgentErrorCategory] = frozenset(get_args(AgentErrorCategory))


@dataclass(frozen=True, slots=True)
class HarnessError:
    """A vendor error the decoder recognised, already mapped onto a kind.

    The kind is what the retry reads; ``request_id`` is the provider's id for the failed request,
    for an operator, and nothing matches on it. Whether another attempt follows is
    `kernel/retry.py`'s to decide, from the kind, the tool calls the attempt made and the budget
    already spent — none of which a pure decoder can see. ``end_attempt`` is true when
    the decoder knows that the child will not recover: the runner then ends the attempt now instead
    of waiting for the child to give up.
    """

    kind: AgentErrorCategory
    message: str
    request_id: str | None = None
    end_attempt: bool = False

    def __post_init__(self) -> None:
        """Refuse a category no decoder names: the SPI exports all of `ErrorCategory`, and only the
        `AgentErrorCategory` members have a retry row, so a wrong one would raise in the runner
        instead of crashing the attempt."""
        if self.kind not in _AGENT_CATEGORIES:
            raise ValueError(f"{self.kind.value!r} is no AgentErrorCategory a decoder may name")


@dataclass(frozen=True, slots=True)
class Refusal:
    """The model declined. The turn still completes, and the entry says it errored."""

    reason: str


@dataclass(frozen=True, slots=True)
class ProviderRetried:
    """The harness retries a failed provider request by itself, and the turn goes on.

    Not a `HarnessError`: no attempt ends and the runner's error does not change. A decoder leaves
    ``retry.at`` unset; the reducer stamps it with the line's own time.
    """

    retry: ProviderRetry


@dataclass(frozen=True, slots=True)
class TextDelta:
    """Visible text, as a stream chunk or as a whole message that streamed none. Main-thread chunks are the
    turn's ``agent_output``."""

    text: str
    thread: str | None = None


@dataclass(frozen=True, slots=True)
class TurnEnded:
    """The harness said the turn is over, with the counts and labels only it knows."""

    stop_reason: str | None = None
    harness_reported_turns: int | None = None
    assistant_turns: int | None = None
    result_subtype: str | None = None
    is_error: bool | None = None


def counted_turn_end(stop_reason: str | None, turns: int, *, completed: bool) -> TurnEnded:
    """The end of a turn whose harness counted its own turns: ``completed`` labels it, else no label."""
    return TurnEnded(
        stop_reason=stop_reason,
        harness_reported_turns=turns,
        assistant_turns=turns,
        result_subtype="completed" if completed else None,
        is_error=False if completed else None,
    )


type Fact = (
    ModelTurnStarted
    | GenerationStarted
    | RequestStarted
    | FirstOutputSeen
    | GenerationEnded
    | ToolStarted
    | ToolEnded
    | UsageTotal
    | CostReported
    | SubagentStarted
    | ContextCompacted
    | HarnessApplied
    | SessionId
    | HarnessError
    | Refusal
    | ProviderRetried
    | TextDelta
    | TurnEnded
)
"""Everything a harness can say. Closed, so the reducer's ``match`` is exhaustive."""


class TurnDecoder(Protocol):
    """What a harness turns its stored lines into facts with: one instance per replicate.

    `decode` is pure: one line in, facts out, and nothing else (R10). `finish` gives the facts
    only the end of the turn can carry, and resets whatever the decoder buffered.
    """

    def decode(self, line: HarnessLine) -> Iterable[Fact]: ...

    def finish(self, outcome: AttemptOutcome) -> Iterable[Fact]: ...


class JsonLineDecoder(ABC):
    """The frame every JSON-lines decoder shares: stdout and followed files, one object per line, a
    reset at `finish`.

    A subclass reads one parsed stdout object in `decode_event` and one parsed record of a followed
    file in `decode_followed` (both pure, like `decode`: R10), builds the facts only the end of the
    turn carries in `flush`, and declares its per-turn buffers in `_reset`, which runs at
    construction and after every `finish`. State that must outlive a turn is set before
    ``super().__init__()``.
    """

    def __init__(self) -> None:
        self._reset()

    @abstractmethod
    def _reset(self) -> None:
        """Set every per-turn buffer to its empty value."""

    def decode(self, line: HarnessLine) -> list[Fact]:
        """The facts one stored line carries. A line on another pipe, or one that is no JSON object, carries none."""
        if line.src not in ("stdout", "follow"):
            return []
        event = json_object(line.line)
        if event is None:
            return []
        return self.decode_followed(event, line) if line.src == "follow" else self.decode_event(event, line)

    @abstractmethod
    def decode_event(self, event: dict[str, Any], line: HarnessLine) -> list[Fact]:
        """The facts one parsed stdout object carries."""

    def decode_followed(self, event: dict[str, Any], line: HarnessLine) -> list[Fact]:
        """The facts one parsed record of a followed file carries; none by default. Pure, like
        `decode_event` (R10)."""
        del event, line
        return []

    def flush(self, outcome: AttemptOutcome) -> list[Fact]:
        """The facts only the end of the turn carries; none by default."""
        del outcome
        return []

    def finish(self, outcome: AttemptOutcome) -> list[Fact]:
        """`flush`, then a clean decoder for the next turn, even when `flush` raised."""
        try:
            return self.flush(outcome)
        finally:
            self._reset()
