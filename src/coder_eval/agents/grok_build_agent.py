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

import asyncio
import contextlib
import json
import logging
import os
import shutil
import tempfile
import time
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any, ClassVar, Final, NoReturn
from urllib.parse import urlsplit
from uuid import uuid4

import tomli_w

from coder_eval.agent import Agent
from coder_eval.agents._cli_harness import (
    DRAIN_SECONDS,
    RESULT_STATUS,
    SIGKILL,
    TERM_GRACE_SECONDS,
    coerce_token_count,
    kill_descendants,
)
from coder_eval.agents._skills import _plugin_skill_dirs
from coder_eval.errors import AgentConfigError, AgentCrashError, TurnTimeoutError
from coder_eval.errors.categories import ErrorCategory
from coder_eval.errors.categorization import provider_error_category
from coder_eval.isolation.docker_runner import STDOUT_LINE_LIMIT_BYTES
from coder_eval.models import (
    GROK_KEY_ENDPOINTS,
    IN_CONTAINER_ENV,
    AgentKind,
    AgentState,
    ApiRoute,
    AssistantMessage,
    CommandTelemetry,
    ContentBlock,
    GrokApiBackend,
    GrokBuildAgentConfig,
    GrokEndpoint,
    GrokReasoningSummary,
    PermissionMode,
    ResultSummary,
    SystemPromptSemantics,
    TokenUsage,
    TurnRecord,
)
from coder_eval.pricing import calculate_cost, is_priced
from coder_eval.streaming.callbacks import StreamCallback, safe_emit
from coder_eval.streaming.collector import EventCollector
from coder_eval.streaming.events import (
    AgentEndEvent,
    AgentEndStatus,
    AgentStartEvent,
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

from .registry import AgentRegistry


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

# Known events that carry no turn content: every stream opens with `available_commands`,
# so counting these would keep the vocabulary-drift guard from ever firing.
# Rationale: .claude/notes/agents.md § Why a clean exit can still be a crash
_HOUSEKEEPING_EVENTS = frozenset({"available_commands", "plan"})
_AUTO_COMPACT_PREFIX = "auto_compact_"
_TERMINAL_TOOL_STATUSES = frozenset({"completed", "failed"})

# Config fields grok does not enforce headless, warned about at start(). Of the tool
# lists, only the web tools and `Agent` are applied: the shared defaults name Claude
# tools with no grok equivalent, so forwarding them as --tools would strip real tools.
_UNSUPPORTED_CONFIG_FIELDS: tuple[str, ...] = ("system_prompt_file", "allowed_tools", "disallowed_tools")

# The F5 hardening of the generated config: no telemetry, update or side-call features.
# Rationale: .claude/notes/agents.md § Grok Build
_DISABLED_FEATURES: tuple[str, ...] = (
    "telemetry",
    "turn_summary",
    "session_recap",
    "title_refresh",
    "image_gen",
    "video_gen",
    "backend_tools",
    "remote_fetch",
    "managed_config",
    "campaigns",
    "feedback",
    "voice_mode",
)
_COMPAT_CELLS: tuple[str, ...] = ("agents", "hooks", "mcps", "rules", "skills")
_XAI_KEY_ENV = "XAI_API_KEY"
_VERSION_TIMEOUT_SECONDS = 10.0
_INTERNAL_ERROR_PREFIX = "Internal error: "
_RETRY_DEADLINE_ENV = "GROK_HEADLESS_RETRY_DEADLINE_SECS"
_RESPONSE_TIMEOUT_HINT = "For a slow endpoint, raise -D agent.response_timeout=<seconds>."
_TRANSIENT_4XX = frozenset({408, 409, 425})

_CLI_DEFAULT_BACKEND: Final[GrokApiBackend] = "chat_completions"
_XAI_FORMAT_ENDPOINTS = frozenset({GrokEndpoint.XAI, GrokEndpoint.AZURE})


def _host(base_url: str | None) -> str | None:
    return None if base_url is None else urlsplit(base_url).hostname


def _written_api_backend(config: GrokBuildAgentConfig) -> GrokApiBackend | None:
    """The ``api_backend`` written on the model entry: the configured one, else ``responses`` on Bedrock.

    Rationale: .claude/notes/agents.md § Grok Build
    """
    if config.api_backend is not None:
        return config.api_backend
    return "responses" if config.endpoint is GrokEndpoint.BEDROCK else None


def _effective_api_backend(config: GrokBuildAgentConfig) -> GrokApiBackend:
    return _written_api_backend(config) or _CLI_DEFAULT_BACKEND


def _effective_reasoning_summary(config: GrokBuildAgentConfig) -> GrokReasoningSummary | None:
    """The configured summary, else ``none`` for the Responses API on Bedrock, else None."""
    if config.reasoning_summary is not None:
        return config.reasoning_summary
    if config.endpoint is GrokEndpoint.BEDROCK and _effective_api_backend(config) == "responses":
        return "none"
    return None


def _reasoning_in_output(config: GrokBuildAgentConfig) -> bool:
    """Whether the endpoint counts ``reasoning_tokens`` inside ``output_tokens``.

    Only Chat Completions at an xAI-format endpoint (xAI itself, Azure) reports them apart.

    Rationale: .claude/notes/agents.md § Grok Build
    """
    return _effective_api_backend(config) == "responses" or config.endpoint not in _XAI_FORMAT_ENDPOINTS


def _canonical_params(tool_name: str, params: dict[str, Any]) -> dict[str, Any]:
    rename = _ARG_RENAME.get(tool_name)
    if not rename:
        return params
    return {rename.get(key, key): value for key, value in params.items()}


def _tool_summary(obj: dict[str, Any]) -> str | None:
    """The tool result as text: ``content[].content.text``, else the ``rawOutput`` prompt text.

    ``rawOutput.output`` is a byte array and is never read.
    """
    return _content_text(obj.get("content")) or _raw_output_text(obj.get("rawOutput"))


def _content_text(content: object) -> str | None:
    if not isinstance(content, list):
        return None
    parts: list[str] = []
    for item in content:
        inner = item.get("content") if isinstance(item, dict) else None
        if isinstance(inner, dict) and isinstance(inner.get("text"), str):
            parts.append(inner["text"])
    return "".join(parts) or None


def _raw_output_text(raw: object) -> str | None:
    if not isinstance(raw, dict):
        return None
    prompt_text = raw.get("output_for_prompt")
    if isinstance(prompt_text, str) and prompt_text:
        return prompt_text
    edits = raw.get("EditsApplied")
    edit_text = edits.get("tool_output_for_prompt") if isinstance(edits, dict) else None
    return edit_text if isinstance(edit_text, str) and edit_text else None


def _grok_error_detail(message: str) -> tuple[str, ErrorCategory | None]:
    """The provider's reason and category from an ``error`` line's ``Internal error: {json}`` message.

    The reason keeps the line's ``error_kind`` and ``http_status``. A retry deadline is a
    timeout; a status the shared ``provider_error_category`` does not map and that is a
    non-transient 4xx is a rejected request. Both are not retried. Never raises: an
    unparsable message comes back unchanged with no category.
    """
    if not message.startswith(_INTERNAL_ERROR_PREFIX):
        return message, None
    try:
        inner = json.loads(message.removeprefix(_INTERNAL_ERROR_PREFIX))
    except json.JSONDecodeError:
        return message, None
    if not isinstance(inner, dict):
        return message, None
    reason = inner.get("message")
    status = inner.get("http_status")
    status = status if isinstance(status, int) and not isinstance(status, bool) else None
    kind = inner.get("error_kind")
    kind = kind if isinstance(kind, str) and kind else None
    detail = _with_error_info(reason, kind, status) if isinstance(reason, str) and reason else message
    if kind == "retry_deadline":
        return f"{detail} {_RESPONSE_TIMEOUT_HINT}", ErrorCategory.AGENT_TIMEOUT
    category = provider_error_category(code=kind, status_code=status)
    if category is None and status is not None and 400 <= status < 500 and status not in _TRANSIENT_4XX:
        category = ErrorCategory.AGENT_INVALID_OUTPUT
    return detail, category


def _with_error_info(reason: str, kind: str | None, status: int | None) -> str:
    info = ", ".join(f"{key}={value}" for key, value in (("error_kind", kind), ("http_status", status)) if value)
    return f"{reason} ({info})" if info else reason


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

    ``reasoning_in_output`` is the config's prior for whether the endpoint reports
    ``reasoning_tokens`` inside ``output_tokens`` (see ``_reasoning_in_output``);
    ``adding_reasoning`` is the live decision, which the fold guard can switch on mid-turn.
    """

    def __init__(
        self,
        *,
        task_id: str,
        iteration: int,
        user_input: str,
        model: str | None,
        reasoning_in_output: bool,
        thread_id: str | None = None,
        clock: TurnClock | None = None,
    ) -> None:
        self.task_id = task_id
        self.iteration = iteration
        self.user_input = user_input
        self.model = model
        self.reasoning_in_output: Final = reasoning_in_output
        self.adding_reasoning = not reasoning_in_output
        self.unadded_reasoning = 0
        self.clock = clock or TurnClock()
        self.started_at = time.monotonic()
        self.thread_id = thread_id

        self.line_usage = TokenUsage()
        self.end_usage: TokenUsage | None = None
        self.cost_usd = 0.0
        self.saw_cost = False

        self.messages: list[AssistantMessage] = []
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
        self.saw_end = False
        self.finalized = False
        self.content_events = 0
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
        """Route one parsed event to its handler; only a content event counts toward the drift guard."""
        event_type = str(obj.get("type") or "")
        handler = _CONTENT_HANDLERS.get(event_type)
        if handler is not None:
            self.content_events += 1
            handler(self, obj)
        elif event_type not in _HOUSEKEEPING_EVENTS and not event_type.startswith(_AUTO_COMPACT_PREFIX):
            self.note_unrecognized(event_type or "<missing type>")

    def note_unrecognized(self, label: str) -> None:
        if len(self.unrecognized_types) < _MAX_UNRECOGNIZED_TYPES:
            self.unrecognized_types.add(label)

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
        if not self.adding_reasoning:
            self.unadded_reasoning += reasoning
        self._open_generation()
        self.line_usage = self.line_usage + step

        completed = self.clock.now()
        opened = self.generation_started_at or completed
        text = "".join(self.generation_text)
        blocks = [ContentBlock(block_type="text", sequence=0, text=text)] if text else []
        tool_ids = list(self.unowned_tool_ids)
        self.unowned_tool_ids = []
        for tool_id in tool_ids:
            blocks.append(ContentBlock(block_type="tool_use", sequence=len(blocks), tool_use_id=tool_id))

        started, generation_ms = self._generation_window(opened, completed)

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
                parent_tool_use_id=self.generation_parent if self.generation_is_sub else None,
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

    def _generation_window(self, opened: datetime, completed: datetime) -> tuple[datetime, float | None]:
        """``(started_at, generation_duration_ms)`` of the generation closing now.

        A main generation starts at the previous main close (and moves that mark); an
        attributed sub-agent one at its own open; an unattributed one is unmeasured, so
        it cannot land in the main thread's tiling.
        """
        if not self.generation_is_sub:
            mark = self.gen_mark if self.gen_mark is not None else opened
            self.gen_mark = completed
            return close_window(mark=mark, now=completed, item_start=opened)
        if self.generation_parent is None:
            return completed, None
        return close_window(mark=opened, now=completed, item_start=opened)

    def _fold(self, usage: dict[str, Any]) -> TokenUsage:
        """One usage object as a ``TokenUsage``.

        Reasoning bills at the output rate: it is added to output unless the endpoint already
        counts it there. A line whose reasoning exceeds its output proves it does not: the
        rest of the turn adds it, and the reasoning of the lines before is added to the line
        sum as one amount that no message carries.
        """
        output = self._as_int(usage.get("output_tokens"))
        reasoning = self._as_int(usage.get("reasoning_tokens"))
        if not self.adding_reasoning and reasoning > output:
            self.adding_reasoning = True
            self.line_usage = self.line_usage.model_copy(
                update={"output_tokens": self.line_usage.output_tokens + self.unadded_reasoning}
            )
            self.unadded_reasoning = 0
            logger.warning(
                "grok-build: unexpected token accounting — reasoning_tokens %d exceed output_tokens %d, so this "
                + "endpoint reports them apart; added for the whole turn",
                reasoning,
                output,
            )
        if self.adding_reasoning:
            output += reasoning
        return TokenUsage(
            uncached_input_tokens=self._as_int(usage.get("input_tokens")),
            output_tokens=output,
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
        if not self.messages:
            self.unowned_tool_ids.append(call_id)
            return 0
        last = self.messages[-1]
        last.tool_use_ids.append(call_id)
        last.content_blocks.append(
            ContentBlock(block_type="tool_use", sequence=len(last.content_blocks), tool_use_id=call_id)
        )
        return len(self.messages) - 1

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
                assistant_turn_index=max(0, len(self.messages) - 1),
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
        self.saw_end = True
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

    def on_max_turns_reached(self, _obj: dict[str, Any]) -> None:
        self.max_turns_exhausted = True

    # --- accounting --------------------------------------------------------

    def _warn_token_shape(self, message: str, *args: Any) -> None:
        """Log a token-accounting anomaly at most once per turn."""
        if self.warned_token_shape:
            return
        self.warned_token_shape = True
        logger.warning("grok-build: unexpected token accounting — " + message, *args)

    def _as_int(self, value: object) -> int:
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


# The single list of content-bearing event types: routing and the drift guard both read it.
_CONTENT_HANDLERS: dict[str, Callable[[_GrokTurnState, dict[str, Any]], None]] = {
    "text": _GrokTurnState.on_text,
    "thought": _GrokTurnState.on_thought,
    "tool_call": _GrokTurnState.on_tool_call,
    "tool_call_update": _GrokTurnState.on_tool_call_update,
    "usage": _GrokTurnState.on_usage,
    "end": _GrokTurnState.on_end,
    "error": _GrokTurnState.on_error,
    "max_turns_reached": _GrokTurnState.on_max_turns_reached,
}


@AgentRegistry.register(AgentKind.GROK_BUILD, GrokBuildAgentConfig)
class GrokBuildAgent(Agent[GrokBuildAgentConfig]):
    """Runs the ``grok`` CLI as a subprocess, one headless invocation per turn."""

    # `should_stop` is polled at every event boundary.
    supports_cooperative_stop: ClassVar[bool] = True

    # `--rules` appends to, never replaces, the CLI's own system prompt.
    # Rationale: .claude/notes/agents.md § The system_prompt_semantics marker
    system_prompt_semantics: ClassVar[SystemPromptSemantics] = "append"

    def __init__(
        self,
        config: GrokBuildAgentConfig,
        route: ApiRoute | None = None,
        *,
        task_id: str = "unknown",
    ) -> None:
        """Every parameter the agent factory can pass is DECLARED, not absorbed.

        ``route`` is accepted for factory parity and deliberately unused: the CLI
        owns its own provider configuration. ``task_id`` only labels the event
        stream.

        Rationale: .claude/notes/agents.md § Why the constructors declare every kwarg
        """
        self.config = config
        self.route = route
        self.task_id = task_id
        self.working_directory: str | None = None
        self._env_path_prepend: list[str] = []
        self._plugin_tools_dir: str | None = None
        self._skill_dirs: list[str] = []
        # Per-agent GROK_HOME (config, sessions, logs). Removed in stop(), NOT in kill().
        # Rationale: .claude/notes/agents.md § Grok Build
        self._grok_home: str | None = None
        self._session_id: str | None = None
        self._grok_version: str | None = None
        self._process: asyncio.subprocess.Process | None = None
        self._spawned_pgids: list[int] = []
        self._state = AgentState.WORKING

    # --- lifecycle ---------------------------------------------------------

    async def start(
        self,
        working_directory: str,
        *,
        env_path_prepend: list[str] | None = None,
        plugin_tools_dir: str | None = None,
    ) -> None:
        """Check the CLI, key and config, then write ``GROK_HOME``.

        Raises:
            AgentConfigError: the CLI is not on PATH, the key variable is empty, the
                model is missing or is a Claude id, or reasoning_summary is set off the
                Responses API. Not retried.
        """
        self._check_config()
        self._skill_dirs = _plugin_skill_dirs(self.config.plugins, log=logger, harness="grok-build")
        if self.config.plugins and not self._skill_dirs:
            logger.warning(
                "grok-build: %d plugin(s) declared but 0 skill dir(s) resolved — the agent will run WITHOUT them "
                + "(see docs/agents/GROK_BUILD.md).",
                len(self.config.plugins),
            )
        self.working_directory = working_directory
        self._env_path_prepend = list(env_path_prepend or [])
        self._plugin_tools_dir = plugin_tools_dir
        self._prepare_grok_home()
        self._session_id = str(uuid4())
        self._grok_version = await self._probe_version()
        self._state = AgentState.WORKING

    def _check_config(self) -> None:
        if shutil.which("grok") is None:
            if os.environ.get(IN_CONTAINER_ENV) == "1":
                raise AgentConfigError(
                    "grok-build: the 'grok' CLI is not in this Docker image. The shared image skips it by default; "
                    + "rebuild it with `make docker-image-grok` (build arg INSTALL_GROK=1), or use a task image "
                    + "that installs grok (see docs/agents/GROK_BUILD.md § Running in Docker)."
                )
            raise AgentConfigError(
                "The 'grok' CLI (xAI Grok Build) was not found on PATH."
                + " Install it with `curl -fsSL https://x.ai/cli/install.sh | bash` (see docs/agents/GROK_BUILD.md)."
            )
        ignored = [f for f in _UNSUPPORTED_CONFIG_FIELDS if getattr(self.config, f, None)]
        if ignored:
            logger.warning(
                "grok-build: %s set but NOT enforced, so the run is unconstrained by them, except that a web "
                + "tool the tool lists leave out is switched off and a disallowed Agent turns off sub-agents "
                + "(see docs/agents/GROK_BUILD.md).",
                ", ".join(ignored),
            )
        self._check_model()
        self._check_api_backend()
        key_env = self.config.api_key_env
        if os.environ.get(key_env):
            return
        if os.environ.get(IN_CONTAINER_ENV) == "1" and key_env not in self.config.required_env_names():
            raise AgentConfigError(self._unforwarded_key_message(key_env))
        raise AgentConfigError(
            f"grok-build: the API key variable {key_env} is not set or is empty "
            + "(agent.api_key_env names it; see docs/agents/GROK_BUILD.md)."
        )

    def _unforwarded_key_message(self, key_env: str) -> str:
        """Why ``key_env`` did not reach the container, naming the variable and host, never a value."""
        endpoint = GROK_KEY_ENDPOINTS.get(key_env)
        if endpoint is None:
            reason = (
                "The docker driver forwards by itself only the known grok key variables "
                + f"({', '.join(sorted(GROK_KEY_ENDPOINTS))}), each to its own endpoint"
            )
        else:
            host = _host(self.config.base_url)
            reason = (
                f"The docker driver forwards {key_env} by itself only to its own endpoint family ({endpoint}), "
                + f"and base_url host {host} is not in it"
            )
        return (
            f"grok-build: the API key variable {key_env} is not set on the host or not forwarded into the "
            + f"container. {reason}. To forward {key_env}, set it on the host and add it to "
            + f"sandbox.docker.env_passthrough_extra (e.g. -D 'sandbox.docker.env_passthrough_extra=[{key_env}]'; "
            + "see docs/agents/GROK_BUILD.md)."
        )

    def _check_model(self) -> None:
        """Reject a missing model the endpoint needs, and a Claude id; warn on an unpriced model.

        A Claude id is what a task with no model inherits from ``experiments/default.yaml``.
        Rationale: .claude/notes/agents.md § Grok Build
        """
        model = self.config.model
        needs_model = [
            name
            for name, value in (
                ("base_url", self.config.base_url),
                ("context_window", self.config.context_window),
                ("api_backend", self.config.api_backend),
                ("reasoning_summary", self.config.reasoning_summary),
            )
            if value is not None
        ]
        if needs_model and not model:
            raise AgentConfigError(
                f"grok-build: {' and '.join(needs_model)} set but model is not; they are written on the model's "
                + "generated entry. Set agent.model in the task, a variant, --model or -D agent.model=."
            )
        if model and "claude" in model.lower():
            raise AgentConfigError(
                f"grok-build: model {model!r} is a Claude model, which a task with no model inherits from "
                + "experiments/default.yaml. Set agent.model in the task, a variant, --model or -D agent.model= "
                + "(e.g. grok-4.7)."
            )
        if model and not is_priced(model):
            logger.warning(
                "grok-build: model %r has no rate-card entry and the CLI reports no cost on a custom endpoint, "
                + "so cost books as 0 and run_limits.max_usd cannot fire. Name the deployment after a priced "
                + "model id or register a rate with register_pricing() (see docs/agents/GROK_BUILD.md).",
                model,
            )

    def _check_api_backend(self) -> None:
        """Reject a summary off the effective Responses API; warn on Responses at Azure Foundry.

        Rationale: .claude/notes/agents.md § Grok Build
        """
        backend = _effective_api_backend(self.config)
        if self.config.reasoning_summary is not None and backend != "responses":
            raise AgentConfigError(
                f"grok-build: reasoning_summary is a Responses API setting, but api_backend is {backend!r}. "
                + "Set -D agent.api_backend=responses or drop reasoning_summary (see docs/agents/GROK_BUILD.md)."
            )
        if backend != "responses" or self.config.endpoint is not GrokEndpoint.AZURE:
            return
        summary = self.config.reasoning_summary
        if summary == "none":
            summary_clause = ""
        elif summary is None:
            summary_clause = " The CLI default summary is rejected with HTTP 400; set reasoning_summary=none."
        else:
            summary_clause = f" reasoning_summary {summary!r} is rejected with HTTP 400; set reasoning_summary=none."
        logger.warning(
            "grok-build: api_backend=responses on Azure Foundry: images in tool results are dropped without an "
            + "error and no reasoning is carried between steps; prefer chat_completions (see "
            + "docs/agents/GROK_BUILD.md).%s",
            summary_clause,
        )

    def _prepare_grok_home(self) -> None:
        """Create a fresh ``GROK_HOME`` and write its ``config.toml``, dropping a prior start()'s dir."""
        self._cleanup_grok_home()
        self._grok_home = tempfile.mkdtemp(prefix="grok-home-")
        (Path(self._grok_home) / "config.toml").write_text(tomli_w.dumps(self._render_config()), encoding="utf-8")

    async def _probe_version(self) -> str | None:
        """``grok --version`` for the run record; ``None`` when it cannot be read."""
        try:
            proc = await asyncio.create_subprocess_exec(
                "grok",
                "--version",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
                env=self._build_env(),
                limit=STDOUT_LINE_LIMIT_BYTES,
            )
        except OSError:
            return None
        try:
            stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=_VERSION_TIMEOUT_SECONDS)
        except (TimeoutError, ValueError):
            return None
        finally:
            if proc.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    proc.kill()
        return stdout.decode("utf-8", "replace").strip() or None

    async def stop(self) -> None:
        await self.kill()
        self._cleanup_grok_home()
        self._mark_stopped()

    def _cleanup_grok_home(self) -> None:
        if self._grok_home is not None:
            shutil.rmtree(self._grok_home, ignore_errors=True)
            self._grok_home = None

    async def kill(self) -> None:
        proc = self._process
        if proc is not None and proc.returncode is None:
            # Off the loop: on a host without /proc the table is read by running `ps`.
            await asyncio.to_thread(kill_descendants, proc.pid)
            with contextlib.suppress(ProcessLookupError):
                proc.terminate()
            with contextlib.suppress(TimeoutError, asyncio.TimeoutError):
                await asyncio.wait_for(proc.wait(), timeout=TERM_GRACE_SECONDS)
            if proc.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    proc.kill()
        self._sweep_process_groups()

    def kill_sync(self) -> None:
        """SIGKILL the in-flight CLI, its tool shells and its process group (watchdog thread; must not await)."""
        proc = self._process
        if proc is not None and proc.returncode is None:
            kill_descendants(proc.pid)
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.kill(proc.pid, SIGKILL)
        self._sweep_process_groups()

    def _sweep_process_groups(self) -> None:
        """SIGKILL every process group this agent spawned (POSIX only)."""
        if os.name != "posix":
            return
        for pgid in self._spawned_pgids:
            with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
                os.killpg(pgid, SIGKILL)
        self._spawned_pgids.clear()

    def get_environment_info(self) -> dict[str, Any]:
        info: dict[str, Any] = {
            **super().get_environment_info(),
            "grok_model": self.config.model,
            "grok_effort": self.config.sdk_options.get("effort"),
        }
        if self.config.base_url is not None:
            info["grok_base_url_host"] = _host(self.config.base_url)
        info["grok_api_backend"] = _effective_api_backend(self.config)
        summary = _effective_reasoning_summary(self.config)
        if summary is not None:
            info["grok_reasoning_summary"] = summary
        if self._session_id:
            info["grok_session_id"] = self._session_id
        if self._grok_version:
            info["grok_version"] = self._grok_version
        if self._skill_dirs:
            info["grok_skill_paths"] = list(self._skill_dirs)
        if self.config.response_timeout is not None:
            info["grok_response_timeout"] = self.config.response_timeout
        return info

    # --- command construction ---------------------------------------------

    def _render_config(self) -> dict[str, Any]:
        """The ``$GROK_HOME/config.toml`` document. Holds the key's env var NAME, never its value."""
        doc: dict[str, Any] = {
            "cli": {"auto_update": False},
            "features": dict.fromkeys(_DISABLED_FEATURES, False),
            "compat": {
                "claude": dict.fromkeys(_COMPAT_CELLS, False),
                "cursor": dict.fromkeys(_COMPAT_CELLS, False),
                "codex": {"hooks": False, "skills": False},
            },
        }
        model = self.config.model
        if model:
            doc["models"] = {"default": model}
        if self.config.response_timeout is not None:
            doc.setdefault("models", {})["inference_idle_timeout_secs"] = self.config.response_timeout
        entry: dict[str, Any] = {}
        if self.config.base_url is not None:
            effort = self.config.sdk_options.get("effort")
            entry = {"model": model, "base_url": self.config.base_url, "env_key": self.config.api_key_env}
            if effort:
                entry["supports_reasoning_effort"] = True
                entry["reasoning_efforts"] = [{"value": effort, "label": effort}]
        if self.config.context_window is not None:
            entry["context_window"] = self.config.context_window
        backend = _written_api_backend(self.config)
        if backend is not None:
            entry["api_backend"] = backend
        summary = _effective_reasoning_summary(self.config)
        if summary is not None:
            entry["reasoning_summary"] = summary
        if entry:
            doc["model"] = {model: entry}
        if self._skill_dirs:
            doc["skills"] = {"paths": list(self._skill_dirs)}
        return doc

    def _session_exists(self) -> bool:
        """Whether an earlier turn created the session (``sessions/<cwd>/<id>/``)."""
        assert self._grok_home is not None and self._session_id is not None
        return any((Path(self._grok_home) / "sessions").glob(f"*/{self._session_id}"))

    def _write_prompt(self, user_input: str) -> str:
        assert self._grok_home is not None
        path = Path(self._grok_home) / f"prompt-{self._iteration}.txt"
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(user_input)
        return str(path)

    def _build_argv(self, prompt_path: str, max_turns: int | None) -> list[str]:
        assert self.working_directory is not None and self._session_id is not None
        argv = [
            "grok",
            "--prompt-file",
            prompt_path,
            "--verbatim",
            "--output-format",
            "streaming-json",
            "--cwd",
            self.working_directory,
        ]
        if self.config.model:
            argv += ["-m", self.config.model]
        effort = self.config.sdk_options.get("effort")
        if effort:
            argv += ["--reasoning-effort", effort]
        if self.config.permission_mode is PermissionMode.PLAN:
            argv += ["--permission-mode", "plan"]
        else:
            # Headless approvals cannot be answered.
            argv.append("--always-approve")
        if max_turns is not None:
            argv += ["--max-turns", str(max_turns)]
        argv += self._tool_flags()
        if self.config.system_prompt:
            argv += ["--rules", self.config.system_prompt]
        argv += ["-r" if self._session_exists() else "-s", self._session_id]
        return argv

    def _tool_flags(self) -> list[str]:
        """The flags that switch off the web tools and sub-agents the tool lists refuse."""
        flags: list[str] = []
        refused_web = self.config.refused_web_tools(_TOOL_NAME_MAP)
        if refused_web:
            flags += ["--disallowed-tools", ",".join(refused_web)]
        if "web_search" in refused_web:
            flags.append("--disable-web-search")
        if self.config.denies_tool("Agent", "spawn_subagent"):
            flags.append("--no-subagents")
        return flags

    def _build_env(self) -> dict[str, str]:
        """The CLI's full environment: the host's, plus ``GROK_HOME`` and the sandbox's contributions.

        The PATH prepend is the mock-shadowing contract (``Agent.start``).
        ``PLUGIN_TOOLS_DIR`` never overrides an inherited value. With no ``base_url``
        the CLI reads its key from ``XAI_API_KEY``, so a differently named
        ``api_key_env`` is copied there. A host ``GROK_HEADLESS_RETRY_DEADLINE_SECS``
        is dropped: only ``response_timeout`` sets it.
        """
        env = dict(os.environ)
        if self._grok_home is not None:
            env["GROK_HOME"] = self._grok_home
        env["GROK_DISABLE_AUTOUPDATER"] = "1"
        env["GROK_MEMORY"] = "0"
        env.pop(_RETRY_DEADLINE_ENV, None)
        if self.config.response_timeout is not None:
            env[_RETRY_DEADLINE_ENV] = str(self.config.response_timeout)
        if self.config.base_url is None and self.config.api_key_env != _XAI_KEY_ENV:
            env[_XAI_KEY_ENV] = os.environ.get(self.config.api_key_env, "")
        if self._env_path_prepend:
            env["PATH"] = os.pathsep.join([*self._env_path_prepend, env.get("PATH", "")])
        if self._plugin_tools_dir and "PLUGIN_TOOLS_DIR" not in env:
            env["PLUGIN_TOOLS_DIR"] = self._plugin_tools_dir
        return env

    # --- the turn ----------------------------------------------------------

    async def communicate(
        self,
        user_input: str,
        *,
        stream_callback: StreamCallback | None = None,
        timeout: float | None = None,
        max_turns: int | None = None,
        should_stop: Callable[[], bool] | None = None,
    ) -> TurnRecord:
        if self.working_directory is None or self._grok_home is None:
            raise RuntimeError("GrokBuildAgent.start() must be called before communicate()")

        self._begin_turn()
        collector = EventCollector()

        def emit(event: StreamEvent) -> None:
            collector.on_event(event)
            if stream_callback is not None:
                safe_emit(stream_callback, event)

        state = _GrokTurnState(
            task_id=self.task_id,
            iteration=self._iteration,
            user_input=user_input,
            model=self.config.model,
            reasoning_in_output=_reasoning_in_output(self.config),
            thread_id=self._session_id,
        )
        state.bind(emit)
        emit(
            AgentStartEvent(
                task_id=self.task_id,
                prompt=user_input,
                iteration=self._iteration,
                model=self.config.model,
                timestamp=state.clock.now(),
            )
        )

        deadline = None if timeout is None else time.monotonic() + timeout
        stopped_early = False
        stderr_drain: asyncio.Future[bytes] | None = None
        proc: asyncio.subprocess.Process | None = None
        try:
            argv = self._build_argv(self._write_prompt(user_input), max_turns)
            proc = await asyncio.create_subprocess_exec(
                *argv,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=self.working_directory,
                env=self._build_env(),
                limit=STDOUT_LINE_LIMIT_BYTES,
                start_new_session=os.name == "posix",
            )
            self._process = proc
            if os.name == "posix":
                self._spawned_pgids.append(proc.pid)
            assert proc.stdout is not None

            # Rationale: .claude/notes/agents.md § Reaping the CLI harnesses
            if proc.stderr is not None:
                stderr_drain = asyncio.ensure_future(proc.stderr.read())

            exit_waiter = asyncio.ensure_future(proc.wait())
            read_task: asyncio.Future[bytes] | None = None
            try:
                while True:
                    remaining = None if deadline is None else deadline - time.monotonic()
                    if remaining is not None and remaining <= 0:
                        await self._timeout_turn(state, collector, timeout or 0.0)

                    if read_task is None:
                        read_task = asyncio.ensure_future(proc.stdout.readline())
                    done, _pending = await asyncio.wait(
                        {read_task, exit_waiter},
                        timeout=remaining,
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                    if not done:
                        await self._timeout_turn(state, collector, timeout or 0.0)
                    if not read_task.done():
                        try:
                            await asyncio.wait_for(asyncio.shield(read_task), DRAIN_SECONDS)
                        except TimeoutError:
                            break
                    line = read_task.result()
                    read_task = None
                    if not line:
                        break

                    self._handle_line(line, state)

                    if should_stop is not None and should_stop():
                        stopped_early = True
                        await self.kill()
                        break
            finally:
                if read_task is not None:
                    read_task.cancel()
                exit_waiter.cancel()

            status = await self._settle_turn(
                proc,
                state,
                collector,
                stderr_drain,
                stopped_early=stopped_early,
                deadline=deadline,
                timeout=timeout,
            )
            state.finalize(status)
            record = collector.build_turn_record()
            self._end_turn_ok()

        except (AgentCrashError, TurnTimeoutError):
            raise
        except asyncio.CancelledError:
            self._finalize_external_cancel(state.finalize)
            self._capture_partial_turn(collector)
            raise
        except Exception as e:
            self._crash_turn(state, collector, f"Grok Build turn failed: {e!s}", cause=e)
        finally:
            if stderr_drain is not None:
                stderr_drain.cancel()
            self._reap_orphaned_cli(proc)
            self._process = None
        return record

    def _reap_orphaned_cli(self, proc: asyncio.subprocess.Process | None) -> None:
        """Kill a CLI still running as the turn unwinds, then sweep and forget its group.

        Synchronous, so it survives a cancel. The group is swept on a clean exit too, at once,
        so a later sweep cannot hit a reused pgid.

        Rationale: .claude/notes/agents.md § Reaping the CLI harnesses
        """
        if proc is None:
            return
        if proc.returncode is None:
            kill_descendants(proc.pid)
            with contextlib.suppress(ProcessLookupError, PermissionError):
                proc.kill()
        self._sweep_process_groups()

    async def _settle_turn(
        self,
        proc: asyncio.subprocess.Process,
        state: _GrokTurnState,
        collector: EventCollector,
        stderr_drain: asyncio.Future[bytes] | None,
        *,
        stopped_early: bool,
        deadline: float | None,
        timeout: float | None,
    ) -> AgentEndStatus:
        """Reap the CLI once the read loop is done and decide the turn's end status.

        Raises ``AgentCrashError`` on an ``error`` line, a non-zero exit, a stream with
        no content event, or an ``end`` with no token usage anywhere, unless the turn
        was cut on purpose (stop or max turns). Raises ``TurnTimeoutError`` when the
        deadline elapses first.
        """
        remaining = None if deadline is None else max(0.0, deadline - time.monotonic())
        try:
            await asyncio.wait_for(proc.wait(), timeout=TERM_GRACE_SECONDS if remaining is None else remaining)
        except TimeoutError:
            if remaining is not None:
                await self._timeout_turn(state, collector, timeout or 0.0)
            await self.kill()
            self._crash_turn(
                state,
                collector,
                f"Grok Build closed its event stream but did not exit within {TERM_GRACE_SECONDS:.0f}s",
            )
        stderr_bytes = b""
        if stderr_drain is not None:
            with contextlib.suppress(TimeoutError):
                stderr_bytes = await asyncio.wait_for(asyncio.shield(stderr_drain), timeout=DRAIN_SECONDS)

        intentional = stopped_early or state.max_turns_exhausted
        if state.error_message is not None and not intentional:
            detail, category = _grok_error_detail(state.error_message)
            self._crash_turn(state, collector, f"Grok error: {detail}", category=category)

        # Exit 1 is how the CLI ends a max-turns run, so it is not a crash then.
        if proc.returncode not in (0, None) and not intentional:
            detail = stderr_bytes.decode("utf-8", "replace").strip() or f"exit code {proc.returncode}"
            self._crash_turn(state, collector, f"Grok Build exited non-zero: {detail}")

        if not intentional:
            self._check_telemetry(state, collector)

        if stopped_early:
            return AgentEndStatus.STOPPED_EARLY
        if state.max_turns_exhausted:
            return AgentEndStatus.MAX_TURNS_EXHAUSTED
        return AgentEndStatus.COMPLETED

    def _check_telemetry(self, state: _GrokTurnState, collector: EventCollector) -> None:
        """Crash a clean exit whose stream carried no content event, or ended with no token usage.

        Rationale: .claude/notes/agents.md § Why a clean exit can still be a crash
        """
        if state.content_events == 0:
            seen = ", ".join(sorted(state.unrecognized_types)) or "none"
            self._crash_turn(
                state,
                collector,
                "Grok Build exited cleanly but the turn captured no content events. Unrecognized event types "
                + f"seen: {seen}. The CLI's event schema may have changed — see docs/agents/GROK_BUILD.md before "
                + "trusting any run from this CLI version.",
            )
        if state.saw_end and state.usage.is_empty():
            self._crash_turn(
                state,
                collector,
                "Grok Build reported the turn finished but no line carried token usage, so its tokens and cost "
                + "are unknown. The CLI's usage schema may have changed — see docs/agents/GROK_BUILD.md.",
            )

    def _crash_turn(
        self,
        state: _GrokTurnState,
        collector: EventCollector,
        message: str,
        *,
        cause: BaseException | None = None,
        category: ErrorCategory | None = None,
    ) -> NoReturn:
        """Park the crashed partial record and raise ``AgentCrashError``."""
        state.close_open_tools()
        try:
            self._finalize_and_raise_crash(state.finalize, message, cause=cause, category=category)
        finally:
            self._capture_partial_turn(collector)

    async def _timeout_turn(self, state: _GrokTurnState, collector: EventCollector, timeout: float) -> NoReturn:
        """Kill the CLI, park the crashed partial record, raise ``TurnTimeoutError``."""
        await self.kill()
        state.close_open_tools()
        try:
            self._finalize_and_raise_timeout(state.finalize, timeout)
        finally:
            self._capture_partial_turn(collector)

    def _handle_line(self, line: bytes, state: _GrokTurnState) -> None:
        """Parse one nd-JSON line and dispatch it. Never raises on bad input."""
        raw = line.decode("utf-8", "replace").strip()
        if not raw:
            return
        try:
            obj = json.loads(raw)
        except json.JSONDecodeError:
            logger.debug("grok-build: skipping non-JSON stdout line: %s", raw[:200])
            return
        if isinstance(obj, dict):
            state.dispatch(obj)
        else:
            state.note_unrecognized(f"<non-object JSON: {type(obj).__name__}>")
