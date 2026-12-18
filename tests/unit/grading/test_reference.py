"""`reference_comparison`.

Staging the reference, validating the model and the chmod window live in `tests/unit/env/` and
`tests/unit/schema/`.

The split that matters: every REFERENCE-side failure escalates (the task author named the file),
and every AGENT-side failure is a scored zero (the task asked for a file the agent did not write).
"""

from __future__ import annotations

import os
from collections.abc import Callable
from pathlib import Path

import pytest
from pydantic import ValidationError

from coder_eval.env.workspace import EnvWorkspace
from coder_eval.grading import scoring
from coder_eval.grading.checkers import CheckerMisuseError, Evidence
from coder_eval.grading.reference import NO_REFERENCE_DIR, ReferenceComparison, ReferenceFileError, read_reference_file
from coder_eval.pipeline.legacy.reader import normalise_legacy
from coder_eval.schema.inputs.criteria import ReferenceComparisonCriterion
from coder_eval.schema.records.grade import CriterionResult
from tests.factories import score_of
from tests.unit.grading.conftest import Plant
from tests.unit.grading.test_scoring import LONG_AGENT, LONG_SOURCE


SOLUTION = "def add(a, b):\n    return a + b\n"


def criterion(**overrides: object) -> ReferenceComparisonCriterion:
    defaults: dict[str, object] = {
        "description": "matches the reference",
        "agent_file": "solution.py",
        "reference_file": "solution.py",
    }
    return ReferenceComparisonCriterion(**(defaults | overrides))  # type: ignore[arg-type]


async def compare(workspace: EnvWorkspace, reference_dir: Path | None, **overrides: object) -> CriterionResult:
    return await ReferenceComparison().check(
        criterion(**overrides), Evidence(workspace=workspace, reference_dir=reference_dir)
    )


def reference(tmp_path: Path, **files: str) -> Path:
    directory = tmp_path / "reference"
    for name, content in files.items():
        path = directory / name.replace("__", "/")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    directory.mkdir(parents=True, exist_ok=True)
    return directory


class TestWithoutAReference:
    async def test_no_reference_directory_scores_zero_and_says_so(self, workspace: EnvWorkspace, plant: Plant) -> None:
        plant(**{"solution.py": SOLUTION})
        result = await compare(workspace, None)
        assert score_of(result) == 0.0
        assert result.error == NO_REFERENCE_DIR

    async def test_no_reference_directory_never_passes_even_at_a_threshold_of_zero(
        self, workspace: EnvWorkspace, plant: Plant
    ) -> None:
        plant(**{"solution.py": SOLUTION})
        result = await compare(workspace, None, pass_threshold=0.0)
        assert (score_of(result), result.passed) == (0.0, False)


class TestTheReferenceSideEscalates:
    async def test_a_missing_reference_file_escalates(self, workspace: EnvWorkspace, tmp_path: Path) -> None:
        with pytest.raises(CheckerMisuseError, match="could not be read"):
            await compare(workspace, reference(tmp_path))

    async def test_an_empty_reference_file_escalates(self, workspace: EnvWorkspace, tmp_path: Path) -> None:
        with pytest.raises(CheckerMisuseError, match="is empty"):
            await compare(workspace, reference(tmp_path, **{"solution.py": ""}))

    async def test_a_symlink_out_of_the_reference_directory_escalates(
        self, workspace: EnvWorkspace, tmp_path: Path
    ) -> None:
        """``resolve()`` follows the link, so containment is decided on the real path."""
        outside = tmp_path / "secret.py"
        outside.write_text(SOLUTION, encoding="utf-8")
        directory = reference(tmp_path, **{"placeholder.py": SOLUTION})
        (directory / "solution.py").symlink_to(outside)
        with pytest.raises(CheckerMisuseError, match="escapes the reference directory"):
            await compare(workspace, directory)

    @pytest.mark.parametrize("method", ["ast", "token"])
    async def test_an_unparseable_reference_escalates(
        self, workspace: EnvWorkspace, plant: Plant, tmp_path: Path, method: str
    ) -> None:
        """``token`` included: its tokenizer swallows a ``TokenError``, so only the parse can refuse."""
        plant(**{"solution.py": SOLUTION})
        broken = reference(tmp_path, **{"solution.py": "def add(a, b)\n    return a + b\n"})
        with pytest.raises(CheckerMisuseError, match="is not valid Python"):
            await compare(workspace, broken, comparison_method=method)

    def test_a_traversing_reference_file_is_refused_at_load(self) -> None:
        """The schema refuses it earlier still, so the checker's guard is defence in depth."""
        with pytest.raises(ValueError, match="must be RELATIVE"):
            criterion(reference_file="../outside.py")


class TestReadReferenceFile:
    """The one reader plan and grade share; grade maps its error to ``CheckerMisuseError``, text unchanged."""

    def test_it_returns_the_text(self, tmp_path: Path) -> None:
        assert read_reference_file(reference(tmp_path, **{"solution.py": SOLUTION}), "solution.py") == SOLUTION

    @pytest.mark.parametrize(
        ("files", "message"),
        [
            ({}, "reference_comparison.reference_file 'solution.py' could not be read from the task's reference "),
            ({"solution.py": ""}, "reference_comparison.reference_file is empty: solution.py"),
            ({"solution.py": "def f(:\n"}, "reference_comparison.reference_file 'solution.py' is not valid Python: "),
        ],
        ids=["unreadable", "empty", "not-python"],
    )
    def test_each_condition_is_one_error(self, tmp_path: Path, files: dict[str, str], message: str) -> None:
        with pytest.raises(ReferenceFileError) as raised:
            read_reference_file(reference(tmp_path, **files), "solution.py")
        assert str(raised.value).startswith(message)

    def test_an_escape_after_resolve_is_one_error(self, tmp_path: Path) -> None:
        outside = tmp_path / "secret.py"
        outside.write_text(SOLUTION, encoding="utf-8")
        directory = reference(tmp_path)
        (directory / "solution.py").symlink_to(outside)
        with pytest.raises(ReferenceFileError) as raised:
            read_reference_file(directory, "solution.py")
        assert str(raised.value) == "reference_comparison.reference_file escapes the reference directory: solution.py"

    @pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="no named pipes on this platform")
    def test_a_named_pipe_is_refused_without_a_read(self, tmp_path: Path) -> None:
        """A read of a pipe with no writer would hold `plan` forever."""
        directory = reference(tmp_path)
        os.mkfifo(directory / "solution.py")
        with pytest.raises(ReferenceFileError) as raised:
            read_reference_file(directory, "solution.py")
        assert str(raised.value) == "reference_comparison.reference_file is not a regular file: solution.py"

    def test_a_file_that_is_not_utf8_is_unreadable(self, tmp_path: Path) -> None:
        directory = reference(tmp_path)
        (directory / "solution.py").write_bytes(b"x = '\xe9'\n")
        with pytest.raises(ReferenceFileError, match="could not be read from the task's reference directory"):
            read_reference_file(directory, "solution.py")

    async def test_the_checker_raises_the_same_text(self, workspace: EnvWorkspace, tmp_path: Path) -> None:
        directory = reference(tmp_path, **{"solution.py": ""})
        with pytest.raises(ReferenceFileError) as read:
            read_reference_file(directory, "solution.py")
        with pytest.raises(CheckerMisuseError) as graded:
            await compare(workspace, directory)
        assert str(graded.value) == str(read.value)
        assert isinstance(graded.value.__cause__, ReferenceFileError)


class TestTheAgentSideScoresZero:
    async def test_a_missing_agent_file_scores_zero(self, workspace: EnvWorkspace, tmp_path: Path) -> None:
        result = await compare(workspace, reference(tmp_path, **{"solution.py": SOLUTION}))
        assert score_of(result) == 0.0
        assert result.error == "Agent file not found: solution.py"

    async def test_an_ambiguous_agent_glob_scores_zero(
        self, workspace: EnvWorkspace, plant: Plant, tmp_path: Path
    ) -> None:
        plant(**{"a__solution.py": SOLUTION, "b__solution.py": SOLUTION})
        result = await compare(workspace, reference(tmp_path, **{"solution.py": SOLUTION}), agent_file="**/solution.py")
        assert score_of(result) == 0.0
        assert "Failed to read agent file" in (result.error or "")

    async def test_an_unparseable_agent_file_scores_zero(
        self, workspace: EnvWorkspace, plant: Plant, tmp_path: Path
    ) -> None:
        plant(**{"solution.py": "def broken(\n"})
        result = await compare(workspace, reference(tmp_path, **{"solution.py": SOLUTION}))
        assert score_of(result) == 0.0
        assert "Comparison failed" in (result.error or "")


class TestTheComparisonMethods:
    async def test_ast_is_the_default_and_matches_itself(
        self, workspace: EnvWorkspace, plant: Plant, tmp_path: Path
    ) -> None:
        plant(**{"solution.py": SOLUTION})
        result = await compare(workspace, reference(tmp_path, **{"solution.py": SOLUTION}))
        assert score_of(result) == 1.0
        assert (result.details or "").startswith("Comparison method: ast\nSimilarity: 1.000\n")

    async def test_token_comparison_scores_its_own_number(
        self, workspace: EnvWorkspace, plant: Plant, tmp_path: Path
    ) -> None:
        plant(**{"solution.py": SOLUTION})
        result = await compare(workspace, reference(tmp_path, **{"solution.py": SOLUTION}), comparison_method="token")
        assert score_of(result) == 1.0
        assert "Comparison method: token" in (result.details or "")

    async def test_a_nested_reference_file_is_read(self, workspace: EnvWorkspace, plant: Plant, tmp_path: Path) -> None:
        plant(**{"solution.py": SOLUTION})
        directory = reference(tmp_path, **{"src__solution.py": SOLUTION})
        result = await compare(workspace, directory, reference_file="src/solution.py")
        assert score_of(result) == 1.0

    async def test_the_details_name_the_threshold_the_criterion_set(
        self, workspace: EnvWorkspace, plant: Plant, tmp_path: Path
    ) -> None:
        plant(**{"solution.py": SOLUTION})
        result = await compare(workspace, reference(tmp_path, **{"solution.py": SOLUTION}), pass_threshold=0.75)
        assert (result.details or "").endswith("Threshold: 0.750")

    @pytest.mark.parametrize("method", ["ast", "token"])
    async def test_a_file_over_the_exact_limit_is_scored_with_autojunk_and_says_so(
        self, workspace: EnvWorkspace, plant: Plant, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, method: str
    ) -> None:
        monkeypatch.setattr(scoring, "EXACT_SIMILARITY_LIMIT", 3)
        plant(**{"solution.py": SOLUTION})
        result = await compare(workspace, reference(tmp_path, **{"solution.py": SOLUTION}), comparison_method=method)
        assert "Scored with difflib autojunk: " in (result.details or "")
        assert "elements > 3\n" in (result.details or "")

    @pytest.mark.parametrize("method", ["ast", "token"])
    async def test_a_file_under_the_exact_limit_does_not_mention_autojunk(
        self, workspace: EnvWorkspace, plant: Plant, tmp_path: Path, method: str
    ) -> None:
        plant(**{"solution.py": SOLUTION})
        result = await compare(workspace, reference(tmp_path, **{"solution.py": SOLUTION}), comparison_method=method)
        assert "autojunk" not in (result.details or "")

    def test_the_default_threshold_is_0_8(self) -> None:
        assert criterion().pass_threshold == 0.8

    def test_an_explicit_pass_threshold_is_kept(self) -> None:
        assert criterion(pass_threshold=0.5).pass_threshold == 0.5

    def test_similarity_threshold_is_an_unknown_key(self) -> None:
        """arch#values-reference-and-judge: one threshold. The retired name is refused like any other unknown key."""
        with pytest.raises(ValidationError, match="similarity_threshold"):
            criterion(similarity_threshold=0.5)

    def test_a_migrated_record_drops_similarity_threshold(self) -> None:
        """A 0.12.7 record stores both names with one value; the retired one goes."""
        old = {**criterion(pass_threshold=0.7).model_dump(mode="json"), "similarity_threshold": 0.7}
        assert ReferenceComparisonCriterion.model_validate(normalise_legacy(old)).pass_threshold == 0.7


SHORT_AGENT = "def add(a, b):\n    return a + b\n"
SHORT_REFERENCE = "def add(a, b):\n    total = a + b\n    return total\n"


class TestTheGoldenSimilarities:
    """The similarity of two pairs that partly match, pinned: a scoring change shows here."""

    @pytest.mark.parametrize(("method", "expected"), [("ast", 0.827586), ("token", 0.9)])
    @pytest.mark.parametrize("side", [-0.01, 0.01])
    async def test_a_short_pair_scores_its_golden_value_and_passes_by_the_threshold(
        self, workspace: EnvWorkspace, plant: Plant, tmp_path: Path, method: str, expected: float, side: float
    ) -> None:
        plant(**{"solution.py": SHORT_AGENT})
        directory = reference(tmp_path, **{"solution.py": SHORT_REFERENCE})
        result = await compare(workspace, directory, comparison_method=method, pass_threshold=expected + side)
        assert score_of(result) == pytest.approx(expected, abs=1e-6)
        assert result.passed is (side < 0)

    @pytest.mark.parametrize(
        ("scorer", "expected"), [(scoring.score_ast_similarity, 0.972028), (scoring.score_token_similarity, 0.96569)]
    )
    def test_a_long_pair_scores_its_golden_value(
        self, scorer: Callable[[str, str], scoring.SequenceRatio], expected: float
    ) -> None:
        assert scorer(LONG_AGENT, LONG_SOURCE).value == pytest.approx(expected, abs=1e-6)
