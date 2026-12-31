"""Codex app-server notifications, stored as ``{"method", "params"}`` lines, folded into facts.

One generation is the buffer between two ``thread/tokenUsage/updated`` events: its items arrive
as ``item/started`` and ``item/completed``, its tokens arrive with the cut, and its window runs
from the previous cut's end to the last item's completion. Everything the turn only implies —
the trailing buffer no cut closed, the `Turn.items` rebuild, the collab child nothing mined —
is flushed by `finish`, and `subagents.py` reads a child thread's half of it.

Pure: one stored line in, facts out, no clock and no I/O (R10). Every stamp is the SDK's own
epoch millisecond value, converted through the kernel's own seam.
"""

from __future__ import annotations

import math
from typing import Any, NamedTuple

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
    ProviderRetried,
    ProviderRetry,
    SessionId,
    TextDelta,
    ToolEnded,
    ToolStarted,
    TurnEnded,
    UsageTotal,
    as_object,
    epoch_stamp,
    kind_for_http_status,
    sequenced,
    token_count,
)
from coder_eval_codex import items as read
from coder_eval_codex.contract import (
    COLLAB_ITEM,
    CONTENT_ITEM_TYPES,
    REASONING_PLACEHOLDER,
    ROLLOUT_NOTIFICATION,
    THREAD_OPENED_NOTIFICATION,
)
from coder_eval_codex.subagents import (
    Subagents,
    joined_text,
    rebuilt_generations,
)
from coder_eval_codex.usage import UNBILLED, breakdown, names_traffic


AUTH_ERRORS = frozenset({"unauthorized"})
"""The `codexErrorInfo` values that mean the credential, not the request."""

RATE_LIMIT_ERRORS = frozenset({"usageLimitExceeded", "sessionBudgetExceeded", "serverOverloaded", "rateLimitExceeded"})
"""The `codexErrorInfo` values worth another attempt."""

CONTEXT_LIMIT_ERRORS = frozenset({"contextWindowExceeded"})
"""The `codexErrorInfo` values for a prompt that the model's context window cannot hold."""

MODEL_OUTPUT_ITEM_TYPES = frozenset({"reasoning", "agentMessage"})
"""The `CONTENT_ITEM_TYPES` that represent model output rather than prompts or metadata."""

FAILED_TURN_STATUS = "failed"
"""The ``turn/completed`` status that is the SDK saying the turn did not run."""

UNKNOWN_ERROR = "codex reported an error with no message"
"""What an error notification that names nothing is recorded as."""


class CodexDecoder(JsonLineDecoder):
    """One replicate's decoder. `finish` flushes the turn and resets every per-turn buffer.

    Three values outlive a turn, because the THREAD outlives it: the session id, whether the
    thread's cumulative total still describes one turn alone, and the last billed `total` (a
    re-sent notice repeats it).
    """

    def __init__(self) -> None:
        self._session: str | None = None
        self._thread_total_open = True
        self._billed_total: dict[str, Any] | None = None
        super().__init__()

    def _reset(self) -> None:
        self._turn = 1
        self._gen_index = 0
        self._subagent_index = 0
        self._generation_open = False
        self._blocks: list[FactBlock] = []
        self._placeholders: list[int] = []
        self._start_ms: dict[str, int] = {}
        self._open_start_ms: int | None = None
        self._open_end_ms: int | None = None
        self._request_start_ms: int | None = None
        self._request_from_user = False
        self._request_user_id: str | None = None
        self._request_sealed = False
        self._first_output_ms: int | None = None
        self._output_seen = False
        self._opened_tools: set[str] = set()
        self._open_tools: set[str] = set()
        self._pending_idless: dict[str, list[str]] = {}
        self._minted = 0
        self._children = Subagents()
        self._completed_items: list[dict[str, Any]] = []
        self._booked_total = False
        self._streamed = False

    @property
    def pending_subagents(self) -> tuple[tuple[str, str | None], ...]:
        """Each child thread a spawn opened, with the model it ran, for the `after` step that mines it.

        Read-only, so the decoder stays pure (R10): `after` is the half that reaches a file, and
        this is the half that says which files there are to reach for.
        """
        return self._children.pending

    def decode_event(self, event: dict[str, Any], line: HarnessLine) -> list[Fact]:
        """The facts one stored notification carries."""
        method = event.get("method")
        if not isinstance(method, str):
            return []
        self._turn = line.turn
        params = as_object(event.get("params"))
        if method == ROLLOUT_NOTIFICATION:
            return self._children.rollout(params, self._next_subagent_id)
        if method == THREAD_OPENED_NOTIFICATION:
            model = params.get("model")
            return [HarnessApplied(Applied(model=model))] if isinstance(model, str) and model else []
        facts = self._session_fact(params)
        match method:
            case "item/started":
                return facts + self._item_started(params)
            case "item/completed":
                return facts + self._item_completed(params)
            case "item/agentMessage/delta":
                return facts + self._delta(params)
            case "thread/tokenUsage/updated":
                return facts + self._token_usage(params)
            case "turn/completed":
                return facts + self._turn_completed(params)
            case "error":
                return facts + self._error(params)
            case _:
                return facts

    def flush(self, outcome: AttemptOutcome) -> list[Fact]:
        """The trailing buffer, the items rebuild and the collab fallback, in that order.

        The order is the decision: the buffer no cut closed is one more generation, the rebuild
        only runs when nothing at all was cut, and a child's returned message is nested only
        where no mined rollout already covered that thread.

        It never reads ``outcome``: a Codex turn's own label is the ``turn/completed``
        notification's, which `decode` has already emitted — an owned turn has no exit code, so
        a `TurnEnded` on the stream is the only thing that can tell the runner the turn ended
        rather than the client having died.
        """
        del outcome
        facts = self._cut(None)
        if self._gen_index == 0:
            facts += rebuilt_generations(self._completed_items, self._next_message_id)
        facts += self._children.fallback(self._next_subagent_id)
        if self._booked_total:
            self._thread_total_open = False
        return facts

    def _session_fact(self, params: dict[str, Any]) -> list[Fact]:
        """A `SessionId` for each thread id that differs from the last one named, whatever the method.

        Every line that reaches here names the turn's own thread: the SDK's router delivers a turn
        handle only that turn's notifications, so a child's work never arrives on this stream. A
        mined ``coder_eval/rollout`` line is the one that names a child, and it never reaches here:
        read as the session it would make the next turn resume the sub-agent.
        """
        found = params.get("thread_id") or as_object(params.get("thread")).get("id")
        if not isinstance(found, str) or not found or found == self._session:
            return []
        self._session = found
        self._thread_total_open = True
        self._billed_total = None
        return [SessionId(found)]

    def _message_id(self) -> str:
        return f"codex-{self._turn}-msg-{self._gen_index}"

    def _next_message_id(self) -> str:
        found = self._message_id()
        self._gen_index += 1
        return found

    def _next_subagent_id(self) -> str:
        found = f"codex-{self._turn}-subagent-{self._subagent_index}"
        self._subagent_index += 1
        return found

    def _open_generation(self) -> list[Fact]:
        """Open the inner turn for the generation now arriving; nothing while one is open."""
        if self._generation_open:
            return []
        self._generation_open = True
        return [ModelTurnStarted(turn_id=self._message_id())]

    def _record_block(self, block: FactBlock, item_id: str, completed_ms: int | None) -> None:
        self._blocks.append(block)
        self._stamp(item_id, completed_ms)

    def _stamp(self, item_id: str, completed_ms: int | None) -> None:
        """Widen the open window to the item's own start and completion stamps."""
        started = self._start_ms.get(item_id)
        if started is not None and (self._open_start_ms is None or started < self._open_start_ms):
            self._open_start_ms = started
        self._widen(completed_ms)

    def _note_output(self, started_ms: int | None) -> None:
        """Seal the request start at the first output item and record its start stamp (or None)."""
        self._request_sealed = True
        if not self._output_seen:
            self._output_seen = True
            self._first_output_ms = started_ms

    def _widen(self, completed_ms: int | None) -> None:
        if completed_ms is not None and (self._open_end_ms is None or completed_ms > self._open_end_ms):
            self._open_end_ms = completed_ms

    def _tool_id(self, item: dict[str, Any], item_type: str, *, starting: bool) -> str:
        """The id a tool item is recorded under, minting one per item type when it names none.

        A minted id is remembered so the ``item/completed`` of an id-less item finds the id its
        ``item/started`` was given, rather than opening a second call.
        """
        found = item.get("id")
        if found:
            return str(found)
        pending = self._pending_idless.setdefault(item_type, [])
        if not starting and pending:
            return pending.pop(0)
        minted = f"{item_type}_{self._minted}"
        self._minted += 1
        if starting:
            pending.append(minted)
        return minted

    def _item_started(self, params: dict[str, Any]) -> list[Fact]:
        item = read.as_v1(as_object(params.get("item")))
        item_type = item.get("type")
        started_ms = _int(params.get("started_at_ms"))
        item_id = item.get("id")
        if item_id and started_ms is not None:
            self._start_ms[str(item_id)] = started_ms
        if not isinstance(item_type, str):
            return []
        if item_type == "userMessage":
            # First userMessage before any output sets the request start (overriding a prior cut's close).
            if not self._request_sealed and not self._request_from_user:
                self._request_start_ms = started_ms
                self._request_from_user = True
                self._request_user_id = str(item_id) if item_id else None
        elif item_type in MODEL_OUTPUT_ITEM_TYPES or item_type not in CONTENT_ITEM_TYPES:
            self._note_output(None if self._streamed and item_type != "agentMessage" else started_ms)
        facts = self._open_generation()
        if item_type in CONTENT_ITEM_TYPES:
            return facts
        if item_type == "webSearch":
            self._open_tools.add(self._tool_id(item, item_type, starting=True))
            return facts
        call_id = self._tool_id(item, item_type, starting=True)
        if started_ms is not None:
            self._start_ms[call_id] = started_ms
        self._opened_tools.add(call_id)
        self._open_tools.add(call_id)
        facts.append(
            ToolStarted(
                call_id,
                read.item_tool_name(item, item_type),
                item_type,
                args=read.tool_parameters(item, item_type),
                started_at=epoch_stamp(started_ms),
            )
        )
        self._record_block(FactBlock(Block(kind="tool_use", sequence=0, tool_use_id=call_id)), call_id, None)
        return facts

    def _item_completed(self, params: dict[str, Any]) -> list[Fact]:
        item = read.as_v1(as_object(params.get("item")))
        item_type = item.get("type")
        completed_ms = _int(params.get("completed_at_ms"))
        if not isinstance(item_type, str):
            return []
        if item_type not in CONTENT_ITEM_TYPES:
            return self._tool_completed(item, item_type, completed_ms)
        if item_type == "reasoning":
            return self._reasoning_completed(item, completed_ms)
        if item_type == "agentMessage":
            return self._message_completed(item, completed_ms)
        if item_type == "contextCompaction":
            return [ContextCompacted()]
        if item_type == "userMessage" and not self._request_sealed:
            raw_id = item.get("id")
            completed_id = str(raw_id) if raw_id else None
            if not self._request_from_user:
                self._request_start_ms = completed_ms
                self._request_from_user = True
                self._request_user_id = completed_id
                self._request_sealed = True
            elif self._request_user_id is not None and completed_id == self._request_user_id:
                if completed_ms is not None:
                    self._request_start_ms = completed_ms
                self._request_sealed = True
        return []

    def _tool_completed(self, item: dict[str, Any], item_type: str, completed_ms: int | None) -> list[Fact]:
        """Close the call, opening it first when no start opened it.

        A `webSearch` is always opened here, because its action can arrive only now; any other
        item is opened here when its result is the only event that named it.
        """
        call_id = self._tool_id(item, item_type, starting=False)
        was_open = call_id in self._open_tools
        self._open_tools.discard(call_id)
        if not was_open and call_id not in self._opened_tools:
            self._note_output(self._start_ms.get(call_id))
        facts: list[Fact] = []
        if call_id not in self._opened_tools:
            facts += self._open_generation()
            self._opened_tools.add(call_id)
            facts.append(
                ToolStarted(
                    call_id,
                    read.item_tool_name(item, item_type),
                    item_type,
                    args=read.tool_parameters(item, item_type),
                    started_at=epoch_stamp(self._start_ms.get(call_id)),
                )
            )
            self._record_block(FactBlock(Block(kind="tool_use", sequence=0, tool_use_id=call_id)), call_id, None)
        ended = read.tool_end(item, item_type)
        facts.append(
            ToolEnded(
                call_id,
                ended.status,
                output=ended.output,
                result_data=ended.result_data,
                error=ended.error,
                completed_at=epoch_stamp(completed_ms),
                started_at=epoch_stamp(self._start_ms.get(call_id)),
                reported_duration_ms=ended.reported_duration_ms,
                args=ended.args,
            )
        )
        if self._blocks:
            self._widen(completed_ms)
        if item_type == COLLAB_ITEM:
            facts += self._children.collab_completed(item, call_id)
        return facts

    def _reasoning_completed(self, item: dict[str, Any], completed_ms: int | None) -> list[Fact]:
        """A reasoning item, whose text is a placeholder until the cut says it was billed."""
        item_id = str(item.get("id") or f"reasoning_{len(self._blocks)}")
        self._note_output(self._start_ms.get(item_id))
        facts = self._open_generation()
        text = joined_text(item)
        if not text:
            self._placeholders.append(len(self._blocks))
        self._record_block(FactBlock(Block(kind="thinking", sequence=0), text or None), item_id, completed_ms)
        return facts

    def _message_completed(self, item: dict[str, Any], completed_ms: int | None) -> list[Fact]:
        """An agent message closes no generation: the following cut does.

        One with no text makes no block, but still stamps the window, so a billed cut carries it.
        A message whose text came in no delta also says that text as a `TextDelta`
        (ADR 0018#codex-message-text-without-deltas). The streamed mark is the turn's, not the
        item's, so if the deltas of two messages interleaved, one text could come twice and the other
        be lost; the app-server streams one agent message at a time.
        """
        item_id = str(item.get("id") or f"msg_{len(self._blocks)}")
        self._note_output(self._start_ms.get(item_id))
        facts = self._open_generation()
        text = item.get("text")
        if isinstance(text, str) and text:
            if not self._streamed:
                facts.append(TextDelta(text))
            self._record_block(FactBlock(Block(kind="text", sequence=0), text), item_id, completed_ms)
        else:
            self._stamp(item_id, completed_ms)
        self._streamed = False
        return facts

    def _delta(self, params: dict[str, Any]) -> list[Fact]:
        delta = params.get("delta")
        if not isinstance(delta, str) or not delta:
            return []
        self._streamed = True
        self._request_sealed = True
        return [*self._open_generation(), TextDelta(delta)]

    def _token_usage(self, params: dict[str, Any]) -> list[Fact]:
        """One per generation: cut the buffer, book its delta, and say what the thread has spent.

        A billed notice that repeats the previous billed `total` is a copy the app-server sends
        before a reconnect, and books nothing (ADR 0018#codex-resent-usage-no-turn). A notice with no
        ``total`` is never a copy, and a change of the thread clears the last billed ``total``.
        """
        usage = as_object(params.get("token_usage"))
        last = as_object(usage.get("last"))
        total = as_object(usage.get("total"))
        facts: list[Fact] = []
        if names_traffic(last):
            if total and total == self._billed_total:
                return []
            self._billed_total = total
            facts += self._open_generation()
        facts += self._cut(last)
        if total and self._thread_total_open:
            self._booked_total = True
            facts.append(UsageTotal(breakdown(total)))
        return facts

    def _cut(self, last: dict[str, Any] | None) -> list[Fact]:
        """Close the open buffer as one generation, priced by ``last``, and reopen an empty one.

        A billed cut with no blocks is still a generation: the tokens must be booked somewhere,
        and a step with no blocks is the honest place. An unbilled empty cut is nothing at all.
        """
        self._resolve_placeholders(token_count(last.get("reasoning_output_tokens"), absent=None) if last else 0)
        if not self._blocks and not (last is not None and names_traffic(last)):
            self._open_start_ms = self._open_end_ms = None
            self._first_output_ms = None
            self._output_seen = False
            self._request_sealed = self._request_from_user
            self._streamed = False
            self._generation_open = False
            return []
        window_end_ms = self._open_end_ms if self._open_end_ms is not None else self._open_start_ms
        facts: list[Fact] = [
            GenerationStarted(mark=epoch_stamp(self._open_start_ms)),
            GenerationEnded(
                message_id=self._next_message_id(),
                blocks=sequenced(self._blocks),
                usage_delta=breakdown(last) if last else UNBILLED,
                completed_at=epoch_stamp(window_end_ms),
                request_started_at=epoch_stamp(self._request_start_ms),
                first_output_at=epoch_stamp(self._first_output_ms),
            ),
        ]
        self._blocks = []
        self._placeholders = []
        self._open_start_ms = None
        self._open_end_ms = None
        self._request_start_ms = None if self._open_tools else window_end_ms
        self._request_from_user = False
        self._request_user_id = None
        self._request_sealed = False
        self._first_output_ms = None
        self._output_seen = False
        self._streamed = False
        self._generation_open = False
        return facts

    def _resolve_placeholders(self, reasoning: int | None) -> None:
        """A text-less reasoning block becomes the placeholder, or leaves when nothing was billed.

        OpenAI never returns raw chain of thought, so an empty reasoning item is evidence only
        once its own cut shows reasoning tokens were billed for it.
        """
        if not self._placeholders:
            return
        if reasoning:
            for index in self._placeholders:
                block = self._blocks[index]
                self._blocks[index] = FactBlock(block.block, REASONING_PLACEHOLDER)
        else:
            empty = set(self._placeholders)
            self._blocks = [block for index, block in enumerate(self._blocks) if index not in empty]
        self._placeholders = []

    def _turn_completed(self, params: dict[str, Any]) -> list[Fact]:
        """The turn's own end, said here and not at `finish`.

        An owned process has no exit code for the runner to read, so a `TurnEnded` on the stream
        is the only thing that distinguishes a turn that ended from a client that died. The
        counts are left unset: what the reducer counted includes the generations
        `finish` is about to flush, which this line precedes.

        The terminal items are kept for a rebuild only `finish` can decide on.
        """
        turn = as_object(params.get("turn"))
        status = read.status_value(turn.get("status")) or "completed"
        found = turn.get("items")
        self._completed_items = (
            [mapped for item in found if (mapped := read.as_v1(as_object(item)))] if isinstance(found, list) else []
        )
        facts: list[Fact] = []
        if status == FAILED_TURN_STATUS:
            facts.append(_classified(as_object(turn.get("error"))))
        facts.append(TurnEnded(result_subtype=status, is_error=status == FAILED_TURN_STATUS))
        return facts

    def _error(self, params: dict[str, Any]) -> list[Fact]:
        """The app-server's own error, or a `ProviderRetried` when it retries the request itself.

        Only the literal ``true`` is a retry: an absent or any other ``will_retry`` is an error.
        """
        error = as_object(params.get("error"))
        if params.get("will_retry") is True:
            return [ProviderRetried(ProviderRetry(**_reading(error)._asdict()))]
        return [_classified(error)]


class _Reading(NamedTuple):
    kind: AgentErrorCategory
    code: str | None
    message: str
    http_status: int | None


def _reading(error: dict[str, Any]) -> _Reading:
    """One ``TurnError``, classified by its structured code and never by a substring."""
    info = error.get("codex_error_info")
    code = info if isinstance(info, str) else next(iter(as_object(info)), None)
    status = _http_status(info, code) if code else None
    return _Reading(_error_kind(code or "", status), code or None, str(error.get("message") or UNKNOWN_ERROR), status)


def _classified(error: dict[str, Any]) -> HarnessError:
    """A ``TurnError`` that ended the request, read as `_reading` reads a retried one."""
    reading = _reading(error)
    return HarnessError(kind=reading.kind, message=reading.message)


def _http_status(info: object, code: str) -> int | None:
    """The ``http_status_code`` an object-form ``codex_error_info`` carries, else ``None``."""
    status = as_object(as_object(info).get(code)).get("http_status_code")
    return status if isinstance(status, int) and not isinstance(status, bool) else None


def _error_kind(code: str, status: int | None) -> AgentErrorCategory:
    """A rate-limit code first, whatever its status; then the context-window code, the status and an auth code."""
    if code in RATE_LIMIT_ERRORS:
        return ErrorCategory.AGENT_RATE_LIMIT
    if code in CONTEXT_LIMIT_ERRORS:
        return ErrorCategory.AGENT_CONTEXT_LIMIT
    if (kind := kind_for_http_status(status)) is not None:
        return kind
    if code in AUTH_ERRORS:
        return ErrorCategory.AGENT_AUTH_ERROR
    return ErrorCategory.AGENT_CRASH


def _int(value: Any) -> int | None:
    """One epoch-millisecond field, or ``None`` where the line carried nothing an ``int`` holds.

    Total on purpose: ``json.loads`` reads a bare ``NaN`` and ``Infinity`` by default and
    ``int()`` raises on either, so one malformed stored line would otherwise crash the decode of
    the whole stream rather than losing one stamp. Not `token_count`: a negative stamp is an
    instant before the epoch, and an absent stamp is never a measured zero.
    """
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    if isinstance(value, float) and not math.isfinite(value):
        return None
    return int(value)
