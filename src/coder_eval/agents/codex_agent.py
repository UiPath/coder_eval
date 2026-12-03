"""Codex agent implementation using the official OpenAI Codex SDK."""

import asyncio
import contextlib
import json
import logging
import os
import re
import shlex
import shutil
import tempfile
import time
from collections.abc import Callable
from datetime import datetime
from enum import Enum
from pathlib import Path
from types import SimpleNamespace
from typing import Any, ClassVar, Literal, NamedTuple
from urllib.parse import urlparse, urlsplit

import tomli_w

from coder_eval.agent import Agent, AgentState
from coder_eval.agents._logging import PrefixedAdapter, log_raw_sdk_event
from coder_eval.agents.registry import AgentRegistry
from coder_eval.agents.watchdog import ThreadedWatchdog
from coder_eval.config import settings
from coder_eval.errors import (
    AgentConfigError,
    AgentCrashError,
    TurnTimeoutError,
    truncate_crash_message,
)
from coder_eval.errors.categorization import provider_error_category
from coder_eval.models import (
    AgentKind,
    ApiRoute,
    AssistantMessage,
    CodexAgentConfig,
    CommandTelemetry,
    ContentBlock,
    DirectRoute,
    ProviderError,
    SystemPromptSemantics,
    TokenUsage,
    TranscriptMessage,
    TurnRecord,
)
from coder_eval.pricing import calculate_cost
from coder_eval.streaming.callbacks import CompositeStreamCallback, StreamCallback
from coder_eval.streaming.collector import EventCollector
from coder_eval.streaming.events import (
    AgentEndEvent,
    AgentEndStatus,
    AgentStartEvent,
    TextChunkEvent,
    ToolEndEvent,
    ToolEndStatus,
    ToolStartEvent,
    TurnEndEvent,
    TurnEndStatus,
    TurnStartEvent,
)
from coder_eval.timing import close_window
from coder_eval.utils import expand_env_vars


logger = logging.getLogger(__name__)

# Tool name mapping: Claude Code SDK names → Codex SDK names
_CLAUDE_TO_CODEX_TOOL_MAP: dict[str, str] = {
    "Bash": "shell",
    "Write": "apply_patch",
    "Edit": "apply_patch",
    "Read": "shell",
    "Grep": "shell",
    "Glob": "shell",
}

# Approval mode — the SAME for every permission mode. Despite the name this is
# the "run autonomously, never prompt, no reviewer" mode: in-sandbox operations
# execute directly, and only escalations BEYOND the sandbox are refused. The
# alternative puts a server-side reviewer in the loop that can flake.
# Rationale: .claude/notes/agents.md § Codex runs full-access on every permission mode
_CODEX_APPROVAL_MODE = "deny_all"

# Provider id selected on the app-server and the thread when CODEX_BASE_URL
# routes to a custom endpoint.
_CUSTOM_PROVIDER_ID = "custom"

# Codex's exec tool caps each command output at the per-call max_output_tokens the model may
# pass, 10000 tokens when it passes none; no Codex config key raises that default.
_EXEC_OUTPUT_TOKEN_CEILING = 10_000

# apply_patch statuses meaning the patch did not apply. Used ONLY to classify the
# Write telemetry honestly, never to fail or retry the turn: "declined" needs an
# approval reviewer, which no permission mode configures, and "failed" (a diff
# context mismatch) is self-healed by the model within the turn. Grading checks
# the actual files regardless.
_FILE_CHANGE_FAILURE_STATUSES = frozenset({"failed", "declined"})

# Items that open no model API call: the prompt, hook injections, and compaction.
_NON_MODEL_ITEM_TYPES = frozenset({"userMessage", "hookPrompt", "contextCompaction"})

# Thread-item types carrying transcript CONTENT or session metadata rather than a
# tool call. Everything ELSE streamed as item/started+item/completed is treated as
# a tool call, so a new Codex tool kind is captured automatically instead of being
# silently dropped.
_CONTENT_ITEM_TYPES = frozenset(
    {
        "reasoning",
        "agentMessage",
        "userMessage",
        "contextCompaction",
        "enteredReviewMode",
        "exitedReviewMode",
        "hookPrompt",
        "plan",
    }
)

# Codex item type -> the canonical (Claude) vocabulary every criterion is written
# against. Unknown types fall back to the raw item type, so they still surface.
# Rationale: .claude/notes/agents.md § Tool-name and argument normalization
_TOOL_ITEM_NAMES: dict[str, str] = {
    "commandExecution": "Bash",
    "fileChange": "Write",
    "collabAgentToolCall": "Agent",
    "mcpToolCall": "Mcp",
    "dynamicToolCall": "Tool",
    "webSearch": "WebSearch",
    "imageGeneration": "ImageGeneration",
    "imageView": "ImageView",
}

# The collabAgentToolCall.tool value that spawns a NEW sub-agent; "wait" and
# messaging act on an already-spawned one, so only spawns register a child thread
# to recover. Lowercased to match _status_value's normalization.
_COLLAB_SPAWN_TOOL = "spawnagent"

# Multi-agent v2's sub-agent item: the `started` kind is the spawn, the other kinds
# are notices about a spawned child.
# Rationale: .claude/notes/agents.md § Codex rollout rebuild
_SUB_AGENT_ACTIVITY_ITEM = "subAgentActivity"
_SUB_AGENT_SPAWN_KIND = "started"

# Tool names for the raw ResponseItem function calls in a sub-agent's on-disk
# rollout, which is the only place its inner tool calls survive.
# Rationale: .claude/notes/agents.md § Codex rollout rebuild
_ROLLOUT_FN_NAMES: dict[str, str] = {
    "exec_command": "Bash",
    "shell": "Bash",
    "local_shell": "Bash",
    "shell_command": "Bash",
    "apply_patch": "Write",
    "spawn_agent": "Agent",
    "wait_agent": "Agent",
}

# A code-mode `exec` script call, and the first line of its output when the script
# ran to the end. Its commands come from the rollout's `item_completed` records.
# Rationale: .claude/notes/agents.md § Codex rollout rebuild
_EXEC_TOOL = "exec"
_EXEC_SCRIPT_COMPLETED = "Script completed"
# The first line of a script that `wait` stopped before it ended: it has no result.
_EXEC_SCRIPT_TERMINATED = "Script terminated"
_ITEM_COMPLETED_EVENT = "item_completed"
_COMMAND_RECORD_ITEM = "CommandExecution"
_FILE_CHANGE_RECORD_ITEM = "FileChange"
# The result line in the header of a direct shell call's output: `shell_command`
# writes `Exit code: N`, `exec_command` and `write_stdin` write `Process exited with
# code N`, or `Process running with session ID N` while the command still runs.
_SHELL_RESULT_LINE = re.compile(
    r"^(?:(?:Exit code: |Process exited with code )(?P<exit_code>-?\d+)|Process running with session ID \d+)",
    re.MULTILINE,
)
# The first line of a script that still runs after its yield time.
_EXEC_SCRIPT_YIELDED = "Script running with cell ID"
_WAIT_TOOL = "wait"
# The whole output Codex writes for a call that an interrupt cut off: a direct
# `exec_command` gets its wall time, any other tool the seconds it ran.
_ABORTED_CALL = re.compile(r"(?:Wall time: [\d.]+ seconds\n)?aborted by user(?: after [\d.]+s)?")
# A direct call that did not run at all: `exec_command failed: ...` when the process
# could not start, `write_stdin failed: Unknown process id 7`. No result line and no
# output body, unlike a patch's `Success. Updated ...`.
_CALL_FAILED = re.compile(r"\w+ failed:")
# A shell wrapper's argv: the shell (sh/bash/zsh/pwsh, powershell, cmd), then the
# flag that precedes the command (a `-c` cluster such as `-lc`, `-Command`, `/c`).
_SHELL_PROGRAM = re.compile(r"(?:.*[\\/])?(?:[a-z]*sh|powershell|cmd)(?:\.exe)?", re.IGNORECASE)
_SHELL_SCRIPT_FLAG = re.compile(r"-[a-z]*c|-command|/c", re.IGNORECASE)
# A JavaScript string escape: `\n`, `\u00e9`, `\u{1F600}`, `\x41`, or any escaped character.
_JS_ESCAPE = re.compile(r"\\(u\{[0-9a-fA-F]+\}|u[0-9a-fA-F]{4}|x[0-9a-fA-F]{2}|.)", re.DOTALL)
_JS_CHAR_ESCAPES = {"n": "\n", "t": "\t", "r": "\r", "b": "\b", "f": "\f", "v": "\v", "0": "\0", "\n": ""}

_ResultStatus = Literal["success", "error", "unknown"]

# Rollout ResponseItem payload types that are sub-agent tool CALLS and their
# matching OUTPUT type (keyed by `call_id`). Anything not listed is skipped.
_ROLLOUT_TOOL_CALL_TYPES = frozenset({"function_call", "local_shell_call", "custom_tool_call"})
_ROLLOUT_TOOL_OUTPUT_TYPES = frozenset({"function_call_output", "custom_tool_call_output"})

# A default rather than catching StopIteration: one raised inside
# ``asyncio.to_thread`` is converted by asyncio into a TypeError that escapes
# ``except StopIteration``, masking the real turn-failure reason.
_STREAM_DONE = object()


def _ms_to_dt(ms: int | None) -> datetime:
    """Convert a Codex Unix-millisecond timestamp to a datetime (now() if absent)."""
    if ms is None:
        return datetime.now()
    return datetime.fromtimestamp(ms / 1000)


class _ItemTiming(NamedTuple):
    """When a Codex tool item ran, as the four fields CommandTelemetry records."""

    timestamp: datetime
    execution_started_at: datetime | None
    execution_completed_at: datetime | None
    duration_ms: float | None


def _item_timing(started_ms: int | None, completed_ms: int | None, sdk_duration_ms: float | None) -> _ItemTiming:
    """Resolve a tool item's timing from the SDK's millisecond stamps.

    One helper for all three telemetry builders, so a command, a file change and
    an MCP call cannot disagree about what a missing stamp means.

    BOTH stamps or neither: pairing a real stamp with ``_ms_to_dt(None)`` — which
    is ``datetime.now()`` — fabricates an interval out of one reading and the
    current time, so the raw values are checked BEFORE conversion.

    Without them, the SDK item's own ``duration_ms`` is used only when it reports
    something. A ``0`` there is an UNREPORTED duration, not an instant command (70
    of 211 commands in one nightly reported ``0`` for calls the message gaps show
    took seconds), so it becomes ``None`` (CE058).

    ``generation_completed_at`` is deliberately absent for all three: it means
    "when the model finished emitting the ``tool_use`` block", which Codex's
    stream does not carry per tool, and the flush time would be a guess.
    """
    if started_ms is not None and completed_ms is not None:
        started = _ms_to_dt(started_ms)
        return _ItemTiming(
            timestamp=started,
            execution_started_at=started,
            execution_completed_at=_ms_to_dt(completed_ms),
            # Clamped for clock skew; both bounds stay as reported so the
            # anomaly remains visible in the record.
            duration_ms=max(0.0, float(completed_ms - started_ms)),
        )
    # Explicit `is None or <= 0`, never `sdk_duration_ms or None`: that is the
    # CE058 coalesce read backwards, and hides the decision being made.
    duration = None if sdk_duration_ms is None or sdk_duration_ms <= 0 else float(sdk_duration_ms)
    return _ItemTiming(
        timestamp=datetime.now(),
        execution_started_at=None,
        execution_completed_at=None,
        duration_ms=duration,
    )


def _status_value(status: Any) -> str:
    """Normalize a Codex status (enum or str) to its lowercase string value."""
    value = getattr(status, "value", status)
    return str(value).lower() if value is not None else ""


def _failed_turn_reason(turn: Any) -> str | None:
    """The crash message for a Turn codex ended as ``failed``, or None for any other status."""
    if turn is None or _status_value(getattr(turn, "status", None)) != "failed":
        return None
    error = getattr(turn, "error", None)
    message = str(getattr(error, "message", "") or "").strip() or "no error message"
    kind, http_status = _codex_error_kind(error)
    status = f", httpStatusCode={http_status}" if http_status is not None else ""
    suffix = f" (codexErrorInfo={kind}{status})" if kind else ""
    return f"Codex turn failed: {message}{suffix}"


def _record_command_text(argv: Any) -> str:
    """The command a CommandExecution record ran, without the shell wrapper Codex adds.

    ``["/bin/zsh", "-lc", "pytest -q"]`` gives ``pytest -q``; an argv that is not a
    shell wrapper is joined with shell quoting.
    """
    if isinstance(argv, str):
        return argv
    if not isinstance(argv, list):
        return ""
    parts = [str(a) for a in argv]
    if len(parts) >= 3 and _SHELL_PROGRAM.fullmatch(parts[0]) and _SHELL_SCRIPT_FLAG.fullmatch(parts[-2]):
        return parts[-1]
    return shlex.join(parts)


def _js_unescaped(source: str) -> str:
    """A script source with its string escapes decoded: a ``"a\\nb"`` literal reads as the two-line command it runs."""

    def decode(match: re.Match[str]) -> str:
        escape = match[1]
        if len(escape) == 1:
            return _JS_CHAR_ESCAPES.get(escape, escape)
        try:
            return chr(int(escape.strip("ux{}"), 16))
        except ValueError:
            return match[0]

    return _JS_ESCAPE.sub(decode, source)


def _file_change_outcome(paths: list[str], status: str) -> tuple[_ResultStatus, str]:
    """(result_status, result_summary) of a Codex file change; a failed or declined patch wrote nothing."""
    if status in _FILE_CHANGE_FAILURE_STATUSES:
        return "error", f"apply_patch {status}: {len(paths)} file(s) not written"
    return "success", f"{len(paths)} file(s) changed"


def _exec_script_status(text: str) -> _ResultStatus:
    """An ``exec`` script's status from the first line of its output, or of a ``wait`` output."""
    output = text.lstrip()
    if output.startswith(_EXEC_SCRIPT_COMPLETED):
        return "success"
    if output.startswith((_EXEC_SCRIPT_TERMINATED, _EXEC_SCRIPT_YIELDED)):
        return "unknown"
    return "error"


def _shell_output_status(text: str) -> _ResultStatus:
    """A direct call's status from the result line in its output header.

    Without one the call succeeded, unless the output says the call itself failed.
    """
    header, has_body, _ = text.partition("\nOutput:")
    result = _SHELL_RESULT_LINE.search(header) if has_body else None
    if result is None:
        return "error" if _CALL_FAILED.match(text.lstrip()) else "success"
    if result["exit_code"] is None:
        return "unknown"
    return "success" if result["exit_code"] == "0" else "error"


def _fresh_input_tokens(raw_input: int, cached: int) -> int:
    """The fresh (uncached) prompt slice = tokens written to cache this call.

    Single definition of the OpenAI cache-write convention, shared by the
    per-message and per-turn paths so they cannot drift.
    """
    return max(raw_input - cached, 0)


class _ThreadTotals(NamedTuple):
    """A snapshot of the Codex SDK's thread-cumulative ``ThreadTokenUsage.total``.

    Held across turns (the thread outlives the turn) so each turn reports its own
    slice, not the running total. ``input`` is the full prompt count, cached
    prefix INCLUDED — the SDK's convention, not ours.

    Rationale: .claude/notes/agents.md § Codex rollout rebuild
    """

    input: int = 0
    output: int = 0
    cached: int = 0

    def since(self, baseline: "_ThreadTotals") -> "_ThreadTotals":
        """This turn's tokens = the cumulative snapshot minus the previous one.

        A total that moved BACKWARDS means the thread restarted, so the snapshot
        is already turn-local: return it whole rather than clamping to zero and
        losing the turn.
        """
        if self.input < baseline.input or self.output < baseline.output or self.cached < baseline.cached:
            return self
        return _ThreadTotals(
            input=self.input - baseline.input,
            output=self.output - baseline.output,
            cached=self.cached - baseline.cached,
        )


def _message_uncached_input(m: AssistantMessage) -> int:
    """A captured generation's fresh (uncached) input.

    Codex children carry 0 ``cache_creation`` (no cache-write fee), but both are
    folded defensively so nothing is dropped if that changes.
    """
    return m.input_tokens + m.cache_creation_tokens


# Wire protocol for the custom model provider. The pinned codex binary only
# supports the Responses API (it rejects `wire_api = "chat"` as "no longer
# supported"), so this is a fixed constant, not an operator knob.
_CODEX_WIRE_API = "responses"

type _TomlValue = str | dict[str, _TomlValue]


def _toml_inline(value: _TomlValue) -> str:
    """Render a string or a (nested) string table as one TOML inline value, for ``codex --config``."""
    if isinstance(value, str):
        return tomli_w.dumps({"v": value}).removeprefix("v = ").rstrip("\n")
    return "{" + ", ".join(f"{_toml_inline(k)} = {_toml_inline(v)}" for k, v in value.items()) + "}"


def _require_credential_free_base_url(url: str) -> None:
    """Raise ``AgentConfigError`` when CODEX_BASE_URL does not parse or embeds a credential.

    The message names the variable, never its value: the URL goes on the app-server command line.
    """
    try:
        parts = urlsplit(url)
    except ValueError:
        raise AgentConfigError("CODEX_BASE_URL is not a valid URL.") from None
    if parts.username is not None or parts.password is not None:
        raise AgentConfigError(
            "CODEX_BASE_URL embeds a credential, which would be visible on the codex app-server "
            + "command line; put the key only in CODEX_API_KEY."
        )


# Login-shell profiles generated into the per-task HOME. ``.bash_profile`` is
# what ``bash -l`` reads and ``.profile`` covers sh/dash; the zsh trio covers
# macOS, where ``.zshenv`` runs in EVERY zsh, ``.zprofile`` in login shells
# (AFTER /etc/zprofile's path_helper) and ``.zshrc`` in interactive ones,
# including codex's shell snapshot.
# Rationale: .claude/notes/agents.md § Codex login-shell PATH restoration
_LOGIN_PROFILE_NAMES = (".bash_profile", ".profile", ".zshenv", ".zprofile", ".zshrc")
_ZSH_PROFILE_NAMES = frozenset({".zshenv", ".zprofile", ".zshrc"})


def _codex_error_kind(error: Any) -> tuple[str | None, int | None]:
    """``(kind, http_status)`` of a codex ``TurnError``'s ``codexErrorInfo``.

    ``codexErrorInfo`` is either a bare category (enum) or a one-key object whose
    key is the category and whose value may carry ``httpStatusCode``.
    """
    info: Any = getattr(getattr(error, "codex_error_info", None), "root", None)
    if isinstance(info, Enum):
        return str(info.value), None
    if hasattr(info, "model_dump"):
        dumped = info.model_dump(by_alias=True, mode="json")
        if len(dumped) == 1:
            kind, body = next(iter(dumped.items()))
            if isinstance(body, dict) and isinstance(body.get("httpStatusCode"), int):
                return kind, body["httpStatusCode"]
            return kind, None
    return None, None


def _provider_error_from(payload: Any) -> ProviderError:
    """Map a codex ``ErrorNotification`` payload onto a ``ProviderError``."""
    error = getattr(payload, "error", None)
    kind, http_status = _codex_error_kind(error)
    return ProviderError(
        at=datetime.now(),
        message=str(getattr(error, "message", "") or ""),
        kind=kind,
        http_status=http_status,
        will_retry=bool(getattr(payload, "will_retry", False)),
        details=getattr(error, "additional_details", None),
    )


def _get_item_root(notification: Any) -> Any:
    """Extract the typed item root from a Codex SDK notification.

    Handles nested getattr safely: notification.payload.item.root
    """
    payload = getattr(notification, "payload", None)
    if payload is None:
        return None
    item = getattr(payload, "item", None)
    if item is None:
        return None
    return getattr(item, "root", None)


def _tool_item_root(notification: Any) -> Any:
    """The item root as the turn state handles it, with multi-agent v2 mapped onto v1.

    A ``subAgentActivity`` ``started`` item becomes the v1 ``collabAgentToolCall``
    spawn of its child, under the same id; its other kinds are notices and give
    None. Every other root passes through.
    Rationale: .claude/notes/agents.md § Codex rollout rebuild
    """
    root = _get_item_root(notification)
    if getattr(root, "type", None) != _SUB_AGENT_ACTIVITY_ITEM:
        return root
    if _status_value(getattr(root, "kind", "")) != _SUB_AGENT_SPAWN_KIND:
        return None
    child = getattr(root, "agent_thread_id", None)
    return SimpleNamespace(
        type="collabAgentToolCall",
        id=getattr(root, "id", None),
        tool=_COLLAB_SPAWN_TOOL,
        status="completed",
        receiver_thread_ids=[str(child)] if child else [],
        agent_path=getattr(root, "agent_path", None),
    )


class _CodexTurnState:
    """Per-turn mutable scratch state for one ``CodexAgent.communicate`` call.

    Holds the stream-pump locals and the transcript reconstruction buffers, with
    one method per notification kind plus ``dispatch`` (True on ``turn/completed``
    to break the pump), ``_flush_message`` and ``finalize``.

    ``commands`` and ``messages`` are the SAME list objects ``communicate`` owns,
    held by identity (no copy), so a mid-turn crash keeps the partial transcript.

    The finalize inputs are COMMITTED by ``communicate`` only after the pump
    returns cleanly, defaulting to None/None/"" — so a crashed turn finalizes from
    the captured messages, and the live pump scratch is intentionally NOT what
    finalize reads.
    """

    def __init__(
        self,
        agent: "CodexAgent",
        *,
        emit: CompositeStreamCallback,
        task_id: str,
        turn_id: str,
        collector: EventCollector,
        commands: list[CommandTelemetry],
        messages: list[TranscriptMessage],
        user_input: str,
        iteration: int,
        turn_start_time: float,
        max_turns: int | None = None,
    ) -> None:
        self._agent = agent
        self.emit = emit
        self.task_id = task_id
        self.turn_id = turn_id
        self.collector = collector
        self.commands = commands
        self.messages = messages
        self.user_input = user_input
        self.iteration = iteration
        self.turn_start_time = turn_start_time
        self.max_turns = max_turns
        self.timeout_hit = False
        self.stopped_early_hit = False
        self.max_turns_hit = False
        self.finalized = False

        # Live pump scratch (set during streaming).
        self.turn_result: Any = None
        self.latest_token_usage: Any = None
        self.provider_errors: list[ProviderError] = []
        self.agent_message_chunks: list[str] = []
        # Sequence per executable item, assigned at item/started and reused at
        # item/completed via this id->seq map.
        self.next_sequence = 0
        self.seq_by_id: dict[str, int] = {}
        # Spawned sub-agent child thread id -> spawning Agent call tool_use_id.
        self.collab_spawn_by_thread: dict[str, str] = {}
        # (child_thread_id, spawning Agent tool_use_id, spawned model) per spawn.
        self.spawned_children: list[tuple[str, str, str | None]] = []
        # child thread id -> returned message (fallback when the rollout is absent).
        self.collab_results: dict[str, str] = {}

        # Assistant-transcript reconstruction buffers (one AssistantMessage per gen).
        self.open_blocks: list[ContentBlock] = []
        self.open_start_ms: int | None = None
        self.open_end_ms: int | None = None
        # Where the NEXT generation window starts: the previous flush's end. None
        # until the first flush, which falls back to its own first item — the SDK
        # gives no "turn began" stamp, and inventing one from time.time() would
        # mix our clock with the SDK's inside one subtraction.
        # Rationale: .claude/notes/agents.md § Per-harness generation marks
        self.gen_mark_ms: int | None = None
        self.start_ms_by_id: dict[str, int] = {}
        self.blocks_by_id: dict[str, ContentBlock] = {}
        # Tools that emitted item/started but not item/completed; whatever remains
        # at turn end is an orphan, force-closed unresolved.
        self.open_tools: dict[str, CommandTelemetry] = {}
        # Text-less reasoning blocks, resolved at flush once reasoning tokens known.
        self.reasoning_placeholders: list[ContentBlock] = []
        self.gen_index = 0
        # Main-thread API calls begun; one spans its first item to its tokenUsage event.
        self.api_calls = 0
        self.in_api_call = False
        self.call_ran_tools = False
        self.in_context_compaction = False
        self.compaction_usage_seen = False

        # Finalize inputs, COMMITTED by communicate after a clean pump return.
        # Defaults are the crash values (no terminal usage; format from messages).
        self.sdk_token_usage: Any = None
        self.result_turn: Any = None
        self.result_text: str = ""

    def _record_block(self, block: ContentBlock, item_id: str, completed_ms: int | None) -> None:
        self.open_blocks.append(block)
        start_ms = self.start_ms_by_id.get(item_id)
        if start_ms is not None and (self.open_start_ms is None or start_ms < self.open_start_ms):
            self.open_start_ms = start_ms
        if completed_ms is not None and (self.open_end_ms is None or completed_ms > self.open_end_ms):
            self.open_end_ms = completed_ms

    def _flush_message(self, last: Any) -> None:
        """Cut the open buffer into AssistantMessage(s) for one generation.

        ``last`` is the SDK breakdown for the generation that produced these
        blocks (None for a safety flush). Emits ONE sub-message per block kind,
        all sharing this generation's ``message_id``.

        Rationale: .claude/notes/agents.md § Why the generation is split into sub-messages
        """
        if not self.open_blocks:
            self.reasoning_placeholders = []
            return
        # Per-generation tokens from the matching tokenUsage `last` delta.
        cached = (getattr(last, "cached_input_tokens", 0) or 0) if last else 0
        raw_input = (getattr(last, "input_tokens", 0) or 0) if last else 0
        total_output = (getattr(last, "output_tokens", 0) or 0) if last else 0
        # OpenAI bills no separate cache-write fee, so cache_creation is 0.
        gen_input = _fresh_input_tokens(raw_input, cached)
        gen_cache_write = 0
        reasoning_tok = (getattr(last, "reasoning_output_tokens", 0) or 0) if last else 0
        # A text-less reasoning block becomes a placeholder when reasoning was
        # billed, and is dropped otherwise.
        if self.reasoning_placeholders:
            if reasoning_tok > 0:
                for blk in self.reasoning_placeholders:
                    blk.thinking = "_Reasoning hidden by OpenAI policy_"
            else:
                for blk in self.reasoning_placeholders:
                    if blk in self.open_blocks:
                        self.open_blocks.remove(blk)
            self.reasoning_placeholders = []
        if not self.open_blocks:
            self.open_start_ms = self.open_end_ms = None
            return

        thinking_blocks = [b for b in self.open_blocks if b.block_type == "thinking"]
        action_blocks = [b for b in self.open_blocks if b.block_type != "thinking"]
        # From the PREVIOUS flush's end, not this generation's first item: the
        # SDK stamps an item with the moment it began EXECUTING, so seeding there
        # discards the model time that produced it.
        mark_ms = self.gen_mark_ms if self.gen_mark_ms is not None else self.open_start_ms
        window_end_ms = self.open_end_ms if self.open_end_ms is not None else self.open_start_ms
        mark = _ms_to_dt(mark_ms)
        completed = _ms_to_dt(window_end_ms)
        # The RAW window, extended to the LAST item's completion — so a
        # generation containing a tool call already CONTAINS its execution, and
        # the collector takes it back out. That is also what makes the sub-message
        # split safe: the two specs SHARE these bounds, so the overlap is
        # subtracted once rather than once per part.
        started, gen_ms = close_window(
            mark=mark,
            now=completed,
            item_start=_ms_to_dt(self.open_start_ms) if self.open_start_ms is not None else None,
        )
        message_id = f"{self.turn_id}-msg-{self.gen_index}"

        # Output split: reasoning portion to the thinking row, the remainder to
        # the action row. With only one kind present, that kind gets all output.
        think_out = reasoning_tok if action_blocks else total_output
        action_out = max(total_output - reasoning_tok, 0) if thinking_blocks else total_output

        # Thinking first. The FIRST carries the gen's input/cache: per-CALL
        # billing figures that must not be split. Generation TIME is a property
        # of the content, so it IS apportioned below.
        specs: list[tuple[list[ContentBlock], int, int]] = []
        if thinking_blocks:
            specs.append((thinking_blocks, think_out, reasoning_tok))
        if action_blocks:
            specs.append((action_blocks, action_out, 0))

        # By OUTPUT-TOKEN share, the last taking the remainder so the parts
        # reconstruct gen_ms to float precision (shares round to 1e-6 ms, so do
        # not assert exact equality on a measured window). With no output anywhere,
        # split evenly. The evalboard's twin weighs by CONTENT SIZE instead, which
        # is deliberate, not an oversight to unify.
        out_total = sum(out_tok for _, out_tok, _ in specs)
        gen_parts: list[float] = []
        assigned = 0.0
        for idx, (_, out_tok, _) in enumerate(specs):
            if idx == len(specs) - 1:
                gen_parts.append(gen_ms - assigned)
            else:
                share = round(gen_ms * (out_tok / out_total if out_total > 0 else 1 / len(specs)), 6)
                gen_parts.append(share)
                assigned += share

        for idx, (blocks, out_tok, reas_tok) in enumerate(specs):
            for i, blk in enumerate(blocks):
                blk.sequence = i
            first = idx == 0
            self.messages.append(
                AssistantMessage(
                    started_at=started,
                    completed_at=completed,
                    generation_duration_ms=gen_parts[idx],
                    content_blocks=blocks,
                    tool_use_ids=[b.tool_use_id for b in blocks if b.block_type == "tool_use" and b.tool_use_id],
                    input_tokens=gen_input if first else 0,
                    output_tokens=out_tok,
                    cache_creation_tokens=gen_cache_write if first else 0,
                    cache_read_tokens=cached if first else 0,
                    reasoning_tokens=reas_tok,
                    model=self._agent._effective_model(),
                    message_id=message_id,
                )
            )
        self.gen_index += 1
        # A message was appended, so the next window starts where this one
        # ended. Both early returns above leave the mark alone on purpose.
        if window_end_ms is not None:
            self.gen_mark_ms = window_end_ms
        self.open_blocks = []
        self.open_start_ms = None
        self.open_end_ms = None

    @property
    def ended_cleanly(self) -> bool:
        """True once the pump broke on purpose (cooperative stop or the turn cap).

        Both are non-crash terminations, so an exception raised while tearing the
        stream down afterwards must not be escalated into a retry.
        """
        return self.stopped_early_hit or self.max_turns_hit

    def max_turns_reached(self) -> bool:
        """True once the model begins API call ``max_turns + 1``, the unit Claude Code's ``--max-turns`` caps.

        Codex closes a call with its tokenUsage event only after that call's tools
        finish, so the calls before the cap run whole.
        """
        return self.max_turns is not None and self.api_calls > self.max_turns

    def _open_api_call(self) -> None:
        self.api_calls += 1
        self.in_api_call = True
        self.call_ran_tools = False

    def dispatch(self, notification: Any) -> bool:
        """Route a notification to its handler. Returns True on ``turn/completed``
        (a valid TurnCompletedNotification) so the pump loop breaks."""
        root = _get_item_root(notification)
        method = notification.method
        log_raw_sdk_event(
            self._agent._log,
            repr_target=notification,
            attr_target=root,
            method=method,
            root_type=getattr(root, "type", None),
        )
        if method == "item/started":
            self.on_item_started(notification)
        elif method == "item/completed":
            self.on_item_completed(notification)
        elif method == "item/agentMessage/delta":
            self.on_agent_message_delta(notification)
        elif method == "thread/tokenUsage/updated":
            self.on_token_usage_updated(notification)
        elif method == "turn/completed":
            return self.on_turn_completed(notification)
        elif method == "error":
            self.on_error(notification)
        return False

    def on_error(self, notification: Any) -> None:
        """Record a provider error; codex retries a stalled stream silently otherwise."""
        err = _provider_error_from(notification.payload)
        self.provider_errors.append(err)
        self._agent._log.warning(
            f"provider error (will_retry={err.will_retry}, kind={err.kind}, "
            + f"http_status={err.http_status}): {err.message}"
        )

    def on_item_started(self, notification: Any) -> None:
        """Emit ToolStartEvent + record the tool_use block for every tool-like item."""
        root = _tool_item_root(notification)
        if root is None:
            return
        # Record the start time for every item kind so flushed messages get real timing.
        item_id = getattr(root, "id", None)
        started_at_ms = getattr(notification.payload, "started_at_ms", None)
        if item_id is not None and started_at_ms is not None:
            self.start_ms_by_id[item_id] = started_at_ms
        root_type = getattr(root, "type", None)
        if root_type == "contextCompaction":
            self.in_context_compaction = True
            self.compaction_usage_seen = False
        if not self.in_api_call and root_type not in _NON_MODEL_ITEM_TYPES:
            self._open_api_call()
        # Any item that isn't transcript content is a tool call (generic capture).
        if root_type is not None and root_type not in _CONTENT_ITEM_TYPES:
            self.call_ran_tools = True
            tool_id = item_id or f"{root_type}_{self.next_sequence}"
            self.seq_by_id[tool_id] = self.next_sequence
            # Recorded on the START telemetry too: close_open_tools publishes
            # this object verbatim for an orphan, and without it an unresolved
            # call cannot be placed on a timeline at all.
            started_at = _ms_to_dt(started_at_ms) if started_at_ms is not None else None
            start_tel = CommandTelemetry(
                tool_name=self._agent._tool_name(root_type),
                tool_id=tool_id,
                timestamp=started_at or datetime.now(),
                execution_started_at=started_at,
                parameters=self._agent._tool_parameters(root, root_type),
                sequence_number=self.next_sequence,
            )
            self.open_tools[tool_id] = start_tel
            self.emit.on_event(ToolStartEvent(task_id=self.task_id, turn_id=self.turn_id, tool=start_tel))
            self.next_sequence += 1
            # is_error is patched at item/completed even after the message is
            # flushed, because the block is held by reference.
            block = ContentBlock(block_type="tool_use", sequence=0, tool_use_id=tool_id)
            self.blocks_by_id[tool_id] = block
            self._record_block(block, tool_id, None)

    def on_item_completed(self, notification: Any) -> None:
        """Emit ToolEndEvent + capture telemetry / sub-agents / transcript blocks."""
        root = _tool_item_root(notification)
        if root is None:
            return
        completed_ms = getattr(notification.payload, "completed_at_ms", None)
        root_type = getattr(root, "type", None)
        if root_type == "contextCompaction":
            self.in_context_compaction = False
        if root_type is not None and root_type not in _CONTENT_ITEM_TYPES:
            tool_id = getattr(root, "id", None) or f"{root_type}_{self.next_sequence}"
            seq = self.seq_by_id.get(tool_id, self.next_sequence)
            # This tool is now resolved — drop it from the orphan set.
            self.open_tools.pop(tool_id, None)

            # `on_item_started` banked the start; passing both in is what lets
            # the builders record real bounds instead of the SDK's frequent 0.
            telemetry, is_error = self._agent._telemetry_for_item(
                root,
                root_type,
                tool_id,
                seq,
                started_ms=self.start_ms_by_id.get(tool_id),
                completed_ms=completed_ms,
            )
            if telemetry:
                self.commands.append(telemetry)
            self.emit.on_event(
                ToolEndEvent(
                    task_id=self.task_id,
                    turn_id=self.turn_id,
                    tool=telemetry
                    or CommandTelemetry(
                        tool_name=self._agent._tool_name(root_type),
                        tool_id=tool_id,
                        timestamp=datetime.now(),
                        sequence_number=seq,
                    ),
                    status=ToolEndStatus.ERROR if is_error else ToolEndStatus.OK,
                )
            )
            # Patch the block recorded at item/started, and extend the still-open
            # message's end time.
            if tool_id in self.blocks_by_id:
                self.blocks_by_id[tool_id].is_error = is_error
            if (
                self.open_blocks
                and completed_ms is not None
                and (self.open_end_ms is None or completed_ms > self.open_end_ms)
            ):
                self.open_end_ms = completed_ms

            # Codex's native multi-agent calls land here as collabAgentToolCall items.
            if root_type == "collabAgentToolCall":
                self._agent._handle_collab_completion(
                    root,
                    tool_id,
                    self.collab_spawn_by_thread,
                    self.spawned_children,
                    self.collab_results,
                )

        elif root_type == "reasoning":
            # OpenAI never returns raw CoT, so a text-less item becomes a
            # placeholder, resolved with its token count at flush.
            reasoning_id = getattr(root, "id", f"reasoning_{self.next_sequence}")
            parts = getattr(root, "content", None) or getattr(root, "summary", None) or []
            text = "\n".join(p for p in parts if p)
            block = ContentBlock(block_type="thinking", sequence=0, thinking=text or None)
            self._record_block(block, reasoning_id, completed_ms)
            if not text:
                self.reasoning_placeholders.append(block)

        elif root_type == "agentMessage":
            # The message is cut at the following tokenUsage event (the
            # generation boundary), not here.
            message_item_id = getattr(root, "id", f"msg_{self.next_sequence}")
            text = getattr(root, "text", "") or ""
            if text:
                self._record_block(
                    ContentBlock(block_type="text", sequence=0, text=text),
                    message_item_id,
                    completed_ms,
                )

    def on_agent_message_delta(self, notification: Any) -> None:
        """Emit TextChunkEvent for streaming assistant text."""
        if notification.payload:
            delta = getattr(notification.payload, "delta", None)
            if delta:
                self.agent_message_chunks.append(delta)
                self.emit.on_event(TextChunkEvent(task_id=self.task_id, turn_id=self.turn_id, text=delta))

    def on_token_usage_updated(self, notification: Any) -> None:
        """Capture generation usage and compaction's context-size estimates.

        Rationale: .claude/notes/agents.md § Codex compaction usage metadata
        """
        usage = getattr(notification.payload, "token_usage", None) if notification.payload else None
        last = getattr(usage, "last", None)
        estimate = (
            self.in_context_compaction
            and self.compaction_usage_seen
            and last is not None
            and all(
                (getattr(last, key, 0) or 0) == 0
                for key in (
                    "input_tokens",
                    "output_tokens",
                    "cached_input_tokens",
                    "cache_write_input_tokens",
                    "reasoning_output_tokens",
                )
            )
        )
        if self.in_context_compaction:
            self.compaction_usage_seen = True
        if not estimate:
            if not self.in_api_call:
                self.api_calls += 1
            self.in_api_call = False
            # Tool results reserve the next model call before its tools can run.
            if self.call_ran_tools:
                self._open_api_call()
        if notification.payload:
            self.latest_token_usage = usage
            self._flush_message(last)

    def on_turn_completed(self, notification: Any) -> bool:
        """Capture the final Turn. Returns True (break the pump) iff the payload is
        a valid TurnCompletedNotification."""
        from openai_codex.generated.v2_all import TurnCompletedNotification

        if isinstance(notification.payload, TurnCompletedNotification):
            self.turn_result = notification.payload.turn
            return True
        return False

    def close_open_tools(self) -> None:
        """Force-close any tool that started but never completed (an orphan) as
        ``unresolved``, so its transcript block keeps a real tool name + count."""
        for start_tel in sorted(self.open_tools.values(), key=lambda t: getattr(t, "sequence_number", 0)):
            start_tel.result_status = "unknown"
            self.emit.on_event(
                ToolEndEvent(
                    task_id=self.task_id,
                    turn_id=self.turn_id,
                    tool=start_tel,
                    status=ToolEndStatus.UNRESOLVED,
                )
            )
        self.open_tools.clear()

    def finalize(self, status: AgentEndStatus, *, crashed: bool = False, crash_reason: str | None = None) -> None:
        """Emit the terminal TurnEnd + AgentEnd and, on a crash, build the partial
        TurnRecord. Idempotent. Reads the COMMITTED finalize inputs (None/"" on a
        crash) so a crashed turn under-reports nothing it didn't actually commit."""
        if self.finalized:
            return
        self.finalized = True

        # On crash/timeout the SDK total stays None, so fall back to the
        # per-generation tokens on the messages — but the thread baseline still
        # has to move past them, or the NEXT turn's delta re-books this one.
        token_usage = self._agent._token_usage_from_sdk(self.sdk_token_usage)
        if token_usage is None:
            token_usage = self._agent._token_usage_from_messages(self.messages)
            self._agent._advance_usage_baseline(token_usage)
        # AFTER the baseline advance: the SDK total covers the parent thread only,
        # so child tokens must not shift the parent's baseline.
        token_usage = self._agent._fold_subagent_tokens(token_usage, self.messages)

        self.emit.on_event(
            TurnEndEvent(
                task_id=self.task_id,
                turn_id=self.turn_id,
                status=TurnEndStatus(status.value),
                tokens=token_usage,
            )
        )

        model_used = getattr(self.result_turn, "model", None) or self._agent.config.model
        usage = token_usage or TokenUsage()
        # Real assistant text arrives as agentMessage deltas; fall back to the raw
        # Turn dump only when nothing streamed.
        agent_output = self.result_text or (
            self._agent._format_turn_result(self.result_turn) if self.result_turn is not None else ""
        )

        self.emit.on_event(
            AgentEndEvent(
                task_id=self.task_id,
                status=status,
                usage=usage,
                iteration=self.iteration,
                user_input=self.user_input,
                agent_output=agent_output,
                model_used=model_used,
                assistant_turn_count=1,
                messages=self.messages,
                num_turns=max(self.api_calls, 1),
                provider_errors=list(self.provider_errors),
                crashed=crashed,
                crash_reason=crash_reason,
                max_turns_exhausted=status is AgentEndStatus.MAX_TURNS_EXHAUSTED,
                duration_seconds=time.monotonic() - self.turn_start_time,
            )
        )

        if crashed:
            self._agent._capture_partial_turn(self.collector)


@AgentRegistry.register(AgentKind.CODEX, CodexAgentConfig)
class CodexAgent(Agent[CodexAgentConfig]):
    """Implementation of the Agent interface for OpenAI Codex using the Codex SDK."""

    # The pump has a between-items guard where `should_stop` runs.
    supports_cooperative_stop: ClassVar[bool] = True

    # `system_prompt` maps to developer_instructions, ON TOP of the base prompt.
    # Rationale: .claude/notes/agents.md § The system_prompt_semantics marker
    system_prompt_semantics: ClassVar[SystemPromptSemantics] = "append"

    def __init__(
        self,
        config: CodexAgentConfig,
        route: ApiRoute | None = None,
        *,
        instance_name: str = "codex",
    ):
        """Initialize the Codex agent.

        Args:
            config: Agent configuration
            route: API routing configuration (unused for Codex, kept for interface compatibility)
            instance_name: Short label used to prefix this instance's log records
        """
        self.config = config
        self.route = route or DirectRoute()
        self.codex_client: Any = None
        self.thread: Any = None
        # Thread-cumulative snapshot as of the END of the last finalized turn:
        # what makes each turn's usage its own delta, not the running total.
        self._thread_usage_baseline = _ThreadTotals()
        self.working_directory: Path | None = None
        self._env_path_prepend: list[str] = []
        self._login_shell_home: Path | None = None
        self._skill_dirs: list[Path] = []
        self._skill_copies: list[Path] = []
        self._skill_parent_dirs: list[Path] = []
        # _state / _iteration / _iteration_was_incremented / pending_turn lifecycle
        # bookkeeping lives on the Agent base class (shared defaults + helpers).
        self._log = PrefixedAdapter(logger, {"prefix": instance_name})
        # Live handle to the in-flight turn, so kill()/kill_sync() can interrupt a
        # stuck one: the watchdog's task.cancel() lands only at an await point,
        # which the to_thread offload is what creates.
        self._active_turn_handle: Any = None

    async def start(
        self,
        working_directory: str,
        *,
        env_path_prepend: list[str] | None = None,
        plugin_tools_dir: str | None = None,
    ) -> None:
        """Initialize and start the Codex agent.

        Args:
            working_directory: Path to the working directory
            env_path_prepend: Absolute directories to prepend to PATH for the
                Codex app-server (typically the resolved
                ``SandboxConfig.mock_path_dirs``), so mock CLIs shadow the
                real ones — same semantics as the Claude agent.
            plugin_tools_dir: Optional plugin tools directory (for skills setup)
        """
        self.working_directory = Path(working_directory)
        self._env_path_prepend = list(env_path_prepend or [])
        self._setup_login_shell_home()
        self._state = AgentState.WORKING
        config_overrides = self._app_server_config_overrides()

        try:
            from openai_codex import Codex, CodexConfig

            config = CodexConfig(env=self._build_codex_env(), config_overrides=config_overrides)

            # Close any prior client FIRST: start() runs through
            # execute_with_retry, so a retried start would otherwise orphan the
            # previous app-server subprocess and its reader threads.
            self._close_client()
            self.codex_client = Codex(config=config)
            self._log.debug("Codex client initialized")

            # Without this the app-server falls back to an existing ChatGPT
            # login, so headless API-key runs (CI) fail to authenticate.
            api_key = os.getenv("CODEX_API_KEY")
            if api_key:
                try:
                    await self._run_async(self.codex_client.login_api_key, api_key)
                except Exception as exc:
                    self._log.warning(
                        "CodexAgent: login_api_key failed — agent will fall back to env-based auth: %s", exc
                    )

            self._collect_skills(plugin_tools_dir)

            # Log permission and tool configuration
            self._log_config_enforcement()

        except ImportError as e:
            raise RuntimeError("Codex SDK not installed. Install with: pip install 'coder-eval[codex]'") from e
        except Exception as e:
            raise RuntimeError(f"Failed to initialize Codex client: {e}") from e

    async def communicate(
        self,
        user_input: str,
        *,
        stream_callback: StreamCallback | None = None,
        timeout: float | None = None,
        max_turns: int | None = None,
        should_stop: Callable[[], bool] | None = None,
    ) -> TurnRecord:
        """Send a message to Codex and receive its response.

        Args:
            user_input: The message/prompt to send
            stream_callback: Optional callback for real-time event streaming
            timeout: Hard wall-clock deadline in seconds
            max_turns: Hard cap on main-thread model API calls, Claude Code's
                unit, enforced in-stream on the same pump boundary as the
                cooperative stop; see docs/agents/HARNESS_PARITY.md.
            should_stop: Cooperative early-stop callback, polled after each
                dispatched notification. When it returns True the pump breaks,
                the in-flight turn is interrupted (best-effort) and the turn
                finalizes cleanly as ``STOPPED_EARLY`` (``crashed=False``).

        Returns:
            TurnRecord containing the complete interaction

        Raises:
            RuntimeError: If agent is not started
            TurnTimeoutError: Timeout elapsed
            AgentCrashError: SDK/CLI failed mid-turn
        """
        if not self.working_directory or not self.codex_client:
            raise RuntimeError("Agent not started. Call start() first.")

        self._install_skills()
        try:
            return await self._communicate_turn(
                user_input,
                stream_callback=stream_callback,
                timeout=timeout,
                max_turns=max_turns,
                should_stop=should_stop,
            )
        finally:
            self._remove_skills()

    async def _communicate_turn(
        self,
        user_input: str,
        *,
        stream_callback: StreamCallback | None,
        timeout: float | None,
        max_turns: int | None,
        should_stop: Callable[[], bool] | None,
    ) -> TurnRecord:
        assert self.config.type is not None, "CodexAgent requires AgentConfig.type to be set before communicate()"

        # Reset the pending slot + bump the iteration counter (shared lifecycle).
        self._begin_turn()

        turn_start_time = time.monotonic()

        # The agent is the SOLE emitter: events fan out to an internal
        # EventCollector and the caller's stream_callback.
        task_id = str(self.config.type)  # str() so a plugin subclass with a non-enum kind also works
        collector = EventCollector()
        emit = CompositeStreamCallback([c for c in (collector, stream_callback) if c is not None])

        # Codex has no per-API-call boundary: one thread.turn() == one turn_id.
        turn_id = f"codex-{self._iteration}"
        # The same commands/messages lists flow through the pump and finalize.
        # `timeout_hit` is written by the watchdog callback (atomic bool).
        state = _CodexTurnState(
            self,
            emit=emit,
            task_id=task_id,
            turn_id=turn_id,
            collector=collector,
            commands=[],
            messages=[],
            user_input=user_input,
            iteration=self._iteration,
            turn_start_time=turn_start_time,
            max_turns=max_turns,
        )

        try:
            emit.on_event(
                AgentStartEvent(
                    task_id=task_id,
                    prompt=user_input,
                    iteration=self._iteration,
                    model=self._effective_model(),
                )
            )

            if self.thread is None:
                thread_kwargs = self._build_thread_options()
                # Add working directory
                if self.working_directory:
                    thread_kwargs["cwd"] = str(self.working_directory)
                self.thread = await self._run_async(self.codex_client.thread_start, **thread_kwargs)
                # A fresh thread counts its cumulative total from zero.
                self._thread_usage_baseline = _ThreadTotals()

            def _on_turn_timeout() -> None:
                state.timeout_hit = True

            with ThreadedWatchdog(
                timeout_seconds=timeout,
                on_timeout=_on_turn_timeout,
                asyncio_task_to_cancel=asyncio.current_task(),
                label=f"Turn timeout ({timeout:g}s)" if timeout else "turn_timeout",
            ):
                self._log.debug("Starting Codex turn...")
                emit.on_event(TurnStartEvent(task_id=task_id, turn_id=turn_id, model=self._effective_model()))

                try:
                    # Committed only on a CLEAN return; a crash skips this, so
                    # finalize reads the defaults and falls back to the messages.
                    state.result_turn, state.sdk_token_usage, state.result_text = await self._run_turn_with_streaming(
                        state, should_stop
                    )
                except asyncio.CancelledError:
                    if state.timeout_hit:
                        self._finalize_and_raise_timeout(state.finalize, timeout or 0)
                    raise
                except Exception as e:
                    if state.timeout_hit:
                        self._finalize_and_raise_timeout(state.finalize, timeout or 0, cause=e)
                    if state.ended_cleanly:
                        # Already stopped on purpose — do not escalate.
                        # Rationale: .claude/notes/agents.md § Why a post-stop exception is not a crash
                        self._log.warning("Ignoring post-stop exception; finalizing cleanly: %s", e)
                    else:
                        self._finalize_and_raise_crash(
                            state.finalize, truncate_crash_message(f"Codex turn failed: {e!s}"), cause=e
                        )

            if state.timeout_hit:
                # Watchdog fired but the pump finished before the cancel landed.
                # Routed through the shared kernel so this path sets _state=ERROR
                # like every other timeout path.
                assert timeout is not None
                self._finalize_and_raise_timeout(state.finalize, timeout)
            failed_reason = None if state.ended_cleanly else _failed_turn_reason(state.result_turn)
            if failed_reason is not None:
                # Codex gave up on the turn (a provider error it would not retry),
                # so the agent never finished: crash, never score it.
                # Rationale: .claude/notes/agents.md § Why a clean exit can still be a crash
                kind, status = _codex_error_kind(getattr(state.result_turn, "error", None))
                self._finalize_and_raise_crash(
                    state.finalize,
                    failed_reason,
                    category=provider_error_category(code=kind, status_code=status),
                )
        except (AgentCrashError, TurnTimeoutError):
            # Already funneled through finalize by the inner handlers.
            raise
        except asyncio.CancelledError:
            # External, or during thread_start before the watchdog block. Close
            # the AgentStart so the event tree stays balanced; finalize is
            # idempotent, so the timeout case is a no-op here.
            if not state.finalized:
                self._finalize_external_cancel(state.finalize)
            raise
        except Exception as e:
            # Failures OUTSIDE the inner turn block, notably thread_start. Without
            # this they escape bare: the orchestrator never drains pending_turn
            # and _iteration stays incremented.
            if state.ended_cleanly and not state.timeout_hit:
                # Same retry-poisoning guard as the inner handler.
                self._log.warning("Ignoring post-stop exception; finalizing cleanly: %s", e)
            else:
                self._finalize_and_raise_crash(
                    state.finalize, truncate_crash_message(f"Codex turn failed: {e!s}"), cause=e
                )

        self._state = AgentState.WORKING
        self._end_turn_ok()

        # Precedence: timeout (raised above) > stopped_early > max_turns > done.
        # Rationale: .claude/notes/agents.md § Shared turn lifecycle
        if state.stopped_early_hit:
            status = AgentEndStatus.STOPPED_EARLY
        elif state.max_turns_hit:
            status = AgentEndStatus.MAX_TURNS_EXHAUSTED
        else:
            status = AgentEndStatus.COMPLETED
        state.finalize(status, crashed=False, crash_reason=None)
        return collector.build_turn_record()

    async def stop(self) -> None:
        """Stop the agent and tear down the Codex SDK session.

        ``Codex(config=...)`` eagerly spawns an app-server subprocess plus reader
        threads, so close before nulling the reference or a batch run leaks one
        set per task.
        """
        self._close_client()
        self.thread = None
        self._thread_usage_baseline = _ThreadTotals()
        self._active_turn_handle = None
        self._cleanup_login_shell_home()
        self._remove_skills()
        self._mark_stopped()

    async def kill(self) -> None:
        """Force-terminate the agent: interrupt any in-flight turn, then tear down."""
        self._interrupt_active_turn()
        await self.stop()

    def kill_sync(self) -> None:
        """Synchronous abort for the watchdog thread (cannot await coroutines).

        Best-effort: interrupt the in-flight turn so the blocked stream iteration
        unblocks, then close the client. Idempotent.
        """
        self._interrupt_active_turn()
        self._close_client()
        self._cleanup_login_shell_home()
        self._remove_skills()

    def _interrupt_active_turn(self) -> None:
        """Interrupt the in-flight Codex turn, if any (best-effort, idempotent)."""
        handle = self._active_turn_handle
        if handle is None:
            return
        with contextlib.suppress(Exception):
            handle.interrupt()

    def _close_client(self) -> None:
        """Close the Codex SDK client (best-effort), reaping its subprocess/threads."""
        client = self.codex_client
        self.codex_client = None
        if client is None:
            return
        with contextlib.suppress(Exception):
            client.close()

    def get_environment_info(self) -> dict[str, Any]:
        """Record the resolved Codex routing so runs are auditable/comparable.

        The routing keys are added only under a custom endpoint, where the model is
        an operator-chosen alias (a deployment name on Azure) and two operators'
        ``gpt-5-codex`` deployments are otherwise indistinguishable in run
        artifacts. The HOST, not the full URL, is recorded, so an embedded
        credential cannot leak; the API key is never recorded.
        """
        info: dict[str, Any] = dict(super().get_environment_info())
        base_url = self._resolve_base_url()
        if not base_url:
            return info
        return {
            **info,
            "codex_base_url_host": urlparse(base_url).hostname or "",
            "codex_wire_api": _CODEX_WIRE_API,
            "codex_api_version": self._resolve_api_version() or "",
            "codex_model_is_deployment": True,
        }

    def _collect_skills(self, plugin_tools_dir: str | None) -> None:
        """Resolve the skill dirs that :meth:`_install_skills` copies in for each turn.

        A source may hold skill dirs directly or be a plugin root whose skills live
        one level deeper; both layouts are scanned, and the first source to provide
        a skill name wins.

        Rationale: .claude/notes/agents.md § Skills, per harness
        """
        self._skill_dirs = []

        skills_sources: list[Path] = []

        # Collect skills directories from config.plugins
        if self.config.plugins:
            for plugin in self.config.plugins:
                if isinstance(plugin, dict) and plugin.get("type") == "local":
                    path_str = plugin.get("path")
                    if path_str:
                        # Expand environment variables in path
                        expanded_path = expand_env_vars(path_str)
                        plugin_path = Path(expanded_path)
                        if plugin_path.exists() and plugin_path.is_dir():
                            skills_sources.append(plugin_path)
                            self._log.debug(f"Found skills from plugin: {plugin_path}")
                        else:
                            # Loud: an unresolved env var or missing dir drops the
                            # skills silently, so the agent runs blind.
                            hint = "env var likely unset" if "$" in expanded_path else "path does not exist"
                            self._log.warning(
                                f"Plugin skills path did not resolve: {path_str!r} "
                                + f"→ {expanded_path!r} ({hint}); no skills taken from it"
                            )

        # Also check plugin_tools_dir parameter
        if plugin_tools_dir:
            plugin_path = Path(plugin_tools_dir)
            if plugin_path.exists() and plugin_path.is_dir():
                skills_sources.append(plugin_path)
                self._log.debug(f"Found skills from plugin_tools_dir: {plugin_path}")

        if not skills_sources:
            return

        try:
            for skills_source in skills_sources:
                scan_dirs = [skills_source]
                nested = skills_source / "skills"
                if nested.is_dir():
                    scan_dirs.append(nested)
                for scan_dir in scan_dirs:
                    for skill_dir in scan_dir.iterdir():
                        if not (skill_dir.is_dir() and (skill_dir / "SKILL.md").exists()):
                            continue
                        if all(d.name != skill_dir.name for d in self._skill_dirs):
                            self._skill_dirs.append(skill_dir)
        except OSError as e:
            self._log.warning(f"Failed to scan skills: {e}")

        if self._skill_dirs:
            self._log.debug(f"Found {len(self._skill_dirs)} skill(s): {[d.name for d in self._skill_dirs]}")
        else:
            # Sources existed but held no SKILL.md, so codex runs with no
            # skill context at all.
            self._log.warning(
                f"0 skills found in {len(skills_sources)} plugin source(s): "
                + f"{[str(s) for s in skills_sources]}; "
                + "check the plugin path points at a skills repo root"
            )

    def _install_skills(self) -> None:
        """Copy the collected skills into ``.agents/skills/``, where Codex auto-discovers them.

        Real copies, not symlinks. Codex resolves a symlinked skill to its source,
        finds the plugin manifest there and lists it as ``<plugin>:<skill>``, which
        models turn into a nonexistent ``<plugin>/<skill>/`` path; ``rg --files`` and
        ``find`` then skip the symlinks, so the search that follows finds nothing. A
        skill dir already in the workspace is left alone and never removed.

        Rationale: .claude/notes/agents.md § Skills, per harness
        """
        if not (self.working_directory and self._skill_dirs):
            return
        agents_skills_dir = self.working_directory / ".agents" / "skills"
        try:
            for parent in (agents_skills_dir.parent, agents_skills_dir):
                if not parent.exists():
                    parent.mkdir()
                    self._skill_parent_dirs.append(parent)
            for skill_dir in self._skill_dirs:
                target = agents_skills_dir / skill_dir.name
                if target.exists() or target.is_symlink():
                    continue
                self._skill_copies.append(target)
                shutil.copytree(skill_dir, target, symlinks=True)
            self._log.debug(f"Copied {len(self._skill_copies)} skill(s) into {agents_skills_dir}")
        except Exception as e:
            self._log.warning(f"Failed to set up skills: {e}")

    def _remove_skills(self) -> None:
        """Remove what :meth:`_install_skills` created (best-effort, idempotent).

        Runs at the end of every turn, so criteria and run artifacts see the workspace
        the agent left, not the skill copies.
        """
        copies, self._skill_copies = self._skill_copies, []
        parents, self._skill_parent_dirs = self._skill_parent_dirs, []
        for copy in copies:
            shutil.rmtree(copy, ignore_errors=True)
        for parent in reversed(parents):
            with contextlib.suppress(OSError):
                parent.rmdir()

    @staticmethod
    def _resolve_base_url() -> str | None:
        """Custom Codex endpoint base URL from CODEX_BASE_URL, or None."""
        return os.getenv("CODEX_BASE_URL") or None

    @staticmethod
    def _resolve_api_version() -> str | None:
        """Azure OpenAI ``api-version`` from CODEX_API_VERSION, or None.

        Azure's Responses endpoint requires it on every request, injected as the
        provider's ``query_params``. Other endpoints leave it unset.
        """
        return os.getenv("CODEX_API_VERSION") or None

    @staticmethod
    def _custom_provider() -> dict[str, _TomlValue] | None:
        """The CODEX_BASE_URL model provider definition, or None on the default endpoint.

        The binary has no base-URL env var, so the provider is defined in config and
        selected by id; ``env_key`` names the key's variable, so the key itself never
        appears here. On Azure, CODEX_API_VERSION adds the required ``api-version`` query
        param and CODEX_MODEL is the deployment name.
        """
        base_url = CodexAgent._resolve_base_url()
        if not base_url:
            return None
        provider: dict[str, _TomlValue] = {
            "name": "Custom",
            "base_url": base_url,
            "env_key": "CODEX_API_KEY",
            "wire_api": _CODEX_WIRE_API,
        }
        api_version = CodexAgent._resolve_api_version()
        if api_version:
            provider["query_params"] = {"api-version": api_version}
        return provider

    def _effective_model(self) -> str | None:
        """Resolve the model: task/CLI ``agent.model`` wins, else CODEX_MODEL.

        Mirrors the Claude agent's precedence, with CODEX_MODEL as the fallback.
        """
        return self.config.model or settings.codex_model

    def _build_codex_env(self) -> dict[str, str] | None:
        """Build the environment passed to the Codex app-server.

        Carries ``CODEX_API_KEY`` and, when the sandbox resolved mock dirs, a PATH
        with those prepended.

        The SDK merges this PARTIAL dict over ``os.environ`` (normalizing the PATH
        key case-insensitively), so a full PATH value here safely replaces the
        inherited one.
        """
        env: dict[str, str] = {}
        api_key = os.getenv("CODEX_API_KEY")
        if api_key:
            env["CODEX_API_KEY"] = api_key
            self._log.debug("CODEX_API_KEY configured")
        if self._env_path_prepend:
            path_key = next((k for k in os.environ if k.upper() == "PATH"), "PATH")
            env[path_key] = os.pathsep.join([*self._env_path_prepend, os.environ.get(path_key, "")])
            self._log.debug(f"PATH prepend: {os.pathsep.join(self._env_path_prepend)}")
        if self._login_shell_home is not None:
            # Login shells point at the generated profile dir while codex state
            # stays pinned to its real location. HOME steers bash/sh; ZDOTDIR
            # steers zsh, which ignores HOME for dotfile selection when set.
            env["HOME"] = str(self._login_shell_home)
            env["ZDOTDIR"] = str(self._login_shell_home)
            # The binary hard-errors on an explicitly set CODEX_HOME that does
            # not exist, and a host that auths via CODEX_API_KEY never ran
            # `codex login`. Create it before pinning.
            codex_home = self._codex_home()
            codex_home.mkdir(parents=True, exist_ok=True)
            env["CODEX_HOME"] = str(codex_home)
        return env if env else None

    def _app_server_config_overrides(self) -> tuple[str, ...]:
        """``--config`` overrides that select the custom provider on the app-server itself.

        The definition is the one the thread options carry; empty on the default endpoint.

        Raises:
            AgentConfigError: CODEX_BASE_URL does not parse or embeds a credential.

        Rationale: .claude/notes/agents.md § Codex custom provider on the app-server
        """
        provider = self._custom_provider()
        if provider is None:
            return ()
        _require_credential_free_base_url(str(provider["base_url"]))
        return (
            f"model_provider={_toml_inline(_CUSTOM_PROVIDER_ID)}",
            f"model_providers.{_CUSTOM_PROVIDER_ID}={_toml_inline(provider)}",
        )

    @staticmethod
    def _login_shell_profiles_supported() -> bool:
        """Whether to generate login-shell profile shims (POSIX shells only)."""
        return os.name == "posix"

    def _setup_login_shell_home(self) -> None:
        """Create a per-task HOME whose profiles restore the mock PATH prepend.

        Codex issues every shell command through a LOGIN shell, which re-sources
        the system profile chain and unconditionally RESETS PATH — silently
        dropping the mock-CLI prepend, so bare commands resolve to the REAL CLIs
        (real-tenant contamination). The per-user dotfiles are sourced AFTER that
        chain, so a generated per-task HOME gets the last word.

        Per-task rather than the user's real dotfiles, so parallel tasks with
        different mocks cannot collide. No-op without mock dirs or on non-POSIX
        hosts, where no profile chain resets PATH.

        **Known residual gap:** a NESTED bash/sh login shell inside a command
        re-reads the real profiles and loses the prepend again. Nested zsh keeps
        it, because ZDOTDIR stays exported.

        Rationale: .claude/notes/agents.md § Codex login-shell PATH restoration
        """
        self._cleanup_login_shell_home()
        if not (self._env_path_prepend and self._login_shell_profiles_supported()):
            return
        original_home = os.environ.get("HOME", "")
        # The user's REAL zsh dotfile dir: their own ZDOTDIR, else their home.
        original_zdotdir = os.environ.get("ZDOTDIR", "") or original_home
        # Executed only under a POSIX shell, so ':' regardless of the host.
        quoted_prepend = shlex.quote(":".join(self._env_path_prepend))
        export_line = f'export PATH={quoted_prepend}:"$PATH"'
        # Tracked BEFORE writing, so a failed write cannot orphan it.
        home = Path(tempfile.mkdtemp(prefix="coder-eval-codex-home-"))
        self._login_shell_home = home
        try:
            for name in _LOGIN_PROFILE_NAMES:
                content = self._login_profile_content(
                    name,
                    original_home,
                    export_line,
                    original_zdotdir=original_zdotdir,
                    generated_home=str(home),
                )
                # LF-only no matter which host builds it, or bash sees a literal
                # carriage return at end of line.
                (home / name).write_text(content, encoding="utf-8", newline="\n")
        except Exception:
            self._cleanup_login_shell_home()
            raise
        self._log.debug(f"Login-shell mock-PATH home: {home}")

    @staticmethod
    def _login_profile_content(
        profile_name: str,
        original_home: str,
        export_line: str,
        *,
        original_zdotdir: str = "",
        generated_home: str = "",
    ) -> str:
        """One generated profile: restore the ORIGINAL ``$HOME``, source the
        user's own counterpart, then re-prepend the mock dirs.

        The env HOME pointing at the generated dir exists ONLY so bash selects this
        file; exporting the original back on the first line keeps every ``$HOME``
        consumer on the real home.

        ``.bash_profile`` mimics bash's first-found chain; the ``.profile`` twin
        sources only ``.profile``, since the bash-specific files may contain
        bashisms a POSIX shell would choke on. The zsh files each source their
        EXACT counterpart, because zsh reads ALL of its startup files rather than a
        first-found chain, and ``.zshenv`` re-pins ZDOTDIR after sourcing in case
        the user's own redefined it. Each zsh file re-prepends: /etc/zprofile
        resets PATH between ``.zshenv`` and ``.zprofile``, and a duplicate PATH
        entry is harmless where a lost prepend is contamination.

        Rationale: .claude/notes/agents.md § Codex login-shell PATH restoration
        """
        lines = [
            "# Generated by coder_eval (CodexAgent): the system profile chain resets",
            "# PATH in login shells, dropping the mock-CLI prepend - this restores it.",
        ]
        if original_home:
            orig = shlex.quote(original_home)
            lines.append(f"export HOME={orig}")
        if profile_name in _ZSH_PROFILE_NAMES:
            if original_zdotdir:
                origz = shlex.quote(original_zdotdir)
                lines += [
                    f"if [ -r {origz}/{profile_name} ]; then . {origz}/{profile_name}",
                    "fi",
                ]
            if profile_name == ".zshenv" and generated_home:
                lines.append(f"export ZDOTDIR={shlex.quote(generated_home)}")
        elif original_home:
            orig = shlex.quote(original_home)
            if profile_name == ".bash_profile":
                lines += [
                    f"if [ -r {orig}/.bash_profile ]; then . {orig}/.bash_profile",
                    f"elif [ -r {orig}/.bash_login ]; then . {orig}/.bash_login",
                    f"elif [ -r {orig}/.profile ]; then . {orig}/.profile",
                    "fi",
                ]
            else:
                lines += [
                    f"if [ -r {orig}/.profile ]; then . {orig}/.profile",
                    "fi",
                ]
        lines.append(export_line)
        return "\n".join(lines) + "\n"

    def _cleanup_login_shell_home(self) -> None:
        """Remove the generated per-task HOME (best-effort, idempotent)."""
        home, self._login_shell_home = self._login_shell_home, None
        if home is None:
            return
        shutil.rmtree(home, ignore_errors=True)

    def _build_thread_options(self) -> dict[str, Any]:
        """Build thread_start options from agent config.

        Rationale: .claude/notes/agents.md § Codex runs full-access on every permission mode
        """
        from openai_codex.api import ApprovalMode, Sandbox  # pyright: ignore[reportPrivateImportUsage]
        from openai_codex.generated.v2_all import WebSearchMode

        options: dict[str, Any] = {}

        # Pin the model, or Codex picks its default and two runs silently differ.
        effective_model = self._effective_model()
        if effective_model:
            options["model"] = effective_model
            self._log.debug(f"Codex model pinned to {effective_model}")

        # ON TOP of Codex's base prompt, matching the append-only contract of the
        # shared config field. `base_instructions` (full replacement) is
        # deliberately not exposed.
        if self.config.system_prompt is not None:
            options["developer_instructions"] = self.config.system_prompt

        permission_mode = self.config.permission_mode.value
        approval_mode_str = _CODEX_APPROVAL_MODE

        # ALWAYS full-access: permission_mode does NOT confine Codex. The docker
        # driver is the only OS-level write boundary; the tempdir/host driver is a
        # working directory, not a confinement boundary, so adversarial or
        # untrusted evals belong on docker. _log_config_enforcement says so.
        # Rationale: .claude/notes/agents.md § Codex runs full-access on every permission mode
        options["sandbox"] = Sandbox.full_access
        options["approval_mode"] = ApprovalMode(approval_mode_str)

        # For logging, use the enum names (which use underscores)
        sandbox_name = options["sandbox"].name
        approval_name = options["approval_mode"].name

        self._log.debug(f"Permission mode {permission_mode} → sandbox={sandbox_name}, approval_mode={approval_name}")

        # Build config dict for tool enforcement
        tool_config: dict[str, Any] = {}

        if self.config.allowed_tools:
            enabled_tools = [_CLAUDE_TO_CODEX_TOOL_MAP.get(tool, tool) for tool in self.config.allowed_tools]
            tool_config["enabled_tools"] = enabled_tools
            normalized = ", ".join(enabled_tools)
            self._log.debug(f"Allowed tools (normalized): {normalized}")

        # Codex's one web tool both searches and opens pages: allowing either canonical web tool keeps it
        # on, and denying either turns it off.
        config = self.config
        web_allowed = config.permits_tool("WebSearch", "web_search") or config.permits_tool("WebFetch")
        if not web_allowed or config.denies_tool("WebSearch", "web_search") or config.denies_tool("WebFetch"):
            tool_config["web_search"] = WebSearchMode.disabled.value
            self._log.debug("WebSearch / WebFetch not permitted: Codex web_search disabled")

        if self.config.disallowed_tools:
            disabled_tools = [_CLAUDE_TO_CODEX_TOOL_MAP.get(tool, tool) for tool in self.config.disallowed_tools]
            tool_config["disabled_tools"] = disabled_tools
            normalized = ", ".join(disabled_tools)
            self._log.warning(
                f"disallowed_tools ({normalized}) is passed to Codex but NOT enforced by the SDK, except that a "
                + "denied WebSearch turns off web_search; do not rely on it as a security boundary."
            )

        provider = self._custom_provider()
        if provider is not None:
            options["model_provider"] = _CUSTOM_PROVIDER_ID
            if not effective_model:
                self._log.warning(
                    "CODEX_BASE_URL is set but no model resolved (agent.model / CODEX_MODEL) "
                    + "— the provider may reject the request."
                )
            tool_config["model_providers"] = {_CUSTOM_PROVIDER_ID: provider}
            host = urlparse(str(provider["base_url"])).hostname or "(unknown)"
            api_version_state = "set" if "query_params" in provider else "unset"
            self._log.debug(f"Codex routed via custom provider (host={host}, api_version={api_version_state})")

        if self.config.context_window is not None:
            # Codex then auto-compacts at 90% of this window.
            tool_config["model_context_window"] = self.config.context_window

        if self.config.tool_output_token_limit is not None:
            tool_config["tool_output_token_limit"] = self.config.tool_output_token_limit

        if tool_config:
            options["config"] = tool_config

        return options

    def _build_turn_options(self) -> dict[str, Any]:
        """Build ``thread.turn`` options from agent config: the reasoning effort, when one is set."""
        effort = self.config.sdk_options.get("effort")
        if effort is None:
            return {}
        from openai_codex.api import ReasoningEffort  # pyright: ignore[reportPrivateImportUsage]

        return {"effort": ReasoningEffort(effort)}

    def _log_config_enforcement(self) -> None:
        """Log configuration settings."""
        if self.config.allowed_tools:
            self._log.debug(f"Allowed tools: {', '.join(self.config.allowed_tools)}")

        if self.config.disallowed_tools:
            self._log.debug(f"Disallowed tools: {', '.join(self.config.disallowed_tools)}")

        self._log.debug(f"Permission mode: {self.config.permission_mode.value}")
        limit = self.config.tool_output_token_limit
        if limit is not None and limit > _EXEC_OUTPUT_TOKEN_CEILING:
            self._log.warning(
                f"tool_output_token_limit {limit} is above {_EXEC_OUTPUT_TOKEN_CEILING}: Codex still caps "
                + f"command output at {_EXEC_OUTPUT_TOKEN_CEILING} tokens unless the model asks for more in "
                + "the call; the value applies in full to MCP and other tool outputs."
            )
        # Fires for EVERY mode, not just bypassPermissions, so operators are not
        # misled that plan/acceptEdits/default confine Codex — none of them do.
        self._log.warning(
            "[SECURITY] Codex runs full-access on every permission_mode "
            + f"(configured: {self.config.permission_mode.value}); permission_mode does not confine it. "
            + "OS-level isolation of untrusted code is the docker driver's job — use it for "
            + "adversarial or untrusted evals; the tempdir/host driver is not a confinement boundary."
        )

    def _format_turn_result(self, turn_result: Any) -> str:
        """Format a Codex Turn to a readable string — fallback when no text streamed.

        The Turn payload has no ``final_response`` field, so this only fires when
        streaming produced nothing, dumping the raw Turn for debugging.
        """
        try:
            result_dict = turn_result.model_dump() if hasattr(turn_result, "model_dump") else vars(turn_result)
            return json.dumps(result_dict, indent=2, default=str)
        except Exception as e:
            self._log.warning(f"Failed to format turn result: {e}")
            return str(turn_result)

    async def _run_turn_with_streaming(
        self, state: _CodexTurnState, should_stop: Callable[[], bool] | None = None
    ) -> tuple[Any, Any, str]:
        """Drive ``turn.stream()`` through the per-turn state, emitting the standard
        event protocol; returns ``(turn_result, latest_token_usage, agent_text)``.

        ``communicate()`` owns the TurnStart/TurnEnd/AgentEnd boundaries; this
        drives the inner pump. ``state`` is mutated IN PLACE, so a mid-turn crash
        keeps the partial.

        ``should_stop`` runs AFTER ``state.dispatch`` (the emission the watcher
        latches on) and BEFORE the next notification is pulled.
        """
        # Starts the turn without blocking, and opens the event stream.
        turn_handle = await self._run_async(self.thread.turn, state.user_input, **self._build_turn_options())
        self._active_turn_handle = turn_handle
        stream = await self._run_async(turn_handle.stream)

        stream_iter = iter(stream)
        try:
            while True:
                # Offloaded so the event loop stays free (parallel agents do not
                # serialize) and the watchdog's task.cancel() can land here.
                notification: Any = await asyncio.to_thread(next, stream_iter, _STREAM_DONE)
                if notification is _STREAM_DONE:
                    break
                if state.dispatch(notification):  # True on a valid turn/completed
                    break
                if should_stop is not None and should_stop():
                    state.stopped_early_hit = True
                    self._log.debug("Cooperative stop requested; ending notification pump at this boundary")
                    self._interrupt_active_turn()  # best-effort; stops server-side spend
                    break
                # The cap shares this boundary: the notification that reached it is
                # dispatched whole, the next is never pulled. After the cooperative
                # stop, so an armed early-stop wins a tie.
                if state.max_turns_reached():
                    state.max_turns_hit = True
                    self._log.debug("max_turns (%s API calls) reached; ending notification pump", state.max_turns)
                    self._interrupt_active_turn()  # best-effort; stops server-side spend
                    break
        finally:
            self._active_turn_handle = None
            # Close orphan tools, flush trailing blocks no tokenUsage event
            # closed, then close the stream. Runs on EVERY exit path.
            state.close_open_tools()
            state._flush_message(None)
            with contextlib.suppress(Exception):
                await self._run_async(stream.close)

        if state.turn_result is None and not state.ended_cleanly:
            raise RuntimeError("Turn did not complete (no turn/completed notification received)")

        # If streaming surfaced no transcript, rebuild it from the terminal
        # Turn's ordered item list.
        if not state.messages:
            state.messages.extend(self._messages_from_items(getattr(state.turn_result, "items", None), state.turn_id))

        # RUNS on a turn-cap stop, because recovery is also the only writer of the
        # `parent_tool_use_id`-tagged messages `_fold_subagent_tokens` sums — so
        # skipping it drops the child threads' spend from the run's cost entirely.
        # Still SKIPPED on a cooperative stop: an armed gate has already decided
        # the run, and children may have no rollout yet.
        # Rationale: .claude/notes/agents.md § Codex rollout rebuild
        if state.spawned_children and not state.stopped_early_hit:
            await self._recover_subagent_tool_calls(
                state.spawned_children,
                state.collab_results,
                state.messages,
                state.commands,
                state.emit,
                state.task_id,
                state.turn_id,
            )

        return state.turn_result, state.latest_token_usage, "".join(state.agent_message_chunks)

    def _messages_from_items(self, items: Any, turn_id: str) -> list[AssistantMessage]:
        """Rebuild the assistant transcript from a Turn's ``items`` list (fallback).

        Same item->block mapping as the streaming path, but Turn items carry no
        per-item timestamps, so there is no window to measure: the bounds fall back
        to now() and ``generation_duration_ms`` is None, never 0.0 (CE058).
        """
        if not items:
            return []

        rebuilt: list[AssistantMessage] = []
        open_blocks: list[ContentBlock] = []

        def _flush() -> None:
            nonlocal open_blocks
            if not open_blocks:
                return
            for i, blk in enumerate(open_blocks):
                blk.sequence = i
            now = datetime.now()
            rebuilt.append(
                AssistantMessage(
                    started_at=now,
                    completed_at=now,
                    generation_duration_ms=None,
                    content_blocks=open_blocks,
                    tool_use_ids=[b.tool_use_id for b in open_blocks if b.block_type == "tool_use" and b.tool_use_id],
                    model=self._effective_model(),
                    message_id=f"{turn_id}-msg-{len(rebuilt)}",
                )
            )
            open_blocks = []

        for item in items:
            root = getattr(item, "root", item)
            root_type = getattr(root, "type", None)
            item_id = getattr(root, "id", "")
            if root_type is not None and root_type not in _CONTENT_ITEM_TYPES:
                # Any tool-like item, mirroring the streaming path's broad capture.
                status = _status_value(getattr(root, "status", "completed"))
                exit_code = getattr(root, "exit_code", None)
                is_error = (
                    status in _FILE_CHANGE_FAILURE_STATUSES
                    or (exit_code is not None and exit_code != 0)
                    or bool(getattr(root, "error", None))
                    or getattr(root, "success", None) is False
                )
                open_blocks.append(
                    ContentBlock(block_type="tool_use", sequence=0, tool_use_id=item_id, is_error=is_error)
                )
            elif root_type == "reasoning":
                parts = getattr(root, "content", None) or getattr(root, "summary", None) or []
                text = "\n".join(p for p in parts if p)
                if text:
                    open_blocks.append(ContentBlock(block_type="thinking", sequence=0, thinking=text))
            elif root_type == "agentMessage":
                text = getattr(root, "text", "") or ""
                if text:
                    open_blocks.append(ContentBlock(block_type="text", sequence=0, text=text))
                _flush()

        _flush()
        return rebuilt

    @staticmethod
    def _tool_name(root_type: str | None) -> str:
        """Friendly tool label for a Codex item type (falls back to the raw type)."""
        return _TOOL_ITEM_NAMES.get(root_type or "", root_type or "Tool")

    def _tool_parameters(self, root: Any, root_type: str | None) -> dict[str, Any]:
        """Best-effort ToolStartEvent parameters for any Codex tool item.

        Per-kind for the items we understand; an empty dict for an unknown kind,
        which is still emitted, just without parameters.
        """
        if root_type == "commandExecution":
            return {"command": getattr(root, "command", "")}
        if root_type == "fileChange":
            changes = getattr(root, "changes", None) or []
            path = str(changes[0].path) if changes and hasattr(changes[0], "path") else "?"
            return {"path": path}
        if root_type == "collabAgentToolCall":
            params: dict[str, Any] = {"operation": _status_value(getattr(root, "tool", ""))}
            if model := getattr(root, "model", None):
                params["model"] = model
            if prompt := getattr(root, "prompt", None):
                params["prompt"] = prompt
            if agent_path := getattr(root, "agent_path", None):
                params["agent_path"] = str(agent_path)
            return params
        if root_type in ("mcpToolCall", "dynamicToolCall"):
            params = {"tool": getattr(root, "tool", "")}
            if server := (getattr(root, "server", None) or getattr(root, "namespace", None)):
                params["server"] = server
            args = getattr(root, "arguments", None)
            if args is not None:
                params["arguments"] = args
            return params
        if root_type == "webSearch":
            return {"query": getattr(root, "query", "")}
        if root_type == "imageView":
            return {"path": str(getattr(root, "path", ""))}
        if root_type == "imageGeneration":
            return {"prompt": getattr(root, "revised_prompt", None) or ""}
        return {}

    def _telemetry_for_item(
        self,
        root: Any,
        root_type: str | None,
        tool_id: str,
        seq: int,
        *,
        started_ms: int | None = None,
        completed_ms: int | None = None,
    ) -> tuple[CommandTelemetry | None, bool]:
        """Build (telemetry, is_error) for a completed tool item.

        commandExecution/fileChange keep their rich extractors; every other kind
        routes through the generic builder so it still produces countable
        telemetry. The SDK's millisecond stamps arrive as ARGUMENTS rather than
        being read back out of the reducer, so each builder stays pure.
        """
        if root_type == "commandExecution":
            exit_code = getattr(root, "exit_code", None)
            return self._extract_command_telemetry(root, seq, started_ms, completed_ms), exit_code != 0
        if root_type == "fileChange":
            changes = getattr(root, "changes", []) or []
            status_str = _status_value(getattr(root, "status", "completed"))
            failed = status_str in _FILE_CHANGE_FAILURE_STATUSES
            return (
                self._extract_file_change_telemetry(tool_id, changes, status_str, seq, started_ms, completed_ms),
                failed,
            )
        return self._extract_generic_telemetry(root, root_type, tool_id, seq, started_ms, completed_ms)

    def _extract_generic_telemetry(
        self,
        root: Any,
        root_type: str | None,
        tool_id: str,
        seq: int,
        started_ms: int | None = None,
        completed_ms: int | None = None,
    ) -> tuple[CommandTelemetry | None, bool]:
        """CommandTelemetry for any tool item without a dedicated extractor.

        Reads status / duration / error generically, so MCP calls, web searches,
        collab-agent spawns and future kinds all render and count uniformly.
        """
        try:
            status_str = _status_value(getattr(root, "status", "") or "")
            err = getattr(root, "error", None)
            success = getattr(root, "success", None)
            is_error = bool(err) or success is False or status_str in _FILE_CHANGE_FAILURE_STATUSES
            timing = _item_timing(started_ms, completed_ms, getattr(root, "duration_ms", None))
            return (
                CommandTelemetry(
                    tool_name=self._tool_name(root_type),
                    tool_id=tool_id,
                    timestamp=timing.timestamp,
                    execution_started_at=timing.execution_started_at,
                    execution_completed_at=timing.execution_completed_at,
                    duration_ms=timing.duration_ms,
                    parameters=self._tool_parameters(root, root_type),
                    result_status="error" if is_error else ("success" if status_str else "unknown"),
                    result_summary=self._summarize_tool_item(root, root_type),
                    error_message=str(err) if err else None,
                    sequence_number=seq,
                ),
                is_error,
            )
        except Exception as e:
            self._log.debug(f"Failed to extract generic tool telemetry ({root_type}): {e}")
            return None, False

    @staticmethod
    def _summarize_tool_item(root: Any, root_type: str | None) -> str:
        """One-line human summary of a generic tool item for telemetry."""
        if root_type == "collabAgentToolCall":
            op = _status_value(getattr(root, "tool", ""))
            states = getattr(root, "agents_states", None) or {}
            messages = [s.message for s in states.values() if getattr(s, "message", None)]
            return f"collab {op}: {'; '.join(messages)[:200]}" if messages else f"collab {op}"
        if root_type == "webSearch":
            return f"query: {getattr(root, 'query', '')}"
        if root_type in ("mcpToolCall", "dynamicToolCall"):
            return f"{getattr(root, 'server', '') or getattr(root, 'namespace', '')}:{getattr(root, 'tool', '')}".strip(
                ":"
            )
        return _status_value(getattr(root, "status", "")) or (root_type or "")

    def _handle_collab_completion(
        self,
        root: Any,
        tool_id: str,
        spawn_by_thread: dict[str, str],
        spawned_children: list[tuple[str, str, str | None]],
        collab_results: dict[str, str],
    ) -> None:
        """Process a completed Codex collab-agent call (spawn / wait / message).

        Two responsibilities:

        1. SPAWN: remember which Agent call owns each spawned child thread, and the
           spawned model. Follow-up ``wait``/messaging calls reuse the same thread
           and are NOT new sub-agents. A child is registered once, so a repeated
           spawn item cannot mine its rollout twice.
        2. RESULT: stash the child's returned message as a FALLBACK, used only when
           the child's rollout cannot be found later.

        Rationale: .claude/notes/agents.md § Codex rollout rebuild
        """
        tool = _status_value(getattr(root, "tool", ""))
        receivers = getattr(root, "receiver_thread_ids", None) or []
        if tool == _COLLAB_SPAWN_TOOL:
            model = getattr(root, "model", None) or self._effective_model() or None
            for thread_id in map(str, receivers):
                if thread_id in spawn_by_thread:
                    continue
                spawn_by_thread[thread_id] = tool_id
                spawned_children.append((thread_id, tool_id, model))

        states = getattr(root, "agents_states", None) or {}
        for thread_id, state in states.items():
            message = getattr(state, "message", None)
            if message and str(thread_id) in spawn_by_thread:
                collab_results[str(thread_id)] = str(message)

    async def _recover_subagent_tool_calls(
        self,
        spawned_children: list[tuple[str, str, str | None]],
        collab_results: dict[str, str],
        messages: list[TranscriptMessage],
        commands: list[CommandTelemetry],
        emit: StreamCallback,
        task_id: str,
        turn_id: str,
    ) -> None:
        """Recover each spawned sub-agent's INNER tool calls AND token usage.

        Per inner call, emits one ``CommandTelemetry`` (so the tool row resolves)
        plus one nested ``AssistantMessage`` parented to the spawning Agent call
        (so the evalboard renders it as an expandable child), carrying that
        generation's real tokens. ``finalize`` folds those into the turn total.

        Best-effort: any failure is swallowed, so a recovery hiccup never fails the
        turn.

        Rationale: .claude/notes/agents.md § Codex rollout rebuild
        """
        home = self._codex_home()
        for thread_id, parent_tool_id, model in spawned_children:
            try:
                path = await self._await_rollout_file(home, thread_id)
                if path is None:
                    # No rollout to mine: nest just the returned message (if any) so
                    # the sub-agent's answer still shows, tokenless.
                    self._log.debug("CodexAgent: no rollout found for sub-agent thread %s", thread_id)
                    result = collab_results.get(thread_id)
                    if result:
                        messages.append(
                            self._subagent_text_message(result, parent_tool_id, model, turn_id, len(messages))
                        )
                    continue
                gens = self._parse_rollout_generations(path)
                # Rebuild the sub-agent's generations in order — each a nested
                # message parented to the spawn, carrying its real per-generation
                # tokens (fresh slice is plain input, cache_creation=0 — Codex has
                # no separate cache-write fee) and its blocks.
                for gi, gen in enumerate(gens):
                    blocks, tools = self._subagent_generation_blocks(gen, thread_id)
                    if not blocks:
                        continue
                    for tel in tools:
                        commands.append(tel)
                        emit.on_event(ToolStartEvent(task_id=task_id, turn_id=turn_id, tool=tel))
                        emit.on_event(
                            ToolEndEvent(
                                task_id=task_id,
                                turn_id=turn_id,
                                tool=tel,
                                status=ToolEndStatus.ERROR if tel.result_status == "error" else ToolEndStatus.OK,
                            )
                        )
                    messages.append(self._subagent_generation_message(blocks, gen, parent_tool_id, model, turn_id, gi))
            except Exception as exc:
                # Best-effort: a recovery hiccup must never fail the turn.
                self._log.debug("CodexAgent: sub-agent recovery failed for %s: %s", thread_id, exc)

    @staticmethod
    def _codex_home() -> Path:
        """Codex data directory (rollouts live under ``<home>/sessions``)."""
        return Path(os.environ.get("CODEX_HOME") or (Path.home() / ".codex"))

    async def _await_rollout_file(self, home: Path, thread_id: str, *, attempts: int = 20) -> Path | None:
        """Locate a thread's rollout file, polling briefly for the async flush.

        The recorder flushes on a background task, so the file can lag the parent
        ``turn/completed`` by a beat. A missing ``<home>/sessions`` bails
        immediately rather than polling for a flush that can never land.
        """
        if not (home / "sessions").is_dir():
            return None
        for _ in range(attempts):
            path = self._find_rollout_file(home, thread_id)
            if path is not None:
                return path
            await asyncio.sleep(0.1)
        return None

    @staticmethod
    def _find_rollout_file(home: Path, thread_id: str) -> Path | None:
        """Find ``<home>/sessions/**/rollout-<ts>-<thread_id>.jsonl`` (the id is
        embedded verbatim in the filename, so a suffix glob is exact)."""
        sessions = home / "sessions"
        if not sessions.is_dir():
            return None
        matches = sorted(sessions.glob(f"**/rollout-*-{thread_id}.jsonl"))
        return matches[-1] if matches else None

    @classmethod
    def _parse_rollout_generations(cls, path: Path) -> list[dict[str, Any]]:
        """Reconstruct a sub-agent's GENERATIONS from its rollout JSONL.

        A ``token_count`` event marks each generation boundary. Tool CALLS are
        paired with their OUTPUT by ``call_id``, since the output can be emitted a
        generation later. A code-mode ``exec`` script's rows are the
        ``item_completed`` records Codex writes for it, one per shell command or file
        change, in the script's generation; a script that left no record is one
        ``exec`` row. Trailing items with no closing ``token_count`` flush as a final
        token-less generation; corrupt lines are skipped.
        Rationale: .claude/notes/agents.md § Codex rollout rebuild
        """
        objs = cls._rollout_objects(path)
        objs = objs[cls._fork_boundary(objs) :]

        # Pass 1: tool OUTPUTs by call_id.
        outputs: dict[str, dict[str, Any]] = {}
        for obj in objs:
            if obj.get("type") == "response_item":
                p = obj.get("payload") or {}
                if p.get("type") in _ROLLOUT_TOOL_OUTPUT_TYPES:
                    outputs[str(p.get("call_id") or "")] = p

        # Pass 2: walk into generations.
        gens: list[dict[str, Any]] = []
        cur: list[dict[str, Any]] = []
        n_calls = 0
        direct_call_ids: set[str] = set()
        # Every exec script with the source text a record is matched against, and the
        # records each one wrote, by its call id: a script's records replace its row.
        scripts: list[tuple[dict[str, Any], str]] = []
        records: dict[str, list[dict[str, Any]]] = {}

        def close(tokens: tuple[int, int, int, int] | None) -> None:
            nonlocal cur
            if not cur and tokens is None:
                return
            gens.append({"tokens": tokens, "items": cur})
            cur = []

        for obj in objs:
            t = obj.get("type")
            p = obj.get("payload") or {}
            if t == "response_item":
                pt = p.get("type")
                if pt in _ROLLOUT_TOOL_CALL_TYPES:
                    call_id = str(p.get("call_id") or p.get("id") or f"call_{n_calls}")
                    n_calls += 1
                    name = p.get("name")
                    summary, status = cls._subagent_output(
                        outputs.get(call_id), exec_script=name in (_EXEC_TOOL, _WAIT_TOOL)
                    )
                    call = {
                        "call_id": call_id,
                        "tool_name": cls._subagent_tool_name(p),
                        "parameters": cls._subagent_parameters(p),
                        "result_summary": summary,
                        "status": status,
                    }
                    if name == _EXEC_TOOL:
                        source = _js_unescaped(str(call["parameters"].get("input", ""))).replace("\\", "")
                        scripts.append((call, source))
                    else:
                        direct_call_ids.add(call_id)
                    cur.append({"kind": "tool", "call": call})
                elif pt == "message" and p.get("role") == "assistant":
                    text = cls._message_text(p.get("content"))
                    if text:
                        cur.append({"kind": "text", "text": text})
            elif t == "event_msg" and p.get("type") == _ITEM_COMPLETED_EVENT:
                record = cls._record_call(p.get("item"), f"call_{n_calls}")
                if record is None or record["call_id"] in direct_call_ids:
                    continue
                owner = cls._record_owner(record, scripts)
                if owner is None:
                    continue
                n_calls += 1
                records.setdefault(owner["call_id"], []).append(record)
            elif t == "event_msg" and p.get("type") == "token_count":
                last = (p.get("info") or {}).get("last_token_usage") or {}
                close(
                    (
                        int(last.get("input_tokens", 0) or 0),
                        int(last.get("cached_input_tokens", 0) or 0),
                        int(last.get("output_tokens", 0) or 0),
                        int(last.get("reasoning_output_tokens", 0) or 0),
                    )
                )
        close(None)
        for gen in gens:
            gen["items"] = [row for item in gen["items"] for row in cls._script_rows(item, records)]
            gen["tools"] = [item["call"] for item in gen["items"] if item["kind"] == "tool"]
        return gens

    @staticmethod
    def _script_rows(item: dict[str, Any], records: dict[str, list[dict[str, Any]]]) -> list[dict[str, Any]]:
        """An item's rows: a script's records in its place when it has any, else the item itself."""
        own = records.get(item["call"]["call_id"]) if item["kind"] == "tool" else None
        return [{"kind": "tool", "call": record} for record in own] if own else [item]

    @staticmethod
    def _rollout_objects(path: Path) -> list[dict[str, Any]]:
        """The JSON-object lines of a rollout file; blank, corrupt and non-object lines are skipped."""
        objs: list[dict[str, Any]] = []
        for raw in path.read_text(encoding="utf-8").splitlines():
            raw = raw.strip()
            if not raw:
                continue
            try:
                obj = json.loads(raw)
            except json.JSONDecodeError:
                continue
            if isinstance(obj, dict):
                objs.append(obj)
        return objs

    @staticmethod
    def _fork_boundary(objs: list[dict[str, Any]]) -> int:
        """Index where the child's own history starts.

        A spawn with ``fork_turns`` copies the parent's history into the child's
        rollout first, parent tool calls included; replaying those would credit
        them to the child. The copy ends at the ``thread_settings_applied`` event
        carrying the rollout's own thread id (its first ``session_meta``); 0 when
        the rollout is not a fork or has no such event.
        Rationale: .claude/notes/agents.md § Codex rollout rebuild
        """
        meta = next(((o.get("payload") or {}) for o in objs if o.get("type") == "session_meta"), {})
        own = meta.get("id")
        if not own or not meta.get("forked_from_id"):
            return 0
        for i, o in enumerate(objs):
            p = o.get("payload") or {}
            if (
                o.get("type") == "event_msg"
                and p.get("type") == "thread_settings_applied"
                and p.get("thread_id") == own
            ):
                return i
        logger.warning("CodexAgent: forked rollout %s has no thread_settings_applied of its own; parsed whole", own)
        return 0

    @staticmethod
    def _message_text(content: Any) -> str:
        """Join the text of a rollout ``message`` ResponseItem's content parts."""
        if isinstance(content, str):
            return content
        if not isinstance(content, list):
            return ""
        parts = [c.get("text", "") for c in content if isinstance(c, dict) and isinstance(c.get("text"), str)]
        return "".join(parts)

    @staticmethod
    def _subagent_tool_name(payload: dict[str, Any]) -> str:
        """Friendly tool name for a rollout tool-call ResponseItem."""
        name = payload.get("name")
        if isinstance(name, str) and name:
            return _ROLLOUT_FN_NAMES.get(name, name)
        if payload.get("type") == "local_shell_call":
            return "Bash"
        return "Tool"

    @staticmethod
    def _subagent_parameters(payload: dict[str, Any]) -> dict[str, Any]:
        """Best-effort parameters for a rollout tool-call ResponseItem.

        Shell-style calls are normalized to ``{"command": ...}`` so the transcript
        renders the command line; everything else passes through.
        """
        args = payload.get("arguments")
        if isinstance(args, str) and args:
            with contextlib.suppress(json.JSONDecodeError):
                parsed = json.loads(args)
                if isinstance(parsed, dict):
                    if "cmd" in parsed and "command" not in parsed:
                        parsed["command"] = parsed["cmd"]
                    return parsed
            return {"arguments": args}
        action = payload.get("action")
        if isinstance(action, dict):
            command = action.get("command")
            if isinstance(command, list):
                return {"command": " ".join(str(c) for c in command)}
            if command is not None:
                return {"command": str(command)}
            return dict(action)
        if isinstance(payload.get("input"), (str, dict)):
            return {"input": payload["input"]}
        return {}

    @staticmethod
    def _subagent_output(payload: dict[str, Any] | None, *, exec_script: bool = False) -> tuple[str, _ResultStatus]:
        """(result_summary, result_status) for a rollout tool-output ResponseItem.

        An ``exec`` script succeeded only when its output starts ``Script completed``.
        A shell call's status is the result line in the header of its output. A call
        with no result is ``unknown``: its output never arrived, an interrupt cut it
        off, or it was stopped or still runs.
        """
        if payload is None:
            return "", "unknown"
        output = payload.get("output")
        if isinstance(output, list):
            text = "".join(str(part.get("text", "")) if isinstance(part, dict) else str(part) for part in output)
        elif isinstance(output, dict):
            text = str(output.get("content") or output.get("output") or json.dumps(output))
        else:
            text = "" if output is None else str(output)
        if _ABORTED_CALL.fullmatch(text.strip()):
            return text, "unknown"
        if exec_script:
            return text, _exec_script_status(text)
        if isinstance(output, dict) and output.get("success") is False:
            return text, "error"
        return text, _shell_output_status(text)

    @staticmethod
    def _record_call(item: Any, fallback_id: str) -> dict[str, Any] | None:
        """The recovered call for an ``item_completed`` record in a rollout.

        A ``CommandExecution`` is a Bash row with its own exit code, a ``FileChange``
        a Write row; any other item gives None.
        """
        if not isinstance(item, dict):
            return None
        call_id = str(item.get("id") or fallback_id)
        if item.get("type") == _COMMAND_RECORD_ITEM:
            exit_code = item.get("exit_code")
            return {
                "call_id": call_id,
                "tool_name": "Bash",
                "parameters": {"command": _record_command_text(item.get("command"))},
                "result_summary": str(item.get("aggregated_output") or ""),
                "status": "success" if exit_code == 0 else "error" if exit_code is not None else "unknown",
            }
        if item.get("type") == _FILE_CHANGE_RECORD_ITEM:
            changes = item.get("changes")
            paths = [str(path) for path in changes] if isinstance(changes, dict) else []
            status, summary = _file_change_outcome(paths, _status_value(item.get("status")))
            return {
                "call_id": call_id,
                "tool_name": "Write",
                "parameters": {"paths": paths},
                "result_summary": summary,
                "status": status,
            }
        return None

    @staticmethod
    def _record_owner(record: dict[str, Any], scripts: list[tuple[dict[str, Any], str]]) -> dict[str, Any] | None:
        """The exec script a record came from.

        The newest script whose source holds the record's command, compared with the
        source's string escapes decoded and backslashes removed; else the newest
        script. None only when the rollout holds no script.
        Rationale: .claude/notes/agents.md § Codex rollout rebuild
        """
        command = record["parameters"].get("command")
        text = str(command or "").replace("\\", "")
        owner = next((s for s, source in reversed(scripts) if text and text in source), None)
        if owner is None and scripts:
            owner = scripts[-1][0]
            logger.debug(
                "CodexAgent: %s record %r matches no script source; attributed to script %s",
                record["tool_name"],
                command or record["parameters"],
                owner["call_id"],
            )
        return owner

    def _subagent_generation_blocks(
        self, gen: dict[str, Any], thread_id: str
    ) -> tuple[list[ContentBlock], list[CommandTelemetry]]:
        """Content blocks + tool telemetry for one recovered sub-agent generation.

        Each tool call gets a ``tool_use`` block whose id matches a
        ``CommandTelemetry``, so the evalboard tool row resolves. Inner ids are
        THREAD-PREFIXED to stay unique across the parent's own tools.
        """
        blocks: list[ContentBlock] = []
        telemetries: list[CommandTelemetry] = []
        for seq, item in enumerate(gen["items"]):
            if item["kind"] == "tool":
                call = item["call"]
                tool_id = f"sub:{thread_id}:{call['call_id']}"
                blocks.append(
                    ContentBlock(
                        block_type="tool_use", sequence=seq, tool_use_id=tool_id, is_error=call["status"] == "error"
                    )
                )
                telemetries.append(
                    CommandTelemetry(
                        tool_name=call["tool_name"],
                        tool_id=tool_id,
                        timestamp=datetime.now(),
                        parameters=call["parameters"],
                        result_status=call["status"],
                        result_summary=call["result_summary"],
                    )
                )
            elif item["kind"] == "text":
                blocks.append(ContentBlock(block_type="text", sequence=seq, text=item["text"]))
        return blocks, telemetries

    def _subagent_generation_message(
        self,
        blocks: list[ContentBlock],
        gen: dict[str, Any],
        parent_tool_use_id: str,
        model: str | None,
        turn_id: str,
        index: int,
    ) -> AssistantMessage:
        """A nested sub-agent generation as an AssistantMessage with real tokens.

        Parented to the spawning Agent call so it nests in the transcript. Tokens
        come from the child's per-generation ``token_count``.
        """
        raw_input, cached, output, reasoning = gen["tokens"] or (0, 0, 0, 0)
        fresh = _fresh_input_tokens(raw_input, cached)
        now = datetime.now()
        return AssistantMessage(
            started_at=now,
            completed_at=now,
            generation_duration_ms=None,
            content_blocks=blocks,
            tool_use_ids=[b.tool_use_id for b in blocks if b.block_type == "tool_use" and b.tool_use_id],
            input_tokens=fresh,
            output_tokens=output,
            cache_creation_tokens=0,
            cache_read_tokens=cached,
            reasoning_tokens=reasoning,
            model=model or self._effective_model(),
            message_id=f"{turn_id}-subagent-{index}",
            parent_tool_use_id=parent_tool_use_id,
        )

    def _subagent_text_message(
        self, text: str, parent_tool_use_id: str, model: str | None, turn_id: str, index: int
    ) -> AssistantMessage:
        """Fallback nested message: just the sub-agent's returned text, tokenless.

        Used only when the child's rollout cannot be found. ``model`` is the
        SPAWNED sub-agent's model, not the parent's, matching the other path."""
        now = datetime.now()
        return AssistantMessage(
            started_at=now,
            completed_at=now,
            generation_duration_ms=None,
            content_blocks=[ContentBlock(block_type="text", sequence=0, text=text)],
            tool_use_ids=[],
            input_tokens=0,
            output_tokens=0,
            cache_creation_tokens=0,
            cache_read_tokens=0,
            model=model or self._effective_model(),
            message_id=f"{turn_id}-subagent-{index}",
            parent_tool_use_id=parent_tool_use_id,
        )

    def _extract_command_telemetry(
        self,
        command_item: Any,
        sequence: int,
        started_ms: int | None = None,
        completed_ms: int | None = None,
    ) -> CommandTelemetry | None:
        """Extract CommandTelemetry from a CommandExecutionThreadItem.

        Rationale: .claude/notes/agents.md § Tool-name and argument normalization
        """

        try:
            # Extract basic info
            command = getattr(command_item, "command", "")
            command_id = getattr(command_item, "id", f"cmd_{sequence}")
            duration_ms = getattr(command_item, "duration_ms", None)
            exit_code = getattr(command_item, "exit_code", None)
            output = getattr(command_item, "aggregated_output", None)

            # Determine result status from exit code
            result_status = "success" if exit_code == 0 else "error" if exit_code is not None else "unknown"

            # Store the output WHOLE: result_summary is the untruncated tool-result
            # body and its length drives result_tokens, so trimming here
            # under-reports tool-output size for every command (CE043). Display
            # trimming belongs in the renderers, not capture.
            summary_parts = [f"Exit code: {exit_code}" if exit_code is not None else "Command executed"]
            if output and len(output.strip()) > 0:
                summary_parts.append(f"Output: {output}")
            result_summary = " | ".join(summary_parts)

            # Try to parse output as JSON
            result_data = None
            if output:
                with contextlib.suppress(json.JSONDecodeError, TypeError):
                    result_data = json.loads(output)

            # Build parameters from command string
            parameters = {"command": command}

            timing = _item_timing(started_ms, completed_ms, duration_ms)
            return CommandTelemetry(
                tool_name="Bash",
                tool_id=command_id,
                timestamp=timing.timestamp,
                execution_started_at=timing.execution_started_at,
                execution_completed_at=timing.execution_completed_at,
                duration_ms=timing.duration_ms,
                parameters=parameters,
                result_status=result_status,
                result_summary=result_summary,
                error_message=None if exit_code == 0 else output or f"Exit code {exit_code}",
                result_data=result_data,
                sequence_number=sequence,
            )
        except Exception as e:
            self._log.debug(f"Failed to extract command telemetry: {e}")
            return None

    def _extract_file_change_telemetry(
        self,
        change_id: str,
        changes: Any,
        status: Any,
        sequence: int,
        started_ms: int | None = None,
        completed_ms: int | None = None,
    ) -> CommandTelemetry | None:
        """Build CommandTelemetry for a Codex fileChange item.

        Recorded as a ``Write`` so cross-agent criteria see the same signal they
        get from Claude's Write/Edit calls. A failed or declined apply_patch is an
        ``error``, never a successful write.
        """
        try:
            paths = [str(c.path) for c in changes if hasattr(c, "path")] if changes else []
            status_str = _status_value(status)
            result_status, result_summary = _file_change_outcome(paths, status_str)
            timing = _item_timing(started_ms, completed_ms, None)
            return CommandTelemetry(
                tool_name="Write",
                tool_id=change_id,
                timestamp=timing.timestamp,
                execution_started_at=timing.execution_started_at,
                execution_completed_at=timing.execution_completed_at,
                duration_ms=timing.duration_ms,
                parameters={"paths": paths},
                result_status=result_status,
                result_summary=result_summary,
                error_message=f"apply_patch {status_str}" if result_status == "error" else None,
                result_data=None,
                sequence_number=sequence,
            )
        except Exception as e:
            self._log.debug(f"Failed to extract file-change telemetry: {e}")
            return None

    def _token_usage_from_sdk(self, sdk_token_usage: Any) -> TokenUsage | None:
        """This turn's own slice of the Codex SDK's thread-cumulative total.

        Single conversion site for both the TurnEndEvent and the AgentEndEvent, so
        cached-input tokens cannot be captured in one path and dropped in the
        other. The SDK surfaces no cost, so it is rate-carded.

        ``ThreadTokenUsage.total`` counts the whole THREAD, and the thread is
        reused for every turn — so the baseline captured at the end of the previous
        turn is subtracted to leave just this one.

        Cache-bucket convention (Codex/OpenAI): ``input_tokens`` is the FULL prompt
        count, INCLUSIVE of the cached prefix, and there is no separate
        cache-write fee. So ``uncached = input - cached``, ``cache_creation = 0``,
        ``cache_read = cached``.

        Rationale: .claude/notes/agents.md § Codex rollout rebuild
        """
        if not sdk_token_usage:
            return None
        total = getattr(sdk_token_usage, "total", None)
        if not total:
            return None
        cumulative = _ThreadTotals(
            input=getattr(total, "input_tokens", 0) or 0,
            output=getattr(total, "output_tokens", 0) or 0,
            cached=getattr(total, "cached_input_tokens", 0) or 0,
        )
        turn = cumulative.since(self._thread_usage_baseline)
        self._thread_usage_baseline = cumulative
        # Fresh slice = full prompt minus the cached prefix.
        uncached = _fresh_input_tokens(turn.input, turn.cached)
        cost = calculate_cost(
            self._effective_model() or "",
            uncached_input_tokens=uncached,
            output_tokens=turn.output,
            cache_read_tokens=turn.cached,
        )
        return TokenUsage(
            uncached_input_tokens=uncached,
            output_tokens=turn.output,
            cache_read_input_tokens=turn.cached,
            total_cost_usd=cost,
        )

    def _advance_usage_baseline(self, usage: TokenUsage | None) -> None:
        """Move the thread baseline past a turn whose SDK total never arrived.

        The crash fallback reads per-generation tokens off the flushed messages,
        so the crashed turn itself is right — but the thread's cumulative total
        kept climbing, and without advancing past it the NEXT turn's delta re-books
        everything this one already reported.
        """
        if usage is None:
            return
        base = self._thread_usage_baseline
        # SDK ``input_tokens`` is the full prompt, so the input baseline advances
        # by uncached + cache_read.
        self._thread_usage_baseline = _ThreadTotals(
            input=base.input + usage.uncached_input_tokens + usage.cache_read_input_tokens,
            output=base.output + usage.output_tokens,
            cached=base.cached + usage.cache_read_input_tokens,
        )

    def _fold_subagent_tokens(self, parent: TokenUsage | None, messages: list[TranscriptMessage]) -> TokenUsage | None:
        """Add recovered sub-agent (child-thread) tokens to the parent turn total.

        Codex bills children on separate threads, so the parent's streamed total
        omits them. Summing the recovered ``parent_tool_use_id``-tagged messages
        here, priced PER CHILD MODEL (sub-agents may run a different one), makes
        the turn total all-inclusive — the same end state Claude reaches naturally.
        A no-op when nothing was recovered.
        """
        children = [
            m
            for m in messages
            if isinstance(m, AssistantMessage)
            and m.parent_tool_use_id is not None
            and (m.input_tokens or m.output_tokens or m.cache_creation_tokens or m.cache_read_tokens)
        ]
        if not children:
            return parent
        base = parent or TokenUsage()

        # Each child generation on its own model, then sum.
        child_cost = 0.0
        for m in children:
            child_cost += (
                calculate_cost(
                    m.model or self._effective_model() or "",
                    uncached_input_tokens=_message_uncached_input(m),
                    output_tokens=m.output_tokens,
                    cache_read_tokens=m.cache_read_tokens,
                )
                or 0.0
            )

        base_cost = base.total_cost_usd
        return TokenUsage(
            uncached_input_tokens=base.uncached_input_tokens + sum(_message_uncached_input(m) for m in children),
            output_tokens=base.output_tokens + sum(m.output_tokens for m in children),
            cache_creation_input_tokens=base.cache_creation_input_tokens,
            cache_read_input_tokens=base.cache_read_input_tokens + sum(m.cache_read_tokens for m in children),
            total_cost_usd=(base_cost or 0.0) + child_cost if (base_cost is not None or child_cost) else None,
        )

    def _token_usage_from_messages(self, messages: list[TranscriptMessage]) -> TokenUsage | None:
        """Sum per-generation tokens off the captured assistant messages.

        Crash/timeout fallback: when the stream raises before returning the SDK
        ``total``, the per-generation tokens were already recorded on the flushed
        messages, so summing them recovers what the crashed turn actually spent.
        None when nothing was captured, matching the SDK path's empty contract.
        """
        # PARENT-thread messages ONLY: sub-agent tokens are added by
        # _fold_subagent_tokens, and summing them here would double-count.
        assistant = [m for m in messages if isinstance(m, AssistantMessage) and m.parent_tool_use_id is None]
        if not assistant:
            return None
        uncached = sum(_message_uncached_input(m) for m in assistant)
        output = sum(m.output_tokens for m in assistant)
        cache_read = sum(m.cache_read_tokens for m in assistant)
        if not (uncached or output or cache_read):
            return None
        cost = calculate_cost(
            self._effective_model() or "",
            uncached_input_tokens=uncached,
            output_tokens=output,
            cache_read_tokens=cache_read,
        )
        return TokenUsage(
            uncached_input_tokens=uncached,
            output_tokens=output,
            cache_read_input_tokens=cache_read,
            total_cost_usd=cost,
        )

    @staticmethod
    async def _run_async(func: Any, *args: Any, **kwargs: Any) -> Any:
        """Run a potentially blocking or async function."""
        result = func(*args, **kwargs)
        if asyncio.iscoroutine(result):
            return await result
        return result
