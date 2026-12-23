"""The Delegate host's nd-JSON lines, folded into facts (arch#harness-what-plugin-implements).

A model call's usage line arrives after its text and thinking and before its own ``tool_call``
lines. So a usage line arms the cut, the ``tool_call`` lines that follow join that
generation, and the next line that is not a call or a result fires it: a call that the model
asked for after the previous call's result joins the same generation. A window
opens at the first model line of the turn, and again when a tool result lands after the cut,
which is when the model starts again; the runner takes the tool time back out of each window.
The host stamps nothing the kernel reads.

Pure: one line in, facts out, no clock and no I/O (R10).
"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

from coder_eval.spi import (
    AgentErrorCategory,
    Applied,
    AttemptOutcome,
    Block,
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
    ObservationStatus,
    Outcome,
    SessionId,
    TextDelta,
    ToolEnded,
    ToolStarted,
    TurnEnded,
    Usage,
    as_object,
    fresh_input,
    kind_for_http_status,
    renamed_args,
    sequenced,
    text_field,
    token_count,
)
from coder_eval_uipath.delegate.contract import (
    ARG_RENAMES,
    AUTH_ERROR,
    CONFIG_ERROR,
    ERROR_LINE,
    INIT_LINE,
    NATIVE_TOOL_NAMES,
    RESULT_LINE,
    SPENDING_LIMIT_ERROR_CODE,
    USAGE_LINE,
)


TOOL_CALL = "tool_call"
"""An armed cut lets it through: a call of the generation the usage line closed."""

TOOL_RESULT = "tool_result"
"""An armed cut lets it through too: a serialized call of the same model call can follow it."""

TOOL_FAILED = "tool failed"
"""A failed call's error when its result names none."""

SDK_ERROR = "the Delegate SDK reported an error"
"""An SDK ``error`` event's message when it names none."""

HOST_ERROR = "the Delegate host failed"
"""A ``coder_eval/error`` line's message when it names none."""


class DelegateDecoder(JsonLineDecoder):
    """One replicate's decoder. `finish` closes the turn's last generation and resets every buffer."""

    def __init__(self) -> None:
        self._handlers: dict[str, Callable[[dict[str, Any]], list[Fact]]] = {
            "thinking": self._thinking_line,
            "message": self._message,
            TOOL_CALL: self._tool_call,
            TOOL_RESULT: self._tool_result,
            USAGE_LINE: self._usage,
            INIT_LINE: self._init,
            "session_start": self._session_fact,
            RESULT_LINE: self._session_fact,
            "error": self._sdk_error,
            ERROR_LINE: self._host_error,
        }
        super().__init__()

    def _reset(self) -> None:
        self._turn = 1
        self._generations = 0
        self._window_open = False
        self._turn_open = False
        self._armed: Usage | None = None
        self._thinking: list[str] = []
        self._text: list[str] = []
        self._tools: list[str] = []
        self._seen: set[str] = set()
        self._model: str | None = None
        self._session: str | None = None
        self._error: HarnessError | None = None

    def decode_event(self, event: dict[str, Any], line: HarnessLine) -> list[Fact]:
        """The facts one stdout line carries."""
        self._turn = line.turn
        kind = event.get("type")
        facts = self._fire() if self._armed is not None and kind not in (TOOL_CALL, TOOL_RESULT) else []
        handler = self._handlers.get(kind) if isinstance(kind, str) else None
        if handler is not None:
            facts += handler(event)
        return facts

    def flush(self, outcome: AttemptOutcome) -> list[Fact]:
        """The armed cut, the blocks no usage line closed, the pending error and the label.

        ``completed`` is a label, so it is written only for a turn that completed with no error
        pending. A window opened at the last tool result with no model line after it closes
        nothing: the reducer drops an unused mark.
        """
        facts = self._fire() if self._armed is not None else []
        if self._thinking or self._text or self._tools:
            facts += self._cut(Usage())
        if self._error is not None:
            facts.append(self._error)
        if self._generations:
            done = outcome is Outcome.COMPLETED and self._error is None
            facts.append(TurnEnded(result_subtype="completed" if done else None, is_error=False if done else None))
        return facts

    def _model_line(self) -> list[Fact]:
        """Open the window and the inner turn for the generation now arriving; nothing while open."""
        facts: list[Fact] = []
        if not self._turn_open:
            self._turn_open = True
            facts.append(ModelTurnStarted(turn_id=self._message_id(), model=self._model))
        if not self._window_open:
            self._window_open = True
            facts.append(GenerationStarted())
        return facts

    def _message_id(self) -> str:
        return f"delegate-{self._turn}-msg-{self._generations}"

    def _thinking_line(self, event: dict[str, Any]) -> list[Fact]:
        content = text_field(event, "content")
        if not content:
            return []
        facts = self._model_line()
        self._thinking.append(content)
        return facts

    def _message(self, event: dict[str, Any]) -> list[Fact]:
        content = text_field(event, "content")
        if not content:
            return []
        facts = self._model_line()
        self._text.append(content)
        facts.append(TextDelta(content))
        return facts

    def _tool_call(self, event: dict[str, Any]) -> list[Fact]:
        call_id = text_field(event, "toolId")
        if not call_id or call_id in self._seen:
            return []
        self._seen.add(call_id)
        facts = self._model_line()
        self._tools.append(call_id)
        native = text_field(event, "toolName") or "unknown"
        canonical = NATIVE_TOOL_NAMES.get(native, native)
        args = renamed_args(as_object(event.get("toolArgs")), ARG_RENAMES.get(canonical, {}))
        facts.append(ToolStarted(call_id, canonical, native, args=args))
        return facts

    def _tool_result(self, event: dict[str, Any]) -> list[Fact]:
        """The call's end; then the model starts again, so a window opens if none is.

        An ``interrupted`` result for a call that never started is the SDK marking a card, not a call (V7).
        """
        call_id = text_field(event, "toolId")
        if not call_id or (event.get("toolStatus") == "interrupted" and call_id not in self._seen):
            return []
        facts: list[Fact] = [tool_ended(call_id, event)]
        if not self._window_open:
            self._window_open = True
            facts.append(GenerationStarted())
        return facts

    def _usage(self, event: dict[str, Any]) -> list[Fact]:
        facts = self._model_line()
        self._armed = usage_of(event)
        return facts

    def _init(self, event: dict[str, Any]) -> list[Fact]:
        """The model the SDK chose after ``initialize()``: every generation names it, and it is read back."""
        self._model = text_field(event, "model") or None
        return [] if self._model is None else [HarnessApplied(Applied(model=self._model))]

    def _session_fact(self, event: dict[str, Any]) -> list[Fact]:
        found = text_field(event, "sessionId")
        if not found or found == self._session:
            return []
        self._session = found
        return [SessionId(found)]

    def _sdk_error(self, event: dict[str, Any]) -> list[Fact]:
        """The SDK's error: its ``errorCode`` or ``statusCode``, which the host adds, can name the kind."""
        if event.get("errorCode") == SPENDING_LIMIT_ERROR_CODE:
            kind = ErrorCategory.AGENT_BILLING_ERROR
        else:
            kind = _status_kind(event.get("statusCode"))
        self._pend(kind, _described(event.get("error")) or SDK_ERROR)
        return []

    def _host_error(self, event: dict[str, Any]) -> list[Fact]:
        """The host's own failure: ``config`` and ``auth`` are never retried; a crash's ``status`` can name the kind."""
        found = event.get("kind")
        if found == CONFIG_ERROR:
            kind = ErrorCategory.AGENT_CONFIG_ERROR
        elif found == AUTH_ERROR:
            kind = ErrorCategory.AGENT_AUTH_ERROR
        else:
            kind = _status_kind(event.get("status"))
        self._pend(kind, text_field(event, "message") or HOST_ERROR)
        return []

    def _pend(self, kind: AgentErrorCategory, message: str) -> None:
        """The first error of the turn is the one `finish` reports, except that a pending `agent_crash` gives
        way to a later error of another kind, which names the cause more exactly."""
        pending = self._error
        if pending is None or (pending.kind is ErrorCategory.AGENT_CRASH and kind is not ErrorCategory.AGENT_CRASH):
            self._error = HarnessError(kind=kind, message=message)

    def _fire(self) -> list[Fact]:
        armed, self._armed = self._armed, None
        return self._cut(armed if armed is not None else Usage())

    def _cut(self, usage: Usage) -> list[Fact]:
        facts = self._model_line()
        blocks = [
            *(FactBlock(Block(kind="thinking", sequence=0), text) for text in _joined(self._thinking)),
            *(FactBlock(Block(kind="text", sequence=0), text) for text in _joined(self._text)),
            *(FactBlock(Block(kind="tool_use", sequence=0, tool_use_id=call_id)) for call_id in self._tools),
        ]
        facts.append(
            GenerationEnded(
                message_id=self._message_id(),
                blocks=sequenced(blocks),
                usage_delta=usage,
                model=self._model,
            )
        )
        self._generations += 1
        self._thinking, self._text, self._tools = [], [], []
        self._window_open = self._turn_open = False
        return facts


def usage_of(payload: dict[str, Any]) -> Usage:
    """One model call's usage. ``promptTokens`` includes the cached and the written prefix.

    A count the line leaves out stays ``None`` (R04), and so does the uncached input when the
    cache counts exceed ``promptTokens`` (ADR 0008#fresh-input-never-clipped). The reducer then
    refuses the generation: that is the signal that the SDK stopped reporting.
    """
    prompt, cached, creation, output = (
        token_count(payload.get(key), absent=None)
        for key in ("promptTokens", "promptTokensCached", "cacheCreationTokens", "completionTokens")
    )
    fresh = fresh_input(prompt, cached, creation)
    return Usage(uncached_input=fresh, output=output, cache_creation=creation, cache_read=cached, reasoning=None)


def tool_ended(call_id: str, event: dict[str, Any]) -> ToolEnded:
    """How a call ended. An ``unknown`` end is resolved and carries no duration."""
    result = event.get("toolResult")
    response = as_object(result).get("responseType")
    step = event.get("toolStatus")
    output = _output(result)
    status: ObservationStatus
    if step == "interrupted" or response == "interrupted":
        status = "unknown"
    elif response == "rejected":
        status = "permission_denied"
    elif step == "failed" or response == "error":
        status = "error"
    else:
        status = "success"
    return ToolEnded(call_id, status, output=output, error=(output or TOOL_FAILED) if status == "error" else None)


def _output(result: Any) -> str | None:
    """A result's ``content`` text when it has one, else the whole result as JSON; ``None`` when absent."""
    if result is None:
        return None
    content = as_object(result).get("content")
    return content if isinstance(content, str) else json.dumps(result)


def _status_kind(value: Any) -> AgentErrorCategory:
    """The kind an HTTP status names; ``agent_crash`` for any other status, and for a value that is not an int."""
    return kind_for_http_status(value) or ErrorCategory.AGENT_CRASH


def _described(value: Any) -> str:
    if isinstance(value, str):
        return value
    return "" if value is None else json.dumps(value)


def _joined(parts: list[str]) -> list[str]:
    joined = "".join(parts)
    return [joined] if joined else []
