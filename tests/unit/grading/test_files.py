"""The four text file criteria, with their expected scores and text.

Each case grades the real `EnvWorkspace` the conftest builds.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from typing import Any

import pytest

from coder_eval.env.protocol import EnvError
from coder_eval.env.workspace import EnvWorkspace
from coder_eval.grading.checkers import Evidence
from coder_eval.grading.files import (
    FileCheck,
    FileContains,
    FileExists,
    FileMatchesRegex,
    _include_exclude_scores,
    read_or_none,
    scored_details,
    with_resolved,
)
from coder_eval.grading.registry import checkers
from coder_eval.kernel.ports import Workspace
from coder_eval.schema.inputs.criteria import (
    FileCheckCriterion,
    FileContainsCriterion,
    FileExistsCriterion,
    FileMatchesRegexCriterion,
    JsonCheckCriterion,
    RegexPattern,
)
from coder_eval.schema.records.common import Measured
from coder_eval.schema.records.grade import CriterionResult
from tests.factories import score_of
from tests.unit.grading.conftest import READ_FAULTS, Plant, UnreadableWorkspace


FLOW_BODY = '{"nodes": [{"type": "uipath.human-in-the-loop.quick-form"}]}'


async def check(checker: Any, criterion: Any, workspace: Workspace) -> CriterionResult:
    return await checker.check(criterion, Evidence(workspace=workspace))


class TestFileExists:
    async def test_a_present_file_scores_one(self, workspace: EnvWorkspace, plant: Plant) -> None:
        plant(**{"hello.py": "print('hi')\n"})
        result = await check(FileExists(), FileExistsCriterion(description="exists", path="hello.py"), workspace)
        assert score_of(result) == 1.0
        assert result.details == "File 'hello.py' exists"

    async def test_an_absent_file_scores_zero(self, workspace: EnvWorkspace) -> None:
        result = await check(FileExists(), FileExistsCriterion(description="missing", path="nope.py"), workspace)
        assert score_of(result) == 0.0
        assert result.details == "File 'nope.py' does not exist"

    async def test_a_directory_exists(self, workspace: EnvWorkspace, plant: Plant) -> None:
        plant(build__keep="")
        result = await check(FileExists(), FileExistsCriterion(description="built", path="build"), workspace)
        assert score_of(result) == 1.0


class TestFileContainsScoring:
    """`file_contains` scoring: the categories never inflate each other."""

    async def test_includes_only_score_not_inflated(self, workspace: EnvWorkspace, plant: Plant) -> None:
        plant(**{"test.txt": "hello world foo"})
        criterion = FileContainsCriterion(
            description="Test includes only", path="test.txt", includes=["hello", "world", "foo", "bar", "baz"]
        )
        assert score_of(await check(FileContains(), criterion, workspace)) == pytest.approx(0.6, abs=0.01)

    async def test_excludes_only_score_not_inflated(self, workspace: EnvWorkspace, plant: Plant) -> None:
        plant(**{"test.txt": "this has badword1 in it"})
        criterion = FileContainsCriterion(
            description="Test excludes only", path="test.txt", includes=[], excludes=["badword1", "badword2"]
        )
        assert score_of(await check(FileContains(), criterion, workspace)) == pytest.approx(0.5, abs=0.01)

    async def test_both_includes_and_excludes_averaged(self, workspace: EnvWorkspace, plant: Plant) -> None:
        plant(**{"test.txt": "hello world"})
        criterion = FileContainsCriterion(
            description="Test both", path="test.txt", includes=["hello", "world"], excludes=["badword"]
        )
        assert score_of(await check(FileContains(), criterion, workspace)) == pytest.approx(1.0, abs=0.01)

    async def test_a_missing_file_scores_zero_and_says_so(self, workspace: EnvWorkspace) -> None:
        criterion = FileContainsCriterion(description="missing", path="gone.txt", includes=["x"])
        result = await check(FileContains(), criterion, workspace)
        assert score_of(result) == 0.0
        assert result.error == "File 'gone.txt' does not exist"

    @pytest.mark.parametrize(("error", "reason"), READ_FAULTS)
    async def test_an_unreadable_file_scores_zero_with_the_reason(self, error: OSError, reason: str) -> None:
        criterion = FileContainsCriterion(description="unreadable", path="result.txt", includes=["x"])
        result = await check(FileContains(), criterion, UnreadableWorkspace(error))
        assert result.status == "evaluated"
        assert (score_of(result), result.passed) == (0.0, False)
        assert result.error == reason

    async def test_the_details_count_both_categories(self, workspace: EnvWorkspace, plant: Plant) -> None:
        plant(**{"test.txt": "hello"})
        criterion = FileContainsCriterion(
            description="both", path="test.txt", includes=["hello", "absent"], excludes=["bad"]
        )
        result = await check(FileContains(), criterion, workspace)
        assert result.details == "Includes: 1/2 found; Excludes: 1/1 absent; Score: 0.75"


class TestFileMatchesRegex:
    """`file_matches_regex` over the real workspace."""

    async def test_regex_match_found(self, workspace: EnvWorkspace, plant: Plant) -> None:
        plant(**{"test.py": "async def my_function():\n    pass\n"})
        criterion = FileMatchesRegexCriterion(
            description="Check for async function", path="test.py", pattern=r"async def \w+\("
        )
        result = await check(FileMatchesRegex(), criterion, workspace)
        assert score_of(result) == 1.0
        assert "async def my_function(" in (result.details or "")
        assert result.error is None

    async def test_regex_match_not_found(self, workspace: EnvWorkspace, plant: Plant) -> None:
        plant(**{"test.py": "def my_function():\n    pass\n"})
        criterion = FileMatchesRegexCriterion(
            description="Check for async function", path="test.py", pattern=r"async def \w+\("
        )
        result = await check(FileMatchesRegex(), criterion, workspace)
        assert score_of(result) == 0.0
        assert "not found" in (result.details or "")
        assert result.error is None

    async def test_regex_must_not_match(self, workspace: EnvWorkspace, plant: Plant) -> None:
        plant(**{"test.py": "x = 5\nprint(x)\n"})
        criterion = FileMatchesRegexCriterion(
            description="No TODOs allowed", path="test.py", pattern=r"TODO", must_match=False
        )
        result = await check(FileMatchesRegex(), criterion, workspace)
        assert score_of(result) == 1.0
        assert "correctly absent" in (result.details or "")

    async def test_regex_must_not_match_fails(self, workspace: EnvWorkspace, plant: Plant) -> None:
        plant(**{"test.py": "# TODO: fix this\nx = 5\n"})
        criterion = FileMatchesRegexCriterion(
            description="No TODOs allowed", path="test.py", pattern=r"TODO", must_match=False
        )
        result = await check(FileMatchesRegex(), criterion, workspace)
        assert score_of(result) == 0.0
        assert "should not be present" in (result.details or "")
        assert "TODO" in (result.details or "")

    async def test_regex_with_flags(self, workspace: EnvWorkspace, plant: Plant) -> None:
        plant(**{"test.txt": "hello world\n"})
        criterion = FileMatchesRegexCriterion(
            description="Check for HELLO (case insensitive)",
            path="test.txt",
            pattern=r"HELLO",
            flags=re.IGNORECASE,
        )
        result = await check(FileMatchesRegex(), criterion, workspace)
        assert score_of(result) == 1.0
        assert "hello" in (result.details or "")

    async def test_regex_file_not_found(self, workspace: EnvWorkspace) -> None:
        criterion = FileMatchesRegexCriterion(
            description="Check non-existent file", path="nonexistent.py", pattern=r"test"
        )
        result = await check(FileMatchesRegex(), criterion, workspace)
        assert score_of(result) == 0.0
        assert "does not exist" in (result.error or "")


class TestFileCheckScoring:
    """`file_check` scoring and its integration cases."""

    async def test_file_not_found(self, workspace: EnvWorkspace) -> None:
        criterion = FileCheckCriterion(description="d", path="x.py", includes=["a"])
        result = await check(FileCheck(), criterion, workspace)
        assert score_of(result) == 0.0
        assert "does not exist" in (result.error or "")

    async def test_existence_only(self, workspace: EnvWorkspace, plant: Plant) -> None:
        plant(**{"x.py": "anything"})
        result = await check(FileCheck(), FileCheckCriterion(description="d", path="x.py"), workspace)
        assert score_of(result) == 1.0
        assert "exists" in (result.details or "")

    async def test_includes_only_not_inflated(self, workspace: EnvWorkspace, plant: Plant) -> None:
        plant(**{"x.py": "a b c"})
        criterion = FileCheckCriterion(description="d", path="x.py", includes=["a", "b", "c", "d", "e"])
        assert score_of(await check(FileCheck(), criterion, workspace)) == pytest.approx(0.6, abs=0.01)

    async def test_excludes_only_not_inflated(self, workspace: EnvWorkspace, plant: Plant) -> None:
        plant(**{"x.py": "has bad1 in it"})
        criterion = FileCheckCriterion(description="d", path="x.py", excludes=["bad1", "bad2"])
        assert score_of(await check(FileCheck(), criterion, workspace)) == pytest.approx(0.5, abs=0.01)

    async def test_patterns_only_not_inflated(self, workspace: EnvWorkspace, plant: Plant) -> None:
        plant(**{"x.py": "def foo():\n    pass"})
        criterion = FileCheckCriterion(
            description="d",
            path="x.py",
            patterns=[RegexPattern(pattern=r"def \w+"), RegexPattern(pattern=r"class \w+")],
        )
        assert score_of(await check(FileCheck(), criterion, workspace)) == pytest.approx(0.5, abs=0.01)

    async def test_all_pass(self, workspace: EnvWorkspace, plant: Plant) -> None:
        plant(**{"x.py": "hello world"})
        criterion = FileCheckCriterion(
            description="d",
            path="x.py",
            includes=["hello"],
            excludes=["bad"],
            patterns=[RegexPattern(pattern=r"hello")],
        )
        assert score_of(await check(FileCheck(), criterion, workspace)) == pytest.approx(1.0, abs=0.01)

    async def test_combined_partial(self, workspace: EnvWorkspace, plant: Plant) -> None:
        plant(**{"x.py": "a hello"})
        criterion = FileCheckCriterion(
            description="d",
            path="x.py",
            includes=["a", "b"],
            excludes=["bad"],
            patterns=[RegexPattern(pattern=r"hello")],
        )
        assert score_of(await check(FileCheck(), criterion, workspace)) == pytest.approx(5.0 / 6.0, abs=0.01)

    async def test_must_not_match_pass(self, workspace: EnvWorkspace, plant: Plant) -> None:
        plant(**{"x.py": "clean code"})
        criterion = FileCheckCriterion(
            description="d", path="x.py", patterns=[RegexPattern(pattern=r"TODO", must_match=False)]
        )
        assert score_of(await check(FileCheck(), criterion, workspace)) == 1.0

    async def test_must_not_match_fail(self, workspace: EnvWorkspace, plant: Plant) -> None:
        plant(**{"x.py": "# TODO fix this"})
        criterion = FileCheckCriterion(
            description="d", path="x.py", patterns=[RegexPattern(pattern=r"TODO", must_match=False)]
        )
        assert score_of(await check(FileCheck(), criterion, workspace)) == 0.0

    async def test_includes_and_patterns_over_a_real_file(self, workspace: EnvWorkspace, plant: Plant) -> None:
        plant(**{"app.py": "import os\n\ndef main():\n    pass\n"})
        criterion = FileCheckCriterion(
            description="combo",
            path="app.py",
            includes=["import os", "def main"],
            patterns=[RegexPattern(pattern=r"def main\(\)")],
        )
        assert score_of(await check(FileCheck(), criterion, workspace)) == pytest.approx(1.0, abs=0.01)


class TestGlobThroughCriteria:
    """A glob path through each file criterion.

    The resolution rules themselves are `tests/unit/env/test_paths.py`'s and
    `tests/contract/env/test_workspace.py`'s; these six cases prove the criteria ride them.
    """

    async def test_file_exists_criterion(self, workspace: EnvWorkspace, plant: Plant) -> None:
        plant(**{"WrapperSolution__Proj__Proj.flow": FLOW_BODY})
        criterion = FileExistsCriterion(description="flow exists", path="**/*.flow")
        assert score_of(await check(FileExists(), criterion, workspace)) == 1.0

    async def test_file_contains_criterion(self, workspace: EnvWorkspace, plant: Plant) -> None:
        plant(**{"WrapperSolution__Proj__Proj.flow": FLOW_BODY})
        criterion = FileContainsCriterion(
            description="has HITL node", path="**/*.flow", includes=['"uipath.human-in-the-loop.quick-form"']
        )
        assert score_of(await check(FileContains(), criterion, workspace)) == 1.0

    async def test_file_check_criterion(self, workspace: EnvWorkspace, plant: Plant) -> None:
        plant(**{"WrapperSolution__Proj__Proj.flow": FLOW_BODY})
        criterion = FileCheckCriterion(
            description="has HITL node, no manual trigger",
            path="**/*.flow",
            includes=['"uipath.human-in-the-loop.quick-form"'],
            excludes=['"core.trigger.manual"'],
        )
        assert score_of(await check(FileCheck(), criterion, workspace)) == 1.0

    async def test_ambiguous_glob_scores_zero_with_message(self, workspace: EnvWorkspace, plant: Plant) -> None:
        plant(**{"a__one.flow": FLOW_BODY, "b__two.flow": FLOW_BODY})
        criterion = FileContainsCriterion(description="ambiguous", path="**/*.flow", includes=["nodes"])
        result = await check(FileContains(), criterion, workspace)
        assert score_of(result) == 0.0
        assert "refusing to guess" in (result.error or "")

    async def test_details_name_the_graded_file(self, workspace: EnvWorkspace, plant: Plant) -> None:
        plant(**{"WrapperSolution__Proj__Proj.flow": FLOW_BODY})
        expected = "WrapperSolution/Proj/Proj.flow"
        exists = await check(FileExists(), FileExistsCriterion(description="e", path="**/*.flow"), workspace)
        contains = await check(
            FileContains(),
            FileContainsCriterion(description="c", path="**/*.flow", includes=["nodes"]),
            workspace,
        )
        assert expected in (exists.details or "")
        assert expected in (contains.details or "")

    async def test_missing_glob_scores_zero(self, workspace: EnvWorkspace) -> None:
        criterion = FileExistsCriterion(description="no flow", path="**/*.flow")
        assert score_of(await check(FileExists(), criterion, workspace)) == 0.0


class TestTheDetailsHelpers:
    @pytest.mark.parametrize(
        ("resolved", "expected"),
        [(None, "File 'a*' exists"), ("a.txt", "File 'a*' exists (resolved: a.txt)")],
        ids=["literal", "glob"],
    )
    def test_the_resolved_suffix(self, resolved: str | None, expected: str) -> None:
        assert with_resolved("File 'a*' exists", resolved) == expected

    @pytest.mark.parametrize(
        ("resolved", "expected"),
        [(None, "Includes: 1/2 found; Score: 0.50"), ("a.txt", "Resolved: a.txt; Includes: 1/2 found; Score: 0.50")],
        ids=["literal", "glob"],
    )
    def test_the_resolved_leading_part(self, resolved: str | None, expected: str) -> None:
        assert scored_details(resolved, ["Includes: 1/2 found"], 0.5) == expected

    @pytest.mark.parametrize(
        ("show_empty", "expected"),
        [(True, ([], ["Includes: 0/0 found"])), (False, ([], []))],
        ids=["contains", "check"],
    )
    def test_an_empty_include_list_is_shown_only_when_asked(
        self, show_empty: bool, expected: tuple[list[float], list[str]]
    ) -> None:
        assert _include_exclude_scores("text", [], [], show_empty=show_empty) == expected

    def test_both_lists_give_one_score_each(self) -> None:
        assert _include_exclude_scores("a b", ["a", "z"], ["b"], show_empty=False) == (
            [0.5, 0.0],
            ["Includes: 1/2 found", "Excludes: 0/1 absent"],
        )


@pytest.mark.parametrize(
    "build",
    [
        lambda: FileContainsCriterion(description="d", path="absent.txt", includes=["x"], pass_threshold=0.0),
        lambda: FileMatchesRegexCriterion(description="d", path="absent.txt", pattern="x", pass_threshold=0.0),
        lambda: FileCheckCriterion(description="d", path="absent.txt", includes=["x"], pass_threshold=0.0),
        lambda: JsonCheckCriterion(description="d", path="absent.json", pass_threshold=0.0),
        lambda: JsonCheckCriterion(description="d", path="bad.json", pass_threshold=0.0),
    ],
    ids=["file_contains", "file_matches_regex", "file_check", "json_check-missing", "json_check-invalid"],
)
async def test_a_file_that_could_not_be_read_never_passes_even_at_a_threshold_of_zero(
    workspace: EnvWorkspace, plant: Plant, build: Callable[[], Any]
) -> None:
    plant(**{"bad.json": "{not json"})
    criterion = build()
    result = await checkers()[criterion.type].check(criterion, Evidence(workspace=workspace))
    assert (result.score, result.passed) == (Measured(value=0.0), False)


async def test_an_environment_failure_escapes_the_read() -> None:
    """Not the agent's failure: `check_one` escalates it, so the read must not score it."""
    with pytest.raises(EnvError, match="exec failed"):
        await read_or_none(UnreadableWorkspace(EnvError("exec failed")), "result.txt", missing="")
