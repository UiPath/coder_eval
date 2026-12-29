"""A criterion that a package outside this repository could register: the type a core test names for "a plugin's"."""

from __future__ import annotations

from typing import Literal

from pydantic import Field

from coder_eval.grading.checkers import Evidence, result
from coder_eval.grading.registry import CriterionEntry
from coder_eval.schema.inputs.criteria import BaseSuccessCriterion
from coder_eval.schema.records.grade import CriterionResult
from coder_eval.spi import SPI_VERSION


spi_version = SPI_VERSION


class DemoCriterion(BaseSuccessCriterion):
    type: Literal["demo_check"] = "demo_check"  # pyright: ignore[reportIncompatibleVariableOverride] — the type narrows the open base type
    target: str = Field(default="x", description="What the demo check names.")


class DemoChecker:
    async def check(self, criterion: BaseSuccessCriterion, ev: Evidence) -> CriterionResult:
        return result(criterion, score=1.0)


DEMO_ENTRY = CriterionEntry(DemoCriterion, DemoChecker())
