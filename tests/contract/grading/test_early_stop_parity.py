"""The one parity replicate with an `early_stop` block: the live verdict passes where 0.12.7 stopped.

`skill-flow-datafabric-smoke-activation-positive` carries a baseline stop on `criterion_passed`
for its `skill_triggered` criterion. Its one engaging call, a `SKILL.md` read, has status
``unknown``. A call that was not refused engages (ADR 0013#skill-engagement-unless-refused), so the
verdict is ``pass`` from that read on, as the row's own ``early_stop`` says.
"""

from __future__ import annotations

import json
from pathlib import Path

from coder_eval.grading.live import SkillTriggeredVerdict
from coder_eval.grading.registry import armed_verdicts
from coder_eval.pipeline.legacy.reader import records_from_legacy
from coder_eval.schema.inputs.criteria import SkillTriggeredCriterion
from coder_eval.schema.records.atif import Trajectory
from coder_eval.schema.records.common import ReplicateKey
from coder_eval.schema.records.views import tool_calls


FIXTURE = (
    Path(__file__).resolve().parents[3]
    / "fixtures"
    / "legacy"
    / "runs"
    / "2026-02-22_04-18-06"
    / "default"
    / "skill-flow-datafabric-smoke-activation-positive"
    / "00"
)


def prefix(trajectory: Trajectory, calls: int) -> Trajectory:
    """The trajectory as the monitor saw it after ``calls`` resolved tool calls."""
    kept = {call.tool_id for call in tool_calls(trajectory)[:calls]}
    steps = [
        step
        for step in trajectory.steps
        if not step.tool_calls or all(call.tool_call_id in kept for call in step.tool_calls)
    ]
    return trajectory.model_copy(update={"steps": steps})


def test_an_unknown_skill_read_passes_where_0_12_7_stopped() -> None:
    old = json.loads((FIXTURE / "task.json").read_text(encoding="utf-8"))
    key = ReplicateKey(variant_id="default", task_id=FIXTURE.parts[-2], replicate=0)
    records = records_from_legacy(old, row=None, run_id=FIXTURE.parents[2].name, key=key)
    assert records.task_plan.task is not None
    assert records.trajectory is not None
    stop = old["early_stop"]
    assert stop["reason"] == "criterion_passed"
    assert stop["deciding_criterion_type"] == "skill_triggered"

    (verdict,) = armed_verdicts(records.task_plan.task)
    assert isinstance(verdict, SkillTriggeredVerdict)
    assert isinstance(verdict.criterion, SkillTriggeredCriterion)
    assert verdict.criterion.description == stop["deciding_criterion_description"]

    calls = tool_calls(records.trajectory)
    (read,) = [index for index, call in enumerate(calls) if call.result_status == "unknown"]
    decided = [verdict.decide(prefix(records.trajectory, count)) for count in range(len(calls) + 1)]
    assert decided == ["undecided"] * (read + 1) + ["pass"] * (len(calls) - read)
