"""What one Codex thread item says: its canonical name, its arguments, and how it ended.

Every reader here takes the item as the serialised notification carries it — a plain object of
snake_case keys — and returns plain data. No clock, no I/O, no vendor import (R10), so the same
functions read a live notification and a replayed line.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

from coder_eval.spi import ObservationStatus, cut_head
from coder_eval_codex.contract import (
    COLLAB_ITEM,
    COLLAB_SPAWN_TOOL,
    ENDED_STATUSES,
    SUB_AGENT_ACTIVITY_ITEM,
    SUB_AGENT_SPAWN_KIND,
    TOOL_NAME_FOR_ITEM_TYPE,
    WEB_FETCH_ACTIONS,
)


SUMMARY_LIMIT = 200
"""How much of a collab child's messages a one-line summary carries, as 0.12.7 trims it."""

DECLINED_COMMAND = "Command declined"
"""The output and the error of a declined command: a command that was refused."""


@dataclass(frozen=True, slots=True)
class ToolEnd:
    """What a completed tool item reports, in the vocabulary `ToolEnded` takes."""

    status: ObservationStatus
    output: str | None
    error: str | None
    result_data: dict[str, Any] | list[Any] | None
    args: dict[str, Any]
    reported_duration_ms: float | None


def as_v1(item: dict[str, Any]) -> dict[str, Any]:
    """An item as the turn state reads it: a multi-agent v2 spawn becomes the v1 spawn of its child.

    A `subAgentActivity` of kind `started` is the spawn, under the spawn call's own id; any
    other kind is a notice and reads as no item. Every other item is unchanged.
    """
    if item.get("type") != SUB_AGENT_ACTIVITY_ITEM:
        return item
    if status_value(item.get("kind")) != SUB_AGENT_SPAWN_KIND:
        return {}
    child = item.get("agent_thread_id")
    spawn: dict[str, Any] = {
        "type": COLLAB_ITEM,
        "id": item.get("id"),
        "tool": COLLAB_SPAWN_TOOL,
        "receiver_thread_ids": [str(child)] if child else [],
    }
    if path := item.get("agent_path"):
        spawn["agent_path"] = str(path)
    return spawn


def item_tool_name(item: dict[str, Any], item_type: str) -> str:
    """The canonical tool name for one Codex item: a `webSearch` that reads a page is `WebFetch`."""
    if item_type == "webSearch" and _web_action(item).get("type") in WEB_FETCH_ACTIONS:
        return "WebFetch"
    return TOOL_NAME_FOR_ITEM_TYPE.get(item_type, item_type)


def status_value(status: Any) -> str:
    """One Codex status as its lowercase string form; an absent one is the empty string."""
    return str(status).lower() if status is not None else ""


def ended_status(status: Any) -> ObservationStatus | None:
    """How an item status ends a call in other than success (`ENDED_STATUSES`); ``None`` for any other status."""
    return ENDED_STATUSES.get(status_value(status))


def tool_parameters(item: dict[str, Any], item_type: str) -> dict[str, Any]:
    """The arguments a call is recorded with, per item kind.

    An unknown kind gets none: the call is still opened and counted, just without arguments.
    """
    match item_type:
        case "commandExecution":
            return {"command": item.get("command") or ""}
        case "fileChange":
            return {"path": _first_path(item)}
        case "collabAgentToolCall":
            return _collab_parameters(item)
        case "mcpToolCall" | "dynamicToolCall":
            return _mcp_parameters(item)
        case "webSearch":
            return _web_parameters(item)
        case "imageView":
            return {"path": str(item.get("path") or "")}
        case "imageGeneration":
            return {"prompt": item.get("revised_prompt") or ""}
        case _:
            return {}


def tool_end(item: dict[str, Any], item_type: str) -> ToolEnd:
    """How a completed tool item ended. The rich readers keep their own shapes."""
    if item_type == "commandExecution":
        return _command_end(item)
    if item_type == "fileChange":
        return file_change_end(_paths(item), item.get("status"))
    return _generic_end(item, item_type)


def summarise(item: dict[str, Any], item_type: str) -> str:
    """One human line for a tool item with no richer reader of its own."""
    if item_type == COLLAB_ITEM:
        operation = status_value(item.get("tool"))
        messages = [text for state in _states(item).values() if (text := _message_of(state))]
        joined = cut_head("; ".join(messages), SUMMARY_LIMIT)
        return f"collab {operation}: {joined}" if messages else f"collab {operation}"
    if item_type == "webSearch":
        return _web_summary(item)
    if item_type in {"mcpToolCall", "dynamicToolCall"}:
        server = item.get("server") or item.get("namespace") or ""
        return f"{server}:{item.get('tool') or ''}".strip(":")
    return status_value(item.get("status")) or item_type


def collab_results(item: dict[str, Any]) -> dict[str, str]:
    """Each child thread's returned message, by thread id, from a completed collab call."""
    return {thread: text for thread, state in _states(item).items() if (text := _message_of(state))}


def spawned_threads(item: dict[str, Any]) -> list[str]:
    """The child threads a `spawnAgent` call opened. Empty for `wait` and for messaging."""
    receivers = item.get("receiver_thread_ids")
    return [str(thread) for thread in receivers] if isinstance(receivers, list) else []


def _collab_parameters(item: dict[str, Any]) -> dict[str, Any]:
    parameters: dict[str, Any] = {"operation": status_value(item.get("tool"))}
    if model := item.get("model"):
        parameters["model"] = model
    if prompt := item.get("prompt"):
        parameters["prompt"] = prompt
    if agent_path := item.get("agent_path"):
        parameters["agent_path"] = agent_path
    return parameters


def _mcp_parameters(item: dict[str, Any]) -> dict[str, Any]:
    parameters: dict[str, Any] = {"tool": item.get("tool") or ""}
    if server := (item.get("server") or item.get("namespace")):
        parameters["server"] = server
    arguments = item.get("arguments")
    if arguments is not None:
        parameters["arguments"] = arguments
    return parameters


def _web_action(item: dict[str, Any]) -> dict[str, Any]:
    action = item.get("action")
    return action if isinstance(action, dict) else {}


def _web_parameters(item: dict[str, Any]) -> dict[str, Any]:
    parameters: dict[str, Any] = {"query": item.get("query") or ""}
    action = _web_action(item)
    for key in ("url", "pattern"):
        value = action.get(key)
        if isinstance(value, str) and value:
            parameters[key] = value
    return parameters


def _web_summary(item: dict[str, Any]) -> str:
    parameters = _web_parameters(item)
    match _web_action(item).get("type"):
        case "openPage":
            return f"open {parameters.get('url', '')}"
        case "findInPage":
            return f"find '{parameters.get('pattern', '')}' in {parameters.get('url', '')}"
        case _:
            return f"query: {parameters['query']}"


def _command_end(item: dict[str, Any]) -> ToolEnd:
    """A `commandExecution`: a declined command is a denial, else the exit code decides; the output is stored whole.

    Untrimmed on purpose: the stored output is what a result-size metric reads, and trimming
    here would under-report every command's output. Display trimming is a renderer's business.
    """
    exit_code = item.get("exit_code")
    output = item.get("aggregated_output")
    text = output if isinstance(output, str) else None
    args = {"command": item.get("command") or ""}
    duration = _duration(item.get("duration_ms"))
    if ended_status(item.get("status")) == "permission_denied":
        return ToolEnd(
            status="permission_denied",
            output=DECLINED_COMMAND,
            error=DECLINED_COMMAND,
            result_data=_json_body(text),
            args=args,
            reported_duration_ms=duration,
        )
    parts = [f"Exit code: {exit_code}" if exit_code is not None else "Command executed"]
    if text and text.strip():
        parts.append(f"Output: {text}")
    failed = exit_code != 0
    return ToolEnd(
        status="error" if failed else "success",
        output=" | ".join(parts),
        error=(text or f"Exit code {exit_code}") if failed else None,
        result_data=_json_body(text),
        args=args,
        reported_duration_ms=duration,
    )


def file_change_end(paths: list[str], status: Any) -> ToolEnd:
    """A file change, streamed or read from a rollout: a failed ``apply_patch`` is an error, a declined one a denial."""
    state = status_value(status)
    ended = ended_status(status)
    return ToolEnd(
        status=ended or "success",
        output=(f"apply_patch {state}: {len(paths)} file(s) not written" if ended else f"{len(paths)} file(s) changed"),
        error=f"apply_patch {state}" if ended else None,
        result_data=None,
        args={"paths": paths},
        reported_duration_ms=None,
    )


def _generic_end(item: dict[str, Any], item_type: str) -> ToolEnd:
    """Any other tool item, read generically: a status in `ENDED_STATUSES` decides first, then an
    ``error`` or a false ``success`` is an error; its own reported duration is kept."""
    error = item.get("error")
    failed = bool(error) or item.get("success") is False
    return ToolEnd(
        status=ended_status(item.get("status")) or ("error" if failed else "success"),
        output=summarise(item, item_type),
        error=str(error) if error else None,
        result_data=None,
        args=tool_parameters(item, item_type),
        reported_duration_ms=_duration(item.get("duration_ms")),
    )


def _duration(value: Any) -> float | None:
    """A duration the item reported, or ``None``.

    Explicit rather than ``value or None``: a reported ``0`` is an UNREPORTED duration on this
    CLI, not an instant command, and the coalesce reads the decision backwards.
    """
    if not isinstance(value, int | float) or isinstance(value, bool) or value <= 0:
        return None
    return float(value)


def _json_body(text: str | None) -> dict[str, Any] | list[Any] | None:
    """A command's output as structured data when it is JSON, and ``None`` when it is not or nests too deep."""
    if not text:
        return None
    try:
        parsed = json.loads(text)
    except (ValueError, RecursionError):
        return None
    return parsed if isinstance(parsed, dict | list) else None


def _paths(item: dict[str, Any]) -> list[str]:
    changes = item.get("changes")
    if not isinstance(changes, list):
        return []
    return [str(change["path"]) for change in changes if isinstance(change, dict) and "path" in change]


def _first_path(item: dict[str, Any]) -> str:
    paths = _paths(item)
    return paths[0] if paths else "?"


def _states(item: dict[str, Any]) -> dict[str, Any]:
    states = item.get("agents_states")
    return {str(key): value for key, value in states.items()} if isinstance(states, dict) else {}


def _message_of(state: Any) -> str | None:
    if not isinstance(state, dict):
        return None
    message = state.get("message")
    return str(message) if message else None
