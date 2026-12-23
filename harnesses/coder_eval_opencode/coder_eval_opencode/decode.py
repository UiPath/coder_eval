"""OpenCode's nd-JSON envelopes, folded into facts (arch#harness-what-plugin-implements).

The CLI writes two envelope shapes on one stream: the normal one carries its payload under
``part``, and its own error line is flat. `decode` reads the envelope itself where there is no
``part``, so the dispatch is written once. Every stamp is the CLI's own epoch-millisecond value,
converted through the kernel's own seam.

Text and tool ids accumulate across a step and become the blocks of the generation that
``step_finish`` closes, which is what makes an OpenCode call resolve before the step that names
it. Pure: one line in, facts out, no clock and no I/O (R10).
"""

from __future__ import annotations

import re
from typing import Any

from coder_eval.spi import (
    AgentErrorCategory,
    AttemptOutcome,
    CostReported,
    ErrorCategory,
    Fact,
    GenerationEnded,
    GenerationStarted,
    HarnessError,
    HarnessLine,
    JsonLineDecoder,
    ModelTurnStarted,
    Outcome,
    SessionId,
    TextDelta,
    ToolEnded,
    ToolStarted,
    Usage,
    as_object,
    counted_turn_end,
    epoch_stamp,
    fresh_input,
    kind_for_http_status,
    refusal_status,
    renamed_args,
    text_then_tool_blocks,
    token_count,
    usd_amount,
)
from coder_eval_opencode.contract import ARG_RENAMES, NATIVE_TOOL_NAMES


AUTH_ERROR_NAME = "ProviderAuthError"
"""The CLI's own name for a rejected credential, which is the only structural auth signal."""

CONTEXT_LIMIT_ERROR_NAME = "ContextOverflowError"
"""The CLI's own name for a prompt that the model's context window cannot hold."""

UNKNOWN_ERROR = "unknown error"
"""What an error envelope that names neither a message nor a kind is recorded as."""

OPEN_STATES = frozenset({"pending", "running"})
"""Tool states that leave the call open. Anything else, absent included, closes it."""

REFUSAL_TEXT = re.compile(
    r"The user (?:rejected permission to use|has specified a rule which prevents you from using)"
    + r" this specific tool call"
)
"""How OpenCode's own refusal starts (1.19.6: PermissionRejectedError, PermissionCorrectedError,
PermissionDeniedError); feedback or the rules follow it. A file error such as
"PermissionDenied: FileSystem.open (…)" is never one."""


class OpenCodeDecoder(JsonLineDecoder):
    """One replicate's decoder. `finish` flushes the turn's counts and resets every buffer."""

    def _reset(self) -> None:
        self._text: list[str] = []
        self._tools: list[str] = []
        self._open_tools: dict[str, dict[str, Any] | None] = {}
        self._minted = 0
        self._minted_ids: dict[tuple[str, str], str] = {}
        self._steps = 0
        self._finished = 0
        self._cost = 0.0
        self._stop: str | None = None
        self._session: str | None = None

    def decode_event(self, event: dict[str, Any], line: HarnessLine) -> list[Fact]:
        """The facts one stdout event carries."""
        del line
        nested = event.get("part")
        part = as_object(nested) if isinstance(nested, dict) else event
        facts = self._session_fact(event, part)
        match event.get("type"):
            case "step_start":
                return facts + self._step_start(event)
            case "text":
                return facts + self._text_part(part)
            case "tool_use":
                return facts + self._tool(part)
            case "step_finish":
                return facts + self._step_finish(part, event)
            case "error":
                return facts + self._error(part)
            case _:
                return facts

    def flush(self, outcome: AttemptOutcome) -> list[Fact]:
        """The counts and the label only the end of the turn carries.

        A turn whose CLI closed no step at all says nothing here: the reducer's own count of the
        generations it saw is then the honest answer. ``completed`` is a label, so it is written
        only for a turn that completed; `TurnReducer.closing_outcome` hands the live run and the
        replay one outcome, except on a truncated turn, where this emits nothing that
        reads it.
        """
        facts: list[Fact] = []
        if self._finished:
            facts.append(counted_turn_end(self._stop, self._steps, completed=outcome is Outcome.COMPLETED))
        return facts

    def _session_fact(self, event: dict[str, Any], part: dict[str, Any]) -> list[Fact]:
        """The conversation id, taken from the first envelope or part that names one."""
        found = event.get("sessionID") or part.get("sessionID")
        if not isinstance(found, str) or not found or found == self._session:
            return []
        self._session = found
        return [SessionId(found)]

    def _step_start(self, event: dict[str, Any]) -> list[Fact]:
        self._steps += 1
        self._text, self._tools = [], []
        return [
            ModelTurnStarted(turn_id=f"step_{self._steps}"),
            GenerationStarted(mark=epoch_stamp(event.get("timestamp"))),
        ]

    def _text_part(self, part: dict[str, Any]) -> list[Fact]:
        """``text`` carries a complete assistant message, not a streaming delta."""
        text = part.get("text")
        if not isinstance(text, str) or not text:
            return []
        self._text.append(text)
        return [TextDelta(text)]

    def _tool(self, part: dict[str, Any]) -> list[Fact]:
        """One call's whole state. A non-terminal state opens it; a later event closes it.

        The open call remembers the last ``input`` any of its events carried, and the close
        restates it: the reducer merges arguments into the call exactly once, at the close, so an
        ``input`` supplied while the call was still open reaches the record no other way. An event
        with no ``input`` supplies nothing (the CLI's first event for a call routinely has none),
        so it never clears what an earlier event supplied.

        A part that names no ``callID`` is given one of its own (`_call_id`), because two such
        parts keyed on one empty string are one call: the second would open on the first's entry
        and the record would carry a duplicate id for whichever survived.
        """
        call_id = self._call_id(part)
        state = as_object(part.get("state"))
        times = as_object(state.get("time"))
        started_at = epoch_stamp(times.get("start"))
        native = str(part.get("tool") or "unknown")
        canonical = NATIVE_TOOL_NAMES.get(native.lower(), native)
        values = as_object(state.get("input"))
        supplied = renamed_args(values, ARG_RENAMES.get(canonical, {})) if values else None
        facts: list[Fact] = []
        if call_id not in self._open_tools:
            self._open_tools[call_id] = supplied
            self._tools.append(call_id)
            facts.append(ToolStarted(call_id, canonical, native, args=supplied or {}, started_at=started_at))
        elif supplied is not None:
            self._open_tools[call_id] = supplied
        if str(state.get("status") or "").lower() in OPEN_STATES:
            return facts
        args = self._open_tools.pop(call_id, None)
        reported = state.get("output")
        output = reported if isinstance(reported, str) else None
        error = _tool_error(state, output)
        facts.append(
            ToolEnded(
                call_id,
                refusal_status(error is not None, error or "", REFUSAL_TEXT),
                output=output or None,
                error=error,
                args=args,
                started_at=started_at,
                completed_at=epoch_stamp(times.get("end")),
            )
        )
        return facts

    def _call_id(self, part: dict[str, Any]) -> str:
        """The id this call is recorded under: its own ``callID``, or a minted ``call_<n>``.

        A part that names no ``callID`` is keyed by its own part identity, so the
        ``pending``/``running``/``completed`` events the CLI reports for ONE such call reach the
        record as one continuing call rather than as one call per event. Two different parts
        still take two ids, and a part that names no identity either mints afresh — nothing on
        the wire joins that one to anything.
        """
        declared = str(part.get("callID") or "")
        if declared:
            return declared
        identity = str(part.get("id") or "")
        if not identity:
            return self._mint_call_id()
        return self._minted_ids.setdefault((str(part.get("messageID") or ""), identity), self._mint_call_id())

    def _mint_call_id(self) -> str:
        self._minted += 1
        return f"call_{self._minted}"

    def _step_finish(self, part: dict[str, Any], event: dict[str, Any]) -> list[Fact]:
        """This step's usage, its blocks and its price, and the window the envelope closes."""
        self._finished += 1
        usage = step_usage(part)
        reason = part.get("reason")
        if isinstance(reason, str) and reason:
            self._stop = reason
        facts: list[Fact] = [
            GenerationEnded(
                message_id=str(part.get("messageID") or "") or None,
                blocks=text_then_tool_blocks(self._text, self._tools),
                usage_delta=usage,
                stop_reason=reason if isinstance(reason, str) else None,
                completed_at=epoch_stamp(event.get("timestamp")),
            )
        ]
        cost = usd_amount(part.get("cost"))
        if cost is not None:
            self._cost += cost
            facts.append(CostReported(self._cost))
        self._text, self._tools = [], []
        return facts

    def _error(self, part: dict[str, Any]) -> list[Fact]:
        """The CLI's own structured error, classified by shape and never by a message substring.

        A structured error that names neither a message nor a kind says so in words: only a
        value that is not an object at all degrades to its own string form.
        """
        reported = part.get("error")
        error = as_object(reported)
        data = as_object(error.get("data"))
        message = (data.get("message") or error.get("name")) if error else reported
        kind = _error_kind(error, data)
        return [HarnessError(kind=kind, message=str(message or UNKNOWN_ERROR))]


def step_usage(part: dict[str, Any]) -> Usage:
    """One step's token delta. A step with no ``tokens`` object measured nothing, and a bucket the
    object omits is unmeasured.

    The fold refuses a generation whose ``input`` or ``output`` is unmeasured under a ``STEP``
    contract, which is what makes an OpenCode turn that reported no telemetry a crashed turn rather
    than a scored one.
    """
    tokens = part.get("tokens")
    if not isinstance(tokens, dict):
        return Usage()
    cache = as_object(tokens.get("cache"))
    reasoning = token_count(tokens.get("reasoning"), absent=None)
    raw_in, raw_out = token_count(tokens.get("input"), absent=None), token_count(tokens.get("output"), absent=None)
    write, read = token_count(cache.get("write"), absent=None), token_count(cache.get("read"), absent=None)
    return Usage(
        uncached_input=_fresh_slice(tokens, raw_in, raw_out, reasoning, write, read),
        output=_plus(raw_out, reasoning),
        cache_creation=write,
        cache_read=read,
        reasoning=reasoning,
    )


def _fresh_slice(
    tokens: dict[str, Any],
    raw_in: int | None,
    raw_out: int | None,
    reasoning: int | None,
    write: int | None,
    read: int | None,
) -> int | None:
    """What ``tokens.input`` means on this stream, decided per step by its own ``total``.

    Flat: ``input`` is already the fresh slice. Nested: the cache buckets are counted inside it
    (the OpenAI ``prompt_tokens`` convention), so the fresh slice is `fresh_input` of ``input`` and
    the two cache buckets: it is unmeasured when a cache bucket is omitted or the buckets exceed
    ``input`` (ADR 0008#fresh-input-never-clipped). With no cache traffic the two coincide, and a
    ``total`` that is missing or matches neither leaves ``input`` as it was read. An unmeasured
    count adds nothing to the two sums that choose the convention, so a step whose measured cache
    buckets are zero reads as flat even when a bucket is omitted: only a step with a non-zero cache
    bucket reaches `fresh_input`.
    """
    total = tokens.get("total")
    if raw_in is None or not isinstance(total, int) or isinstance(total, bool):
        return raw_in
    nested = raw_in + (raw_out or 0) + (reasoning or 0)
    if total == nested + (read or 0) + (write or 0):
        return raw_in
    if total == nested:
        return fresh_input(raw_in, read, write)
    return raw_in


def _error_kind(error: dict[str, Any], data: dict[str, Any]) -> AgentErrorCategory:
    if error.get("name") == AUTH_ERROR_NAME:
        return ErrorCategory.AGENT_AUTH_ERROR
    if error.get("name") == CONTEXT_LIMIT_ERROR_NAME:
        return ErrorCategory.AGENT_CONTEXT_LIMIT
    return kind_for_http_status(data.get("statusCode")) or ErrorCategory.AGENT_CRASH


def _tool_error(state: dict[str, Any], output: str | None) -> str | None:
    if str(state.get("status") or "").lower() != "error" and not state.get("error"):
        return None
    return str(state.get("error") or output or "tool failed")


def _plus(left: int | None, right: int | None) -> int | None:
    """Reasoning bills at the output rate but is reported apart from it, so the two add."""
    return None if left is None or right is None else left + right
