"""One old turn record into its ATIF steps.

The shapes come from :mod:`coder_eval.schema.records.steps`, which the kernel's reducer also
builds from, so a migrated trajectory and a reduced one are the same object. What is here is the
reading of the old dict: which key holds what, and where 0.12.7 left a field unset.

Commands attach to the agent step their ``assistant_turn_index`` names; 0.12.7 left that
index unset on most calls, so the rest land on the turn's last agent step — which is where
0.12.7's own ATIF emitter put them.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from coder_eval.schema.records import steps as build
from coder_eval.schema.records.atif import ObservationResult, Step, ToolCall
from coder_eval.schema.records.common import Usage
from coder_eval.schema.records.extension import Block, SimulatorInfo


def steps_of_turn(turn: dict[str, Any], *, number: int, attempt: int, first_step: int) -> list[Step]:
    """Every step of one turn, numbered from ``first_step``.

    The turn's own input comes first, then each simulated user utterance, then the agent steps.
    """
    messages = turn.get("messages") or []
    users = [item for item in messages if item.get("role") == "user"]
    agents = [item for item in messages if item.get("role") == "assistant"]

    steps: list[Step] = [_turn_input_step(turn, number=number, attempt=attempt)]
    steps += [_user_step(item, number=number, attempt=attempt) for item in users]
    agent_from = len(steps)
    steps += [_agent_step(item, number=number, attempt=attempt, index=index) for index, item in enumerate(agents)]
    commands = turn.get("commands") or []
    if commands and not agents:
        steps.append(build.synthetic_agent_step(turn=number, attempt=attempt))

    _attach_commands(steps, commands, agents_from=agent_from)
    for offset, step in enumerate(steps):
        steps[offset] = step.model_copy(update={"step_id": first_step + offset})
    return steps


def _at(value: Any) -> datetime | None:
    """A stamp the old JSON wrote as an ISO string."""
    return datetime.fromisoformat(value) if isinstance(value, str) else None


def _user_step(message: dict[str, Any], *, number: int, attempt: int) -> Step:
    return build.user_step(
        turn=number,
        attempt=attempt,
        message=message.get("text") or "",
        at=_at(message.get("started_at")),
        raw_text=message.get("raw_text"),
        started_at=_at(message.get("started_at")),
        completed_at=_at(message.get("completed_at")),
        generation_ms=message.get("generation_duration_ms"),
        simulator=SimulatorInfo(
            model=message.get("model"),
            input_tokens=message.get("input_tokens"),
            output_tokens=message.get("output_tokens"),
            stop_requested=message.get("stop_requested"),
        ),
    )


def _turn_input_step(turn: dict[str, Any], *, number: int, attempt: int) -> Step:
    """The prompt the host sent to open the turn.

    It carries no simulator, which is what tells it apart from a simulated user's utterance: in
    dialog mode a turn has both, and the two say different things.
    """
    return build.user_step(
        turn=number, attempt=attempt, message=turn.get("user_input") or "", at=_at(turn.get("timestamp"))
    )


def _agent_step(message: dict[str, Any], *, number: int, attempt: int, index: int) -> Step:
    blocks = message.get("content_blocks") or []
    return build.agent_step(
        turn=number,
        attempt=attempt,
        inner_turn=index,
        parent_tool_call_id=message.get("parent_tool_use_id"),
        model=message.get("model"),
        message_id=message.get("message_id"),
        stop_reason=message.get("stop_reason"),
        blocks=[_block(item) for item in blocks],
        usage=Usage(
            uncached_input=message.get("input_tokens"),
            output=message.get("output_tokens"),
            cache_creation=message.get("cache_creation_tokens"),
            cache_read=message.get("cache_read_tokens"),
            reasoning=message.get("reasoning_tokens"),
        ),
        started_at=_at(message.get("started_at")),
        completed_at=_at(message.get("completed_at")),
        generation_ms=message.get("generation_duration_ms"),
    )


def _block(item: dict[str, Any]) -> tuple[Block, str | None]:
    """The block, and its own text beside it.

    Where that text lands is :func:`coder_eval.schema.records.steps.agent_step`'s rule, so the
    migration and the reducer cannot put it in two different places.
    """
    kind = item["block_type"]
    block = Block(
        kind=kind,
        sequence=item["sequence"],
        signature=item.get("signature"),
        tool_use_id=item.get("tool_use_id"),
        is_error=item.get("is_error"),
    )
    return block, item.get("thinking") if kind == "thinking" else item.get("text")


def _attach_commands(steps: list[Step], commands: list[dict[str, Any]], *, agents_from: int) -> None:
    """Put each command on the agent step it names, and the rest on the turn's last one."""
    agents = steps[agents_from:]
    if not agents:
        return
    by_step: dict[int, list[dict[str, Any]]] = {}
    for command in commands:
        index = command.get("assistant_turn_index")
        position = index if isinstance(index, int) and 0 <= index < len(agents) else len(agents) - 1
        by_step.setdefault(position, []).append(command)

    for position, own in by_step.items():
        agents[position] = build.attach(
            agents[position],
            [_tool_call(command) for command in own],
            [_observation_result(command) for command in own],
        )
    steps[agents_from:] = agents


def _tool_call(command: dict[str, Any]) -> ToolCall:
    return build.tool_call(
        call_id=command["tool_id"],
        canonical=command["tool_name"],
        native=command["tool_name"],
        arguments=command.get("parameters") or {},
        sequence=command.get("sequence_number"),
        assistant_turn_index=command.get("assistant_turn_index"),
        issued_at=_at(command.get("timestamp")),
        generation_completed_at=_at(command.get("generation_completed_at")),
    )


def _observation_result(command: dict[str, Any]) -> ObservationResult:
    return build.observation_result(
        call_id=command["tool_id"],
        content=command.get("result_summary"),
        status=command.get("result_status"),
        execution_started_at=_at(command.get("execution_started_at")),
        execution_completed_at=_at(command.get("execution_completed_at")),
        duration_ms=command.get("duration_ms"),
        error_message=command.get("error_message"),
        result_data=command.get("result_data"),
    )
