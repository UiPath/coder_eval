"""``reports.harbor.portability``: the criteria portability audit.

Only ``cli_called`` blocks (``reports/harbor/portability.py``).

Registry-derived coverage (the same shape CE036 uses for
``live_decidable_polarities``): every criterion type in the real
``SuccessCriterion`` union must have a portability classification, so a 16th
criterion type added later fails this test instead of silently exporting as
if it were ``PORTABLE``.
"""

from __future__ import annotations

import typing
from collections.abc import Callable

import pytest

from coder_eval.reports.harbor.portability import (
    _PORTABILITY_BY_TYPE,
    CriterionPortability,
    UnknownCriterionTypeError,
    audit_criteria,
    classify,
)
from coder_eval.schema.inputs.criteria import (
    AgentJudgeCriterion,
    ClassificationMatchCriterion,
    CliCalledCriterion,
    CommandExecutedCriterion,
    CommandsEfficiencyCriterion,
    FileCheckCriterion,
    FileContainsCriterion,
    FileExistsCriterion,
    FileMatchesRegexCriterion,
    JsonCheckCriterion,
    LLMJudgeCriterion,
    ReferenceComparisonCriterion,
    RunCommandCriterion,
    SkillTriggeredCriterion,
    SuccessCriterion,
    UiPathEvalCriterion,
)


def _union_member_type_tags() -> set[str]:
    """Every ``type:`` literal tag actually reachable through the real union."""
    # SuccessCriterion is `Annotated[X | Y | ..., Field(discriminator="type")]`.
    union = typing.get_args(SuccessCriterion)[0]
    tags: set[str] = set()
    for member in typing.get_args(union):
        default = member.model_fields["type"].default
        assert isinstance(default, str)
        tags.add(default)
    return tags


def test_every_real_criterion_type_is_classified() -> None:
    """Fails closed: a new criterion type added to the union with no line here is a bug, not a PORTABLE default."""
    assert _union_member_type_tags() == set(_PORTABILITY_BY_TYPE)


def test_unknown_type_raises_rather_than_defaulting_portable() -> None:
    with pytest.raises(UnknownCriterionTypeError):
        classify("not_a_real_criterion_type")


@pytest.mark.parametrize(
    "criterion",
    [
        FileExistsCriterion(description="d", path="p"),
        FileContainsCriterion(description="d", path="p", includes=["t"]),
        FileMatchesRegexCriterion(description="d", path="p", pattern="."),
        JsonCheckCriterion(description="d", path="p"),
        FileCheckCriterion(description="d", path="p"),
        RunCommandCriterion(description="d", command="true"),
        ClassificationMatchCriterion(description="d", path="p", expected_label="x", allowed_labels=["x", "y"]),
    ],
)
def test_portable_criteria_never_block_export(criterion: object) -> None:
    assert audit_criteria([criterion]) == []  # type: ignore[list-item]


def test_reference_comparison_does_not_block_export() -> None:
    """NEEDS_REFERENCE is not in _BLOCKING — C2 always emits tests/reference/."""
    criterion = ReferenceComparisonCriterion(description="d", agent_file="p", reference_file="r")
    assert audit_criteria([criterion]) == []


@pytest.mark.parametrize(
    "criterion",
    [
        CommandExecutedCriterion(description="d", command_pattern="."),
        CommandsEfficiencyCriterion(description="d", expected_commands=3),
        SkillTriggeredCriterion(description="d", expected_skill="s", skill_name="s"),
    ],
)
def test_trajectory_criteria_export(criterion: object) -> None:
    """``tests/test.sh`` passes the agent phase's trajectory to the verifier."""
    assert audit_criteria([criterion]) == []  # type: ignore[list-item]


def test_the_recorder_criterion_always_blocks_export() -> None:
    """The export bakes no recorder shim in, so a ``cli_called`` criterion blocks the export."""
    criterion = CliCalledCriterion(description="d", verb="v")
    issues = audit_criteria([criterion])
    assert [(issue.criterion_type, issue.portability) for issue in issues] == [
        ("cli_called", CriterionPortability.NEEDS_CLI_RECORDER)
    ]


@pytest.mark.parametrize(
    "build",
    [
        lambda: LLMJudgeCriterion(description="d", prompt="p"),
        lambda: AgentJudgeCriterion(description="d", prompt="p"),
        lambda: UiPathEvalCriterion(description="d", agent_name="a", eval_set="p", thresholds={}),
    ],
    ids=["llm_judge", "agent_judge", "uipath_eval"],
)
def test_credential_criteria_export_without_a_flag(build: Callable[[], object]) -> None:
    """Built lazily: an agent judge's default config needs the harness registry, loaded per session."""
    assert audit_criteria([build()]) == []  # type: ignore[list-item]


def test_a_clean_multi_criterion_task_reports_no_issues() -> None:
    criteria = [
        FileExistsCriterion(description="d1", path="p1"),
        ReferenceComparisonCriterion(description="d2", agent_file="p2", reference_file="r"),
    ]
    assert audit_criteria(criteria) == []


def test_a_mixed_task_reports_only_the_blocking_criteria() -> None:
    criteria = [
        FileExistsCriterion(description="portable", path="p1"),
        SkillTriggeredCriterion(description="needs trajectory", expected_skill="s", skill_name="s"),
        LLMJudgeCriterion(description="needs credentials", prompt="p"),
        CliCalledCriterion(description="needs the recorder", verb="v"),
    ]
    issues = audit_criteria(criteria)
    assert [(i.criterion_description, i.portability) for i in issues] == [
        ("needs the recorder", CriterionPortability.NEEDS_CLI_RECORDER)
    ]
