"""One turn entry and its steps, projected back into today's ``iterations[]`` shape.

ATIF holds a message as ``message`` / ``reasoning_content`` / ``tool_calls``; the block order,
the signatures and each block's own text come back from the extension, so the four block kinds
are rebuilt in ``sequence`` order exactly as the old record wrote them.
"""

from __future__ import annotations

from typing import Any

from coder_eval.pipeline.legacy.compat_values import stamp, usage_view
from coder_eval.schema.records import views
from coder_eval.schema.records.atif import Step, Trajectory
from coder_eval.schema.records.common import Outcome, seconds
from coder_eval.schema.records.extension import (
    AgentStepExtension,
    Block,
    ProviderCall,
    TurnEntry,
    UserStepExtension,
    agent_extension,
    extension_of,
)
from coder_eval.schema.records.replicate import Replicate
from coder_eval.schema.records.views import ToolCallView


def iteration_views(replicate: Replicate) -> list[dict[str, Any]]:
    """One entry per attempt, in the order the trajectory holds them.

    When a structural cap ended the run (the execution's outcome), the last entry gets that
    cap's flag. The cap is the runner's decision, kept on the execution, because a turn is
    derived from its stream alone.
    """
    trajectory = replicate.trajectory
    if trajectory is None:
        return []
    found = [_iteration(entry, replicate, trajectory) for entry in replicate.entries]
    cap = replicate.execution.outcome if replicate.execution is not None else None
    if found and cap is not None and (flag := views.CAP_FLAGS.get(cap)) is not None:
        found[-1][flag] = True
    return found


def _iteration(entry: TurnEntry, replicate: Replicate, trajectory: Trajectory) -> dict[str, Any]:
    calls = sorted(replicate.calls_of(entry.turn, entry.attempt), key=_issue_order)
    flags = {flag: entry.outcome is outcome for outcome, flag in views.CAP_FLAGS.items()}
    tool_call_flag = views.CAP_FLAGS[Outcome.TOOL_CALL_CAP]
    flags[tool_call_flag] = flags[tool_call_flag] or entry.hit_tool_call_cap
    crashed = views.crashed(entry)
    return {
        "iteration": entry.turn,
        "user_input": replicate.turn_prompt(entry.turn, entry.attempt),
        "agent_output": entry.agent_output or "",
        "commands": [_command(call) for call in calls],
        "timestamp": stamp(entry.started_at),
        "duration_seconds": seconds(entry.duration_ms),
        "harness_startup_ms": entry.timing.head_ms,
        "harness_teardown_ms": entry.timing.tail_ms,
        "tool_union_ms": entry.timing.tool_ms,
        "token_usage": _turn_usage(entry),
        "model_used": entry.model,
        "assistant_turn_count": entry.assistant_turns or 0,
        "messages": _messages(trajectory, entry),
        "num_turns": entry.harness_reported_turns,
        **flags,
        "result_summary": _result_summary(entry),
        "provider_call_costs": [_provider_call(call) for call in entry.provider_calls],
        "crashed": crashed,
        "crash_reason": entry.error if crashed else None,
    }


def _issue_order(call: ToolCallView) -> tuple[int, int]:
    """The order the harness issued the calls in, which is what the old list preserved.

    A step-order walk regroups them whenever a turn mixes calls that name their agent message
    with calls that do not, so the stored sequence number is what decides.
    """
    return (0, call.sequence_number) if call.sequence_number is not None else (1, 0)


def _belongs(extension: UserStepExtension | AgentStepExtension, entry: TurnEntry) -> bool:
    return extension.turn == entry.turn and extension.attempt == entry.attempt


def _messages(trajectory: Trajectory, entry: TurnEntry) -> list[dict[str, Any]]:
    """The old transcript: simulator user messages, agent messages, then the reconciliation."""
    out: list[dict[str, Any]] = []
    for step in trajectory.steps:
        if step.source == "user":
            user = extension_of(step.extra, UserStepExtension)
            if user is not None and _belongs(user, entry) and user.simulator is not None:
                out.append(_user_message(step, user))
        elif step.source == "agent":
            agent = agent_extension(step)
            if agent is not None and _belongs(agent, entry) and _was_delivered(agent):
                out.append(_agent_message(step, agent))
    if entry.reconciliation is not None:
        out.append(
            {
                "role": "reconciliation",
                "input_tokens": entry.reconciliation.uncached_input,
                "output_tokens": entry.reconciliation.output,
                "cache_creation_tokens": entry.reconciliation.cache_creation,
                "cache_read_tokens": entry.reconciliation.cache_read,
                "note": entry.reconciliation.note,
            }
        )
    return out


def _was_delivered(extension: AgentStepExtension) -> bool:
    """False for a step that exists only to carry tool calls the harness reported without a message.

    Every agent message a harness delivers is stamped, so an unstamped agent step with no blocks
    was never a message and has no place in the old transcript.
    """
    return extension.started_at is not None or bool(extension.blocks)


def _user_message(step: Step, extension: UserStepExtension) -> dict[str, Any]:
    simulator = extension.simulator
    return {
        "role": "user",
        "text": step.message if isinstance(step.message, str) else "",
        "raw_text": extension.raw_text,
        "stop_requested": simulator.stop_requested if simulator is not None else None,
        "started_at": stamp(extension.started_at),
        "completed_at": stamp(extension.completed_at),
        "generation_duration_ms": extension.generation_ms,
        "input_tokens": (simulator.input_tokens or 0) if simulator is not None else 0,
        "output_tokens": (simulator.output_tokens or 0) if simulator is not None else 0,
        "model": simulator.model if simulator is not None else None,
        "simulator_failed": False,
    }


def _agent_message(step: Step, extension: AgentStepExtension) -> dict[str, Any]:
    usage = extension.usage
    return {
        "role": "assistant",
        "started_at": stamp(extension.started_at),
        "completed_at": stamp(extension.completed_at),
        "generation_duration_ms": extension.generation_ms,
        "first_output_latency_ms": extension.first_output_latency_ms,
        "content_blocks": _blocks(extension.blocks, step),
        "tool_use_ids": [block.tool_use_id for block in extension.blocks if block.kind == "tool_use"],
        "input_tokens": usage.uncached_input or 0,
        "output_tokens": usage.output or 0,
        "cache_creation_tokens": usage.cache_creation or 0,
        "cache_read_tokens": usage.cache_read or 0,
        "reasoning_tokens": usage.reasoning or 0,
        "stop_reason": extension.stop_reason,
        "model": step.model_name,
        "message_id": extension.message_id,
        "parent_tool_use_id": extension.parent_tool_call_id,
    }


def _blocks(blocks: list[Block], step: Step) -> list[dict[str, Any]]:
    """Every block in ``sequence`` order, each with the text it was written from."""
    return [_block(block, step, text_index=index) for index, block in _with_text_ordinals(blocks)]


def _with_text_ordinals(blocks: list[Block]) -> list[tuple[int, Block]]:
    """Pair each block with its position among the TEXT blocks, which is what indexes the parts.

    A block's own ``sequence`` counts every kind, so a message whose text is split by a tool
    call has text blocks at 0 and 2 while the step holds two content parts.
    """
    out: list[tuple[int, Block]] = []
    seen = 0
    for block in blocks:
        out.append((seen, block))
        if block.kind == "text":
            seen += 1
    return out


def _block(block: Block, step: Step, *, text_index: int = 0) -> dict[str, Any]:
    """A text block reads its text back from the step's own content parts."""
    text = block.content
    if block.kind == "text" and text is None:
        text = _text_part(step, text_index)
    return {
        "block_type": block.kind,
        "sequence": block.sequence,
        "text": text if block.kind in {"text", "tool_result"} else None,
        "thinking": block.content if block.kind == "thinking" else None,
        "signature": block.signature,
        "tool_use_id": block.tool_use_id,
        "is_error": bool(block.is_error),
    }


def _text_part(step: Step, index: int) -> str | None:
    """The ``index``-th text part of the step's message."""
    parts = step.message if isinstance(step.message, list) else []
    texts = [part.text for part in parts if part.text is not None]
    return texts[index] if index < len(texts) else None


def _command(call: ToolCallView) -> dict[str, Any]:
    return {
        "tool_name": call.tool_name,
        "tool_id": call.tool_id,
        "assistant_turn_index": call.assistant_turn_index,
        "timestamp": stamp(call.timestamp),
        "duration_ms": call.duration_ms,
        "generation_completed_at": stamp(call.generation_completed_at),
        "execution_started_at": stamp(call.execution_started_at),
        "execution_completed_at": stamp(call.execution_completed_at),
        "parameters": dict(call.parameters),
        "result_status": call.result_status,
        "result_summary": call.result_summary,
        "error_message": call.error_message,
        "result_data": call.result_data,
        "sequence_number": call.sequence_number or 0,
        "result_tokens": call.result_tokens,
    }


def _provider_call(call: ProviderCall) -> dict[str, Any]:
    return {
        "call_id": call.call_id,
        "cost_usd": call.cost.usd,
        "input_tokens": call.usage.uncached_input,
        "cache_read_tokens": call.usage.cache_read,
        "cache_write_tokens": call.usage.cache_creation,
        "output_tokens": call.usage.output,
    }


def _turn_usage(entry: TurnEntry) -> dict[str, Any] | None:
    if entry.usage.is_unreported():
        return None
    return usage_view(entry.usage, entry.cost.usd if entry.cost is not None else None)


def _result_summary(entry: TurnEntry) -> dict[str, Any] | None:
    if entry.result_subtype is None and entry.is_error is None:
        return None
    return {
        "is_error": bool(entry.is_error),
        "subtype": entry.result_subtype or "",
        "stop_reason": entry.stop_reason,
        "result": entry.final_reply,
    }
