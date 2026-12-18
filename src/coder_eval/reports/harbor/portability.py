"""Which criteria can grade inside a Harbor verifier container another harness built.

Each of the fifteen criterion types has one classification, so the packager refuses an
unsupported task at export time, where the operator sees why:

- ``PORTABLE``: filesystem and exit-code checks.
- ``NEEDS_REFERENCE``: ``reference_comparison``; never blocking, since the export copies the
  task's reference into ``tests/reference/``.
- ``NEEDS_TRAJECTORY``: ``command_executed``, ``commands_efficiency``, ``skill_triggered``. Never
  blocking: ``tests/test.sh`` passes the agent phase's ``/logs/agent/trajectory.json``.
- ``NEEDS_CLI_RECORDER``: ``cli_called``. Blocking: the export bakes no recorder shim in.
- ``NEEDS_CREDENTIALS``: ``llm_judge``, ``agent_judge``, ``uipath_eval``. Never blocking: the
  operator provisions model access in the verifier.
"""

from __future__ import annotations

import enum
from collections.abc import Sequence
from dataclasses import dataclass

from coder_eval.schema.inputs.criteria import SuccessCriterion


class CriterionPortability(enum.Enum):
    """How, or whether, a criterion type can grade inside a Harbor verifier container."""

    PORTABLE = "portable"
    NEEDS_REFERENCE = "needs_reference"
    NEEDS_TRAJECTORY = "needs_trajectory"
    NEEDS_CLI_RECORDER = "needs_cli_recorder"
    NEEDS_CREDENTIALS = "needs_credentials"


_PORTABILITY_BY_TYPE: dict[str, CriterionPortability] = {
    "file_exists": CriterionPortability.PORTABLE,
    "file_contains": CriterionPortability.PORTABLE,
    "file_matches_regex": CriterionPortability.PORTABLE,
    "json_check": CriterionPortability.PORTABLE,
    "file_check": CriterionPortability.PORTABLE,
    "run_command": CriterionPortability.PORTABLE,
    "classification_match": CriterionPortability.PORTABLE,
    "reference_comparison": CriterionPortability.NEEDS_REFERENCE,
    "command_executed": CriterionPortability.NEEDS_TRAJECTORY,
    "commands_efficiency": CriterionPortability.NEEDS_TRAJECTORY,
    "skill_triggered": CriterionPortability.NEEDS_TRAJECTORY,
    "cli_called": CriterionPortability.NEEDS_CLI_RECORDER,
    "llm_judge": CriterionPortability.NEEDS_CREDENTIALS,
    "agent_judge": CriterionPortability.NEEDS_CREDENTIALS,
    "uipath_eval": CriterionPortability.NEEDS_CREDENTIALS,
}

_BLOCKING = frozenset({CriterionPortability.NEEDS_CLI_RECORDER})


class UnknownCriterionTypeError(Exception):
    """A criterion type has no portability classification: fail closed, not open."""


@dataclass(frozen=True)
class PortabilityIssue:
    """One criterion this export cannot grade truthfully inside Harbor's verifier."""

    criterion_description: str
    criterion_type: str
    portability: CriterionPortability


def classify(criterion_type: str) -> CriterionPortability:
    """One criterion type's portability.

    Raises:
        UnknownCriterionTypeError: the type has no classification.
    """
    try:
        return _PORTABILITY_BY_TYPE[criterion_type]
    except KeyError:
        raise UnknownCriterionTypeError(
            f"Criterion type {criterion_type!r} has no Harbor-export portability classification "
            + f"(known types: {sorted(_PORTABILITY_BY_TYPE)}). Classify it in "
            + "coder_eval.reports.harbor.portability before exporting a task that uses it."
        ) from None


def audit_criteria(criteria: Sequence[SuccessCriterion]) -> list[PortabilityIssue]:
    """Every criterion the export would refuse, in task order; ``[]`` when the task exports cleanly.

    Only ``NEEDS_CLI_RECORDER`` blocks: the export bakes no recorder shim in.

    Raises:
        UnknownCriterionTypeError: a criterion type has no classification.
    """
    issues: list[PortabilityIssue] = []
    for criterion in criteria:
        portability = classify(criterion.type)
        if portability not in _BLOCKING:
            continue
        issues.append(
            PortabilityIssue(
                criterion_description=criterion.description, criterion_type=criterion.type, portability=portability
            )
        )
    return issues
