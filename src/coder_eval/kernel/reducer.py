"""The one writer of a trajectory: facts in, ATIF+ steps and turn entries out (arch#turnreducer-one-reducer-one).

One reducer serves a whole replicate. ``begin_turn`` opens an attempt, ``apply`` folds each
fact, and ``end_turn`` hands the attempt to :mod:`coder_eval.kernel.close`, which does the
arithmetic. ``snapshot()`` is the trajectory so far, which is what a live criterion is asked
about.

Nothing here crosses the runner boundary as an exception except a bug: ``ReducerError`` means
the kernel's own bookkeeping is wrong, and ``TypeError`` means a harness broke the basis rule.
A crashed or timed-out turn is a ``ClosedAttempt`` like any other.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol, assert_never

from coder_eval.kernel import close
from coder_eval.kernel.attempt_state import (
    UNKNOWN_TOOL,
    ClosedCall,
    OpenAttempt,
    OpenCall,
    final_metrics,
    generation_model,
    merged_applied,
    sum_residuals,
    thread_of,
)
from coder_eval.kernel.errors import truncate_crash_message
from coder_eval.kernel.facts import (
    ContextCompacted,
    CostReported,
    Fact,
    FirstOutputSeen,
    GenerationEnded,
    GenerationStarted,
    HarnessApplied,
    HarnessError,
    ModelTurnStarted,
    ProviderRetried,
    Refusal,
    RequestStarted,
    SessionId,
    SubagentStarted,
    TextDelta,
    ToolEnded,
    ToolStarted,
    TurnEnded,
    UsageTotal,
)
from coder_eval.kernel.identities import check_identities
from coder_eval.kernel.pricing import total_cost
from coder_eval.kernel.timing import Clock, Window, close_window, elapsed_ms
from coder_eval.schema.inputs.harness_contract import TimingBasis, UsageGranularity
from coder_eval.schema.records import steps as build
from coder_eval.schema.records.atif import AtifAgent, Step, Trajectory
from coder_eval.schema.records.common import AttemptOutcome, Cost, Usage, sum_usage
from coder_eval.schema.records.extension import (
    Applied,
    HarnessRef,
    Requested,
    SystemStepExtension,
    TrajectoryExtension,
    TurnEntry,
    UserStepExtension,
    with_extension,
)


logger = logging.getLogger(__name__)

ARITHMETIC_REFUSAL = "does not close its own arithmetic"
"""The reducer rejecting its OWN numbers. No fact script can cause it, so a test that treats it as
one more way to refuse cannot sense a broken identity check."""

GRANULARITY_REFUSAL = "a harness whose contract reports usage per"
"""The reducer rejecting a SCRIPT: a delta that does not say what it burned under a contract that
promised one."""


class ReducerError(RuntimeError):
    """The kernel's own bookkeeping is wrong: an order, a thread or an identity it cannot honour."""


@dataclass(frozen=True, slots=True)
class ClosedAttempt:
    """What one closed attempt produced: the ``trajectory_delta`` of arch#turnrunner-kernel-owns-turn,
    which is the entry and its steps.

    ``error`` is the full failure text; ``entry.error`` is its capped copy.
    """

    entry: TurnEntry
    steps: tuple[Step, ...]
    error: str | None
    error_request_id: str | None = None


@dataclass(frozen=True, slots=True)
class StepAppended:
    """A step joined the trajectory."""

    step: Step


type Projection = StepAppended | ClosedAttempt
"""What a sink is told. The trajectory itself stays the reducer's."""


class Sink(Protocol):
    """Something watching the fold. A raising sink is logged and never breaks the turn (ruff BLE001)."""

    def on_projection(self, projection: Projection) -> None: ...


type _ValueFact = (
    UsageTotal
    | CostReported
    | SubagentStarted
    | HarnessApplied
    | SessionId
    | HarnessError
    | Refusal
    | ProviderRetried
    | TextDelta
    | TurnEnded
)
"""The facts that put a value on the attempt. Naming them keeps ``apply``'s match exhaustive."""


class TurnReducer:
    """One replicate's fold. Every turn and every attempt of it go through one instance."""

    def __init__(
        self,
        *,
        harness: HarnessRef,
        requested: Requested,
        basis: TimingBasis,
        granularity: UsageGranularity,
        clock: Clock,
        empty_turn_exempt: bool = False,
        sinks: Sequence[Sink] = (),
        trust_reported_cost: bool = True,
    ) -> None:
        self._harness = harness
        self._trust_reported_cost = trust_reported_cost
        self._requested = requested
        self._basis = basis
        self._granularity = granularity
        self._clock = clock
        self._empty_turn_exempt = empty_turn_exempt
        self._hidden_model_calls = harness.contract is not None and harness.contract.hidden_model_calls
        self._sinks = list(sinks)
        self._steps: list[Step] = []
        self._entries: list[TurnEntry] = []
        self._applied = Applied()
        self._session_id: str | None = None
        self._open: OpenAttempt | None = None
        self._closed: ClosedAttempt | None = None
        self._begun = False

    @property
    def turn_open(self) -> bool:
        return self._open is not None

    @property
    def inner_turns(self) -> int:
        """Main-thread model turns this attempt has started."""
        return self._open.inner_turns if self._open is not None else 0

    @property
    def tool_calls(self) -> int:
        """Every call this attempt started, on every thread, finished or not."""
        return self._open.calls_started if self._open is not None else 0

    @property
    def session_id(self) -> str | None:
        """The harness's own conversation id, as the last `SessionId` fact of the replicate named it."""
        return self._session_id

    @property
    def turn_ended(self) -> bool:
        """Whether the open attempt's harness reported the end of its turn."""
        return self._open is not None and self._open.ended is not None

    @property
    def harness_error(self) -> HarnessError | None:
        """The last error the harness reported in the open attempt. A later `Refusal` leaves it."""
        return self._open.harness_error if self._open is not None else None

    @property
    def entries(self) -> Sequence[TurnEntry]:
        """Every attempt closed so far, in order. An attempt whose close raised has none."""
        return tuple(self._entries)

    @property
    def open_usage(self) -> Usage:
        """What the open attempt has burned so far; nothing when no attempt is open."""
        return self._open.usage if self._open is not None else Usage()

    def open_cost(self) -> Cost | None:
        """What the open attempt has cost so far, by the rule its entry will be priced by.

        ``None`` when no attempt is open: a cost of nothing has no source to name.
        """
        if self._open is None:
            return None
        cost, _ = close.attempt_cost(self._open, self._requested, hidden_model_calls=self._hidden_model_calls)
        return cost

    def call_thread(self, call_id: str) -> str | None:
        """The thread a call of the open attempt is filed under: the one it opened on.

        ``None`` is the main thread, and also a call this attempt never saw.
        """
        current = self._open
        if current is None:
            return None
        if (closed := current.closed_calls.get(call_id)) is not None:
            return closed.opened.thread
        opened = current.open_calls.get(call_id)
        return opened.thread if opened is not None else None

    def begin_turn(self, turn: int, attempt: int, prompt: str, *, user: UserStepExtension | None = None) -> None:
        """Open one attempt at one turn and append its user step.

        ``user`` is a dialog driver's record of the utterance, stamped here with the turn and
        the attempt that sent it.

        Raises:
            ReducerError: another turn is still open.
        """
        if self._open is not None:
            raise ReducerError(
                f"begin_turn({turn}, {attempt}) while turn {self._open.turn} attempt "
                + f"{self._open.attempt} is still open: end_turn() closes an attempt."
            )
        self._begun = True
        self._closed = None
        started_at = self._clock.now()
        self._open = OpenAttempt(turn=turn, attempt=attempt, started_at=started_at)
        self._append(build.opening_user_step(turn, attempt, message=prompt, at=started_at, user=user))

    def apply(self, fact: Fact) -> None:
        """Fold one fact into the open attempt.

        Raises:
            ReducerError: no turn is open, a thread is unregistered, or a usage delta the
                contract says must be complete is not.
            TypeError: a main-thread fact broke the basis rule.
        """
        current = self._current
        match fact:
            case ModelTurnStarted():
                self._turn_started(current, fact)
            case GenerationStarted():
                self._generation_started(current, fact)
            case RequestStarted():
                self._request_started(current, fact)
            case FirstOutputSeen():
                self._first_output_seen(current, fact)
            case GenerationEnded():
                self._generation_ended(current, fact)
            case ToolStarted():
                self._tool_started(current, fact)
            case ToolEnded():
                self._tool_ended(current, fact)
            case ContextCompacted():
                self._compacted(current, fact)
            case _:
                self._record(current, fact)

    def apply_closing(self, fact: Fact) -> None:
        """`apply`, for a fact `Harness.finish` produced once the stream ended (`OpenAttempt.closing`)."""
        self._current.closing = True
        self.apply(fact)

    def closing_outcome(self, outcome: AttemptOutcome) -> AttemptOutcome:
        """The outcome `Harness.finish` is called with: ``outcome`` after the empty-turn rule.

        Read before the terminal facts are folded, and therefore the same value on a live run
        (from the finalize table) and on a replay (from the recorded ``attempt_ended``, which the
        rule leaves alone because it already applied), so a decoder whose `finish` branches on
        the outcome reads one outcome either way. A budget that the closing facts cross changes the
        recorded outcome after `finish`, so a replay reads ``attempt_ended.finish_outcome`` when the
        line has one. The one other exception is a truncated
        turn: live ``COMPLETED``, replay ``CRASHED``. It exists only when `finish` emitted no
        `TurnEnded`, and `finish`'s other output must not depend on the outcome then.

        Raises:
            ReducerError: no turn is open, so there is nothing to close.
        """
        return close.downgraded(outcome, self._current, empty_turn_exempt=self._empty_turn_exempt)

    def end_turn(
        self,
        outcome: AttemptOutcome,
        *,
        error: str | None = None,
        hit_tool_call_cap: bool = False,
    ) -> ClosedAttempt:
        """Close the open attempt and return everything it produced.

        A second call after a CLEAN close returns the first `ClosedAttempt` and emits nothing. After a
        raised close there is nothing to return, and the attempt is closed either way, so a
        second call raises ``ReducerError``: a runner must not make this its cleanup.

        Raises:
            ReducerError: no turn is open, or the reducer's own arithmetic does not hold.
            TypeError: the attempt's stamps do not share one basis. The attempt still closes.
        """
        if self._open is None and self._closed is not None:
            return self._closed
        current = self._current
        # The attempt closes on every exit. A rejected entry is dropped, not kept — but leaving
        # the attempt open would cost the runner the whole replicate instead of this one turn: it
        # could neither record the crashed attempt nor begin the next. The `finally` covers the
        # raises this body does not spell: `timing` and pydantic raise from inside the calls.
        try:
            entry, failure = close.close_attempt(
                current,
                outcome=outcome,
                error=error,
                hit_tool_call_cap=hit_tool_call_cap,
                ended_at=self._clock.now(),
                requested=self._requested,
                empty_turn_exempt=self._empty_turn_exempt,
                hidden_model_calls=self._hidden_model_calls,
            )
            # Nothing is committed until the arithmetic holds: a rejected entry left in the
            # trajectory would make every later turn re-raise this one's problem, and `snapshot()`
            # would keep handing out a trajectory the kernel has just declared invalid.
            steps = [*self._steps, *_numbered(current.steps, len(self._steps))]
            entries = [*self._entries, entry]
            problems = check_identities(self._trajectory(steps, entries))
        finally:
            self._open = None
        if problems:
            raise ReducerError(
                f"turn {current.turn} attempt {current.attempt} {ARITHMETIC_REFUSAL}:\n"
                + "\n".join(f"  {problem}" for problem in problems)
            )
        self._steps, self._entries = steps, entries
        closed = ClosedAttempt(
            entry=entry,
            steps=tuple(current.steps),
            error=failure,
            error_request_id=decoded.request_id if (decoded := current.harness_error) is not None else None,
        )
        self._closed = closed
        self._project(closed)
        return closed

    def snapshot(self) -> Trajectory:
        """The trajectory so far: every closed turn, plus the open attempt's steps.

        A turn in flight contributes its STEPS, so a live criterion sees the calls and the text
        the harness has produced — including a call it finished before the generation that names
        it. It does not yet contribute a ``TurnEntry``, so the root totals (``usage``, ``cost``,
        ``timing``, ``final_metrics``) cover the closed turns only. A budget reads the turn in
        flight from ``open_usage`` and ``open_cost`` instead.

        Raises:
            ReducerError: no turn has begun, so there is nothing to describe.
        """
        if not self._begun:
            raise ReducerError("snapshot() before the first begin_turn(): the replicate has no steps yet")
        steps = list(self._steps)
        if self._open is not None:
            steps += _numbered(close.snapshot_steps(self._open), len(steps))
        return self._trajectory(steps, self._entries)

    def _trajectory(self, steps: list[Step], entries: list[TurnEntry]) -> Trajectory:
        """One ATIF+ trajectory over these steps and entries, with every total summed once."""
        usage = sum_usage(*[entry.usage for entry in entries])
        extension = self._extension(usage, entries)
        return Trajectory(
            agent=AtifAgent(name=self._harness.kind, version=self._harness.version or "unknown"),
            session_id=self._session_id,
            steps=steps,
            final_metrics=final_metrics(usage, len(steps), extension.cost),
            extra=with_extension(None, extension),
        )

    def _extension(self, usage: Usage, entries: list[TurnEntry]) -> TrajectoryExtension:
        """The run's own totals, each summed once from the entries that hold them."""
        return TrajectoryExtension(
            timing_basis=self._basis,
            harness=self._harness,
            requested=self._requested,
            applied=self._applied,
            usage=usage,
            reconciliation=sum_residuals([entry.reconciliation for entry in entries]),
            cost=total_cost([entry.cost for entry in entries if entry.cost is not None]),
            turns=list(entries),
        )

    @property
    def _current(self) -> OpenAttempt:
        if self._open is None:
            raise ReducerError("no turn is open: begin_turn() opens one and end_turn() closes it")
        return self._open

    def _record(self, current: OpenAttempt, fact: _ValueFact) -> None:
        """The facts that only put a value on the attempt, with no step and no arithmetic."""
        match fact:
            case UsageTotal():
                current.usage_total, current.total_by_model = fact.usage, fact.by_model
                current.usage_after_total = Usage()
                current.wrote = current.wrote or not fact.usage.is_unreported()
            case CostReported():
                current.reported_usd, current.reported_by_model = _trusted(fact, trust=self._trust_reported_cost)
            case SubagentStarted():
                current.threads[fact.thread] = fact.parent_call_id
            case HarnessApplied():
                self._applied = merged_applied(self._applied, fact.applied)
                current.models.note(fact.applied.model)
            case SessionId():
                self._session_id = fact.id
            case HarnessError():
                current.error, current.harness_error = fact.message, fact
            case Refusal():
                current.refused = True
                current.error = fact.reason
            case ProviderRetried():
                capped = {"at": self._clock.now(), "message": truncate_crash_message(fact.retry.message)}
                current.provider_retries.append(fact.retry.model_copy(update=capped))
            case TextDelta():
                if fact.thread is None:
                    current.text.append(fact.text)
                    current.wrote = True
            case TurnEnded():
                current.ended = fact
            case _:
                assert_never(fact)

    def _turn_started(self, current: OpenAttempt, fact: ModelTurnStarted) -> None:
        if fact.thread is None:
            current.inner_turns += 1
            current.models.note(fact.model)
            current.wrote = True
        else:
            _require_thread(current, fact.thread)

    def _generation_started(self, current: OpenAttempt, fact: GenerationStarted) -> None:
        if fact.thread is not None:
            _require_thread(current, fact.thread)
        mark = self._stamp("mark", fact.mark, fact.thread)
        if fact.thread is None:
            current.first_output_at = None
        if mark is None:
            # The CLI gave no stamp, so nothing opened a window; a stale mark would invent one.
            current.marks.pop(fact.thread, None)
        else:
            current.marks[fact.thread] = mark

    def _request_started(self, current: OpenAttempt, fact: RequestStarted) -> None:
        current.request_started_at = self._stamp("mark", fact.mark, None)
        current.first_output_at = None

    def _first_output_seen(self, current: OpenAttempt, fact: FirstOutputSeen) -> None:
        mark = self._stamp("mark", fact.mark, None)
        if current.first_output_at is not None:
            return
        if mark is None:
            # The first output came with no stamp, so a later one must not measure this request.
            current.request_started_at = None
        current.first_output_at = mark

    def _generation_ended(self, current: OpenAttempt, fact: GenerationEnded) -> None:
        if fact.thread is not None:
            _require_thread(current, fact.thread)
        _check_granularity(fact, self._granularity, closing=current.closing)
        completed_at = self._stamp("completed_at", fact.completed_at, fact.thread)
        # Every refusal above this line, every mutation below it: a fact the basis rejects must
        # leave the attempt exactly as it found it, or a rejected generation stays priced forever.
        if current.usage_total is not None:
            current.usage_after_total = sum_usage(current.usage_after_total, fact.usage_delta)
        window = _window(current, fact.thread, current.marks.pop(fact.thread, None), completed_at)
        current.wrote = True
        if fact.thread is None:
            current.models.note(fact.model)
        position = len(current.steps)
        if window is not None:
            current.windows[position] = window
            current.closes[fact.thread] = window.completed_at
        if fact.thread is None:
            _book_request(current, position)
        model = generation_model(fact.model, fact.thread, current.models, self._requested.model)
        self._append(
            build.agent_step(
                turn=current.turn,
                attempt=current.attempt,
                inner_turn=_inner_turn_index(current, fact.thread),
                thread_id=fact.thread,
                parent_tool_call_id=current.threads.get(fact.thread or ""),
                model=model,
                message_id=fact.message_id,
                stop_reason=fact.stop_reason,
                blocks=[(item.block, item.text) for item in fact.blocks],
                usage=fact.usage_delta,
                started_at=window.started_at if window is not None else completed_at,
                completed_at=window.completed_at if window is not None else completed_at,
            )
        )
        current.add_delta(model, fact.usage_delta)

    def _tool_started(self, current: OpenAttempt, fact: ToolStarted) -> None:
        if fact.thread is not None:
            _require_thread(current, fact.thread)
        if fact.call_id in current.closed_calls:
            logger.debug("ignoring a repeated open for tool id %s, already closed in this turn", fact.call_id)
            return
        started_at = self._stamp("started_at", fact.started_at, fact.thread)
        current.wrote = True
        current.open_calls[fact.call_id] = OpenCall(
            thread=fact.thread,
            started_at=started_at,
            issued_at=started_at if started_at is not None else self._clock.now(),
            canonical=fact.canonical,
            native=fact.native,
            args=dict(fact.args),
            sequence=current.sequence,
            generation_completed_at=started_at if fact.generation_completed else None,
        )
        current.sequence += 1

    def _tool_ended(self, current: OpenAttempt, fact: ToolEnded) -> None:
        if fact.call_id in current.closed_calls:
            logger.debug("ignoring a repeated close for tool id %s, the first end wins", fact.call_id)
            return
        if fact.thread is not None:
            _require_thread(current, fact.thread)
        # Everything that can refuse this fact runs first, and the call is only then popped: a
        # refusal must leave the call OPEN so `sweep_orphans` closes it `unknown`, rather than the
        # call vanishing from the trajectory. `_duration` raises too, through `elapsed_ms`.
        opened = current.open_calls.get(fact.call_id)
        thread = opened.thread if opened is not None else fact.thread
        _refuse_reported_timing(fact, thread, self._basis)
        completed_at = self._stamp("completed_at", fact.completed_at, thread)
        started_at = (opened.started_at if opened is not None else None) or fact.started_at
        resolved = fact.status != "unknown"
        duration_ms = _duration(fact, started_at, completed_at, resolved=resolved)
        current.open_calls.pop(fact.call_id, None)
        current.wrote = True
        if opened is None:
            opened = _unopened(current, thread, issued_at=self._clock.now())
        current.closed_calls[fact.call_id] = ClosedCall(
            call_id=fact.call_id,
            opened=opened,
            args=fact.args if fact.args is not None else opened.args,
            status=fact.status,
            output=fact.output,
            result_data=fact.result_data,
            error=fact.error,
            started_at=started_at,
            completed_at=completed_at if resolved else None,
            duration_ms=duration_ms,
        )

    def _compacted(self, current: OpenAttempt, fact: ContextCompacted) -> None:
        """A system step where the harness replaced its context. It is no write of the agent's, so
        a turn whose only output is a compaction stays empty."""
        if fact.thread is not None:
            _require_thread(current, fact.thread)
        extension = SystemStepExtension(
            turn=current.turn,
            attempt=current.attempt,
            thread_id=fact.thread,
            trigger=fact.trigger,
            pre_tokens=fact.pre_tokens,
            post_tokens=fact.post_tokens,
        )
        self._append(build.compaction_step(extension, at=self._clock.now()))

    def _stamp(self, field_name: str, value: datetime | None, thread: str | None) -> datetime | None:
        """Who stamps a fact: the kernel's clock, or the harness.

        Raises:
            TypeError: a main-thread fact carried a stamp under ``TURN_CLOCK``.
        """
        if thread is not None:
            if value is not None:
                return value
            return self._clock.now() if self._basis is TimingBasis.TURN_CLOCK else None
        if self._basis is TimingBasis.TURN_CLOCK:
            if value is not None:
                raise TypeError(
                    f"{field_name}= is not accepted under TimingBasis.TURN_CLOCK: the reducer stamps the clock"
                )
            return self._clock.now()
        return value

    def _append(self, step: Step) -> None:
        self._current.steps.append(step)
        self._project(StepAppended(step))

    def _project(self, projection: Projection) -> None:
        for sink in self._sinks:
            try:
                sink.on_projection(projection)
            except Exception:
                logger.exception("a projection sink raised; the turn is unaffected")


def _book_request(current: OpenAttempt, position: int) -> None:
    """Give the open request to the step at ``position``. A request with a stamp missing is unmeasured."""
    started_at, first_output_at = current.request_started_at, current.first_output_at
    current.request_started_at = current.first_output_at = None
    if started_at is not None and first_output_at is not None:
        current.request_latencies[position] = Window(started_at=started_at, completed_at=first_output_at)


def _trusted(fact: CostReported, *, trust: bool) -> tuple[float | None, Mapping[str, float] | None]:
    """A reported cost and its split by model, or nothing when the route's report is not the bill."""
    return (fact.usd, fact.by_model) if trust else (None, None)


def _unopened(current: OpenAttempt, thread: str | None, *, issued_at: datetime) -> OpenCall:
    """The start a call that only ended never had: unknown names, its end's thread, the next number."""
    opened = OpenCall(
        thread=thread,
        started_at=None,
        issued_at=issued_at,
        canonical=UNKNOWN_TOOL,
        native=UNKNOWN_TOOL,
        args={},
        sequence=current.sequence,
        generation_completed_at=None,
    )
    current.sequence += 1
    return opened


def _inner_turn_index(current: OpenAttempt, thread: str | None) -> int:
    """This step's position among the attempt's agent steps on its own thread."""
    return sum(1 for step in current.steps if step.source == "agent" and thread_of(step) == thread)


def _window(
    current: OpenAttempt, thread: str | None, mark: datetime | None, completed_at: datetime | None
) -> Window | None:
    """The generation window this emission closes, or ``None`` when nothing measured one.

    It opens where the last one on its thread closed, which is what makes the windows tile
    contiguously and what stops a backwards harness stamp overlapping the previous window and
    booking the overlap twice. Only the first window of a thread opens at its own mark, and a
    generation with neither a mark nor a previous close — or with no completion stamp — is
    unmeasured.
    """
    previous = current.closes.get(thread)
    opener = previous if previous is not None else mark
    if opener is None or completed_at is None:
        return None
    return close_window(mark=opener, now=completed_at)


def _refuse_reported_timing(fact: ToolEnded, thread: str | None, basis: TimingBasis) -> None:
    """Under ``TURN_CLOCK`` the kernel stamps, so a CLI's own timing would be a second clock."""
    if basis is not TimingBasis.TURN_CLOCK or thread is not None:
        return
    if fact.started_at is not None:
        raise TypeError("ToolEnded.started_at is not accepted under TURN_CLOCK: the reducer stamps the clock")
    if fact.reported_duration_ms is not None:
        raise TypeError(
            "ToolEnded.reported_duration_ms is not accepted under TURN_CLOCK: "
            + "a stamped call is measured, not reported"
        )


def _check_granularity(fact: GenerationEnded, granularity: UsageGranularity, *, closing: bool) -> None:
    """A contract that promises a delta per generation or step must deliver a complete one.

    While the turn runs, a delta naming no bucket is a harness that stopped reporting, and the
    refusal crashes the turn. Once the stream has ended it is a generation no usage
    report closed: unmeasured, never a fabricated ``0`` (R04). A PARTIAL delta is
    refused either way — it is what a decoder that stopped reading one bucket makes.
    """
    if fact.thread is not None or granularity is UsageGranularity.TURN:
        return
    delta = fact.usage_delta
    if closing and delta.is_unreported() and delta.reasoning is None:
        return
    if delta.output is None or delta.uncached_input is None:
        raise ReducerError(
            f"{GRANULARITY_REFUSAL} {granularity.value} sent a "
            + f"generation with output={delta.output!r} and uncached_input={delta.uncached_input!r}. "
            + "A budget cannot be enforced on a delta that does not say what it burned."
        )


def _numbered(steps: list[Step], offset: int) -> list[Step]:
    """ATIF numbers steps sequentially from 1 over the whole trajectory.

    Committed steps keep the number they were given, so a long replicate does not re-copy every
    earlier step on every turn.
    """
    return [step.model_copy(update={"step_id": offset + index + 1}) for index, step in enumerate(steps)]


def _require_thread(current: OpenAttempt, thread: str) -> None:
    """A sub-agent's steps hang off the call that spawned it, so the kernel must know the thread."""
    if thread not in current.threads:
        raise ReducerError(
            f"a fact names thread {thread!r}, which no SubagentStarted registered. "
            + "A sub-agent's steps hang off the call that spawned it, so the kernel must know it."
        )


def _duration(
    fact: ToolEnded, started_at: datetime | None, completed_at: datetime | None, *, resolved: bool
) -> float | None:
    """How long a call ran: the stamps when both are there, else what the CLI reported."""
    if not resolved:
        return None
    if completed_at is not None and started_at is not None:
        return max(0.0, elapsed_ms(started_at, completed_at))
    if fact.reported_duration_ms is not None and fact.reported_duration_ms > 0:
        return fact.reported_duration_ms
    return None
