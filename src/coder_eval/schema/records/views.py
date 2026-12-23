"""Pure views over a stored trajectory: the numbers nobody stores twice.

The tool list per turn, the command statistics, the visible-turn count and the timing buckets
are all functions of the trajectory, so they are computed here rather than written into a
record. An overage is a view too — a stored one would drift from the target it compares
against.

Everything here is total: a missing trajectory or an unmeasured bucket yields ``None``, never a
fabricated zero.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Iterable, Sequence
from datetime import datetime
from typing import Any, Literal, NamedTuple

from pydantic import Field

from coder_eval.schema.inputs.limits import RunLimits
from coder_eval.schema.records.atif import ContentPart, Step, Trajectory
from coder_eval.schema.records.common import Millis, Outcome, Part, Timing, sum_int_measured, sum_measured
from coder_eval.schema.records.execution import ExecutionRecord
from coder_eval.schema.records.extension import (
    FAILED_STATUSES,
    AgentStepExtension,
    ObservationExtension,
    ObservationStatus,
    ToolCallExtension,
    TrajectoryExtension,
    TurnEntry,
    UserStepExtension,
    agent_extension,
    extension_of,
)
from coder_eval.schema.records.plan import TaskPlan


CRASHED_OUTCOMES: frozenset[Outcome] = frozenset({Outcome.CRASHED, Outcome.TIMEOUT})
"""0.12.7 marks a timed-out turn crashed; a stop the run asked for was no crash."""

CAP_FLAGS: dict[Outcome, str] = {
    Outcome.TOOL_CALL_CAP: "tool_calls_exhausted",
    Outcome.MODEL_TURN_CAP: "max_turns_exhausted",
}
"""Each structural cap's flag: a `RowSummary` field and a ``task.json`` key."""

_SLOWEST_COMMANDS = 5
_CHARS_PER_TOKEN = 4
_SEQUENCE_LENGTH = 3


class ToolCallView(NamedTuple):
    """One tool call rebuilt from its ATIF call, its observation and their extensions.

    The fourteen fields 0.12.7's ``CommandTelemetry`` carried, plus ``result_tokens``, the
    ``(turn, attempt)`` the call belongs to — which 0.12.7 read off its owning record —
    and ``native_name``. ``tool_name`` is the CANONICAL name, as 0.12.7's telemetry was:
    a decoder maps its vendor's spelling before the call is recorded, so the statistics compare
    across harnesses.
    """

    turn: int
    attempt: int
    tool_name: str
    native_name: str
    tool_id: str
    assistant_turn_index: int | None
    timestamp: datetime | None
    duration_ms: float | None
    generation_completed_at: datetime | None
    execution_started_at: datetime | None
    execution_completed_at: datetime | None
    parameters: dict[str, Any]
    result_status: ObservationStatus | None
    result_summary: str | None
    error_message: str | None
    result_data: dict[str, Any] | list[Any] | None
    sequence_number: int | None
    thread_id: str | None

    @property
    def result_tokens(self) -> int:
        """Approximate size of the result the model received: ``ceil(len / 4)``, ``0`` when empty."""
        if not self.result_summary:
            return 0
        return -(-len(self.result_summary) // _CHARS_PER_TOKEN)


class SlowestCommand(Part):
    """One entry of the slowest-commands ranking. Only a timed call is eligible."""

    tool: str = Field(description="The tool name.")
    duration_ms: Millis = Field(description="How long it ran.")
    parameters: dict[str, Any] = Field(default_factory=dict, description="The call's arguments.")
    tool_id: str | None = Field(default=None, description="The tool invocation id.")


class CommandStatistics(Part):
    """Aggregated tool-call statistics over a whole replicate."""

    total_commands: int = Field(description="Tool calls the agent issued, crashed partials included.")
    commands_by_tool: dict[str, int] = Field(default_factory=dict, description="Tool name -> call count.")
    total_command_time_ms: Millis = Field(default=0.0, description="Sum of the timed calls' durations.")
    avg_command_time_ms: Millis | None = Field(default=None, description="Mean duration; None when none was timed.")
    slowest_commands: list[SlowestCommand] = Field(default_factory=list, description="The five slowest timed calls.")
    successful_commands: int = Field(default=0, description="Calls the harness reported as succeeded.")
    failed_commands: int = Field(default=0, description="Calls the harness reported as failed.")
    unknown_commands: int = Field(default=0, description="Calls whose status the harness never reported.")
    success_rate: float | None = Field(  # noqa: R03 reason: a 0-100 percentage the 0.12.7 row publishes, not a 0-1 Score docs/design/architecture.md#records
        default=None, description="Percentage of KNOWN calls that succeeded; None when no call reported a status."
    )
    most_common_sequence: str | None = Field(default=None, description="The most frequent three-call sequence.")


def trajectory_extension(trajectory: Trajectory) -> TrajectoryExtension | None:
    """The coder-eval extension on the trajectory root, or ``None`` on a foreign ATIF document."""
    return extension_of(trajectory.extra, TrajectoryExtension)


def agent_steps(trajectory: Trajectory, turn: int | None = None, attempt: int | None = None) -> list[Step]:
    """The agent steps of one turn or attempt, or of the whole trajectory when both are ``None``."""
    return [step for step, extension in _agent_steps(trajectory) if _selects(extension, turn, attempt)]


def assistant_turn_count(trajectory: Trajectory, turn: int, attempt: int | None = None) -> int | None:
    """Agent messages the harness counted for that attempt, or ``None`` when it counted none.

    The harness's own number, read back from the turn entry rather than counted off the steps:
    a harness that splits one generation into several emissions reports one turn, not several,
    and the two have never agreed on a recorded run.
    """
    counts = [
        entry.assistant_turns
        for entry in turn_entries(trajectory)
        if entry.turn == turn and (attempt is None or entry.attempt == attempt)
    ]
    return sum_int_measured(counts)


def tool_calls(trajectory: Trajectory, turn: int | None = None, attempt: int | None = None) -> list[ToolCallView]:
    """Every tool call of one turn or attempt, or of the whole trajectory, in step order.

    ``assistant_turn_index`` is the harness's own report of which agent message issued the
    call, not the step's position: a harness that did not report one leaves it ``None``, and a
    position would claim a fact nobody recorded.

    A sub-agent's calls are included, as 0.12.7's ``turn.commands`` included them: the
    call-counting criteria read this.
    """
    return [
        call
        for step, extension in _agent_steps(trajectory)
        if _selects(extension, turn, attempt)
        for call in _tool_calls_of_step(step, extension)
    ]


def statistics_of(replicates: Sequence[Sequence[ToolCallView]]) -> CommandStatistics:
    """The ten aggregate numbers over the calls of one replicate or of a run's pool of them.

    One call list per replicate: a three-call sequence never spans two replicates.
    """
    calls = [call for replicate in replicates for call in replicate]
    if not calls:
        return CommandStatistics(total_commands=0)

    by_tool: dict[str, int] = {}
    for call in calls:
        by_tool[call.tool_name] = by_tool.get(call.tool_name, 0) + 1

    timed = [(call.duration_ms, call) for call in calls if call.duration_ms is not None]
    total_time = sum(duration for duration, _ in timed)
    successful = sum(1 for call in calls if call.result_status == "success")
    failed = sum(1 for call in calls if call.result_status in FAILED_STATUSES)
    known = successful + failed

    return CommandStatistics(
        total_commands=len(calls),
        commands_by_tool=by_tool,
        total_command_time_ms=total_time,
        avg_command_time_ms=total_time / len(timed) if timed else None,
        slowest_commands=[
            SlowestCommand(tool=call.tool_name, duration_ms=duration, parameters=call.parameters, tool_id=call.tool_id)
            for duration, call in sorted(timed, key=lambda pair: pair[0], reverse=True)[:_SLOWEST_COMMANDS]
        ],
        successful_commands=successful,
        failed_commands=failed,
        unknown_commands=len(calls) - known,
        success_rate=(successful / known * 100) if known else None,
        most_common_sequence=_most_common_sequence(replicates),
    )


def has_final_reply(entries: Iterable[TurnEntry]) -> bool:
    """True when any turn produced a non-empty final reply."""
    return any(entry.final_reply is not None and entry.final_reply.strip() for entry in entries)


def visible_turn_count(calls: Sequence[ToolCallView], entries: Iterable[TurnEntry]) -> int:
    """Entries the timeline renders: one per tool call, plus one for a final reply."""
    return len(calls) + (1 if has_final_reply(entries) else 0)


def crashed(entry: TurnEntry) -> bool:
    """Whether the attempt failed mid-way, as task.json, run.json and the reports count it."""
    return entry.outcome in CRASHED_OUTCOMES


def hit_tool_call_cap(entries: Iterable[TurnEntry]) -> bool:
    """True when any attempt was ended by the tool-call cap.

    The flag is sticky, as in 0.12.7: a turn that hit ``max_tool_calls`` marks the whole replicate
    even when a later turn finished cleanly and the criteria then passed.
    """
    return any(entry.hit_tool_call_cap for entry in entries)


def iteration_count(entries: Iterable[TurnEntry]) -> int:
    """Turns completed, not turn records: a retried turn counts once."""
    return len({entry.turn for entry in entries})


def cap_flags(execution: ExecutionRecord, entries: Iterable[TurnEntry]) -> dict[str, bool]:
    """Which cap ended the replicate. The tool-call flag is sticky: an attempt that hit it counts."""
    flags = {flag: execution.outcome is outcome for outcome, flag in CAP_FLAGS.items()}
    if hit_tool_call_cap(entries):
        flags[CAP_FLAGS[Outcome.TOOL_CALL_CAP]] = True
    return flags


def commands_efficiency(expected: int | None, calls: Sequence[ToolCallView] | None) -> float | None:
    """The command efficiency of ``calls`` against ``expected``, or ``None`` without both (``calls`` is
    ``None`` when there is no trajectory)."""
    if calls is None or expected is None or expected < 1:
        return None
    return compute_commands_efficiency(len(calls), expected)


def launch_options(execution: ExecutionRecord) -> dict[str, Any] | None:
    """The vendor options the launch built, or ``None`` when the harness reported none."""
    options = execution.harness.applied.launch_options
    return None if options is None else dict(options)


def agent_config(task_plan: TaskPlan, *, mode: Literal["python", "json"] = "python") -> dict[str, Any] | None:
    """The resolved agent config, dumped from the concrete kind class."""
    task = task_plan.task
    if task is None or task.agent is None:
        return None
    return task.agent.model_dump(mode=mode)


def total_turns(entries: Iterable[TurnEntry]) -> int:
    """The harness's own inner-loop turn counts, summed over the replicate.

    An ``int``, not a measurement: the 0.12.7 row publishes ``0`` for a run whose harness
    counted nothing, and every consumer of the row reads it that way.
    """
    return sum(entry.harness_reported_turns or 0 for entry in entries)


def total_assistant_turns(entries: Iterable[TurnEntry]) -> int | None:
    """The harness's own agent-message counts across every attempt, or ``None`` when it kept none."""
    return sum_int_measured(entry.assistant_turns for entry in entries)


class DialogTurn(NamedTuple):
    """One answered attempt of a dialog turn: its logical ``turn``, its ``attempt``, the user's
    ``prompt``, the agent's ``reply`` (every message it wrote in the attempt, `turn_text`), and
    whether a later answered attempt of the same turn ``superseded`` it."""

    turn: int
    attempt: int
    prompt: str
    reply: str
    superseded: bool


def user_turns(trajectory: Trajectory) -> list[DialogTurn]:
    """The dialog: one `DialogTurn` per answered (turn, attempt), in step order.

    The prompt is the first user step of that attempt; the reply is that attempt's
    :func:`turn_text`, or an empty string when it left none. An attempt with no user step is
    skipped, because there was nothing the agent was answering, and so is an attempt
    :func:`answered_entries` drops; a skipped attempt supersedes nothing.
    """
    unanswered = _stop_only_attempts(trajectory)
    replies = {(entry.turn, entry.attempt): turn_text(trajectory, entry) or "" for entry in turn_entries(trajectory)}
    answered = [(key, prompt) for key, prompt in turn_prompts(trajectory).items() if key not in unanswered]
    last_attempt = {turn: attempt for (turn, attempt), _ in answered}
    return [
        DialogTurn(turn, attempt, prompt, replies.get((turn, attempt), ""), attempt != last_attempt[turn])
        for (turn, attempt), prompt in answered
    ]


def turn_prompts(trajectory: Trajectory) -> dict[tuple[int, int], str]:
    """The prompt each ``(turn, attempt)`` received, in step order: the text of its first user step,
    the simulator's included. An attempt with no user step has no entry."""
    prompts: dict[tuple[int, int], str] = {}
    for step, extension in _user_steps(trajectory):
        prompts.setdefault((extension.turn, extension.attempt), _result_text(step.message) or "")
    return prompts


def turn_text(trajectory: Trajectory, entry: TurnEntry) -> str | None:
    """Everything the agent wrote in one attempt: each main-thread agent message, in step order,
    with a blank line between two messages.

    A question that the agent asked before its last message is part of its answer, so a reader of
    the turn gets every message, not only the final reply. When no step of the attempt carries text
    (a 0.12.7 codex turn), the entry's ``agent_output``, else its ``final_reply``. ``None`` when the
    attempt wrote nothing.
    """
    messages = [
        text
        for step, extension in _agent_steps(trajectory)
        if extension.thread_id is None
        and _selects(extension, entry.turn, entry.attempt)
        and (text := message_text(step.message).strip())
    ]
    return "\n\n".join(messages) or entry.agent_output or entry.final_reply or None


def answered_entries(trajectory: Trajectory) -> list[TurnEntry]:
    """The turn entries a judge reads as the dialog's turns: every entry but a stop-only attempt.

    A stop-only attempt has a user step whose simulator requested the stop, and no agent step: the
    shape of 0.12.7's post-grade stop record, which no agent answered.
    """
    unanswered = _stop_only_attempts(trajectory)
    return [entry for entry in turn_entries(trajectory) if (entry.turn, entry.attempt) not in unanswered]


def last_call_context(trajectory: Trajectory, turn: int, attempt: int) -> int | None:
    """The prompt size of the attempt's last main-thread model call, cache reads and writes included.

    Every main-thread step of the attempt that shares the last step's ``message_id`` is summed, so
    a message split over emissions counts once whichever emission a decoder booked its input on.
    ``None`` when the attempt has no main-thread step or nothing was measured.
    """
    main = [
        extension
        for _, extension in _agent_steps(trajectory)
        if extension.thread_id is None and _selects(extension, turn, attempt)
    ]
    if not main:
        return None
    last = main[-1]
    calls = [extension for extension in main if extension.message_id == last.message_id]
    return sum_int_measured(
        extension.usage.prompt_total() for extension in (calls if last.message_id is not None else [last])
    )


def turn_entries(trajectory: Trajectory) -> list[TurnEntry]:
    """The turn entries of the extension, or an empty list on a foreign ATIF document."""
    extension = trajectory_extension(trajectory)
    return extension.turns if extension is not None else []


def bucket_sums(entries: Iterable[TurnEntry]) -> Timing:
    """The four buckets over these turns, each summed once; ``None`` where no turn measured it."""
    turns = list(entries)
    return Timing(
        head_ms=sum_measured(entry.timing.head_ms for entry in turns),
        generation_ms=sum_measured(entry.timing.generation_ms for entry in turns),
        tool_ms=sum_measured(entry.timing.tool_ms for entry in turns),
        tail_ms=sum_measured(entry.timing.tail_ms for entry in turns),
    )


def agent_wall_ms(entries: Iterable[TurnEntry]) -> float | None:
    """The agent's own wall clock: its turns summed, without setup, grading or a simulated user.

    ``None`` when no turn was timed (R04); a timed zero counts.
    """
    return sum_measured(entry.duration_ms for entry in entries)


def compute_commands_efficiency(actual: int, expected: int) -> float:
    """``expected / max(actual, expected)``, or ``0.0`` when nothing ran. ``expected`` must be >= 1."""
    if expected < 1:
        raise ValueError(f"expected must be >= 1, got {expected}")
    if actual == 0:
        return 0.0
    return expected / max(actual, expected)


def recorded_run_limit(task_plan: TaskPlan, read: Callable[[RunLimits], int | None]) -> int | None:
    """The positive limit ``read`` takes from the ``run_limits`` the plan resolved, else ``None``."""
    limits = task_plan.task.run_limits if task_plan.task is not None else None
    value = read(limits) if limits is not None else None
    return value if value is not None and value >= 1 else None


def expected_tool_calls_overage(task_plan: TaskPlan, visible_turns: int | None) -> tuple[int, int] | None:
    """``(visible_turns, expected)`` when the visible events exceed the target, else ``None``;
    ``visible_turns`` is ``None`` when there is no trajectory."""
    expected = recorded_run_limit(task_plan, lambda limits: limits.expected_tool_calls)
    if expected is None or visible_turns is None:
        return None
    return (visible_turns, expected) if visible_turns > expected else None


def expected_turns_overage(task_plan: TaskPlan, execution: ExecutionRecord) -> tuple[int, int] | None:
    """``(model_turns, expected)`` when the counted model turns exceed the target, else ``None``."""
    expected = recorded_run_limit(task_plan, lambda limits: limits.expected_turns)
    model_turns = execution.model_turns
    if expected is None or model_turns is None or model_turns <= expected:
        return None
    return model_turns, expected


def _agent_steps(trajectory: Trajectory) -> list[tuple[Step, AgentStepExtension]]:
    """Every agent step that carries a coder-eval extension, paired with it, in order."""
    return [(step, extension) for step in trajectory.steps if (extension := agent_extension(step)) is not None]


def _user_steps(trajectory: Trajectory) -> list[tuple[Step, UserStepExtension]]:
    """Every user step that carries a coder-eval extension, paired with it, in order."""
    pairs: list[tuple[Step, UserStepExtension]] = []
    for step in trajectory.steps:
        if step.source != "user":
            continue
        extension = extension_of(step.extra, UserStepExtension)
        if extension is not None:
            pairs.append((step, extension))
    return pairs


def _stop_only_attempts(trajectory: Trajectory) -> set[tuple[int, int]]:
    """The (turn, attempt) pairs whose user step requested the stop and that no agent step answered."""
    stops = {
        (extension.turn, extension.attempt)
        for _, extension in _user_steps(trajectory)
        if extension.simulator is not None and extension.simulator.stop_requested is True
    }
    return stops - {(extension.turn, extension.attempt) for _, extension in _agent_steps(trajectory)}


def message_text(content: str | list[ContentPart] | None) -> str:
    """A message's text parts joined with nothing between them; ``""`` for no message."""
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    return "".join(part.text or "" for part in content)


def _result_text(content: str | list[ContentPart] | None) -> str | None:
    """A tool result as 0.12.7 recorded it: one string, or ``None`` when there was none.

    ATIF allows a multimodal result; its text parts joined by a newline are what a reader of
    the old ``result_summary`` saw, and what ``result_tokens`` measures.
    """
    if content is None or isinstance(content, str):
        return content
    parts = [part.text for part in content if part.text is not None]
    return "\n".join(parts) if parts else None


def _selects(extension: AgentStepExtension, turn: int | None, attempt: int | None) -> bool:
    return (turn is None or extension.turn == turn) and (attempt is None or extension.attempt == attempt)


def _tool_calls_of_step(step: Step, extension: AgentStepExtension) -> list[ToolCallView]:
    if not step.tool_calls:
        return []
    observations = {
        result.source_call_id: result
        for result in (step.observation.results if step.observation is not None else [])
        if result.source_call_id is not None
    }
    out: list[ToolCallView] = []
    for call in step.tool_calls:
        call_extra = extension_of(call.extra, ToolCallExtension) or ToolCallExtension()
        result = observations.get(call.tool_call_id)
        result_extra = (
            extension_of(result.extra, ObservationExtension) if result is not None else None
        ) or ObservationExtension()
        content = _result_text(result.content) if result is not None else None
        out.append(
            ToolCallView(
                turn=extension.turn,
                attempt=extension.attempt,
                tool_name=call_extra.canonical_name or call.function_name,
                native_name=call_extra.native_name or call.function_name,
                tool_id=call.tool_call_id,
                assistant_turn_index=call_extra.assistant_turn_index,
                timestamp=call_extra.issued_at,
                duration_ms=result_extra.duration_ms,
                generation_completed_at=call_extra.generation_completed_at,
                execution_started_at=result_extra.execution_started_at,
                execution_completed_at=result_extra.execution_completed_at,
                parameters=call.arguments,
                result_status=result_extra.status,
                result_summary=content,
                error_message=result_extra.error_message,
                result_data=result_extra.result_data,
                sequence_number=call_extra.sequence,
                thread_id=extension.thread_id,
            )
        )
    return out


def _most_common_sequence(replicates: Sequence[Sequence[ToolCallView]]) -> str | None:
    """The most frequent three-call sequence, within one attempt of one replicate, in step order.

    A tie is broken by first appearance, which is what ``Counter.most_common`` does and what
    0.12.7's per-turn scan produced.
    """
    by_attempt: dict[tuple[int, int, int], list[str]] = {}
    for position, calls in enumerate(replicates):
        for call in calls:
            by_attempt.setdefault((position, call.turn, call.attempt), []).append(call.tool_name)
    sequences = [
        " → ".join(names[index : index + _SEQUENCE_LENGTH])
        for names in by_attempt.values()
        for index in range(len(names) - _SEQUENCE_LENGTH + 1)
    ]
    if not sequences:
        return None
    return Counter(sequences).most_common(1)[0][0]
