"""A foreign ATIF file, read as a trajectory the checkers can grade.

The checkers read agent steps through their ``AgentStepExtension``, and a tool call's outcome
through its ``ObservationExtension``. Another agent's ATIF file carries neither, so each missing
one is added: the turn is the number of user steps so far (at least 1), and the status and
duration come from ``extra["result_status"]`` and ``extra["duration_ms"]`` where the writer put
them. An extension a step or a result already carries is kept. Every extension the file
does carry is validated on read, so a malformed one is refused before anything is stored.
"""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any, cast, get_args

from coder_eval.schema.records.atif import Observation, ObservationResult, Step, ToolCall, Trajectory
from coder_eval.schema.records.extension import (
    EXTENSION_KEY,
    AgentStepExtension,
    ObservationExtension,
    ObservationStatus,
    ToolCallExtension,
    TrajectoryExtension,
    UserStepExtension,
    agent_extension,
    extension_of,
)
from coder_eval.schema.records.extension import with_extension as extra_with


_STATUSES: frozenset[str] = frozenset(get_args(ObservationStatus))


def read_trajectory(path: Path) -> Trajectory:
    """Parse an ATIF file and add the extensions it lacks.

    Raises:
        ValidationError: the file is not ATIF v1 JSON, or an extension it carries is malformed.
        OSError: the file cannot be read.
    """
    trajectory = Trajectory.model_validate_json(path.read_bytes())
    _check_extensions(trajectory)
    return with_extension(trajectory)


def with_extension(trajectory: Trajectory) -> Trajectory:
    """``trajectory`` with an extension on every agent step and tool result; the input is not changed."""
    steps: list[Step] = []
    turn = 0
    for step in trajectory.steps:
        if step.source == "user":
            turn += 1
        if step.source == "agent":
            step = _agent_step(step, max(turn, 1))
        steps.append(step)
    return trajectory.model_copy(update={"steps": steps})


def _check_extensions(trajectory: Trajectory) -> None:
    """Validate every ``coder_eval`` extension the file carries, at every level a reader reads."""
    extension_of(trajectory.extra, TrajectoryExtension)
    for step in trajectory.steps:
        if step.source == "agent":
            agent_extension(step)
        elif step.source == "user":
            extension_of(step.extra, UserStepExtension)
        for call in step.tool_calls or []:
            extension_of(call.extra, ToolCallExtension)
        for result in step.observation.results if step.observation is not None else []:
            extension_of(result.extra, ObservationExtension)


def _agent_step(step: Step, turn: int) -> Step:
    """The step with its extension and every result's; what it already carries is kept."""
    update: dict[str, Any] = {}
    if agent_extension(step) is None:
        update["extra"] = extra_with(step.extra, AgentStepExtension(turn=turn))
    if step.observation is not None:
        calls = {call.tool_call_id: call for call in step.tool_calls or []}
        results = [_result(result, calls.get(result.source_call_id or "")) for result in step.observation.results]
        update["observation"] = Observation(results=results)
    return step.model_copy(update=update) if update else step


def _result(result: ObservationResult, call: ToolCall | None) -> ObservationResult:
    if result.extra is not None and EXTENSION_KEY in result.extra:
        return result
    extras = [result.extra or {}, (call.extra or {}) if call is not None else {}]
    statuses = (extra.get("result_status") for extra in extras)
    status = next((value for value in statuses if isinstance(value, str) and value in _STATUSES), None)
    extension = ObservationExtension(
        status=cast(ObservationStatus | None, status), duration_ms=_duration(extras[0].get("duration_ms"))
    )
    return result.model_copy(update={"extra": extra_with(result.extra, extension)})


def _duration(value: object) -> float | None:
    """A finite number of milliseconds, or ``None`` for anything else a writer put there."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    try:
        duration = float(value)
    except OverflowError:
        return None
    return duration if math.isfinite(duration) else None
