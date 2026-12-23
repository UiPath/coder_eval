"""`classification_match`: the checker.

The `aggregate` cases belong to `tests/unit/grading/test_suite.py`,
the `suite_thresholds` validator cases live in `tests/unit/schema/test_task_models.py`,
and the registry case is `tests/unit/grading/test_registry.py`'s.
"""

from __future__ import annotations

import pytest

from coder_eval.env.workspace import EnvWorkspace
from coder_eval.grading.checkers import Evidence
from coder_eval.grading.classification import (
    NO,
    YES,
    ClassificationMatch,
    expected_label_of,
)
from coder_eval.kernel.ports import Workspace
from coder_eval.schema.inputs.criteria import (
    ClassificationMatchCriterion,
    FileExistsCriterion,
    SkillTriggeredCriterion,
)
from coder_eval.schema.inputs.criteria.files import SENTINEL_NONE, SENTINEL_OTHER
from coder_eval.schema.records.grade import ClassificationDetail, CriterionResult
from tests.factories import score_of
from tests.unit.grading.conftest import READ_FAULTS, Plant, UnreadableWorkspace


LABELS = ["positive", "negative"]


async def observe(
    workspace: Workspace, *, expected_label: str = "positive", case_sensitive: bool = False, path: str = "result.txt"
) -> CriterionResult:
    criterion = ClassificationMatchCriterion(
        description="c",
        path=path,
        expected_label=expected_label,
        allowed_labels=LABELS,
        case_sensitive=case_sensitive,
    )
    return await ClassificationMatch().check(criterion, Evidence(workspace=workspace))


def labels(result: CriterionResult) -> tuple[str, str]:
    assert isinstance(result.detail, ClassificationDetail)
    return result.detail.observed_label, result.detail.expected_label


async def test_exact_match(workspace: EnvWorkspace, plant: Plant) -> None:
    plant(**{"result.txt": "positive\n"})
    result = await observe(workspace)
    assert score_of(result) == 1.0
    assert labels(result) == ("positive", "positive")


async def test_case_insensitive_canonicalization(workspace: EnvWorkspace, plant: Plant) -> None:
    plant(**{"result.txt": "POSITIVE"})
    result = await observe(workspace)
    assert score_of(result) == 1.0
    assert labels(result)[0] == "positive"


async def test_case_sensitive_mismatch(workspace: EnvWorkspace, plant: Plant) -> None:
    plant(**{"result.txt": "POSITIVE"})
    result = await observe(workspace, case_sensitive=True)
    assert score_of(result) == 0.0
    assert labels(result)[0] == SENTINEL_OTHER


async def test_wrong_label(workspace: EnvWorkspace, plant: Plant) -> None:
    plant(**{"result.txt": "negative"})
    result = await observe(workspace)
    assert score_of(result) == 0.0
    assert labels(result) == ("negative", "positive")


async def test_unknown_label_becomes_other_sentinel(workspace: EnvWorkspace, plant: Plant) -> None:
    plant(**{"result.txt": "maybe"})
    result = await observe(workspace)
    assert score_of(result) == 0.0
    assert labels(result)[0] == SENTINEL_OTHER


async def test_missing_file_becomes_none_sentinel(workspace: EnvWorkspace) -> None:
    result = await observe(workspace)
    assert score_of(result) == 0.0
    assert labels(result)[0] == SENTINEL_NONE


async def test_empty_file_becomes_none_sentinel(workspace: EnvWorkspace, plant: Plant) -> None:
    plant(**{"result.txt": "   \n"})
    result = await observe(workspace)
    assert score_of(result) == 0.0
    assert labels(result)[0] == SENTINEL_NONE


async def test_the_details_name_both_labels(workspace: EnvWorkspace, plant: Plant) -> None:
    plant(**{"result.txt": "negative"})
    result = await observe(workspace)
    assert result.details == "observed='negative', expected='positive'"


async def test_a_path_matching_several_files_scores_zero_with_the_reason(workspace: EnvWorkspace, plant: Plant) -> None:
    """An agent can plant a second match, so it is the agent's zero, never a grading error."""
    plant(**{"a__label.txt": "positive", "b__label.txt": "positive"})
    result = await observe(workspace, path="**/label.txt")
    assert result.status == "evaluated"
    assert score_of(result) == 0.0
    assert result.passed is False
    assert labels(result)[0] == SENTINEL_OTHER
    assert result.details is not None
    assert result.details.startswith("observed='(other)', expected='positive'; ")
    assert "label.txt" in result.details.split("; ", 1)[1]


@pytest.mark.parametrize(("error", "reason"), READ_FAULTS)
async def test_an_unreadable_file_scores_zero_as_other_with_the_reason(error: OSError, reason: str) -> None:
    result = await observe(UnreadableWorkspace(error))
    assert result.status == "evaluated"
    assert (score_of(result), result.passed) == (0.0, False)
    assert labels(result) == (SENTINEL_OTHER, "positive")
    assert result.details == f"observed='(other)', expected='positive'; {reason}"


async def test_a_path_matching_several_files_never_passes_even_at_a_threshold_of_zero(
    workspace: EnvWorkspace, plant: Plant
) -> None:
    plant(**{"a__label.txt": "positive", "b__label.txt": "positive"})
    criterion = ClassificationMatchCriterion(
        description="c", path="**/label.txt", expected_label="positive", allowed_labels=LABELS, pass_threshold=0.0
    )
    result = await ClassificationMatch().check(criterion, Evidence(workspace=workspace))
    assert (score_of(result), result.passed) == (0.0, False)


class TestTheExpectedLabel:
    """The one derivation both checkers and the suite's failed rows read."""

    def test_a_classification_label_is_canonicalised_against_the_allowed_labels(self) -> None:
        criterion = ClassificationMatchCriterion(
            description="c", path="r.txt", expected_label="  POSITIVE ", allowed_labels=LABELS
        )
        assert expected_label_of(criterion) == "positive"

    def test_a_case_sensitive_label_is_only_stripped(self) -> None:
        criterion = ClassificationMatchCriterion(
            description="c",
            path="r.txt",
            expected_label=" POSITIVE",
            allowed_labels=["POSITIVE", "negative"],
            case_sensitive=True,
        )
        assert expected_label_of(criterion) == "POSITIVE"

    @pytest.mark.parametrize(("expected_skill", "label"), [("foo", YES), ("bar", NO), ("", NO)])
    def test_a_skill_label_is_yes_only_when_the_row_expects_this_skill(self, expected_skill: str, label: str) -> None:
        criterion = SkillTriggeredCriterion(description="s", skill_name="foo", expected_skill=expected_skill)
        assert expected_label_of(criterion) == label

    def test_any_other_criterion_has_no_label(self) -> None:
        assert expected_label_of(FileExistsCriterion(description="f", path="a.txt")) is None
