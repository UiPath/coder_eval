"""Pi's nd-JSON events, folded into facts (arch#harness-what-plugin-implements).

``turn_end`` carries a step's own usage once — ``message_end`` echoes the same numbers, so
reading both would double-count. Text and tool ids accumulate across a step and become the blocks
of the generation ``turn_end`` closes, which is what makes a Pi call resolve before the step that
names it. Pi stamps nothing the kernel reads: the reducer's clock bounds every window.

``agent_start`` can arrive more than once — Pi retries a transient provider error internally — so
``agent_end`` is not terminal and the decoder never treats it as one. An error step that a later
step replaces or clears was a request Pi retried: it is a `ProviderRetried`. Pure: one line in, facts
out, no clock and no I/O (R10).
"""

from __future__ import annotations

import re
from typing import Any

from coder_eval.spi import (
    Applied,
    AttemptOutcome,
    CostReported,
    ErrorCategory,
    Fact,
    FirstOutputSeen,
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
    RequestStarted,
    SessionId,
    TextDelta,
    ToolEnded,
    ToolStarted,
    Usage,
    as_object,
    counted_turn_end,
    refusal_status,
    renamed_args,
    text_then_tool_blocks,
    token_count,
    usd_amount,
)
from coder_eval_pi.contract import ARG_RENAMES, NATIVE_TOOL_NAMES


ERROR_STOP_REASON = "error"
"""The ``stopReason`` Pi closes a step with when the provider failed it; Pi may still retry."""

BLOCK_STARTS = frozenset({"text_start", "thinking_start", "toolcall_start"})
"""The ``message_update`` types that open an output item."""

REFUSAL_TEXT = re.compile(r"(?:Tool \S+ not found|Tool execution was blocked)\Z")
"""The whole text of Pi's own refusal (pi-agent-core 0.87.1 agent-loop.js): a tool that is not active, or a call
that an extension blocked with no reason. A failed command's text ends "Command exited with code N", so it is
never one."""

SESSION_KEYS = ("sessionId", "sessionID", "id")
"""How a ``session`` line may name the conversation, first spelling present wins."""


class PiDecoder(JsonLineDecoder):
    """One replicate's decoder. `finish` flushes the turn's counts and resets every buffer."""

    def _reset(self) -> None:
        self._text: list[str] = []
        self._tools: list[str] = []
        self._open_tools: set[str] = set()
        self._turns = 0
        self._ended = 0
        self._cost = 0.0
        self._stop: str | None = None
        self._session: str | None = None
        self._error: HarnessError | None = None

    def decode_event(self, event: dict[str, Any], line: HarnessLine) -> list[Fact]:
        """The facts one stdout event carries."""
        del line
        match event.get("type"):
            case "session":
                return self._session_fact(event)
            case "turn_start":
                return self._turn_start()
            case "message_start":
                return applied_model(event)
            case "message_update":
                return self._message_update(event)
            case "tool_execution_start":
                return self._tool_start(event)
            case "tool_execution_end":
                return self._tool_end(event)
            case "turn_end":
                return self._turn_end(event)
            case _:
                return []

    def flush(self, outcome: AttemptOutcome) -> list[Fact]:
        """The pending provider error, the counts and the label.

        A turn whose CLI closed no step at all says nothing here: the reducer's own count of the
        generations it saw is then the honest answer. ``completed`` is a label, so it is written
        only for a turn that completed with no error pending; `TurnReducer.closing_outcome` hands
        the live run and the replay one outcome, except on a truncated turn, where this
        emits nothing that reads it.
        """
        facts: list[Fact] = [self._error] if self._error is not None else []
        if self._ended:
            completed = outcome is Outcome.COMPLETED and self._error is None
            facts.append(counted_turn_end(self._stop, self._turns, completed=completed))
        return facts

    def _session_fact(self, event: dict[str, Any]) -> list[Fact]:
        """Pi's own id for the conversation, so the record names what the CLI used."""
        found = next((event[key] for key in SESSION_KEYS if isinstance(event.get(key), str) and event[key]), None)
        if found is None or found == self._session:
            return []
        self._session = found
        return [SessionId(found)]

    def _turn_start(self) -> list[Fact]:
        self._turns += 1
        self._text, self._tools = [], []
        return [ModelTurnStarted(turn_id=f"turn_{self._turns}"), GenerationStarted(), RequestStarted()]

    def _message_update(self, event: dict[str, Any]) -> list[Fact]:
        """Stream a ``text_delta``; a block's start is an output item, and any other update says nothing.

        The assistant ``message_start`` is no output: Pi writes it when the HTTP headers arrive.
        """
        inner = event.get("assistantMessageEvent")
        if not isinstance(inner, dict):
            return []
        kind = inner.get("type")
        if isinstance(kind, str) and kind in BLOCK_STARTS:
            return [FirstOutputSeen()]
        if kind != "text_delta":
            return []
        delta = inner.get("delta")
        if not isinstance(delta, str) or not delta:
            return []
        self._text.append(delta)
        return [TextDelta(delta)]

    def _tool_start(self, event: dict[str, Any]) -> list[Fact]:
        call_id = str(event.get("toolCallId") or "")
        if call_id in self._open_tools:
            return []
        self._open_tools.add(call_id)
        self._tools.append(call_id)
        native = str(event.get("toolName") or "unknown")
        canonical = NATIVE_TOOL_NAMES.get(native.lower(), native)
        args = renamed_args(as_object(event.get("args")), ARG_RENAMES.get(canonical, {}))
        return [ToolStarted(call_id, canonical, native, args=args)]

    def _tool_end(self, event: dict[str, Any]) -> list[Fact]:
        call_id = str(event.get("toolCallId") or "")
        self._open_tools.discard(call_id)
        text = result_text(event.get("result"))
        failed = bool(event.get("isError"))
        message = text or "tool failed"
        return [
            ToolEnded(
                call_id,
                refusal_status(failed, message, REFUSAL_TEXT),
                output=text or None,
                error=message if failed else None,
            )
        ]

    def _turn_end(self, event: dict[str, Any]) -> list[Fact]:
        """This step's usage, its blocks and its price; an error step makes the error pending.

        A later step replaces or clears a pending error, because Pi retried the request: each one
        it leaves behind is one `ProviderRetried`, with no code and no HTTP status (Pi sends
        neither). The last one still pending at `finish` is the turn's `HarnessError`.

        A duplicate ``turn_end`` with no intervening ``turn_start`` books its own generation and
        its own tokens, and nothing else: the text and the tool ids were cleared by the first one,
        so the previous step's content cannot be republished as this one's.
        """
        self._ended += 1
        message = as_object(event.get("message"))
        reported = message.get("usage")
        stop = message.get("stopReason")
        if isinstance(stop, str) and stop:
            self._stop = stop
        facts: list[Fact] = [
            GenerationEnded(
                message_id=str(message.get("responseId") or "") or None,
                blocks=text_then_tool_blocks(self._text, self._tools),
                usage_delta=turn_usage(reported),
                stop_reason=stop if isinstance(stop, str) else None,
            )
        ]
        total = reported_cost(reported)
        if total is not None:
            self._cost += total
            facts.append(CostReported(self._cost))
        if self._error is not None:
            facts.append(ProviderRetried(ProviderRetry(kind=self._error.kind, message=self._error.message)))
        self._error = self._provider_error(message) if stop == ERROR_STOP_REASON else None
        self._text, self._tools = [], []
        return facts

    def _provider_error(self, message: dict[str, Any]) -> HarnessError:
        """``pi -p`` exits 0 after exhausting its retries, so the error `finish` emits crashes the turn."""
        reported = message.get("errorMessage")
        return HarnessError(
            kind=ErrorCategory.AGENT_CRASH,
            message=reported if isinstance(reported, str) and reported else "pi reported stopReason=error",
        )


def applied_model(event: dict[str, Any]) -> list[Fact]:
    """The ``provider/model`` an assistant ``message_start`` names, the form ``PiAgentConfig.model`` takes.

    Every such line says it again; the reducer keeps the last value. Any other role, or a
    missing part, says nothing.
    """
    message = as_object(event.get("message"))
    provider, model = message.get("provider"), message.get("model")
    if message.get("role") != "assistant" or not (isinstance(provider, str) and isinstance(model, str)):
        return []
    return [HarnessApplied(Applied(model=f"{provider}/{model}"))] if provider and model else []


def turn_usage(reported: Any) -> Usage:
    """One step's token delta. A ``turn_end`` with no ``usage`` object at all measured nothing.

    The fold refuses such a generation under a ``STEP`` contract, which is what makes a Pi turn
    that reported no telemetry a crashed turn rather than a scored one. ``output`` already holds
    ``reasoning``, and a bucket the object omits is unmeasured.
    """
    if not isinstance(reported, dict):
        return Usage()
    return Usage(
        uncached_input=token_count(reported.get("input"), absent=None),
        output=token_count(reported.get("output"), absent=None),
        cache_creation=token_count(reported.get("cacheWrite"), absent=None),
        cache_read=token_count(reported.get("cacheRead"), absent=None),
        reasoning=token_count(reported.get("reasoning"), absent=None),
    )


def reported_cost(reported: Any) -> float | None:
    """What this step cost, when the usage object named a total a price can be. ``None`` otherwise."""
    cost = reported.get("cost") if isinstance(reported, dict) else None
    return usd_amount(cost.get("total")) if isinstance(cost, dict) else None


def result_text(result: Any) -> str | None:
    """A ``tool_execution_end.result`` flattened to text.

    Pi results are ``{"content": [{"type": "text", "text": …}, …]}``; any other shape degrades to
    its string form so a summary is never silently dropped.
    """
    if isinstance(result, dict):
        content = result.get("content")
        if isinstance(content, list):
            joined = "".join(str(item.get("text", "")) for item in content if isinstance(item, dict))
            if joined:
                return joined
    return None if result is None else str(result)
