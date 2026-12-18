"""``classification_match``: one label the agent wrote, against the row's ground truth.

The two sentinels are their own classes in the suite's confusion matrix, so "wrote nothing" and
"wrote something unrecognisable" stay visible failure modes instead of vanishing.
"""

from __future__ import annotations

from typing import overload

from coder_eval.grading.checkers import Evidence, result, scored_zero
from coder_eval.grading.files import read_or_none
from coder_eval.kernel.ports import Workspace
from coder_eval.schema.inputs.criteria import ClassificationMatchCriterion, SkillTriggeredCriterion
from coder_eval.schema.inputs.criteria.base import BaseSuccessCriterion
from coder_eval.schema.inputs.criteria.files import SENTINEL_NONE, SENTINEL_OTHER, canonicalize
from coder_eval.schema.records.grade import ClassificationDetail, CriterionResult


YES = "yes"
NO = "no"


@overload
def expected_label_of(criterion: ClassificationMatchCriterion | SkillTriggeredCriterion) -> str: ...
@overload
def expected_label_of(criterion: BaseSuccessCriterion) -> str | None: ...
def expected_label_of(criterion: BaseSuccessCriterion) -> str | None:
    """The label a classification criterion expects; ``None`` for a criterion that emits no label.

    ``classification_match``: its ``expected_label`` canonicalised against ``allowed_labels``.
    ``skill_triggered``: ``yes`` when the row expects this skill, else ``no``.
    """
    match criterion:
        case ClassificationMatchCriterion():
            return canonicalize(
                criterion.expected_label, criterion.allowed_labels, case_sensitive=criterion.case_sensitive
            )
        case SkillTriggeredCriterion():
            return YES if criterion.expected_skill == criterion.skill_name else NO
        case _:
            return None


class ClassificationMatch:
    """``classification_match``: 1.0 when the observed label equals the expected one."""

    async def check(self, criterion: ClassificationMatchCriterion, ev: Evidence) -> CriterionResult:
        expected = expected_label_of(criterion)
        observed, unread = await self._observed(criterion, ev.workspace)
        details = f"observed={observed!r}, expected={expected!r}"
        detail = ClassificationDetail(observed_label=observed, expected_label=expected)
        if unread:
            return scored_zero(criterion, details=f"{details}; {unread}", detail=detail)
        return result(criterion, score=1.0 if observed == expected else 0.0, details=details, detail=detail)

    @staticmethod
    async def _observed(criterion: ClassificationMatchCriterion, workspace: Workspace) -> tuple[str, str]:
        """The observed label, and the reason the file could not be read (``""`` when it could)."""
        raw, reason = await read_or_none(workspace, criterion.path, missing="")
        if raw is None:
            return (SENTINEL_OTHER, reason) if reason else (SENTINEL_NONE, "")
        content = raw.strip()
        if not content:
            return SENTINEL_NONE, ""
        observed = canonicalize(content, criterion.allowed_labels, case_sensitive=criterion.case_sensitive)
        if observed not in {*criterion.allowed_labels, SENTINEL_NONE}:
            return SENTINEL_OTHER, ""
        return observed, ""
