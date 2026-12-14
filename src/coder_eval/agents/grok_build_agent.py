"""Grok Build agent implementation (xAI's ``grok`` CLI — https://x.ai/cli).

Drives ``grok`` headless with ``--output-format streaming-json``, which streams
newline-delimited JSON events on stdout, and reduces that stream into the
standardized coder_eval event protocol so :class:`EventCollector` builds the
``TurnRecord``.

Three grammar facts that are not obvious from the event names (``grok`` 1.0.112):

- A model response's ``tool_call`` lines arrive AFTER its own ``usage`` line, so
  they attach to the message that ``usage`` closed.
- Sub-agent generations and tool calls are interleaved in the same stream with no
  parent tag; they are the lines seen while a ``spawn_subagent`` call is open.
- ``end`` is terminal and carries the turn total; on a failure an ``error`` line
  replaces it.

Rationale: .claude/notes/agents.md § Grok Build
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from datetime import datetime
from typing import Any

from coder_eval.agents._cli_harness import RESULT_STATUS, coerce_token_count
from coder_eval.models import (
    AssistantMessage,
    CommandTelemetry,
    ContentBlock,
    ResultSummary,
    TokenUsage,
    TranscriptMessage,
)
from coder_eval.pricing import calculate_cost
from coder_eval.streaming.events import (
    AgentEndEvent,
    AgentEndStatus,
    StreamEvent,
    TextChunkEvent,
    ToolEndEvent,
    ToolEndStatus,
    ToolStartEvent,
    TurnEndEvent,
    TurnEndStatus,
    TurnStartEvent,
)
from coder_eval.timing import TurnClock, close_window


logger = logging.getLogger(__name__)

_MAX_UNRECOGNIZED_TYPES = 8

# grok's native tool names -> the canonical (Claude) vocabulary every criterion is
# written against. Unknown tools pass through unchanged.
# Rationale: .claude/notes/agents.md § Tool-name and argument normalization
_TOOL_NAME_MAP: dict[str, str] = {
    "run_terminal_command": "Bash",
    "read_file": "Read",
    "write": "Write",
    "search_replace": "Edit",
    "grep": "Grep",
    "list_dir": "LS",
    "todo_write": "TodoWrite",
    "spawn_subagent": "Agent",
    "web_search": "WebSearch",
    "web_fetch": "WebFetch",
}

# Per-tool INPUT-arg key -> canonical key, keyed by the canonical tool name.
_ARG_RENAME: dict[str, dict[str, str]] = {
    "Read": {"target_file": "file_path"},
    "LS": {"target_directory": "path"},
}

_RECOGNIZED_EVENTS = frozenset(
    {
        "available_commands",
        "text",
        "thought",
        "tool_call",
        "tool_call_update",
        "usage",
        "plan",
        "end",
        "error",
        "max_turns_reached",
    }
)
_AUTO_COMPACT_PREFIX = "auto_compact_"
_TERMINAL_TOOL_STATUSES = frozenset({"completed", "failed"})


def _canonical_params(tool_name: str, params: dict[str, Any]) -> dict[str, Any]:
    rename = _ARG_RENAME.get(tool_name)
    if not rename:
        return params
    return {rename.get(key, key): value for key, value in params.items()}


def _tool_summary(obj: dict[str, Any]) -> str | None:
    """The tool result as text: ``content[].content.text``, else the ``rawOutput`` prompt text.

    ``rawOutput.output`` is a byte array and is never read.
    """
    parts: list[str] = []
    content = obj.get("content")
    if isinstance(content, list):
        for item in content:
            inner = item.get("content") if isinstance(item, dict) else None
            if isinstance(inner, dict) and isinstance(inner.get("text"), str):
                parts.append(inner["text"])
    joined = "".join(parts)
    if joined:
        return joined
    raw = obj.get("rawOutput")
    if not isinstance(raw, dict):
        return None
    prompt_text = raw.get("output_for_prompt")
    if isinstance(prompt_text, str) and prompt_text:
        return prompt_text
    edits = raw.get("EditsApplied")
    if isinstance(edits, dict):
        edit_text = edits.get("tool_output_for_prompt")
        if isinstance(edit_text, str) and edit_text:
            return edit_text
    return None


def _exit_code(obj: dict[str, Any]) -> int | None:
    raw = obj.get("rawOutput")
    code = raw.get("exit_code") if isinstance(raw, dict) else None
    return code if isinstance(code, int) and not isinstance(code, bool) else None


class _GrokTurnState:
    """Per-``communicate()`` accumulator: events in, finalization payload out.

    A generation opens on the first ``text``/``thought`` after the previous
    ``usage`` (or implicitly at a ``usage`` with nothing before it) and closes on
    ``usage``. A generation opened while exactly one ``spawn_subagent`` call is open
    belongs to that sub-agent: it is tagged with ``parent_tool_use_id``, emits no
    turn events and does not count as a main turn.
    """

    def __init__(
        self,
        *,
        task_id: str,
        iteration: int,
        user_input: str,
        model: str | None,
        clock: TurnClock | None = None,
    ) -> None:
        self.task_id = task_id
        self.iteration = iteration
        self.user_input = user_input
        self.model = model
        self.clock = clock or TurnClock()
        self.started_at = time.monotonic()
        self.thread_id: str | None = None

        self.line_usage = TokenUsage()
        self.end_usage: TokenUsage | None = None
        self.cost_usd = 0.0
        self.saw_cost = False

        self.messages: list[TranscriptMessage] = []
        self.text_parts: list[str] = []
        self.turn_count = 0
        self.turn_id = ""

        self.generation_open = False
        self.generation_is_sub = False
        self.generation_parent: str | None = None
        self.generation_started_at: datetime | None = None
        self.generation_text: list[str] = []
        # Where the next MAIN window starts: the previous main window's close.
        # Rationale: .claude/notes/agents.md § Per-harness generation marks
        self.gen_mark: datetime | None = None

        self.open_tools: dict[str, CommandTelemetry] = {}
        self.spawn_open: list[str] = []
        # Tool calls seen before any message exists; the next message adopts them.
        self.unowned_tool_ids: list[str] = []
        self.sequence = 0

        self.stop_reason: str | None = None
        self.error_message: str | None = None
        self.max_turns_exhausted = False
        self.finalized = False
        self.recognized_events = 0
        self.unrecognized_types: set[str] = set()
        self.warned_token_shape = False
        self.warned_parallel_spawn = False

        self._emit: Callable[[StreamEvent], None] = lambda _e: None

    def bind(self, emit: Callable[[StreamEvent], None]) -> None:
        self._emit = emit

    def emit(self, event: StreamEvent) -> None:
        self._emit(event)

    @property
    def agent_output(self) -> str:
        return "".join(self.text_parts)

    @property
    def usage(self) -> TokenUsage:
        """The turn total: ``end.usage`` when the stream reported a complete one, else the summed lines."""
        return self.end_usage if self.end_usage is not None else self.line_usage

    def dispatch(self, obj: dict[str, Any]) -> None:
        """Count one parsed event against the vocabulary and route it to its handler."""
        event_type = str(obj.get("type") or "")
        if event_type in _RECOGNIZED_EVENTS or event_type.startswith(_AUTO_COMPACT_PREFIX):
            self.recognized_events += 1
        elif len(self.unrecognized_types) < _MAX_UNRECOGNIZED_TYPES:
            self.unrecognized_types.add(event_type or "<missing type>")

        if event_type == "text":
            self.on_text(obj)
        elif event_type == "thought":
            self.on_thought(obj)
        elif event_type == "tool_call":
            self.on_tool_call(obj)
        elif event_type == "tool_call_update":
            self.on_tool_call_update(obj)
        elif event_type == "usage":
            self.on_usage(obj)
        elif event_type == "end":
            self.on_end(obj)
        elif event_type == "error":
            self.on_error(obj)
        elif event_type == "max_turns_reached":
            self.on_max_turns_reached()

    # --- generations -------------------------------------------------------

    def _open_generation(self) -> None:
        if self.generation_open:
            return
        self.generation_open = True
        self.generation_is_sub = bool(self.spawn_open)
        self.generation_parent = self._sub_agent_parent() if self.generation_is_sub else None
        self.generation_started_at = self.clock.now()
        self.generation_text = []
        if self.generation_is_sub:
            return
        self.turn_count += 1
        self.turn_id = f"turn_{self.turn_count}"
        self.emit(
            TurnStartEvent(task_id=self.task_id, thread_id=self.thread_id, turn_id=self.turn_id, model=self.model)
        )

    def on_text(self, obj: dict[str, Any]) -> None:
        data = obj.get("data")
        if not isinstance(data, str) or not data:
            return
        self._open_generation()
        self.generation_text.append(data)
        if self.generation_is_sub:
            return
        self.text_parts.append(data)
        self.emit(TextChunkEvent(task_id=self.task_id, thread_id=self.thread_id, turn_id=self.turn_id, text=data))

    def on_thought(self, _obj: dict[str, Any]) -> None:
        self._open_generation()

    def _sub_agent_parent(self) -> str | None:
        if len(self.spawn_open) == 1:
            return self.spawn_open[0]
        if not self.warned_parallel_spawn:
            self.warned_parallel_spawn = True
            logger.debug(
                "grok-build: %d sub-agents open at once; their generations stay unattributed", len(self.spawn_open)
            )
        return None

    def on_usage(self, obj: dict[str, Any]) -> None:
        raw_usage = obj.get("usage")
        if not isinstance(raw_usage, dict):
            self._warn_token_shape("usage line carried no usage object; this generation counted as 0")
        usage = raw_usage if isinstance(raw_usage, dict) else {}
        step = self._fold(usage)
        reasoning = self._as_int(usage.get("reasoning_tokens"))
        self._open_generation()
        self.line_usage = _add(self.line_usage, step)

        completed = self.clock.now()
        opened = self.generation_started_at or completed
        text = "".join(self.generation_text)
        blocks = [ContentBlock(block_type="text", sequence=0, text=text)] if text else []
        tool_ids = list(self.unowned_tool_ids)
        self.unowned_tool_ids = []
        for tool_id in tool_ids:
            blocks.append(ContentBlock(block_type="tool_use", sequence=len(blocks), tool_use_id=tool_id))

        parent: str | None = None
        generation_ms: float | None
        if self.generation_is_sub:
            parent = self.generation_parent
            if parent is None:
                # Unattributed: a measured window here would land in the main thread's tiling.
                started, generation_ms = completed, None
            else:
                started, generation_ms = close_window(mark=opened, now=completed, item_start=opened)
        else:
            started, generation_ms = close_window(
                mark=self.gen_mark if self.gen_mark is not None else opened, now=completed, item_start=opened
            )
            self.gen_mark = completed

        self.messages.append(
            AssistantMessage(
                started_at=started,
                completed_at=completed,
                generation_duration_ms=generation_ms,
                content_blocks=blocks,
                tool_use_ids=tool_ids,
                input_tokens=step.uncached_input_tokens,
                output_tokens=step.output_tokens,
                cache_creation_tokens=step.cache_creation_input_tokens,
                cache_read_tokens=step.cache_read_input_tokens,
                reasoning_tokens=reasoning,
                model=self.model,
                # The stream carries no response id, so one is synthesized per generation.
                message_id=f"{self.turn_id or 'turn_0'}-msg-{len(self.messages)}",
                parent_tool_use_id=parent,
            )
        )
        self.generation_open = False
        if not self.generation_is_sub:
            self.emit(
                TurnEndEvent(
                    task_id=self.task_id,
                    thread_id=self.thread_id,
                    turn_id=self.turn_id,
                    status=TurnEndStatus.COMPLETED,
                    tokens=step,
                )
            )

    def _fold(self, usage: dict[str, Any]) -> TokenUsage:
        """One usage object as a ``TokenUsage``; reasoning bills at the output rate, so it folds into output."""
        return TokenUsage(
            uncached_input_tokens=self._as_int(usage.get("input_tokens")),
            output_tokens=self._as_int(usage.get("output_tokens")) + self._as_int(usage.get("reasoning_tokens")),
            cache_creation_input_tokens=self._as_int(usage.get("cache_creation_input_tokens")),
            cache_read_input_tokens=self._as_int(usage.get("cache_read_input_tokens")),
        )

    # --- tools -------------------------------------------------------------

    def on_tool_call(self, obj: dict[str, Any]) -> None:
        call_id = str(obj.get("toolCallId") or f"call_{self.sequence + 1}")
        if call_id in self.open_tools:
            return
        self.sequence += 1
        raw_tool = str(obj.get("toolName") or obj.get("title") or "unknown")
        tool_name = _TOOL_NAME_MAP.get(raw_tool, raw_tool)
        raw_input = obj.get("rawInput")
        params = raw_input if isinstance(raw_input, dict) else {}
        started = self.clock.now()
        telemetry = CommandTelemetry(
            tool_name=tool_name,
            tool_id=call_id,
            assistant_turn_index=self._attach_tool(call_id),
            timestamp=started,
            execution_started_at=started,
            parameters=_canonical_params(tool_name, params),
            sequence_number=self.sequence,
        )
        self.open_tools[call_id] = telemetry
        if raw_tool == "spawn_subagent":
            self.spawn_open.append(call_id)
        self.emit(ToolStartEvent(task_id=self.task_id, thread_id=self.thread_id, turn_id=self.turn_id, tool=telemetry))

    def _attach_tool(self, call_id: str) -> int:
        """Record the call on the message whose ``usage`` preceded it; return that message's index.

        The index is the 0-based position among assistant messages (``assistant_turn_index``).
        """
        assistant = [m for m in self.messages if isinstance(m, AssistantMessage)]
        if not assistant:
            self.unowned_tool_ids.append(call_id)
            return 0
        last = assistant[-1]
        last.tool_use_ids.append(call_id)
        last.content_blocks.append(
            ContentBlock(block_type="tool_use", sequence=len(last.content_blocks), tool_use_id=call_id)
        )
        return len(assistant) - 1

    def on_tool_call_update(self, obj: dict[str, Any]) -> None:
        status = obj.get("status")
        if status not in _TERMINAL_TOOL_STATUSES:
            return
        call_id = str(obj.get("toolCallId") or "")
        summary = _tool_summary(obj)
        exit_code = _exit_code(obj)
        if status == "failed":
            self._close_tool(call_id, status=ToolEndStatus.ERROR, summary=summary, error=summary or "tool failed")
        elif exit_code:
            # A non-zero shell exit is an error in the canonical vocabulary, though grok reports `completed`.
            self._close_tool(
                call_id, status=ToolEndStatus.ERROR, summary=summary, error=f"command exited with code {exit_code}"
            )
        else:
            self._close_tool(call_id, status=ToolEndStatus.OK, summary=summary, error=None)
        if call_id in self.spawn_open:
            self.spawn_open.remove(call_id)

    def _close_tool(self, call_id: str, *, status: ToolEndStatus, summary: str | None, error: str | None) -> None:
        telemetry = self.open_tools.pop(call_id, None)
        if telemetry is None:
            self.sequence += 1
            telemetry = CommandTelemetry(
                tool_name="unknown",
                tool_id=call_id,
                assistant_turn_index=max(0, sum(isinstance(m, AssistantMessage) for m in self.messages) - 1),
                timestamp=self.clock.now(),
                sequence_number=self.sequence,
            )
        # Rationale: .claude/notes/agents.md § Why only a RESOLVED tool is timed
        if status is not ToolEndStatus.UNRESOLVED:
            completed = self.clock.now()
            telemetry.execution_completed_at = completed
            if telemetry.execution_started_at is not None:
                telemetry.duration_ms = (completed - telemetry.execution_started_at).total_seconds() * 1000
        telemetry.result_status = RESULT_STATUS[status]
        telemetry.result_summary = summary
        telemetry.error_message = error
        self.emit(
            ToolEndEvent(
                task_id=self.task_id, thread_id=self.thread_id, turn_id=self.turn_id, tool=telemetry, status=status
            )
        )

    def close_open_tools(self) -> None:
        """Force-close every tool still awaiting a result (crash/timeout orphans)."""
        for call_id in list(self.open_tools):
            self._close_tool(call_id, status=ToolEndStatus.UNRESOLVED, summary=None, error="no result observed")
        self.spawn_open.clear()

    # --- terminal lines ----------------------------------------------------

    def on_end(self, obj: dict[str, Any]) -> None:
        stop_reason = obj.get("stopReason")
        if isinstance(stop_reason, str) and stop_reason:
            self.stop_reason = stop_reason
        if stop_reason == "max_turn_requests":
            self.max_turns_exhausted = True
        usage = obj.get("usage")
        if isinstance(usage, dict) and obj.get("usage_is_incomplete") is not True:
            self.end_usage = self._fold(usage)
            if self.end_usage != self.line_usage:
                self._warn_token_shape(
                    "end.usage %s does not equal the summed usage lines %s; end.usage wins",
                    self.end_usage.model_dump(),
                    self.line_usage.model_dump(),
                )
        cost = obj.get("total_cost_usd")
        if isinstance(cost, int | float) and not isinstance(cost, bool):
            self.cost_usd = float(cost)
            self.saw_cost = True

    def on_error(self, obj: dict[str, Any]) -> None:
        message = obj.get("message")
        self.error_message = message if isinstance(message, str) and message else "grok reported an error"

    def on_max_turns_reached(self) -> None:
        self.max_turns_exhausted = True

    # --- accounting --------------------------------------------------------

    def _warn_token_shape(self, message: str, *args: Any) -> None:
        """Log a token-accounting anomaly at most once per turn."""
        if self.warned_token_shape:
            return
        self.warned_token_shape = True
        logger.warning("grok-build: unexpected token accounting — " + message, *args)

    def _as_int(self, value: Any) -> int:
        return coerce_token_count(value, self._warn_token_shape)

    def _rate_card_cost(self) -> float | None:
        usage = self.usage
        if not self.model or usage.is_empty():
            return None
        return calculate_cost(
            self.model,
            uncached_input_tokens=usage.uncached_input_tokens,
            output_tokens=usage.output_tokens,
            cache_creation_tokens=usage.cache_creation_input_tokens,
            cache_read_tokens=usage.cache_read_input_tokens,
        )

    def _resolve_cost(self) -> float | None:
        """The stream's ``total_cost_usd`` when it reported a nonzero one, else the rate card.

        Rationale: .claude/notes/agents.md § Cost: the stream versus the rate card
        """
        rate = self._rate_card_cost()
        if not self.saw_cost:
            return rate
        if self.cost_usd == 0.0 and rate:
            return rate
        return self.cost_usd

    def finalize(self, status: AgentEndStatus, *, crashed: bool = False, crash_reason: str | None = None) -> None:
        """Close orphaned tools and emit the terminal ``AgentEndEvent`` (idempotent)."""
        if self.finalized:
            return
        self.finalized = True
        self.close_open_tools()
        usage = self.usage
        cost = self._resolve_cost()
        if cost is not None:
            usage = usage.model_copy(update={"total_cost_usd": cost})
        if self.generation_open and not self.generation_is_sub:
            self.emit(
                TurnEndEvent(
                    task_id=self.task_id,
                    thread_id=self.thread_id,
                    turn_id=self.turn_id,
                    status=TurnEndStatus(status.value),
                    tokens=None,
                )
            )
        self.generation_open = False
        self.emit(
            AgentEndEvent(
                task_id=self.task_id,
                thread_id=self.thread_id,
                status=status,
                usage=usage,
                iteration=self.iteration,
                user_input=self.user_input,
                agent_output=self.agent_output,
                model_used=self.model,
                assistant_turn_count=self.turn_count,
                messages=list(self.messages),
                num_turns=self.turn_count,
                max_turns_exhausted=self.max_turns_exhausted,
                result_summary=ResultSummary(
                    is_error=crashed,
                    subtype=status.value,
                    stop_reason=self.stop_reason,
                    result=crash_reason or self.error_message,
                ),
                crashed=crashed,
                crash_reason=crash_reason,
                duration_seconds=time.monotonic() - self.started_at,
                timestamp=self.clock.now(),
            )
        )


def _add(a: TokenUsage, b: TokenUsage) -> TokenUsage:
    return TokenUsage(
        uncached_input_tokens=a.uncached_input_tokens + b.uncached_input_tokens,
        output_tokens=a.output_tokens + b.output_tokens,
        cache_creation_input_tokens=a.cache_creation_input_tokens + b.cache_creation_input_tokens,
        cache_read_input_tokens=a.cache_read_input_tokens + b.cache_read_input_tokens,
    )
