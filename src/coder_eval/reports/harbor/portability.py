"""Which criteria cannot grade inside a Harbor verifier container.

The packager refuses such a task at export time, where the operator sees why.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from coder_eval.grading.registry import BUILTIN_ENTRIES, criteria
from coder_eval.schema.inputs.agent_config import package_extras
from coder_eval.schema.inputs.criteria import BaseSuccessCriterion


_BUILTIN_TYPES = frozenset(entry.type_name for entry in BUILTIN_ENTRIES)


@dataclass(frozen=True)
class PortabilityIssue:
    """One criterion this export cannot grade truthfully inside Harbor's verifier."""

    criterion_description: str
    criterion_type: str
    reason: str


def audit_criteria(declared: Sequence[BaseSuccessCriterion]) -> list[PortabilityIssue]:
    """Every criterion the export would refuse, in task order; ``[]`` when the task exports cleanly.

    Each type is registered: `plan` refuses a task with any other.
    """
    return [
        PortabilityIssue(criterion.description, criterion.type, reason)
        for criterion in declared
        if (reason := _refusal(criterion)) is not None
    ]


def _refusal(criterion: BaseSuccessCriterion) -> str | None:
    if criterion.type not in _BUILTIN_TYPES and criterion.extra not in package_extras():
        return "no extra of coder-eval installs its package in the verifier"
    return criteria()[criterion.type].export_refusal
