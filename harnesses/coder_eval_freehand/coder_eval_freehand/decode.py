"""Freehand's ``--json`` lines and its session journal, folded into facts (arch#harness-what-plugin-implements).

A ``model_call`` line opens a generation, and the next ``model_call``, the ``result`` or `finish`
closes it. Its usage comes from the journal's ``model_call`` record of the same turn number
(ADR 0025#freehand-usage-from-journal). The status of each ``bash`` call that ran comes from the suffix
that Freehand appends to the ``tool_end`` result; a call that did not run, or a result with no suffix,
takes the error of a journal ``tool_error`` record of that call, else it is ``unknown``
(ADR 0025#freehand-tool-status-from-suffix).
The stored stream does not keep the order of the two sources (ADR 0026#followed-file-order-not-kept),
so every fact goes through one queue, and a closed generation or an ended call with no status from
a suffix holds the queue until its record arrives, until a record of a later call shows that none
will, or until `finish`. Freehand runs its tool calls one after the other, so each ``tool_end`` ends the oldest open
call, and the i-th call of the generation that ``model_call`` N opened is the i-th ``tool_call``
record of turn N.

When no record will come for a held generation or call, a ``max_turns`` or ``max_tool_calls`` stop
lands one model call late. The stall watchdog is off while a call waits; the turn deadline still
applies. A journal with no record that this decoder reads holds each fact after the end of the first
generation until `finish`, so neither cap fires in the turn, and a later command that writes no line
for ``stall_seconds`` stops the turn as a stall.

The bound of `decode_followed` needs one partial order: a record of turn N+1 is stored after
the stdout ``model_call`` N of its session, because Freehand prints that line a whole model call
earlier and flushes it, and the runner reads stdout as it comes; and the ``session`` line of a
resumed attempt comes before its first usage record. If a slow read of stdout breaks that order, the
records are ignored: a generation is dropped or unmeasured, a call is ``unknown``, and the
`UsageTotal` that this turn's ``result`` gives does not change.

``result.usage`` holds the totals of the whole session, so the turn's `UsageTotal` is the difference
from the previous ``result`` of the same session, and `finish` emits it after every generation.
``result.status`` names the error kind (ADR 0025#freehand-status-gives-error-kind). Freehand stamps no
line: the reducer's clock bounds every window. Pure: one line in, facts out, no clock and no I/O (R10).
"""

from __future__ import annotations

import re
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Final, Literal

from coder_eval.spi import (
    AgentErrorCategory,
    Applied,
    AttemptOutcome,
    Block,
    ContextCompacted,
    ErrorCategory,
    Fact,
    FactBlock,
    GenerationEnded,
    GenerationStarted,
    HarnessApplied,
    HarnessError,
    HarnessLine,
    JsonLineDecoder,
    ModelTurnStarted,
    Outcome,
    ProviderRetried,
    ProviderRetry,
    Refusal,
    SessionId,
    TextDelta,
    ToolEnded,
    ToolStarted,
    Usage,
    UsageTotal,
    as_object,
    counted_turn_end,
    fresh_input,
    kind_for_http_status,
    sequenced,
    sum_usage,
    text_field,
    text_then_tool_blocks,
    token_count,
)
from coder_eval_freehand.contract import NATIVE_TOOL_NAMES


BASH_RESULT_SUFFIX = re.compile(r"\[(?:exit (-?\d+), -?[0-9.]+s|killed after (\d+)s timeout)\]\Z")
"""What Freehand appends to the result of a ``bash`` command that ran, after its output: the exit code
and the wall-clock duration, or the timeout that killed it. The command cannot write after it. The
result of a call that did not run can end with text that the model sent, so `_ran` decides first."""

HOOK_BLOCKED = "bash: blocked by hook: "
"""How Freehand starts the result of a call that a ``pre_bash`` hook blocked. The hook writes the rest,
and the agent can write the hook."""

COMPLETED_STATUSES = frozenset({"done", "replied"})
"""The ``result.status`` values of a turn that ended as it should: a new task, or a resumed message."""

STATUS_ERRORS: Final[dict[str, AgentErrorCategory]] = {
    "context_full": ErrorCategory.AGENT_CONTEXT_LIMIT,
    "stopped_usage_limit": ErrorCategory.AGENT_BILLING_ERROR,
}
"""The ``result.status`` values, other than ``error``, that name an error kind. ``stopped_usage_limit``
is the quota of a ChatGPT plan, which waits for hours."""

ZERO = Usage(uncached_input=0, output=0, cache_read=0, cache_creation=0)
"""The totals of a session before its first request."""

type _CallKey = tuple[int, int]
"""One call in the journal: the turn number, and the place of its ``tool_call`` record in that turn from 1."""

type _EndStatus = tuple[Literal["error", "unknown"], str | None]


@dataclass
class _Generation:
    """One open generation: the turn number of the ``model_call`` that opened it, its text, its reasoning
    and its tool call ids."""

    turn: int | None
    parts: list[str] = field(default_factory=list)
    reasoning: list[str] = field(default_factory=list)
    tools: list[str] = field(default_factory=list)


@dataclass(frozen=True, slots=True)
class _HeldGeneration:
    """A closed generation that waits for the ``model_call`` record of its turn."""

    turn: int | None
    blocks: tuple[FactBlock, ...]


@dataclass(frozen=True, slots=True)
class _HeldTool:
    """An ended call that did not run or whose result has no suffix, which waits for its end record."""

    key: _CallKey | None
    call_id: str
    output: str | None


type _Held = _HeldGeneration | _HeldTool


class FreehandDecoder(JsonLineDecoder):
    """One replicate's decoder. `finish` releases what is held, counts the turn and resets.

    The session totals of the last ``result`` outlive the turn: the next turn of that session books
    its share against them. An attempt with no totals adds to them what its generations booked. The
    last stdout ``model_call`` turn of the session also outlives the turn, because Freehand's turn
    numbers run on across the attempts of one session; a resumed attempt of that session starts from it.
    """

    def __init__(self) -> None:
        self._last: tuple[str, Usage] | None = None
        self._reached: tuple[str, int] | None = None
        super().__init__()

    def _reset(self) -> None:
        self._open: _Generation | None = None
        self._pending: list[tuple[str, _CallKey | None, bool]] = []
        self._calls = 0
        self._started = 0
        self._gens = 0
        self._status: str | None = None
        self._session: str | None = None
        self._total: Usage | None = None
        self._booked = Usage()
        self._queue: deque[Fact | _Held] = deque()
        self._usage: dict[int, Usage] = {}
        self._compaction: dict[int, Usage] = {}
        self._journal_calls: dict[int, int] = {}
        self._tool_status: dict[_CallKey, _EndStatus] = {}
        self._journal_turn = 0
        self._stdout_turn = 0

    def decode_event(self, event: dict[str, Any], line: HarnessLine) -> list[Fact]:
        """The facts one stdout event releases."""
        del line
        items: list[Fact | _Held] = []
        match event.get("type"):
            case "session":
                items = [*self._session_line(event)]
            case "model_call":
                items = [*self._close(), *self._start(token_count(event.get("turn"), absent=None))[0]]
            case "text":
                items = [*self._text(event)]
            case "reasoning":
                facts, generation = self._generation()
                generation.reasoning.append(text_field(event, "delta"))
                items = [*facts]
            case "tool_start":
                items = [*self._tool_start(event)]
            case "tool_end":
                items = [*self._tool_end(event)]
            case "retry":
                items = [_retry(event)]
            case "context_edit":
                items = [_compacted("context_edit", event, "tokens_before", "tokens_after_est")]
            case "compaction":
                trigger = text_field(event, "reason") or "compaction"
                items = [_compacted(trigger, event, "tokens_before", "estimated_tokens_after")]
            case "result":
                items = self._result(event)
            case _:
                pass
        self._queue.extend(items)
        return self._drain(closing=False)

    def decode_followed(self, event: dict[str, Any], line: HarnessLine) -> list[Fact]:
        """What one journal record says of its turn, then the held facts it releases.

        The agent can append to its own journal (ADR 0026#followed-file-reads-as-reader). A record with
        no integer ``turn``, or with a turn more than one past the last stdout ``model_call`` of the
        session, says nothing; a second main record of a turn adds its tokens to the first; a main
        record with no output count or no fresh input count measures nothing, but still shows that
        Freehand reached its turn; only the first end record of a call key counts. A record names no
        model, sets no status of a call that ran and whose result has the suffix, and makes no call a success.
        """
        del line
        turn = token_count(event.get("turn"), absent=None)
        if turn is None or turn > self._stdout_turn + 1:
            return []
        match event.get("kind"):
            case "model_call" if event.get("purpose") == "compaction":
                self._compaction[turn] = sum_usage(self._compaction.get(turn, Usage()), _record_usage(event))
            case "model_call":
                self._main_record(turn, event)
            case "tool_call":
                self._journal_calls[turn] = self._journal_calls.get(turn, 0) + 1
            case "tool_result" | "tool_error":
                self._tool_status.setdefault((turn, self._journal_calls.get(turn, 0)), _tool_end_status(event))
            case _:
                pass
        self._journal_turn = max(self._journal_turn, turn)
        return self._drain(closing=False)

    def flush(self, outcome: AttemptOutcome) -> list[Fact]:
        """Every held fact, then the turn's `UsageTotal`, then the counts and the label of a turn that
        wrote its ``result``.

        A generation that no record measured closes unmeasured, or is dropped when a record of a
        later turn shows that its call failed, and a call with no status from a suffix that no
        ``tool_error`` record ended is ``unknown``. A stream with no ``result`` line emits no
        `TurnEnded`, so the attempt reads as truncated, and a call with no ``tool_end`` stays open for
        the reducer to close. Only `COMPLETED_STATUSES` are labelled completed.
        """
        self._queue.extend(self._close())
        facts = self._drain(closing=True)
        if self._total is not None:
            facts.append(UsageTotal(self._total))
        else:
            self._advance_baseline()
        if self._status is not None:
            completed = outcome is Outcome.COMPLETED and self._status in COMPLETED_STATUSES
            facts.append(counted_turn_end(self._status, self._gens, completed=completed))
        return facts

    def _drain(self, *, closing: bool) -> list[Fact]:
        """The facts at the front of the queue, up to the first hold that must still wait; with
        ``closing``, every one."""
        facts: list[Fact] = []
        while self._queue:
            item = self._queue[0]
            if isinstance(item, _HeldGeneration | _HeldTool):
                released = self._released(item, closing=closing)
                if released is None:
                    break
                facts += released
            else:
                facts.append(item)
            self._queue.popleft()
        return facts

    def _main_record(self, turn: int, event: dict[str, Any]) -> None:
        """Add one main ``model_call`` record to its turn. Headless Freehand writes one for each turn: the
        steer path that books a call again needs ``agent.steerable``, which ``-p`` does not set."""
        usage = _record_usage(event)
        if usage.output is None or usage.uncached_input is None:
            return
        self._usage[turn] = sum_usage(self._usage.get(turn, Usage()), usage)

    def _released(self, held: _Held, *, closing: bool) -> list[Fact] | None:
        """What a hold becomes now, or ``None`` while it must wait.

        A generation books its turn's main record with the compaction records of that turn, and names
        no model, so the reducer books it under the applied or the requested model. With no main record
        it is dropped once the journal has a record of a later turn, because its call failed, at
        `finish` too; else at `finish` it is unmeasured. A call with no status from a suffix takes its end record's
        status; with none, it is ``unknown`` once the journal has the next call of its turn or a later turn, or at
        `finish`. A hold with no turn number cannot be joined, so the first record ends it.
        """
        match held:
            case _HeldGeneration(turn=turn, blocks=blocks):
                if turn is not None and (usage := self._usage.get(turn)) is not None:
                    self._gens += 1
                    delta = sum_usage(usage, self._compaction.get(turn, Usage()))
                    self._booked = sum_usage(self._booked, delta)
                    return [GenerationEnded(blocks=blocks, usage_delta=delta)]
                if self._journal_turn > (turn or 0):
                    return []
                if closing:
                    self._gens += 1
                    return [GenerationEnded(blocks=blocks, usage_delta=Usage())]
                return None
            case _HeldTool(key=key, call_id=call_id, output=output):
                ended = None if key is None else self._tool_status.get(key)
                if ended is not None:
                    return [ToolEnded(call_id, ended[0], output=output, error=ended[1])]
                turn, index = key or (0, 0)
                if closing or self._journal_calls.get(turn, 0) > index or self._journal_turn > turn:
                    return [ToolEnded(call_id, "unknown", output=output)]
                return None

    def _session_line(self, event: dict[str, Any]) -> list[Fact]:
        """The session id; a session that is not resumed starts its totals at `ZERO`, and a resumed one
        continues from its last stdout ``model_call`` turn."""
        session = text_field(event, "id") or None
        self._session = session
        if session is None:
            return []
        if event.get("resumed") is not True:
            self._last = (session, ZERO)
        elif self._reached is not None and self._reached[0] == session:
            self._stdout_turn = max(self._stdout_turn, self._reached[1])
        return [SessionId(session)]

    def _start(self, turn: int | None = None) -> tuple[list[Fact], _Generation]:
        """The one place a generation opens, for the ``model_call`` of ``turn``."""
        generation = self._open = _Generation(turn)
        self._started += 1
        self._stdout_turn = max(self._stdout_turn, turn or 0)
        if self._session is not None:
            self._reached = (self._session, self._stdout_turn)
        return [ModelTurnStarted(turn_id=f"gen_{self._started}"), GenerationStarted()], generation

    def _generation(self) -> tuple[list[Fact], _Generation]:
        """The open generation, opened first when a model-side line comes before any ``model_call``."""
        return ([], self._open) if self._open is not None else self._start()

    def _close(self) -> list[_Held]:
        """Hold the open generation, its thinking block before its text and tool blocks; nothing when none is open."""
        generation = self._open
        if generation is None:
            return []
        self._open = None
        reasoning = "".join(generation.reasoning)
        thinking = [FactBlock(Block(kind="thinking", sequence=0), reasoning)] if reasoning else []
        blocks = sequenced([*thinking, *text_then_tool_blocks(generation.parts, generation.tools)])
        return [_HeldGeneration(generation.turn, blocks)]

    def _text(self, event: dict[str, Any]) -> list[Fact]:
        facts, generation = self._generation()
        text = text_field(event, "delta")
        if text:
            generation.parts.append(text)
            facts.append(TextDelta(text))
        return facts

    def _tool_start(self, event: dict[str, Any]) -> list[Fact]:
        """A call numbered from 1 in the turn, which joins the open generation and waits for its ``tool_end``."""
        facts, generation = self._generation()
        self._calls += 1
        call_id = f"call_{self._calls}"
        native = text_field(event, "name")
        generation.tools.append(call_id)
        key = None if generation.turn is None else (generation.turn, len(generation.tools))
        self._pending.append((call_id, key, _ran(native, event.get("args"))))
        facts.append(
            ToolStarted(call_id, NATIVE_TOOL_NAMES.get(native, native), native, args=as_object(event.get("args")))
        )
        return facts

    def _tool_end(self, event: dict[str, Any]) -> list[Fact | _Held]:
        """The oldest open call ends with the status of its result's suffix, or, when it did not run or has
        no suffix, waits for its end record; a ``tool_end`` with no open call says nothing."""
        if not self._pending:
            return []
        call_id, key, ran = self._pending.pop(0)
        result = text_field(event, "result")
        output = result or None
        if not ran or result.startswith(HOOK_BLOCKED) or (suffix := BASH_RESULT_SUFFIX.search(result)) is None:
            return [_HeldTool(key, call_id, output)]
        exit_code, killed_after = suffix.groups()
        if killed_after is not None:
            return [ToolEnded(call_id, "error", output=output, error=f"killed after {killed_after}s timeout")]
        if int(exit_code) == 0:
            return [ToolEnded(call_id, "success", output=output)]
        return [ToolEnded(call_id, "error", output=output, error=f"exit code {int(exit_code)}")]

    def _result(self, event: dict[str, Any]) -> list[Fact | _Held]:
        """Close the generation, keep the turn's usage for `finish`, then the applied model and the fact the
        status names."""
        items: list[Fact | _Held] = [*self._close()]
        self._status = text_field(event, "status") or None
        usage = event.get("usage")
        measured = isinstance(usage, dict)
        if measured:
            self._total = self._turn_usage(_record_usage(as_object(usage)))
        if model := text_field(event, "model"):
            items.append(HarnessApplied(Applied(model=model)))
        if self._status is not None and (said := _status_fact(self._status, text_field(event, "summary"), measured)):
            items.append(said)
        return items

    def _advance_baseline(self) -> None:
        """Add what the generations booked to the baseline of a session whose attempt wrote no totals, so
        that the next ``result`` of the session books only the rest; a bucket with no baseline stays ``None``."""
        if self._last is None or self._last[0] != self._session:
            return
        base, booked = self._last[1], self._booked
        self._last = (
            self._last[0],
            Usage(
                uncached_input=_plus(base.uncached_input, booked.uncached_input),
                output=_plus(base.output, booked.output),
                cache_read=_plus(base.cache_read, booked.cache_read),
                cache_creation=_plus(base.cache_creation, booked.cache_creation),
            ),
        )

    def _turn_usage(self, now: Usage) -> Usage:
        """``now`` less the last totals of the same session, each bucket never clipped; every bucket
        ``None`` when this decoder has no baseline for the session. ``now`` becomes the baseline."""
        base = self._last[1] if self._last is not None and self._last[0] == self._session else None
        if self._session is not None:
            self._last = (self._session, now)
        if base is None:
            return Usage()
        return Usage(
            uncached_input=fresh_input(now.uncached_input, base.uncached_input),
            output=fresh_input(now.output, base.output),
            cache_read=fresh_input(now.cache_read, base.cache_read),
            cache_creation=fresh_input(now.cache_creation, base.cache_creation),
        )


def _plus(base: int | None, booked: int | None) -> int | None:
    return None if base is None else base + (booked or 0)


def _record_usage(record: dict[str, Any]) -> Usage:
    """The tokens of one journal ``model_call`` record, or the session totals of one ``result.usage``.

    ``input_tokens`` holds both cache buckets (ADR 0008#fresh-input-never-clipped). Freehand writes
    ``int(reasoning or 0)``, so a ``reasoning_tokens`` of 0 is unmeasured; ``result.usage`` has none.
    A record's ``cost_usd`` and ``request_model`` are not read.
    """
    cached = token_count(record.get("cached_tokens"), absent=None)
    written = token_count(record.get("cache_write_tokens"), absent=None)
    return Usage(
        uncached_input=fresh_input(token_count(record.get("input_tokens"), absent=None), cached, written),
        output=token_count(record.get("output_tokens"), absent=None),
        cache_read=cached,
        cache_creation=written,
        reasoning=token_count(record.get("reasoning_tokens"), absent=None) or None,
    )


def _ran(name: str, args: object) -> bool:
    """Whether the ``tool_start`` arguments pass the check of ``invalid_arguments`` in Freehand's
    ``runtime/agent.py``, whose refusal text ends with the arguments that the model sent. Each later
    refusal ends with Freehand's own text, which has no suffix."""
    return name == "bash" and isinstance(args, dict) and isinstance(args.get("command"), str)


def _tool_end_status(record: dict[str, Any]) -> _EndStatus:
    """The status that one end record gives a call that did not run or whose result has no suffix: a
    ``tool_error`` (the tool raised) is an error with its text. Freehand writes a ``tool_result`` only
    for a command that ran, and the result of that command has the suffix, so with a ``tool_result``
    the call is ``unknown``."""
    if record.get("kind") == "tool_error":
        return "error", text_field(record, "error") or None
    return "unknown", None


def _status_fact(status: str, summary: str, measured: bool) -> Fact | None:
    """The fact a ``result.status`` names, with the summary (else the status) as its message.

    An ``error`` with no ``usage`` object is Freehand's credential check before any request.
    ``stopped_max_turns``, ``stopped_max_cost``, ``interrupted`` and an unknown status name no fact.
    """
    message = summary or status
    if status == "stopped_refusal":
        return Refusal(message)
    if status == "error":
        return HarnessError(ErrorCategory.AGENT_CRASH if measured else ErrorCategory.AGENT_AUTH_ERROR, message)
    kind = STATUS_ERRORS.get(status)
    return None if kind is None else HarnessError(kind, message)


def _retry(event: dict[str, Any]) -> ProviderRetried:
    """Freehand's own retry of a request: the kind from the HTTP status, else a crash."""
    status = token_count(event.get("status"), absent=None)
    attempt = token_count(event.get("attempt"), absent=None)
    message = text_field(event, "reason") or f"retry {attempt if attempt is not None else '?'}"
    kind: AgentErrorCategory = kind_for_http_status(status) or ErrorCategory.AGENT_CRASH
    return ProviderRetried(ProviderRetry(kind=kind, message=message, http_status=status))


def _compacted(trigger: str, event: dict[str, Any], before: str, after: str) -> ContextCompacted:
    return ContextCompacted(
        trigger=trigger,
        pre_tokens=token_count(event.get(before), absent=None),
        post_tokens=token_count(event.get(after), absent=None),
    )
