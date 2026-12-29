"""A criterion a package outside this repository could ship: it grades a host copy of the workspace.

It imports the SPI and nothing else of coder-eval. `tests/test_spi.py` counts its imports as a
plugin's, so each name it needs stays exported.
"""

from __future__ import annotations

import asyncio
import json
import tempfile
from pathlib import Path
from typing import Literal

from pydantic import Field

from coder_eval.spi import (
    BaseSuccessCriterion,
    Cost,
    CriterionEntry,
    CriterionResult,
    Environment,
    Evidence,
    JudgeInfrastructureError,
    PluginDetail,
    Usage,
    finished,
    prune_tree,
    result,
    scored_zero,
    unrunnable,
)


spi_version = 1

GRADES = "grades"
"""The directory the grader owns. What the agent left there is removed before the grading."""


class HostFolderCriterion(BaseSuccessCriterion):
    """Grade a copy of the workspace with a program that needs a host folder."""

    type: Literal["host_folder_grade"] = "host_folder_grade"  # pyright: ignore[reportIncompatibleVariableOverride] — the type narrows the open base type
    answer: str = Field(description="What answer.txt must hold.")
    login: Literal["valid", "expired", "absent"] = Field(default="valid", description="The grader's login.")

    @property
    def makes_paid_calls(self) -> bool:
        return True

    def end_of_dialog_only(self, reference_dir: Path | None) -> str | None:
        return f"the agent would read {GRADES}/report.json in the next turn"


class HostFolderChecker:
    async def check(self, criterion: HostFolderCriterion, ev: Evidence) -> CriterionResult:
        if criterion.login == "expired":
            raise JudgeInfrastructureError("the grader's login expired")
        if criterion.login == "absent":
            return unrunnable(criterion, "the grader has no login")
        env = ev.host_env
        if env is None:
            return unrunnable(criterion, "the check needs the environment of the workspace")
        root = str(ev.workspace.root)
        await env.remove(f"{root}/{GRADES}")
        answer = await finished(_grade_copy(env, root))
        usage, cost = Usage(uncached_input=100, output=10), Cost(usd=0.25, source="rate_card")
        detail = PluginDetail(data={"answer": answer, "files": [f"{GRADES}/report.json"]})
        if answer is None:
            return scored_zero(criterion, details="answer.txt is absent", detail=detail, usage=usage, cost=cost)
        return result(criterion, score=float(answer == criterion.answer), detail=detail, usage=usage, cost=cost)


async def _grade_copy(env: Environment, root: str) -> str | None:
    """Grade a host copy and write the report back. Run it through `finished`: a cancel cannot stop the copy."""
    with tempfile.TemporaryDirectory(prefix="host-folder-") as scratch:
        run = Path(scratch) / "run"
        await env.download(root, run)
        await asyncio.to_thread(prune_tree, run, frozenset())  # a planted link would read a file of the host
        answer = await asyncio.to_thread(_grade, run)
        await env.upload(run / GRADES, f"{root}/{GRADES}")
    return answer


def _grade(run: Path) -> str | None:
    found = run / "answer.txt"
    answer = found.read_text(encoding="utf-8", errors="replace").strip() if found.is_file() else None
    (run / GRADES).mkdir()
    (run / GRADES / "report.json").write_text(json.dumps({"answer": answer}), encoding="utf-8")
    return answer


ENTRY = CriterionEntry(HostFolderCriterion, HostFolderChecker())
