"""The plan check of what an agent judge's ``agent:`` block needs from the staged reference."""

from __future__ import annotations

import posixpath
import re
from pathlib import Path

from coder_eval.grading.checkers import CheckerMisuseError
from coder_eval.grading.judge_context import iter_reference_files
from coder_eval.resolve.contract import TaskResolutionError
from coder_eval.schema.inputs.container_paths import REFERENCE_DIR_TOKEN, REFERENCE_DIR_VAR
from coder_eval.schema.inputs.criteria import AgentJudgeCriterion
from coder_eval.schema.inputs.criteria.judges import ReferenceLimits
from coder_eval.schema.inputs.task import TaskDefinition


_REFERENCE_FILE = re.compile(
    rf"\$(?:{REFERENCE_DIR_VAR}|\{{{REFERENCE_DIR_VAR}\}})(?:\\?\"|')?/([\w./-]*\.\w+)(?![\w./*?\[{{$-])"
)
"""A file with an extension that the JSON of an ``agent:`` block names below the reference; no glob, no directory."""


def validate_judge_agents(task: TaskDefinition, *, task_dir: Path) -> None:
    """Refuse an enabled agent judge whose ``agent:`` block needs a reference, or a file of it, that it does not get.

    A hook that cannot find its script can block each call of the judge, and the paid session then
    scores 0.0 for a fault of the task. A settings file that the block names is not read. A
    reference that `validate_reference_files` refuses is left to that check.

    Raises:
        TaskResolutionError: the block names ``$REFERENCE_DIR`` and the judge has no staged reference,
            or it names a file that the staged copy does not hold.
    """
    for index, criterion in enumerate(task.success_criteria):
        if not (
            isinstance(criterion, AgentJudgeCriterion)
            and criterion.enabled
            and criterion.agent_uses(REFERENCE_DIR_TOKEN)
        ):
            continue
        path = f"success_criteria[{index}].agent"
        if task.reference is None or not criterion.include_reference:
            fix = "add a reference: block" if task.reference is None else "set include_reference: true"
            raise TaskResolutionError(
                f"{path} uses {REFERENCE_DIR_TOKEN}, which the judge has only with a staged reference; {fix}",
                path=path,
            )
        named = {posixpath.normpath(name.lstrip("/")) for name in _REFERENCE_FILE.findall(criterion.agent_text)}
        if missing := _not_staged(named, task.reference.under(task_dir), criterion.reference_limits):
            raise TaskResolutionError(
                f"{path} uses {', '.join(f'{REFERENCE_DIR_TOKEN}/{name}' for name in missing)}, which the judge's copy "
                + f"of the reference {task.reference.directory!r} does not hold; the copy has only the text files "
                + "that are not empty, and no links",
                path=path,
            )


def _not_staged(named: set[str], reference_dir: Path, limits: ReferenceLimits) -> list[str]:
    if not named:
        return []
    try:
        walk = iter_reference_files(reference_dir, limits, name_skipped=False)
        return sorted(named - {path.relative_to(reference_dir).as_posix() for path, _ in walk})
    except CheckerMisuseError:
        return []
