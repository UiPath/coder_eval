"""The conversation trace of `task.html`: turns grouped by iteration, their attempts and tool calls.

A turn whose attempts crashed and were retried is one group with a banner: recovered when a
later attempt finished, terminal when none did.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

from coder_eval.reports.templating import count_text, ms_text, seconds_text
from coder_eval.schema.records import views
from coder_eval.schema.records.atif import Trajectory
from coder_eval.schema.records.common import seconds
from coder_eval.schema.records.extension import TurnEntry
from coder_eval.schema.records.replicate import Replicate


MAX_VALUE_LEN = 400
MAX_RESULT_LEN = 1200
_MAX_PARAMS_LEN = 4000
_MAX_PROMPT_LEN = 2000
_MAX_RESPONSE_LEN = 4000


@dataclass(frozen=True)
class Call:
    sequence: str
    tool: str
    status: str
    ok: bool
    duration: str
    parameters: str
    result: str
    error: str


@dataclass(frozen=True)
class Attempt:
    heading: str
    assistant_turns: str
    tokens: str
    duration: str
    exhausted: bool
    crashed: bool
    recovered: bool
    prompt: str
    response: str
    calls: tuple[Call, ...]
    transition: str


@dataclass(frozen=True)
class Iteration:
    banner: str
    modifier: str
    attempts: tuple[Attempt, ...]


def iterations(replicate: Replicate) -> tuple[Iteration, ...]:
    """The trace, one group per turn: its attempts in order; none without a trajectory."""
    trajectory = replicate.trajectory
    if trajectory is None:
        return ()
    groups: list[list[TurnEntry]] = []
    for entry in replicate.entries:
        if groups and groups[-1][0].turn == entry.turn:
            groups[-1].append(entry)
        else:
            groups.append([entry])
    return tuple(_iteration(replicate, trajectory, group) for group in groups)


def _iteration(replicate: Replicate, trajectory: Trajectory, group: list[TurnEntry]) -> Iteration:
    turn, count = group[0].turn, len(group)
    crashed = sum(1 for entry in group if views.crashed(entry))
    recovered = any(not views.crashed(entry) for entry in group)
    banner, modifier = "", ""
    if count > 1 and recovered:
        banner = f"Iteration {turn} — recovered after {crashed} crashed attempt{'s' if crashed != 1 else ''}"
        modifier = "iteration-group--recovered"
    elif count > 1:
        banner, modifier = (
            f"Iteration {turn} — terminal failure ({count} crashed attempts)",
            "iteration-group--terminal",
        )
    attempts = []
    for position, entry in enumerate(group):
        is_crashed = views.crashed(entry)
        attempts.append(
            Attempt(
                heading=f"Attempt {position + 1} of {count}" if count > 1 else f"Iteration {turn}",
                assistant_turns=f"{count_text(entry.assistant_turns)} assistant turns",
                tokens=_tokens(trajectory, entry),
                duration=seconds_text(seconds(entry.duration_ms)),
                exhausted=entry.hit_tool_call_cap,
                crashed=is_crashed,
                recovered=recovered and count > 1 and not is_crashed,
                prompt=_cut(replicate.turn_prompt(entry.turn, entry.attempt), _MAX_PROMPT_LEN),
                response=_cut(entry.final_reply or "", _MAX_RESPONSE_LEN),
                calls=tuple(_call(c) for c in replicate.calls_of(entry.turn, entry.attempt)),
                transition=(entry.error or "Agent crashed") if is_crashed and position + 1 < count else "",
            )
        )
    return Iteration(banner=banner, modifier=modifier, attempts=tuple(attempts))


def _tokens(trajectory: Trajectory, entry: TurnEntry) -> str:
    """The attempt's token badge; ``ctx``, the last call's prompt size, only when it was measured."""
    usage = entry.usage
    pairs = [("in", usage.uncached_input), ("out", usage.output), ("cache", usage.cache_read)]
    context = views.last_call_context(trajectory, entry.turn, entry.attempt)
    if context is not None:
        pairs.append(("ctx", context))
    return " · ".join(f"{label} {count_text(value)}" for label, value in pairs)


def _call(call: views.ToolCallView) -> Call:
    result = call.result_summary or ""
    if len(result) > MAX_RESULT_LEN:
        result = f"{result[:MAX_RESULT_LEN]}\n\n… (truncated, {len(result) - MAX_RESULT_LEN} more chars)"
    return Call(
        sequence=f"#{call.sequence_number}" if call.sequence_number is not None else "",
        tool=call.tool_name,
        status=(call.result_status or "unknown").upper(),
        ok=call.result_status == "success",
        duration=ms_text(call.duration_ms),
        parameters=_cut(format_params(call.parameters), _MAX_PARAMS_LEN),
        result=result,
        error=_cut(call.error_message or "", 2000),
    )


def format_params(params: dict[str, Any]) -> str:
    """Tool parameters as indented JSON, each long string value cut with a count of what was cut."""
    trimmed = {
        key: f"{value[:MAX_VALUE_LEN]}… ({len(value) - MAX_VALUE_LEN} more chars)"
        if isinstance(value, str) and len(value) > MAX_VALUE_LEN
        else value
        for key, value in params.items()
    }
    return json.dumps(trimmed, indent=2, ensure_ascii=False, default=str)


def _cut(text: str, limit: int) -> str:
    return text[:limit]
