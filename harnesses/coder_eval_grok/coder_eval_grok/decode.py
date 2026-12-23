"""grok's ``streaming-json`` lines, folded into facts (arch#harness-what-plugin-implements).

grok writes a generation's ``thought`` and ``text`` lines, then its one ``usage`` line, then the
tool calls of that generation. So a generation's close waits from its ``usage`` line until the
next model-side line of its thread, the end of the call that spawned the thread, ``end``, ``error``
or `finish`. grok stamps no line: the reducer's clock bounds every window.

While exactly one foreground ``spawn_subagent`` call is open, the main agent waits on it, so every
model-side line is the sub-agent's and books on the thread that the call id names. A tool call
books on the thread of the last model-side line. Pure: one line in, facts out, no clock and no
I/O (R10).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from coder_eval.spi import (
    AgentErrorCategory,
    Applied,
    AttemptOutcome,
    ErrorCategory,
    Fact,
    GenerationEnded,
    GenerationStarted,
    HarnessApplied,
    HarnessError,
    HarnessLine,
    JsonLineDecoder,
    ModelTurnStarted,
    Outcome,
    Refusal,
    SessionId,
    SubagentStarted,
    TextDelta,
    ToolEnded,
    ToolStarted,
    Usage,
    as_object,
    counted_turn_end,
    json_object,
    kind_for_http_status,
    permission_status,
    renamed_args,
    text_field,
    text_then_tool_blocks,
    token_count,
)
from coder_eval_grok.contract import ARG_RENAMES, NATIVE_TOOL_NAMES


PERMISSION_WORDS = ("permission policy",)
"""grok's own words for a call that a deny rule stopped: ``Denied by permission policy``."""

INTERNAL_ERROR = "Internal error: "
"""What an ``error`` message starts with when a JSON body with the HTTP status follows."""

UNKNOWN_ERROR = "grok reported an error with no message"
"""What an ``error`` line that carries no message is recorded as."""

SPAWN_TOOL = "spawn_subagent"
"""The native tool that starts a sub-agent the decoder can follow."""

COMPLETED_STOP = "end_turn"
"""The only ``stopReason`` that is a success."""


@dataclass
class _Generation:
    """One open generation: its text, its tool ids, and the usage that holds its close."""

    parts: list[str] = field(default_factory=list)
    tools: list[str] = field(default_factory=list)
    usage: Usage | None = None


XAI_MODEL_MARK = "grok"
"""What an xAI model id holds: ``grok-4.7``, ``us.xai.grok-4.7``."""


def reports_reasoning_apart(model: str | None) -> bool:
    """Whether a ``usage`` line without ``signature`` reports the reasoning apart from ``output_tokens``
    (ADR 0024#grok-reasoning-by-signature): for an xAI model, and for an unknown one.

    Measured: Azure with Chat Completions (``grok-4.7`` and ``grok-4-1-fast-reasoning`` apart,
    ``gpt-6-luna`` inside), Bedrock with the Responses API, and the LiteLLM proxy with
    ``deepseek/deepseek-v4.1-flash`` through OpenRouter (inside).
    """
    return model is None or XAI_MODEL_MARK in model.lower()


class GrokDecoder(JsonLineDecoder):
    """One replicate's decoder. `finish` closes what is open, counts the turn and resets.

    `use_model` sets the reasoning convention for the replicate; until then it is the xAI one.
    """

    def __init__(self) -> None:
        self._reasoning_apart = True
        super().__init__()

    def use_model(self, model: str | None) -> None:
        """Read each later ``usage`` line under the reasoning convention of ``model``."""
        self._reasoning_apart = reports_reasoning_apart(model)

    def _reset(self) -> None:
        self._open: dict[str | None, _Generation] = {}
        self._calls: set[str] = set()
        self._spawns: list[str] = []
        self._current: str | None = None
        self._threads: set[str] = set()
        self._opened = 0
        self._gens = 0
        self._stop: str | None = None
        self._ended = False
        self._session: str | None = None
        self._tools_listed = False

    def decode_event(self, event: dict[str, Any], line: HarnessLine) -> list[Fact]:
        """The facts one stdout event carries."""
        del line
        match event.get("type"):
            case "available_commands":
                return self._tools_list(event)
            case "thought":
                return self._model_line()
            case "text":
                return self._text(event)
            case "usage":
                return self._usage(event)
            case "tool_call":
                return self._tool_call(event)
            case "tool_call_update":
                return self._tool_update(event)
            case "end":
                return self._end(event)
            case "error":
                return [*self._close_all_held(), _error(text_field(event, "message"))]
            case _:
                return []

    def flush(self, outcome: AttemptOutcome) -> list[Fact]:
        """Every generation still open, then the counts and the label of a turn that sent ``end``.

        A held generation closes with its usage, and one that no ``usage`` line held (text, then an
        error or a stop) with an empty delta, which the reducer accepts only at the close. A stream
        with no ``end`` line emits no `TurnEnded`, so the attempt reads as truncated. Only
        ``end_turn`` is labelled completed.
        """
        facts = self._close_all_held()
        for thread in self._thread_order():
            facts += self._close(thread, Usage())
        if self._ended:
            completed = outcome is Outcome.COMPLETED and self._stop == COMPLETED_STOP
            facts.append(counted_turn_end(self._stop, self._gens, completed=completed))
        return facts

    def _tools_list(self, event: dict[str, Any]) -> list[Fact]:
        """The first tool list grok offers; a line whose ``tools`` is not a list lists nothing."""
        if self._tools_listed:
            return []
        self._tools_listed = True
        tools = event.get("tools")
        listed = [str(tool) for tool in tools] if isinstance(tools, list) else None
        return [HarnessApplied(Applied(tools_listed=listed))]

    def _model_line(self) -> list[Fact]:
        """Close the held generation of the line's thread, and open one when none is open."""
        thread = self._spawns[0] if len(self._spawns) == 1 else None
        self._current = thread
        facts = self._close_held(thread)
        if thread not in self._open:
            facts += self._start(thread)
        return facts

    def _text(self, event: dict[str, Any]) -> list[Fact]:
        """grok sends its text under ``data``."""
        facts = self._model_line()
        text = text_field(event, "data")
        if text:
            self._open[self._current].parts.append(text)
            facts.append(TextDelta(text, thread=self._current))
        return facts

    def _usage(self, event: dict[str, Any]) -> list[Fact]:
        """Hold the generation's delta (ADR 0024#grok-reasoning-by-signature)."""
        facts = self._model_line()
        counts = as_object(event.get("usage"))
        reasoning = token_count(counts.get("reasoning_tokens"), absent=None)
        output = token_count(counts.get("output_tokens"), absent=None)
        if output is not None and reasoning is not None and "signature" not in event and self._reasoning_apart:
            output += reasoning
        self._open[self._current].usage = Usage(
            uncached_input=token_count(counts.get("input_tokens"), absent=None),
            output=output,
            cache_creation=token_count(counts.get("cache_creation_input_tokens"), absent=None),
            cache_read=token_count(counts.get("cache_read_input_tokens"), absent=None),
            reasoning=reasoning,
        )
        return facts

    def _tool_call(self, event: dict[str, Any]) -> list[Fact]:
        """A call joins the generation of the last model-side line's thread; a foreground spawn opens a thread."""
        thread = self._current
        facts = [] if thread in self._open else self._start(thread)
        call_id = text_field(event, "toolCallId")
        native = text_field(event, "toolName") or "unknown"
        canonical = NATIVE_TOOL_NAMES.get(native, native)
        raw = as_object(event.get("rawInput"))
        facts.append(
            ToolStarted(
                call_id, canonical, native, args=renamed_args(raw, ARG_RENAMES.get(canonical, {})), thread=thread
            )
        )
        self._open[thread].tools.append(call_id)
        self._calls.add(call_id)
        if native == SPAWN_TOOL and raw.get("background") is False:
            self._spawns.append(call_id)
        return facts

    def _tool_update(self, event: dict[str, Any]) -> list[Fact]:
        """A ``completed`` or ``failed`` update ends a call that started; every other update says nothing.

        A spawn that ends closes its thread's held generation, and the next tool call books on main.
        """
        call_id = text_field(event, "toolCallId")
        status = event.get("status")
        if status not in ("completed", "failed") or call_id not in self._calls:
            return []
        self._calls.discard(call_id)
        text = _content_text(event.get("content"))
        facts: list[Fact] = [_tool_ended(call_id, status == "failed", text, as_object(event.get("rawOutput")))]
        if call_id in self._spawns:
            self._spawns.remove(call_id)
            facts += self._close_held(call_id)
            self._current = None
        return facts

    def _end(self, event: dict[str, Any]) -> list[Fact]:
        """Close every held generation, then the session, the applied model and a refusal."""
        self._ended = True
        facts = self._close_all_held()
        session = event.get("sessionId")
        if isinstance(session, str) and session and session != self._session:
            self._session = session
            facts.append(SessionId(session))
        models = event.get("modelUsage")
        if isinstance(models, dict) and len(models) == 1:
            facts.append(HarnessApplied(Applied(model=str(next(iter(models))))))
        stop = event.get("stopReason")
        self._stop = stop if isinstance(stop, str) else None
        if self._stop == "refusal":
            facts.append(Refusal("refusal"))
        return facts

    def _start(self, thread: str | None) -> list[Fact]:
        """The one place a generation opens, and a sub-agent thread is registered first."""
        facts: list[Fact] = []
        if thread is not None and thread not in self._threads:
            self._threads.add(thread)
            facts.append(SubagentStarted(thread=thread, parent_call_id=thread))
        self._opened += 1
        self._open[thread] = _Generation()
        return [
            *facts,
            ModelTurnStarted(turn_id=f"gen_{self._opened}", thread=thread),
            GenerationStarted(thread=thread),
        ]

    def _close_all_held(self) -> list[Fact]:
        """Close every held generation, the sub-agents' first."""
        facts: list[Fact] = []
        for thread in self._thread_order():
            facts += self._close_held(thread)
        return facts

    def _close_held(self, thread: str | None) -> list[Fact]:
        """Close ``thread``'s generation when a ``usage`` line holds it; nothing otherwise."""
        generation = self._open.get(thread)
        if generation is None or generation.usage is None:
            return []
        return self._close(thread, generation.usage)

    def _close(self, thread: str | None, usage: Usage) -> list[Fact]:
        generation = self._open.pop(thread)
        if thread is None:
            self._gens += 1
        blocks = text_then_tool_blocks(generation.parts, generation.tools)
        return [GenerationEnded(blocks=blocks, usage_delta=usage, thread=thread)]

    def _thread_order(self) -> list[str | None]:
        """The threads with an open generation: the sub-agents' in the order they opened, then main."""
        return [thread for thread in self._open if thread is not None] + ([None] if None in self._open else [])


def _content_text(content: Any) -> str:
    """The text items of a ``tool_call_update``'s ``content``, joined; a diff item has no text."""
    if not isinstance(content, list):
        return ""
    return "".join(text_field(as_object(as_object(item).get("content")), "text") for item in content)


def _tool_ended(call_id: str, failed: bool, text: str, raw: dict[str, Any]) -> ToolEnded:
    """A failed call is a denial or an error by its text; a completed shell call with a non-zero
    exit code is an error. Another tool's ``exit_code`` (``grep`` sends 1 for no match) is not read."""
    exit_code = raw.get("exit_code")
    if failed:
        message = text or "tool failed"
        return ToolEnded(
            call_id, permission_status(True, message, PERMISSION_WORDS), output=text or None, error=message
        )
    if raw.get("type") == "Bash" and isinstance(exit_code, int) and not isinstance(exit_code, bool) and exit_code:
        return ToolEnded(call_id, "error", output=text or None, error=f"exit code {exit_code}")
    return ToolEnded(call_id, "success", output=text or None)


def _error(message: str) -> HarnessError:
    """The kind comes from the ``http_status`` of an ``Internal error:`` JSON body, never from the
    words (ADR 0024#grok-error-from-status); the body's ``message`` is the message."""
    body = json_object(message.removeprefix(INTERNAL_ERROR)) if message.startswith(INTERNAL_ERROR) else None
    if body is None:
        return HarnessError(kind=ErrorCategory.AGENT_CRASH, message=message or UNKNOWN_ERROR)
    kind: AgentErrorCategory = kind_for_http_status(body.get("http_status")) or ErrorCategory.AGENT_CRASH
    return HarnessError(kind=kind, message=text_field(body, "message") or message)
