"""What one attempt holds while its facts arrive (`OpenAttempt`), and the note its residual carries.

Pure data and small readers over it. The fold that fills it is :mod:`coder_eval.kernel.reducer`;
the arithmetic that closes it is :mod:`coder_eval.kernel.close`.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from coder_eval.kernel.facts import HarnessError, TurnEnded
from coder_eval.kernel.timing import Window
from coder_eval.schema.records.atif import FinalMetrics, Step
from coder_eval.schema.records.common import (
    PRICED_BUCKETS,
    USAGE_BUCKETS,
    Cost,
    Reconciliation,
    Timing,
    Usage,
    sum_usage,
)
from coder_eval.schema.records.extension import (
    Applied,
    ObservationStatus,
    ProviderRetry,
    agent_extension,
)


EMPTY_TURN_REASON = "the harness ended the turn cleanly but reported no model turn, tool call, text or usage"
"""Why a turn that wrote nothing is crashed rather than graded as agent behaviour."""

TRUNCATED_STREAM_REASON = "the harness exited 0 before it reported the end of the turn"
"""Why a turn that wrote something and then exited cleanly with no `TurnEnded` is crashed."""

UNKNOWN_TOOL = "unknown"
"""The name a call gets when it ends without ever having started."""

BILLED_NOTE = (
    "Tokens the agent billed but never surfaced as a generation "
    "(fixed prompt overhead + sub-agent input/cache the stream doesn't bubble up). "
    "Booked here so the transcript reconciles to the turn total."
)
"""Every residual is non-negative: the stream under-reported the bill."""

RESIDUAL_NOTE = (
    "Per-bucket residual reconciling the captured generations to the turn total "
    "(negative where the stream over-reports a bucket). "
    "Booked here so the transcript sums to the authoritative usage."
)
"""Some residual is negative, so "billed but not surfaced" would misread as an over-count."""


@dataclass(slots=True)
class ModelTrail:
    """The models an attempt ran under, in the order a price is looked up.

    ``start`` is what the harness resolved when it opened the attempt; ``last`` is the most
    recent model any main-thread fact named. Only a main-thread fact is noted: a sub-agent's
    model prices nothing on this thread. The reducer keeps one per attempt, and the monitor reads
    the reducer's, so a turn's recorded cost and the cost a budget is checked against read the
    same models.
    """

    start: str | None = None
    last: str | None = None

    def note(self, model: str | None) -> None:
        self.start = self.start or model
        self.last = model or self.last

    def ranked(self, requested: str | None) -> tuple[str | None, str | None, str | None]:
        return (requested, self.start, self.last)

    def reported(self, requested: str | None) -> str | None:
        """The model a record names: the last one seen, else the start, else what was asked for."""
        return self.last or self.start or requested


@dataclass(slots=True)
class OpenCall:
    """A tool call the reducer has seen start and not yet seen end."""

    thread: str | None
    started_at: datetime | None
    issued_at: datetime
    canonical: str
    native: str
    args: dict[str, Any]
    sequence: int
    generation_completed_at: datetime | None


@dataclass(slots=True)
class ClosedCall:
    """A resolved or swept call, ready to attach to the step that owns it.

    ``opened`` is the call as it started; a call that ended without a start gets one built from
    its end, named ``UNKNOWN_TOOL``. ``args`` and ``started_at`` may come from the end.
    """

    call_id: str
    opened: OpenCall
    args: dict[str, Any]
    status: ObservationStatus
    output: str | None
    result_data: dict[str, Any] | list[Any] | None
    error: str | None
    started_at: datetime | None
    completed_at: datetime | None
    duration_ms: float | None


@dataclass(slots=True)
class OpenAttempt:
    """One try at one turn. Every ``begin_turn`` makes a fresh one, so nothing leaks across."""

    turn: int
    attempt: int
    started_at: datetime
    steps: list[Step] = field(default_factory=list)
    open_calls: dict[str, OpenCall] = field(default_factory=dict)
    closed_calls: dict[str, ClosedCall] = field(default_factory=dict)
    attached: set[str] = field(default_factory=set)
    threads: dict[str, str] = field(default_factory=dict)
    marks: dict[str | None, datetime] = field(default_factory=dict)
    closes: dict[str | None, datetime] = field(default_factory=dict)
    windows: dict[int, Window] = field(default_factory=dict)
    request_started_at: datetime | None = None
    first_output_at: datetime | None = None
    request_latencies: dict[int, Window] = field(default_factory=dict)
    sequence: int = 0
    inner_turns: int = 0
    text: list[str] = field(default_factory=list)
    usage_total: Usage | None = None
    usage_after_total: Usage = field(default_factory=Usage)
    delta_sum: Usage = field(default_factory=Usage)
    deltas_by_model: dict[str | None, Usage] = field(default_factory=dict)
    total_by_model: Mapping[str, Usage] | None = None
    reported_usd: float | None = None
    reported_by_model: Mapping[str, float] | None = None
    models: ModelTrail = field(default_factory=ModelTrail)
    error: str | None = None
    harness_error: HarnessError | None = None
    provider_retries: list[ProviderRetry] = field(default_factory=list)
    refused: bool = False
    wrote: bool = False
    ended: TurnEnded | None = None
    closing: bool = False
    """Whether the stream has ended and `Harness.finish`'s facts are being folded.

    Set by `TurnReducer.apply_closing`. From then on a main-thread generation naming NO token
    bucket is accepted as unmeasured, because no budget is left to enforce on what the end of the
    turn flushes; a PARTIAL delta is still refused."""

    @property
    def main_windows(self) -> list[Window]:
        """The generation windows of this attempt's main thread, in step order."""
        return [window for position, window in sorted(self.windows.items()) if thread_of(self.steps[position]) is None]

    @property
    def calls_started(self) -> int:
        """Every call this attempt saw start or end, open or closed, on every thread, whatever its status."""
        return len(self.open_calls) + len(self.closed_calls)

    @property
    def usage(self) -> Usage:
        """What the attempt burned, bucket by bucket.

        A total says what the harness had billed when it sent it, so a generation that follows
        is work it had not billed yet and adds. A bucket the total stayed silent about is not
        un-measured by that silence: the steps' own sum stands for it, and its residual is zero.
        The monitor reads this property, so the record and the cap cannot answer differently.
        """
        return attempt_usage(self.usage_total, after_total=self.usage_after_total, summed=self.delta_sum)

    def add_delta(self, model: str | None, delta: Usage) -> None:
        """Book one agent step's token delta, on any thread, under the model the step names.

        Called once per step the reducer appends, so ``delta_sum`` and ``deltas_by_model`` are
        every step's delta without re-reading a step: a sub-agent's tokens were billed too.
        """
        self.delta_sum = sum_usage(self.delta_sum, delta)
        self.deltas_by_model[model] = sum_usage(self.deltas_by_model.get(model, Usage()), delta)

    def wrote_nothing(self) -> bool:
        """No inner turn, tool, text, generation or usage: a system step such as a compaction is not output."""
        return not self.wrote


def attempt_usage(total: Usage | None, *, after_total: Usage, summed: Usage) -> Usage:
    """One attempt's tokens, by the rule `OpenAttempt.usage` states."""
    if total is None:
        return summed
    billed = sum_usage(total, after_total)
    return Usage(
        **{
            bucket: getattr(billed, bucket) if getattr(total, bucket) is not None else getattr(summed, bucket)
            for bucket in USAGE_BUCKETS
        }
    )


def generation_model(model: str | None, thread: str | None, trail: ModelTrail, requested: str | None) -> str | None:
    """The model a generation is booked under: its own, else the main thread's last, else the requested.

    A sub-agent generation that names no model is not the main thread's, so it skips the trail.
    """
    return model or (trail.last if thread is None else None) or requested


def merged_applied(current: Applied, applied: Applied) -> Applied:
    """Field by field, the last non-``None`` wins: a later report refines, never erases.

    A decoder keeps no state for it, so a resumed turn states it again.
    """
    update = {name: value for name, value in applied.model_dump().items() if value is not None}
    return current.model_copy(update=update)


def thread_of(step: Step) -> str | None:
    """Which sub-agent thread a step belongs to; ``None`` is the main thread."""
    extension = agent_extension(step)
    return extension.thread_id if extension is not None else None


def reported(ended: TurnEnded | None, name: str, counted: int) -> int:
    """The harness's own count when it gave one, else what the reducer counted."""
    value = getattr(ended, name) if ended is not None else None
    return value if value is not None else counted


def timing_of(
    head_ms: float | None, generation_ms: float | None, tool_ms: float | None, tail_ms: float | None
) -> Timing:
    """The four buckets, named at the one place that fills all of them."""
    return Timing(head_ms=head_ms, generation_ms=generation_ms, tool_ms=tool_ms, tail_ms=tail_ms)


def final_metrics(usage: Usage, total_steps: int, cost: Cost) -> FinalMetrics:
    """ATIF's own summary. Its prompt total is the whole prompt, so the three buckets add.

    ``cost`` is the trajectory's extension cost, so ``total_cost_usd`` is ``None`` when it is unmeasured.
    """
    return FinalMetrics(
        total_prompt_tokens=usage.prompt_total(),
        total_completion_tokens=usage.output,
        total_cached_tokens=usage.cache_read,
        total_cost_usd=cost.usd,
        total_steps=total_steps,
    )


def sum_residuals(residuals: Sequence[Reconciliation | None]) -> Reconciliation | None:
    """The replicate's residual: its turns' residuals added bucket by bucket.

    The note follows the sum's own signs, by ``close.reconciliation``'s rule. Carrying the first
    turn's note would let a total that nets negative say "billed but never surfaced", which is
    the misreading ``RESIDUAL_NOTE`` exists to prevent.
    """
    present = [residual for residual in residuals if residual is not None]
    if not present:
        return None
    summed = {bucket: sum(getattr(residual, bucket) for residual in present) for bucket in PRICED_BUCKETS}
    return Reconciliation(**summed, note=note_for(summed.values()))


def note_for(residuals: Iterable[int]) -> str:
    """Which note a set of residuals carries. One rule, so a roll-up cannot label itself apart."""
    return BILLED_NOTE if all(value >= 0 for value in residuals) else RESIDUAL_NOTE
