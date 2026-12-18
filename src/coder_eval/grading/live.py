"""The two live verdicts: `command_executed` and `skill_triggered` deciding mid-run (arch#turnmonitor).

Each is a `kernel.ports.LiveVerdict` over one criterion instance, deciding from the
trajectory alone through the same matchers the checkers use, so the live count and the final
score cannot disagree. `registry.armed_verdicts` builds the set the pipeline hands
`TurnRunner(armed=...)`.
"""

from __future__ import annotations

from coder_eval.grading.trajectory import all_engaged, compiled_patterns, matching_commands
from coder_eval.kernel.ports import Verdict
from coder_eval.schema.inputs.criteria import CommandExecutedCriterion, SkillTriggeredCriterion
from coder_eval.schema.inputs.criteria.base import LiveSuccessCriterion
from coder_eval.schema.records.atif import Trajectory
from coder_eval.schema.records.views import tool_calls


class CommandExecutedVerdict:
    """``fail`` once the count passes ``max_count``; ``pass`` once it reaches an unbounded ``min_count``.

    A bounded range never passes live: the pass is final only at the end of the run.
    """

    def __init__(self, criterion: CommandExecutedCriterion) -> None:
        self._criterion = criterion

    @property
    def criterion(self) -> LiveSuccessCriterion:
        return self._criterion

    def decide(self, trajectory: Trajectory) -> Verdict:
        matched = matching_commands(self._criterion, tool_calls(trajectory), *compiled_patterns(self._criterion)).labels
        count = len(matched)
        if self._criterion.max_count is not None and count > self._criterion.max_count:
            return "fail"
        if self._criterion.max_count is None and 0 < self._criterion.min_count <= count:
            return "pass"
        return "undecided"


class SkillTriggeredVerdict:
    """The any-engagement latch: decided the instant THIS skill is engaged, anywhere in the run.

    A positive criterion can only ever ``pass`` and a distractor only ever ``fail``; the absence
    of an engagement is never decidable mid-run.
    """

    def __init__(self, criterion: SkillTriggeredCriterion) -> None:
        self._criterion = criterion

    @property
    def criterion(self) -> LiveSuccessCriterion:
        return self._criterion

    def decide(self, trajectory: Trajectory) -> Verdict:
        if self._criterion.skill_name not in all_engaged(trajectory):
            return "undecided"
        return "pass" if self._criterion.expected_skill == self._criterion.skill_name else "fail"
