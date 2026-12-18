"""One replicate's stored records, and the facts every reader derives from them, each computed once.

`RunStore.load` and the legacy reader build a :class:`Replicate`; the row, ``task.json``, the
reports, the reward and the bench read its facts rather than derive their own.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from functools import cached_property

from coder_eval.schema.records import views
from coder_eval.schema.records.atif import Trajectory
from coder_eval.schema.records.common import Timing
from coder_eval.schema.records.execution import ExecutionRecord
from coder_eval.schema.records.extension import TurnEntry
from coder_eval.schema.records.grade import Grade
from coder_eval.schema.records.plan import TaskPlan
from coder_eval.schema.status import FinalStatus, ReportBucket, report_bucket
from coder_eval.schema.status import status as final_status


def last_of(grades: Sequence[Grade]) -> Grade | None:
    """The current verdict: the last grade appended, or ``None`` before the first."""
    return grades[-1] if grades else None


@dataclass(frozen=True)
class Replicate:
    """Everything stored for one key. ``execution`` is ``None`` until the key has run."""

    task_plan: TaskPlan
    execution: ExecutionRecord | None
    trajectory: Trajectory | None
    grades: tuple[Grade, ...]

    def executed(self) -> ExecutionRecord:
        """The execution record, for a reader that has nothing to say about a key that never ran.

        Raises:
            ValueError: the replicate has no execution record.
        """
        if self.execution is None:
            raise ValueError(f"{self.task_plan.key.label} has no execution record")
        return self.execution

    @cached_property
    def last_grade(self) -> Grade | None:
        return last_of(self.grades)

    @cached_property
    def status(self) -> FinalStatus:
        return FinalStatus.NOT_GRADED if self.execution is None else final_status(self.execution, self.grades)

    @cached_property
    def category(self) -> ReportBucket:
        error = self.execution.error if self.execution is not None else None
        return report_bucket(self.status, boundary=error.boundary if error is not None else None)

    @cached_property
    def model_used(self) -> str | None:
        """The model the harness reported, else the model requested."""
        if self.execution is None:
            return None
        harness = self.execution.harness
        return harness.applied.model or harness.requested.model

    @cached_property
    def entries(self) -> tuple[TurnEntry, ...]:
        return tuple(views.turn_entries(self.trajectory)) if self.trajectory is not None else ()

    @cached_property
    def calls(self) -> tuple[views.ToolCallView, ...]:
        """Every tool call in step order, sub-agents' included; ``()`` without a trajectory."""
        return tuple(views.tool_calls(self.trajectory)) if self.trajectory is not None else ()

    def calls_of(self, turn: int, attempt: int) -> tuple[views.ToolCallView, ...]:
        return tuple(call for call in self.calls if call.turn == turn and call.attempt == attempt)

    @cached_property
    def _turn_prompts(self) -> dict[tuple[int, int], str]:
        return views.turn_prompts(self.trajectory) if self.trajectory is not None else {}

    @cached_property
    def timing(self) -> Timing:
        """The four buckets summed over the turns (:func:`views.bucket_sums`)."""
        return views.bucket_sums(self.entries)

    @cached_property
    def has_final_reply(self) -> bool:
        return views.has_final_reply(self.entries)

    @cached_property
    def visible_turns(self) -> int:
        """What the timeline renders: one per tool call, plus one for a final reply."""
        return views.visible_turn_count(self.calls, self.entries)

    @cached_property
    def iteration_count(self) -> int:
        return views.iteration_count(self.entries)

    @cached_property
    def cap_flags(self) -> dict[str, bool]:
        """Which cap ended the replicate; ``{}`` before it ran."""
        return views.cap_flags(self.execution, self.entries) if self.execution is not None else {}

    @cached_property
    def actual_commands(self) -> int | None:
        """The tool calls the agent issued; ``None`` without a trajectory."""
        return len(self.calls) if self.trajectory is not None else None

    @cached_property
    def expected_commands(self) -> int | None:
        """The task's ``expected_commands`` target, from the plan entry; ``None`` without a task."""
        task = self.task_plan.task
        return task.expected_commands if task is not None else None

    @cached_property
    def commands_efficiency(self) -> float | None:
        if self.execution is None:
            return None
        return views.commands_efficiency(
            self.expected_commands, self.calls if self.actual_commands is not None else None
        )

    @cached_property
    def total_turns(self) -> int:
        return views.total_turns(self.entries)

    @cached_property
    def total_assistant_turns(self) -> int | None:
        return views.total_assistant_turns(self.entries)

    @cached_property
    def tool_calls_overage(self) -> tuple[int, int] | None:
        """``(visible_turns, expected_tool_calls)`` when the visible events exceed the target."""
        visible = self.visible_turns if self.trajectory is not None else None
        return views.expected_tool_calls_overage(self.task_plan, visible)

    @cached_property
    def command_statistics(self) -> views.CommandStatistics | None:
        """The ten aggregate numbers over the calls; ``None`` without a trajectory."""
        return views.statistics_of([self.calls]) if self.trajectory is not None else None

    def turn_prompt(self, turn: int, attempt: int) -> str:
        """The prompt that opened the attempt (:func:`views.turn_prompts`); ``""`` when none was filed."""
        return self._turn_prompts.get((turn, attempt), "")
