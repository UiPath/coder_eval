"""The arithmetic that closes one attempt: attachment, subtraction, the residual, and the entry.

Free functions over an :class:`~coder_eval.kernel.attempt_state.OpenAttempt`, so the fold in
:mod:`coder_eval.kernel.reducer` stays the reading of facts and this stays the reading of
clocks and tokens. Every duration goes through :mod:`coder_eval.kernel.timing` (R05). The step
shapes are :mod:`coder_eval.schema.records.steps`; here is what only a fold over facts needs:
the final reply, the token residual, and which step owns a tool call.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from datetime import datetime
from typing import Literal

from coder_eval.kernel.attempt_state import (
    EMPTY_TURN_REASON,
    ClosedCall,
    OpenAttempt,
    note_for,
    reported,
    thread_of,
    timing_of,
)
from coder_eval.kernel.errors import truncate_crash_message
from coder_eval.kernel.facts import TurnEnded
from coder_eval.kernel.pricing import price_attempt
from coder_eval.kernel.timing import (
    Window,
    bounded_spans,
    clipped,
    decompose_turn,
    elapsed_ms,
    subtract_tool_time,
    union_ms,
)
from coder_eval.schema.records import steps as build
from coder_eval.schema.records.atif import ObservationResult, Step, ToolCall
from coder_eval.schema.records.common import (
    PRICED_BUCKETS,
    AttemptOutcome,
    Cost,
    Outcome,
    Reconciliation,
    Usage,
    sum_measured,
)
from coder_eval.schema.records.extension import ModelSpend, Requested, TurnEntry, agent_extension, with_extension


def sweep_orphans(current: OpenAttempt) -> None:
    """A call nobody saw finish closes ``unknown`` and is never timed."""
    for call_id in list(current.open_calls):
        opened = current.open_calls.pop(call_id)
        current.closed_calls[call_id] = ClosedCall(
            call_id=call_id,
            opened=opened,
            args=opened.args,
            status="unknown",
            output=None,
            result_data=None,
            error=None,
            started_at=opened.started_at,
            completed_at=None,
            duration_ms=None,
        )


def attach_calls(current: OpenAttempt) -> None:
    """Put every unattached call on the step that owns it, and record that it is placed."""
    current.steps = attached_steps(current, current.closed_calls.values())
    current.attached |= {closed.call_id for closed in current.closed_calls.values()}


def attached_steps(current: OpenAttempt, calls: Iterable[ClosedCall]) -> list[Step]:
    """The attempt's steps with ``calls`` placed on the step that owns each one.

    Pure, so ``snapshot()`` can show the shape ``end_turn`` will store without committing to it.
    The owner is the agent step whose blocks named the call; everything else lands on the turn's
    last agent step, which is where the migration puts it too. A turn whose harness reported
    calls but no message gets one synthetic step to hold them.
    """
    pending = [closed for closed in calls if closed.call_id not in current.attached]
    steps = list(current.steps)
    if not pending:
        return steps
    if not any(step.source == "agent" for step in steps):
        steps.append(build.synthetic_agent_step(turn=current.turn, attempt=current.attempt))
    agents = [index for index, step in enumerate(steps) if step.source == "agent"]
    by_step: dict[int, list[ClosedCall]] = {}
    for closed in sorted(pending, key=lambda item: item.opened.sequence):
        owner = owner_index(steps, closed.call_id)
        position = agents[owner] if owner is not None and owner < len(agents) else agents[-1]
        by_step.setdefault(position, []).append(closed)
    for position, own in by_step.items():
        steps[position] = build.attach(
            steps[position],
            [built_call(current, closed) for closed in own],
            [built_result(closed) for closed in own],
        )
    return steps


def built_call(current: OpenAttempt, closed: ClosedCall) -> ToolCall:
    """The ATIF call, with the index of the agent step that named it."""
    opened = closed.opened
    return build.tool_call(
        call_id=closed.call_id,
        canonical=opened.canonical,
        native=opened.native,
        arguments=closed.args,
        sequence=opened.sequence,
        assistant_turn_index=owner_index(current.steps, closed.call_id),
        issued_at=opened.issued_at,
        generation_completed_at=opened.generation_completed_at,
    )


def built_result(closed: ClosedCall) -> ObservationResult:
    """What the call returned, with the stamps that time it."""
    return build.observation_result(
        call_id=closed.call_id,
        content=closed.output,
        status=closed.status,
        execution_started_at=closed.started_at,
        execution_completed_at=closed.completed_at,
        duration_ms=closed.duration_ms,
        error_message=closed.error,
        result_data=closed.result_data,
    )


def snapshot_steps(current: OpenAttempt) -> list[Step]:
    """The open attempt's steps as ``end_turn`` will store them, calls already placed.

    A live criterion asks about the run so far, and on a CLI that ends a tool before the
    generation naming it, a call the armed set must see has no owning step yet. Placing every
    closed call here — on its owner where there is one, on one synthetic step where there is
    not — is what makes ``views.tool_calls`` see it, a sub-agent's calls included, as
    0.12.7's collector did. Nothing is committed: the attempt's own steps are untouched
    until ``end_turn``.
    """
    return attached_steps(current, current.closed_calls.values())


def apply_net_generation(current: OpenAttempt, spans: list[tuple[datetime, datetime]]) -> None:
    """Take the main-thread tool union back out of the main-thread windows, once.

    A sub-agent window keeps its raw duration: its own tools are not in ``spans``, and the call
    that spawned the thread already covers that interval.
    """
    main = [
        (position, window)
        for position, window in sorted(current.windows.items())
        if thread_of(current.steps[position]) is None
    ]
    nets = subtract_tool_time([(window, window.duration_ms) for _, window in main], spans)
    for (position, _), net in zip(main, nets, strict=True):
        current.steps[position] = with_generation_ms(current.steps[position], net)
    for position, window in current.windows.items():
        if thread_of(current.steps[position]) is not None:
            current.steps[position] = with_generation_ms(current.steps[position], window.duration_ms)


def apply_first_output_latency(current: OpenAttempt, *, attempt_duration_ms: float) -> None:
    """Write each step's raw same-clock request-to-first-output latency, dropping impossible values.

    Not clipped to the host attempt bracket: a skewed container clock shifts both stamps together,
    so clipping would collapse a valid latency to ``0.0`` or shorten it. An inverted interval or
    one longer than the attempt itself is recorded as ``None`` instead of clamped.
    """
    for position, latency in current.request_latencies.items():
        raw_ms = elapsed_ms(latency.started_at, latency.completed_at)
        value = raw_ms if 0.0 <= raw_ms <= attempt_duration_ms else None
        current.steps[position] = _with_millis(current.steps[position], "first_output_latency_ms", value)


def downgraded(outcome: AttemptOutcome, current: OpenAttempt, *, empty_turn_exempt: bool) -> AttemptOutcome:
    """The outcome this attempt really ends with: a completed attempt that wrote nothing is crashed.

    The one place the empty-turn rule is spelled. `TurnReducer.closing_outcome` asks it before the
    terminal facts are folded, so the runner and a replay hand `Harness.finish` one outcome.
    """
    if outcome is Outcome.COMPLETED and not empty_turn_exempt and current.wrote_nothing():
        return Outcome.CRASHED
    return outcome


def close_attempt(
    current: OpenAttempt,
    *,
    outcome: AttemptOutcome,
    error: str | None,
    hit_tool_call_cap: bool,
    ended_at: datetime,
    requested: Requested,
    empty_turn_exempt: bool,
    hidden_model_calls: bool = False,
) -> tuple[TurnEntry, str | None]:
    """The attempt's row, and the full failure text whose capped copy is the row's ``error``.

    Sweeps, attaches and subtracts on ``current`` in place, as this module's other steps do.

    The row's outcome may differ from ``outcome``: a turn the harness ended cleanly but that wrote
    nothing at all is crashed, unless the harness declares itself exempt. Only main-thread calls bound the tool
    spans the generation windows are netted against — a sub-agent's call is the parent call's time.
    Every window and tool span is clipped into the host's bracket of the attempt first, so a
    container clock that runs ahead cannot book more time than the turn took.
    """
    sweep_orphans(current)
    failure = error if error is not None else current.error
    if downgraded(outcome, current, empty_turn_exempt=empty_turn_exempt) is not outcome:
        outcome, failure = Outcome.CRASHED, EMPTY_TURN_REASON
    attach_calls(current)
    lo, hi = current.started_at, ended_at
    current.windows = _clipped_windows(current.windows, lo=lo, hi=hi)
    spans = bounded_spans(
        (
            None if closed.started_at is None else clipped(closed.started_at, lo=lo, hi=hi),
            None if closed.completed_at is None else clipped(closed.completed_at, lo=lo, hi=hi),
        )
        for closed in current.closed_calls.values()
        if closed.opened.thread is None
    )
    apply_net_generation(current, spans)
    duration_ms = max(0.0, elapsed_ms(current.started_at, ended_at))
    apply_first_output_latency(current, attempt_duration_ms=duration_ms)
    entry = build_entry(
        current,
        outcome=outcome,
        failure=failure,
        hit_tool_call_cap=hit_tool_call_cap,
        ended_at=ended_at,
        duration_ms=duration_ms,
        spans=spans,
        requested=requested,
        hidden_model_calls=hidden_model_calls,
    )
    return entry, failure


def build_entry(
    current: OpenAttempt,
    *,
    outcome: AttemptOutcome,
    failure: str | None,
    hit_tool_call_cap: bool,
    ended_at: datetime,
    duration_ms: float,
    spans: list[tuple[datetime, datetime]],
    requested: Requested,
    hidden_model_calls: bool = False,
) -> TurnEntry:
    """The turn's own row: its usage, its price, its four buckets and the harness's own labels."""
    usage = current.usage
    windows = current.main_windows
    head_ms, tail_ms = decompose_turn(
        first_started_at=min((window.started_at for window in windows), default=None),
        last_completed_at=max((window.completed_at for window in windows), default=None),
        agent_started_at=current.started_at,
        agent_ended_at=ended_at,
        tool_spans=spans,
    )
    generation_ms = sum_measured(
        extension.generation_ms
        for step in current.steps
        if (extension := agent_extension(step, main_only=True)) is not None
    )
    ended = current.ended
    cost, by_model = attempt_cost(current, requested, hidden_model_calls=hidden_model_calls)
    return TurnEntry(
        turn=current.turn,
        attempt=current.attempt,
        started_at=current.started_at,
        ended_at=ended_at,
        outcome=outcome,
        stop_reason=(ended.stop_reason if ended is not None else None) or _refusal(current),
        hit_tool_call_cap=hit_tool_call_cap,
        error=truncate_crash_message(failure) if failure is not None else None,
        usage=usage,
        reconciliation=reconciliation(usage, [current.delta_sum]),
        cost=cost,
        by_model=by_model,
        provider_retries=list(current.provider_retries),
        harness_reported_turns=reported(ended, "harness_reported_turns", current.inner_turns),
        assistant_turns=reported(ended, "assistant_turns", current.inner_turns),
        final_reply=final_reply(current.steps),
        timing=timing_of(head_ms, generation_ms, union_ms(spans) if spans else None, tail_ms),
        model=current.models.reported(requested.model),
        duration_ms=duration_ms,
        result_subtype=ended.result_subtype if ended is not None else None,
        is_error=_is_error(ended, refused=current.refused),
        agent_output="".join(current.text) or None,
    )


def attempt_cost(
    current: OpenAttempt, requested: Requested, *, hidden_model_calls: bool = False
) -> tuple[Cost, dict[str, ModelSpend] | None]:
    """What the attempt has cost so far, by the one rule the record and the cap share.

    With ``hidden_model_calls`` (`HarnessContract.hidden_model_calls`) a priced cost is a floor
    (``complete=False``): the harness made calls that its stream does not show.
    """
    cost, by_model = price_attempt(
        current.usage,
        total_by_model=current.total_by_model,
        deltas_by_model=current.deltas_by_model,
        main=current.models.reported(requested.model),
        reported_usd=current.reported_usd,
        reported_by_model=current.reported_by_model,
        ranked=current.models.ranked(requested.model),
    )
    floor = hidden_model_calls and cost.usd is not None
    return (cost.model_copy(update={"complete": False}) if floor else cost), by_model


def final_reply(steps: Sequence[Step]) -> str | None:
    """The text after the last tool call in the last main-thread agent step.

    What the agent said once it stopped calling tools, which is what a reader means by "the
    answer". ``None`` when the turn produced no main-thread generation, or none of its text
    followed its tools.
    """
    main = [(step, extension) for step in steps if (extension := agent_extension(step, main_only=True)) is not None]
    if not main:
        return None
    step, extension = main[-1]
    parts = _text_parts(step)
    blocks = extension.blocks
    last_tool = max((index for index, block in enumerate(blocks) if block.kind == "tool_use"), default=-1)
    tail: list[str] = []
    ordinal = 0
    for index, block in enumerate(blocks):
        if block.kind != "text":
            continue
        if index > last_tool and ordinal < len(parts):
            tail.append(parts[ordinal])
        ordinal += 1
    return "".join(tail) or None


def reconciliation(total: Usage, deltas: Sequence[Usage]) -> Reconciliation | None:
    """What the turn was billed that no generation surfaced, or ``None`` when nothing was.

    Computed over the buckets the total reports: a bucket the harness never totalled cannot have
    a residual, only an unknown. A residual of zero in every reported bucket returns ``None``,
    because there is nothing to book.
    """
    residuals = {
        bucket: _residual(getattr(total, bucket), [getattr(delta, bucket) for delta in deltas])
        for bucket in PRICED_BUCKETS
    }
    if not any(residuals.values()):
        return None
    return Reconciliation(**residuals, note=note_for(residuals.values()))


def owner_index(steps: Sequence[Step], call_id: str) -> int | None:
    """Which agent step of the attempt named this call, by position among the agent steps.

    0.12.7's ``assistant_turn_index``: the first step whose blocks carry the call's
    ``tool_use`` id. ``None`` when no step named it, which is what a call attached by the
    last-step rule records.

    Every agent step counts, nested ones included — the migration indexes the same way, and an
    index that skipped a thread would not name the same step the attachment then picks.
    """
    for index, step in enumerate(step for step in steps if step.source == "agent"):
        extension = agent_extension(step)
        if extension is not None and any(block.tool_use_id == call_id for block in extension.blocks):
            return index
    return None


def with_generation_ms(step: Step, value: float | None) -> Step:
    """Write the net generation time onto a step's extension, keeping everything else."""
    return _with_millis(step, "generation_ms", value)


def _clipped_windows(windows: dict[int, Window], *, lo: datetime, hi: datetime) -> dict[int, Window]:
    """Clip every window's bounds into the attempt's ``[lo, hi]`` bracket."""
    return {
        position: Window(
            started_at=clipped(window.started_at, lo=lo, hi=hi),
            completed_at=clipped(window.completed_at, lo=lo, hi=hi),
        )
        for position, window in windows.items()
    }


def _with_millis(step: Step, name: Literal["generation_ms", "first_output_latency_ms"], value: float | None) -> Step:
    """Write one duration onto a step's ``AgentStepExtension``, keeping everything else."""
    extension = agent_extension(step)
    if extension is None:
        return step
    updated = extension.model_copy(update={name: value})
    return step.model_copy(update={"extra": with_extension(step.extra, updated)})


def _is_error(ended: TurnEnded | None, *, refused: bool) -> bool | None:
    """Whether the harness called the finished turn errored.

    A refusal is one whatever the harness said. Otherwise its own answer stands, including an
    explicit ``False`` — that is a measurement, and ``None`` means it never said.
    """
    if refused:
        return True
    return ended.is_error if ended is not None else None


def _refusal(current: OpenAttempt) -> str | None:
    return "refusal" if current.refused else None


def _text_parts(step: Step) -> list[str]:
    return [part.text or "" for part in step.message] if isinstance(step.message, list) else [step.message]


def _residual(total: int | None, deltas: Sequence[int | None]) -> int:
    """The bucket's residual. A bucket the total never reported has none to book."""
    if total is None:
        return 0
    return total - sum(delta for delta in deltas if delta is not None)
