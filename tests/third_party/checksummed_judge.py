"""A criterion a package outside this repository could ship: an agent judge whose findings carry a checksum.

It imports the SPI and nothing else of coder-eval, as `retried_judge.py` does.
"""

from __future__ import annotations

import zlib
from typing import Literal

from coder_eval.spi import (
    AgentJudgeCriterion,
    CriterionEntry,
    CriterionResult,
    Evidence,
    JudgeVerdict,
    PluginDetail,
    run_agent_judge,
)


spi_version = 1


class ChecksummedJudgeCriterion(AgentJudgeCriterion):
    """Grade with an agent judge whose findings are lines of ``<crc32> <text>``."""

    type: Literal["checksummed_judge"] = "checksummed_judge"  # pyright: ignore[reportIncompatibleVariableOverride] — the type narrows the open base type


class ChecksummedJudgeChecker:
    async def check(self, criterion: ChecksummedJudgeCriterion, ev: Evidence) -> CriterionResult:
        verdicts: list[JudgeVerdict] = []
        ended = await run_agent_judge(criterion, ev, on_verdict=verdicts.append)
        if not verdicts:
            return ended
        intact = [_is_intact(line) for verdict in verdicts for line in verdict.findings]
        return ended.model_copy(update={"detail": PluginDetail(data={"intact": intact})})


def checksummed(text: str) -> str:
    return f"{zlib.crc32(text.encode()):08x} {text}"


def _is_intact(line: str) -> bool:
    return line == checksummed(line.partition(" ")[2])


ENTRY = CriterionEntry(ChecksummedJudgeCriterion, ChecksummedJudgeChecker())
