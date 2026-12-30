"""A criterion a package outside this repository could ship: an agent judge that is asked a second time.

It imports the SPI and nothing else of coder-eval, as `host_folder_grader.py` does.
"""

from __future__ import annotations

from typing import Literal

from coder_eval.spi import (
    JUDGE_TIMED_OUT,
    AgentJudgeCriterion,
    CriterionEntry,
    CriterionResult,
    Evidence,
    JudgeDetail,
    run_agent_judge,
    sum_usage,
    total_cost,
)


spi_version = 1

AGAIN = "An earlier session gave no verdict. Read only what you need, then call submit_verdict."


class RetriedJudgeCriterion(AgentJudgeCriterion):
    """Grade with an agent judge, and ask once more when the first session gives no verdict."""

    type: Literal["retried_judge"] = "retried_judge"  # pyright: ignore[reportIncompatibleVariableOverride] — the type narrows the open base type


class RetriedJudgeChecker:
    async def check(self, criterion: RetriedJudgeCriterion, ev: Evidence) -> CriterionResult:
        first = await run_agent_judge(criterion, ev)
        if first.error is None or first.error.startswith(JUDGE_TIMED_OUT):  # the same time would end the same way
            return first
        prompt = f"{criterion.prompt}\n\n{AGAIN}"
        second = await run_agent_judge(criterion.model_copy(update={"prompt": prompt}), ev)
        both = (first, second)
        usages = [session.usage for session in both if session.usage is not None]
        return second.model_copy(
            update={
                "details": f"{second.details}\nfirst session: {first.error} (transcript: {_transcript(first)})",
                "usage": sum_usage(*usages) if usages else None,
                "cost": total_cost(session.cost for session in both if session.cost is not None),
            }
        )


def _transcript(session: CriterionResult) -> str | None:
    return session.detail.transcript_file if isinstance(session.detail, JudgeDetail) else None


ENTRY = CriterionEntry(RetriedJudgeCriterion, RetriedJudgeChecker())
