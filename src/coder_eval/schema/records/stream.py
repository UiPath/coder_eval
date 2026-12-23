"""``stream.jsonl``: one line per raw record a harness produced, plus the runner's own events.

The stream is the truth (arch#rule-raw-stream-truth): the trajectory and the execution record are folded
from it, and ``coder_eval.harness.replay`` re-derives them from the stored bytes. One file, one
``src`` discriminator, and no ``schema_version`` — a line is not a record.

A runner line is closed: :data:`RunnerLine` is a union of seventeen event models discriminated by
``event``, nested inside the ``src`` union, so an unknown event and an unknown key are both
refused at the parse.

Every ``t`` here is ``kernel.timing.utc_now()`` — naive UTC in memory, written with a ``Z``: the
one basis a stored stream keeps on whichever host later replays it, and the basis a harness's
own epoch stamps convert into.
"""

from __future__ import annotations

import json
from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, model_validator

from coder_eval.schema.inputs.harness_contract import RawKind
from coder_eval.schema.records.common import AttemptOutcome, Outcome, Stamp, StopOutcome
from coder_eval.schema.records.execution import (
    BudgetName,
    CommandResult,
    DialogInfo,
    EarlyStopInfo,
    ExecutionError,
    WorkspaceInfo,
)


HarnessSource = Literal["stdout", "stderr", "stdin", "sdk", "recorder", "follow"]
"""Where a harness line came from. ``stdin`` is what the host wrote to the CLI, so a replay has
both directions; ``recorder`` comes from the CLI recorder shim inside the environment; ``follow``
is one record of a file that the launch names in ``CliLaunch.follow``."""

FOLLOWED_STREAM_PATTERN = r"^[a-z][a-z0-9_]*$"
"""What a followed file's stream name must match: a lower-case letter, then lower-case letters,
digits and underscores."""

Phase = Literal["build", "pre_run", "turns", "post_run", "grade"]
"""The phases a runner brackets. ``grade`` is written but folds into no execution bucket."""


class HarnessLine(BaseModel):
    """One raw line the harness produced, or the host wrote to it, host-stamped and unfiltered."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    t: Stamp = Field(description="The runner's clock when the line was ingested, in UTC.")
    turn: int = Field(ge=0, description="The turn this line belongs to; 0 outside a turn.")
    attempt: int = Field(ge=0, description="The attempt this line belongs to; 0 outside a turn.")
    src: HarnessSource = Field(description="Which side of the conversation the line came from.")
    line: str = Field(description="The raw vendor JSON or text, exactly as it was read or written.")
    recorded_at: Stamp | None = Field(
        default=None,
        description=(
            "The shim's own clock on a recorder line, in UTC like t. "
            "None on every other src, where t is the only clock."
        ),
    )
    stream: str | None = Field(
        default=None,
        pattern=FOLLOWED_STREAM_PATTERN,
        description="The stream name of a followed file on a follow line. None on every other src.",
    )

    @model_validator(mode="after")
    def _stream_named_exactly_on_a_follow_line(self) -> Self:
        if (self.src == "follow") != (self.stream is not None):
            raise ValueError("a follow line names its stream, and a line of any other src names none")
        return self


class RunnerEvent(BaseModel):
    """What every runner line carries. Frozen and closed: a written line is never edited."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    t: Stamp = Field(description="The runner's clock when the event happened, in UTC.")
    turn: int = Field(ge=0, description="The turn this event belongs to; 0 outside a turn.")
    attempt: int = Field(ge=0, description="The attempt this event belongs to; 0 outside a turn.")
    src: Literal["runner"] = Field(default="runner", description="Marks the line as a runner event.")


class StreamOpened(RunnerEvent):
    """The header. It must be the first line, and it says what the rest of the stream holds."""

    event: Literal["stream_opened"] = "stream_opened"
    raw_kind: RawKind = Field(description="What a harness line's `line` holds.")
    harness_kind: str = Field(description="The registered harness kind that produced the stream.")
    harness_version: str | None = Field(default=None, description="The harness CLI version, when one was probed.")
    sdk_package: str | None = Field(default=None, description="The SDK distribution a replay must have installed.")
    sdk_version: str | None = Field(default=None, description="The SDK version the stream was recorded against.")

    @model_validator(mode="after")
    def _sdk_fields_match_the_raw_kind(self) -> Self:
        """A replay refuses an ``sdk_message`` stream whose package is missing, so both are required.

        A ``cli_line`` stream imports nothing, so naming a package would describe a check that
        never runs.
        """
        named = self.sdk_package is not None and self.sdk_version is not None
        if self.raw_kind == "sdk_message" and not named:
            raise ValueError("an sdk_message stream must name sdk_package and sdk_version")
        if self.raw_kind == "cli_line" and (self.sdk_package is not None or self.sdk_version is not None):
            raise ValueError("a cli_line stream names no SDK: nothing imports one to replay it")
        return self


class PhaseStarted(RunnerEvent):
    """A phase opened. Its duration is the gap to the matching ``phase_ended``."""

    event: Literal["phase_started"] = "phase_started"
    phase: Phase = Field(description="Which phase opened.")


class PhaseEnded(RunnerEvent):
    """A phase closed, carrying the command results it produced."""

    event: Literal["phase_ended"] = "phase_ended"
    phase: Phase = Field(description="Which phase closed.")
    commands: list[CommandResult] = Field(default_factory=list, description="The pre_run or post_run results.")


class InTurn(RunnerEvent):
    """A line that exists only inside a turn, so ``turn`` and ``attempt`` are both one-based.

    ``RunnerEvent`` allows ``0`` for a line outside a turn. An attempt line that claimed to be
    outside one would number an attempt ``0``, which then reads as the first attempt as well.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    @model_validator(mode="after")
    def _numbered_from_one(self) -> Self:
        if self.turn < 1 or self.attempt < 1:
            raise ValueError(f"{self.__class__.__name__} belongs to a turn, so turn and attempt count from 1")
        return self


class AttemptStarted(InTurn):
    """A try at a turn began, and why the runner is trying again."""

    event: Literal["attempt_started"] = "attempt_started"
    reason: str | None = Field(default=None, description="Why a retry happened; None on the first attempt.")
    delay_s: float | None = Field(default=None, description="How long the runner waited before this attempt.")


class ProcessSpawned(RunnerEvent):
    """A process started, and who owns its lifetime."""

    event: Literal["process_spawned"] = "process_spawned"
    pid: int | None = Field(default=None, description="The process id, when the runner could see one.")
    owner: Literal["runner"] = Field(
        description="Who reaps it: always 'runner'. The process is a cli child or the session adapter the "
        + "runner spawned; for the adapter, this line marks its start in the attempt that waited for it."
    )


class StallDetected(RunnerEvent):
    """The stream went quiet for longer than the stall budget."""

    event: Literal["stall_detected"] = "stall_detected"
    stall_seconds: int = Field(ge=0, description="How long nothing arrived.")


class StopRequested(RunnerEvent):
    """The monitor latched a stop, and the outcome it makes of the attempt.

    The runner then kills the child, unless the child has already ended: the latch that closes an
    ended attempt writes this line with no stop sent and no kill.
    """

    event: Literal["stop_requested"] = "stop_requested"
    outcome: StopOutcome = Field(description="The outcome the requested stop makes of the attempt.")


class DeadlineExpired(RunnerEvent):
    """A wall-clock budget ran out."""

    event: Literal["deadline_expired"] = "deadline_expired"
    budget_s: float = Field(description="The budget that expired, in seconds.")
    scope: Literal["turn", "task"] = Field(description="Which budget it was.")


class InterruptSent(RunnerEvent):
    """The runner asked the harness to stop. It records the runner's act, not that the stop landed."""

    event: Literal["interrupt_sent"] = "interrupt_sent"
    signal: str = Field(
        description="What the runner sent. 'SIGINT' on the cli arm: a signal to the process group the "
        + "runner spawned. 'stop' on the adapter arm: a stop line on the session adapter's stdin. On "
        + "Windows, which has no group signal, 'SIGINT' names the interrupt step, a tree kill there."
    )


class ReapDone(RunnerEvent):
    """The runner finished reaping, and what it found."""

    event: Literal["reap_done"] = "reap_done"
    signal: str = Field(
        description="What ended the reap. On the cli arm, the signal the child ended on: 'SIGINT', or "
        + "'SIGKILL' when it ignored the interrupt. On the adapter arm, 'stop' when the adapter ended the "
        + "turn and is kept (exit_code is then the exit code of a vendor child it reaped), and 'SIGKILL' "
        + "when the runner retired it. On Windows, which has no group signal, 'SIGINT' names the interrupt "
        + "step, a tree kill there."
    )
    exit_code: int | None = Field(default=None, description="The exit code, when one was collected.")
    swept_pids: int = Field(default=0, ge=0, description="Survivors the sweep had to kill.")


class ProcessExited(RunnerEvent):
    """The harness process ended."""

    event: Literal["process_exited"] = "process_exited"
    exit_code: int | None = Field(default=None, description="The exit code, when one was collected.")
    deliberate: bool = Field(default=False, description="Whether the runner ended it on purpose.")


class AttemptEnded(InTurn):
    """One attempt at one turn finished, and how."""

    event: Literal["attempt_ended"] = "attempt_ended"
    outcome: AttemptOutcome = Field(description="How the attempt ended.")
    tool_calls: int | None = Field(
        default=None, description="Tool calls the attempt started, on every thread, finished or not."
    )
    error: str | None = Field(default=None, description="The failure text, when it failed.")
    finish_outcome: AttemptOutcome | None = Field(
        default=None,
        description="The outcome Harness.finish was told, when a budget that the closing facts crossed changed "
        + "the outcome after finish; None when finish was told closing_outcome of outcome: the outcome "
        + "of this line after the empty-turn rule.",
    )


class BudgetLatched(RunnerEvent):
    """A budget breach the monitor latched, with the figures that tripped it."""

    event: Literal["budget_latched"] = "budget_latched"
    budget: BudgetName = Field(description="Which budget the run is over.")
    actual: float = Field(description="What was measured.")
    limit: float = Field(description="What the cap allowed.")


class EarlyStopFired(RunnerEvent):
    """An armed live criterion decided the run."""

    event: Literal["early_stop_fired"] = "early_stop_fired"
    info: EarlyStopInfo = Field(description="Why and when it fired.")


class OutcomeEvent(RunnerEvent):
    """How the execute phase ended, and what only the runner knows.

    The last line, unless the task has a `post_run`: its phase lines follow, after the grade.
    """

    event: Literal["outcome"] = "outcome"
    outcome: Outcome = Field(description="How the agent phase ended.")
    error: ExecutionError | None = Field(default=None, description="Why it failed, when it did.")
    model_turns: int | None = Field(default=None, description="Main-thread model turns the monitor counted.")
    dialog: DialogInfo | None = Field(default=None, description="The simulated dialog, in dialog mode.")
    workspace: WorkspaceInfo | None = Field(default=None, description="Where the agent's files ended up.")


class FollowedFileRewritten(RunnerEvent):
    """A followed file shrank, changed the bytes already read, or is gone.

    The bytes up to the last newline at the read that saw the rewrite are not handed on; later
    appends are. A file that is gone and appears again continues after the bytes already read when
    it starts with them; otherwise it is read from its start.
    """

    event: Literal["followed_file_rewritten"] = "followed_file_rewritten"
    stream: str = Field(pattern=FOLLOWED_STREAM_PATTERN, description="The stream name of the followed file.")
    path: str = Field(description="The matched path of the file in the environment.")
    offset: int = Field(ge=0, description="The bytes the follower treats as consumed.")
    size: int | None = Field(ge=0, description="The file's size now; None when it is gone.")


class FollowedFileSilent(RunnerEvent):
    """A followed file stored no line in an attempt whose decoder opened a generation, so no mid-turn limit or
    stall reading came from it."""

    event: Literal["followed_file_silent"] = "followed_file_silent"
    stream: str = Field(pattern=FOLLOWED_STREAM_PATTERN, description="The stream name of the followed file.")


RunnerLine = Annotated[
    StreamOpened
    | PhaseStarted
    | PhaseEnded
    | AttemptStarted
    | ProcessSpawned
    | StallDetected
    | StopRequested
    | DeadlineExpired
    | InterruptSent
    | ReapDone
    | ProcessExited
    | AttemptEnded
    | BudgetLatched
    | EarlyStopFired
    | OutcomeEvent
    | FollowedFileRewritten
    | FollowedFileSilent,
    Field(discriminator="event"),
]
"""One thing the runner decided or observed, discriminated by ``event``."""

StreamLine = Annotated[HarnessLine | RunnerLine, Field(discriminator="src")]
"""One line of ``stream.jsonl``, discriminated by ``src``."""

_STREAM_LINE = TypeAdapter[HarnessLine | RunnerLine](StreamLine)


def parse_stream_line(text: str) -> HarnessLine | RunnerLine:
    """Validate one JSON line of ``stream.jsonl``.

    An unknown ``src``, an unknown ``event`` and an unknown key are all validation errors.
    """
    return _STREAM_LINE.validate_python(json.loads(text))
