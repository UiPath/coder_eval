"""The ATIF step shapes, built one way.

Two producers build these: the step-1 migration, which reads an old turn record, and the
kernel's reducer, which folds facts. They must agree field for field, or ``task_json_view``
reads a reduced trajectory differently from a migrated one — so the builders live here and both
callers use them.

ATIF splits a message into ``message`` / ``reasoning_content`` / ``tool_calls``, which loses the
original block order, the thinking signatures and each block's own text. Those live in the
extension instead (arch#records).
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from types import MappingProxyType
from typing import Any, Final

from coder_eval.schema.records.atif import (
    ContentPart,
    Metrics,
    Observation,
    ObservationResult,
    Step,
    ToolCall,
)
from coder_eval.schema.records.common import Usage, naive_utc, zulu
from coder_eval.schema.records.extension import (
    AgentStepExtension,
    Block,
    ObservationExtension,
    ObservationStatus,
    SimulatorInfo,
    SystemStepExtension,
    ToolCallExtension,
    UserStepExtension,
    with_extension,
)


PLACEHOLDER_STEP_ID = 1
"""What every builder writes into ``step_id``. The caller numbers the steps it owns.

ATIF requires ``step_id`` to run sequentially from 1 over the whole trajectory, which only the
caller assembling the list knows.
"""

CONTEXT_MANAGEMENT_KEY = "context_management"
"""The ``Step.extra`` key under which ATIF declares how a system step changes the agent's context."""

COMPACTION_MARKER: Final = MappingProxyType({"type": "compaction", "boundary": "replace"})
"""The ``context_management`` value of a compaction: the prior context was replaced."""

UNNUMBERED = 1
"""What a driver writes into ``turn`` and ``attempt`` on a user step it builds ahead of the turn.

`opening_user_step` stamps the real numbers over it: the reducer owns the numbering, and a
driver that computed its own would be a second writer of the same two facts.
"""


def user_step(
    *,
    turn: int,
    attempt: int,
    message: str,
    at: datetime | None = None,
    simulator: SimulatorInfo | None = None,
    raw_text: str | None = None,
    started_at: datetime | None = None,
    completed_at: datetime | None = None,
    generation_ms: float | None = None,
) -> Step:
    """The prompt that opened a turn, or an utterance a simulator produced.

    ``simulator`` is what tells the two apart: in dialog mode a turn has both, and they say
    different things. A turn's own prompt carries none.
    """
    return user_step_of(
        UserStepExtension(
            turn=turn,
            attempt=attempt,
            raw_text=raw_text,
            started_at=started_at,
            completed_at=completed_at,
            generation_ms=generation_ms,
            simulator=simulator,
        ),
        message=message,
        at=at,
    )


def user_step_of(extension: UserStepExtension, *, message: str, at: datetime | None = None) -> Step:
    """The user step one already-built extension describes. ``at`` is when the TURN opened."""
    return Step(
        step_id=PLACEHOLDER_STEP_ID,
        source="user",
        timestamp=_stamp(at),
        message=message,
        extra=with_extension(None, extension),
    )


def opening_user_step(
    turn: int, attempt: int, *, message: str, at: datetime | None = None, user: UserStepExtension | None = None
) -> Step:
    """The user step a turn opens with: the prompt, plus what a dialog driver put on it.

    A driver builds ``user`` from the simulator's own result, without knowing which attempt will
    send it; the turn and the attempt are stamped over whatever it carried, so a retry files the
    same utterance again under the attempt that re-sent it.
    """
    given = user if user is not None else UserStepExtension(turn=turn, attempt=attempt)
    return user_step_of(given.model_copy(update={"turn": turn, "attempt": attempt}), message=message, at=at)


def synthetic_agent_step(*, turn: int, attempt: int) -> Step:
    """A turn whose harness reported tool calls but no message still needs a step to hold them."""
    return Step(
        step_id=PLACEHOLDER_STEP_ID,
        source="agent",
        message=[],
        extra=with_extension(None, AgentStepExtension(turn=turn, attempt=attempt)),
    )


def compaction_step(extension: SystemStepExtension, *, at: datetime | None) -> Step:
    """Where a harness replaced its context, by the ATIF RFC's ``context_management`` convention
    (``rfcs/0001-trajectory-format.md``).

    The step has no observation: no CLI sends the summary on its boundary line, so the step
    records where the context was replaced, not what replaced it.
    """
    return Step(
        step_id=PLACEHOLDER_STEP_ID,
        source="system",
        timestamp=_stamp(at),
        message="Context compaction performed",
        extra=with_extension({CONTEXT_MANAGEMENT_KEY: dict(COMPACTION_MARKER)}, extension),
    )


def agent_step(
    *,
    turn: int,
    attempt: int,
    inner_turn: int | None = None,
    thread_id: str | None = None,
    parent_tool_call_id: str | None = None,
    model: str | None = None,
    message_id: str | None = None,
    stop_reason: str | None = None,
    blocks: Sequence[tuple[Block, str | None]] = (),
    usage: Usage | None = None,
    started_at: datetime | None = None,
    completed_at: datetime | None = None,
    generation_ms: float | None = None,
    first_output_latency_ms: float | None = None,
) -> Step:
    """One model generation.

    ``blocks`` pairs each block with its own text, and this decides where that text lands: a
    text block's becomes a ``ContentPart`` of the step's message, a thinking block's becomes
    ``reasoning_content``, and a kind ATIF has no home for keeps its text on ``Block.content``.
    The block itself keeps the order, the signature and the ids ATIF has no field for.
    """
    tokens = usage or Usage()
    texts = [text or "" for block, text in blocks if block.kind == "text"]
    thinking = [text or "" for block, text in blocks if block.kind == "thinking"]
    return Step(
        step_id=PLACEHOLDER_STEP_ID,
        source="agent",
        timestamp=_stamp(started_at),
        model_name=model,
        message=[ContentPart(type="text", text=text) for text in texts],
        reasoning_content="\n".join(thinking) if thinking else None,
        metrics=_metrics_of(tokens),
        extra=with_extension(
            None,
            AgentStepExtension(
                turn=turn,
                attempt=attempt,
                inner_turn=inner_turn,
                thread_id=thread_id,
                parent_tool_call_id=parent_tool_call_id,
                started_at=started_at,
                completed_at=completed_at,
                generation_ms=generation_ms,
                first_output_latency_ms=first_output_latency_ms,
                usage=tokens,
                message_id=message_id,
                stop_reason=stop_reason,
                blocks=[_with_own_text(block, text) for block, text in blocks],
            ),
        ),
    )


def _metrics_of(usage: Usage) -> Metrics | None:
    """ATIF's prompt total is the whole prompt; ``None`` when the harness reported nothing."""
    if usage.is_unreported():
        return None
    return Metrics(
        prompt_tokens=usage.prompt_total(),
        completion_tokens=usage.output,
        cached_tokens=usage.cache_read,
    )


def tool_call(
    *,
    call_id: str,
    canonical: str | None,
    native: str | None,
    arguments: dict[str, Any],
    sequence: int | None = None,
    assistant_turn_index: int | None = None,
    issued_at: datetime | None = None,
    generation_completed_at: datetime | None = None,
) -> ToolCall:
    """One tool invocation, with the names and stamps ATIF has no field for in its extension.

    ATIF's ``function_name`` is the CANONICAL name: a reader outside this project compares tool
    use across harnesses, which is what canonicalising is for. The name the harness itself used
    survives beside it, on the extension.
    """
    return ToolCall(
        tool_call_id=call_id,
        function_name=canonical or native or "unknown",
        arguments=arguments,
        extra=with_extension(
            None,
            ToolCallExtension(
                canonical_name=canonical,
                native_name=native,
                assistant_turn_index=assistant_turn_index,
                sequence=sequence,
                issued_at=issued_at,
                generation_completed_at=generation_completed_at,
            ),
        ),
    )


def observation_result(
    *,
    call_id: str,
    content: str | None = None,
    status: ObservationStatus | None = None,
    execution_started_at: datetime | None = None,
    execution_completed_at: datetime | None = None,
    duration_ms: float | None = None,
    error_message: str | None = None,
    result_data: dict[str, Any] | list[Any] | None = None,
) -> ObservationResult:
    """What one tool invocation returned."""
    return ObservationResult(
        source_call_id=call_id,
        content=content,
        extra=with_extension(
            None,
            ObservationExtension(
                status=status,
                execution_started_at=execution_started_at,
                execution_completed_at=execution_completed_at,
                duration_ms=duration_ms,
                error_message=error_message,
                result_data=result_data,
            ),
        ),
    )


def attach(step: Step, calls: Sequence[ToolCall], results: Sequence[ObservationResult]) -> Step:
    """Put calls and their results on one step.

    ATIF requires every ``source_call_id`` to name a ``tool_call_id`` on the SAME step, so the
    two lists travel together and a caller cannot split a call from its result.
    """
    return step.model_copy(update={"tool_calls": list(calls), "observation": Observation(results=list(results))})


_OWN_TEXT_KINDS = frozenset({"thinking", "tool_result"})
"""The block kinds whose text ATIF has no field for, so it stays on the block."""


def _with_own_text(block: Block, text: str | None) -> Block:
    """Put a block's text on it when ATIF has nowhere else for it, and nowhere else twice."""
    if block.kind not in _OWN_TEXT_KINDS or text is None:
        return block
    return block.model_copy(update={"content": text})


def _stamp(value: datetime | None) -> str | None:
    """ATIF's ``Step.timestamp`` is an ISO string; the extension keeps the typed stamp."""
    return zulu(naive_utc(value)) if value is not None else None
