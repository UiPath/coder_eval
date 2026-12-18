"""The Judge Findings section of `run.md`: no 0.12.7 layout to match, so these cases are its gate."""

from __future__ import annotations

from coder_eval.grading.checkers import result
from coder_eval.schema.inputs.criteria.judges import LLMJudgeCriterion
from coder_eval.schema.records.common import ReplicateKey
from coder_eval.schema.records.grade import CriterionResult, JudgeDetail
from tests import factories
from tests.unit.reports.conftest import extract, render, row


KEY = ReplicateKey(variant_id="default", task_id="t", replicate=1)


def judged(*findings: str, description: str = "is it good", score: float = 0.8) -> CriterionResult:
    criterion = LLMJudgeCriterion(description=description, prompt="grade it")
    return result(criterion, score=score, detail=JudgeDetail(findings=list(findings)))


def _md(criteria: list[CriterionResult], diagnostics: list[CriterionResult] | None = None) -> str:
    grade = factories.grade(criteria=criteria, diagnostics=diagnostics or [])
    return render([row("t", replicate=1)], extracts=[extract(KEY, grade=grade)])


def test_a_finding_renders_under_its_task_and_criterion() -> None:
    md = _md([judged("the tests pass", "the README is stale")])
    section = md[md.index("## Judge Findings") :]
    assert "### `t [01]` — `llm_judge`: is it good — score 0.800" in section
    assert "- the tests pass\n- the README is stale" in section


def test_a_diagnostic_is_labelled_and_follows_the_criteria() -> None:
    md = _md([judged("first")], diagnostics=[judged("after the failure")])
    section = md[md.index("## Judge Findings") :]
    assert section.index("`llm_judge`: is it good") < section.index("`llm_judge` (diagnostic): is it good")
    assert "- after the failure" in section


def test_no_section_when_no_judge_produced_findings() -> None:
    assert "Judge Findings" not in _md([])
    assert "Judge Findings" not in render([row("t")])


def test_a_judge_with_empty_findings_adds_nothing() -> None:
    assert "Judge Findings" not in _md([judged()])


def test_an_unmeasured_judge_shows_n_a_not_zero() -> None:
    criterion = LLMJudgeCriterion(description="d", prompt="p")
    unmeasured = result(criterion, score=None, status="not_evaluated", detail=JudgeDetail(findings=["x"]))
    assert "— score n/a" in _md([unmeasured])


def test_a_pipe_and_a_newline_in_a_finding_stay_on_its_line() -> None:
    md = _md([judged("a | b\nc")])
    assert "- a \\| b c" in md
