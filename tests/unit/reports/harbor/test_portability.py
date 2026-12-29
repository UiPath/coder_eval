"""``reports.harbor.portability``: the criteria that a Harbor export refuses."""

from __future__ import annotations

from collections.abc import Callable

import pytest

from coder_eval.grading.registry import BUILTIN_ENTRIES, CriterionEntry
from coder_eval.reports.harbor.portability import audit_criteria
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
)
from tests.unit.grading.fake_plugin_criterion import DemoChecker, DemoCriterion


def test_every_built_in_type_was_asked_whether_it_exports() -> None:
    """A new built-in type fails here until someone decides whether the verifier can grade it."""
    exports = {entry.type_name for entry in BUILTIN_ENTRIES if entry.export_refusal is None}
    assert exports == {
        "file_exists",
        "file_contains",
        "file_matches_regex",
        "json_check",
        "file_check",
        "run_command",
        "classification_match",
        "reference_comparison",
        "command_executed",
        "commands_efficiency",
        "skill_triggered",
        "llm_judge",
        "agent_judge",
    }
    assert {entry.type_name for entry in BUILTIN_ENTRIES} - exports == {"cli_called"}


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
    """The export always emits ``tests/reference/``."""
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
    assert [(issue.criterion_type, issue.reason) for issue in issues] == [
        ("cli_called", "the export has no CLI recorder")
    ]


@pytest.mark.parametrize(
    "build",
    [
        lambda: LLMJudgeCriterion(description="d", prompt="p"),
        lambda: AgentJudgeCriterion(description="d", prompt="p"),
    ],
    ids=["llm_judge", "agent_judge"],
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
    assert [(i.criterion_description, i.reason) for i in issues] == [
        ("needs the recorder", "the export has no CLI recorder")
    ]


NOT_INSTALLED = "no extra of coder-eval installs its package in the verifier"


@pytest.mark.parametrize(
    ("extra", "own", "reason"),
    [
        (None, None, NOT_INSTALLED),
        ("acme", "it needs a login", NOT_INSTALLED),
        ("uipath", None, None),
        ("uipath", "it needs a login", "it needs a login"),
    ],
)
def test_a_plugin_type_exports_only_with_an_extra_of_coder_eval_and_no_refusal_of_its_own(
    monkeypatch: pytest.MonkeyPatch, extra: str | None, own: str | None, reason: str | None
) -> None:
    """The verifier installs ``coder-eval[<extra>]`` and nothing else."""
    monkeypatch.setattr(DemoCriterion, "extra", extra)
    entry = CriterionEntry(DemoCriterion, DemoChecker(), export_refusal=own)
    monkeypatch.setattr("coder_eval.reports.harbor.portability.criteria", lambda: {"demo_check": entry})
    reasons = [issue.reason for issue in audit_criteria([DemoCriterion(description="d")])]
    assert reasons == ([] if reason is None else [reason])
