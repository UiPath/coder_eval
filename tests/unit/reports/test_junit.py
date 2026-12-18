"""`junit.xml`: one testcase per row, grouped by variant, plus the skipped tasks and the suite gates.

The writer reads nothing from disk: it renders a typed index, the plan's skipped tasks and each
row's last grade, so a failure body comes from `Grade.criteria` and `Grade.diagnostics`, and a
suite gate from the verdict pinned on the suite's tally.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from defusedxml.ElementTree import fromstring

from coder_eval.grading.checkers import result, scored_zero
from coder_eval.grading.judge_context import truncate
from coder_eval.grading.suite import grade_suite
from coder_eval.pipeline.redact import Redactor
from coder_eval.pipeline.run_layout import RunStoreError
from coder_eval.pipeline.run_store import RunStore
from coder_eval.reports.junit import _BODY_LIMIT, criterion_lines, render_junit
from coder_eval.reports.templating import UNGRADED_SCORE_TEXT
from coder_eval.schema.inputs.criteria import FileExistsCriterion, RunCommandCriterion
from coder_eval.schema.inputs.criteria.files import FileContainsCriterion
from coder_eval.schema.inputs.criteria.trajectory import CommandsEfficiencyCriterion, SkillTriggeredCriterion
from coder_eval.schema.records.common import (
    Cost,
    FailureBoundary,
    Measured,
    Outcome,
    ReplicateKey,
    Usage,
    as_score,
    score_value,
)
from coder_eval.schema.records.execution import Identity, PhaseTiming, PlanRef
from coder_eval.schema.records.extension import Applied, HarnessInfo
from coder_eval.schema.records.grade import CriterionResult, Gate, Grade
from coder_eval.schema.records.index import RowSummary, Tally, row_summary
from coder_eval.schema.records.plan import SkippedTask
from coder_eval.schema.records.replicate import Replicate
from coder_eval.schema.records.suite import CriterionAggregate, SuiteVerdict, ThresholdCheck
from coder_eval.schema.records.tally import rollup
from coder_eval.schema.status import FinalStatus
from tests import factories
from tests.unit.reports.conftest import index, row


if TYPE_CHECKING:
    from xml.etree.ElementTree import Element


FILE_EXISTS = FileExistsCriterion(description="output.txt must exist", path="output.txt")
FILE_CONTAINS = FileContainsCriterion(description="greeting present", path="greeting.txt", includes=["hello"])
RUN_COMMAND = RunCommandCriterion(description="validator runs", command="true")
INFORMATIONAL = CommandsEfficiencyCriterion(
    description="informational efficiency metric", expected_commands=1, weight=0.0
)


def _row(
    task_id: str,
    status: FinalStatus,
    *,
    variant_id: str = "default",
    replicate: int = 0,
    duration: float | None = 1.5,
    task_path: str | None = "tasks/sample.yaml",
    weighted_score: float | None = 0.5,
    model_used: str | None = "claude-haiku-4-5-20251001",
    total_tokens: int | None = 1234,
    total_cost_usd: float | None = 0.01,
    visible_turns: int = 3,
) -> RowSummary:
    return row(
        task_id,
        status,
        variant_id=variant_id,
        replicate=replicate,
        weighted_score=weighted_score,
        duration=duration,
        task_path=task_path,
        model_used=model_used,
        total_tokens=total_tokens,
        total_cost_usd=total_cost_usd,
        visible_turns=visible_turns,
    )


def _grade(
    summary: RowSummary, criteria: Sequence[CriterionResult] = (), **fields: object
) -> dict[ReplicateKey, Grade]:
    return {summary.key: factories.grade(criteria=list(criteria), **fields)}


def _xml(
    rows: Sequence[RowSummary],
    grades: Mapping[ReplicateKey, Grade] | None = None,
    *,
    skipped: Sequence[SkippedTask] = (),
    by_variant_suite: dict[str, Tally] | None = None,
) -> str:
    return render_junit(
        index(rows, by_variant_suite=by_variant_suite), factories.plan(skipped=list(skipped)), grades or {}
    )


def _root(
    rows: Sequence[RowSummary],
    grades: Mapping[ReplicateKey, Grade] | None = None,
    *,
    skipped: Sequence[SkippedTask] = (),
    by_variant_suite: dict[str, Tally] | None = None,
) -> Element:
    return fromstring(_xml(rows, grades, skipped=skipped, by_variant_suite=by_variant_suite))


def _suite(root: Element, name: str) -> Element | None:
    return next((suite for suite in root.findall("testsuite") if suite.get("name") == name), None)


def _case(root: Element, suite: str) -> Element:
    found = _suite(root, suite)
    assert found is not None
    case = found.find("testcase")
    assert case is not None
    return case


def _body(root: Element, suite: str, tag: str = "failure") -> str:
    child = _case(root, suite).find(tag)
    assert child is not None
    return child.text or ""


def _counts(element: Element) -> tuple[str | None, ...]:
    """``(tests, failures, errors, skipped)``, as the element states them."""
    return tuple(element.get(name) for name in ("tests", "failures", "errors", "skipped"))


def _props(case: Element) -> dict[str, str | None]:
    properties = case.find("properties")
    if properties is None:
        return {}
    return {str(p.get("name")): p.get("value") for p in properties.findall("property")}


def _one_failing(criteria: Sequence[CriterionResult], **fields: object) -> tuple[RowSummary, dict[ReplicateKey, Grade]]:
    summary = _row("t_fail", FinalStatus.FAILURE, variant_id="v1")
    return summary, _grade(summary, criteria, **fields)


class TestGroupingAndCounts:
    def test_happy_path_grouping_and_counts(self) -> None:
        rows = [
            _row(task, status, variant_id=variant)
            for variant in ("v1", "v2")
            for task, status in (
                ("t_pass", FinalStatus.SUCCESS),
                ("t_fail", FinalStatus.FAILURE),
                ("t_err", FinalStatus.ERROR),
            )
        ]
        root = _root(rows)
        assert root.tag == "testsuites"
        assert _counts(root) == ("6", "2", "2", "0")
        for variant in ("v1", "v2"):
            suite = _suite(root, variant)
            assert suite is not None
            cases = suite.findall("testcase")
            assert int(suite.get("tests") or -1) == len(cases) == 3
            assert suite.get("failures") == "1"
            assert suite.get("errors") == "1"
            assert all(case.get("classname") == "sample" for case in cases)
            assert all(float(case.get("time") or -1) == 1.5 for case in cases)

    def test_root_counts_equal_summed_children(self) -> None:
        root = _root(
            [
                _row("a", FinalStatus.SUCCESS),
                _row("b", FinalStatus.FAILURE),
                _row("c", FinalStatus.TOOL_CALLS_EXHAUSTED),
            ]
        )
        cases = [case for suite in root.findall("testsuite") for case in suite.findall("testcase")]
        failures = sum(1 for case in cases if case.find("failure") is not None)
        errors = sum(1 for case in cases if case.find("error") is not None)
        assert int(root.get("tests") or -1) == len(cases)
        assert int(root.get("failures") or -1) == failures
        assert int(root.get("errors") or -1) == errors
        assert (failures, errors) == (2, 0), "TOOL_CALLS_EXHAUSTED is in the failed bucket"

    def test_the_default_variant_groups_and_names_the_class(self) -> None:
        """Was ``test_variant_none_grouped_as_default``: a key's variant is never None, and a row
        without a task path takes its variant as its classname."""
        case = _case(_root([_row("t", FinalStatus.SUCCESS, task_path=None)]), "default")
        assert case.get("classname") == "default"

    def test_replicates_naming_and_per_replicate_grade(self) -> None:
        rows = [_row("task", FinalStatus.FAILURE, variant_id="v1", replicate=i) for i in (0, 1)]
        grades = {
            **_grade(rows[0], [result(FILE_EXISTS, score=0.0, details="REP0DETAIL")]),
            **_grade(rows[1], [result(FILE_EXISTS, score=0.0, details="REP1DETAIL")]),
        }
        suite = _suite(_root(rows, grades), "v1")
        assert suite is not None
        bodies = {case.get("name"): (case.findtext("failure") or "") for case in suite.findall("testcase")}
        assert set(bodies) == {"task[00]", "task[01]"}
        assert "REP0DETAIL" in bodies["task[00]"]
        assert "REP1DETAIL" not in bodies["task[00]"]
        assert "REP1DETAIL" in bodies["task[01]"]
        assert "REP0DETAIL" not in bodies["task[01]"]


class TestTimeAndProperties:
    def test_duration_none_renders_zero(self) -> None:
        assert float(_case(_root([_row("t", FinalStatus.SUCCESS, duration=None)]), "default").get("time") or -1) == 0.0

    @pytest.mark.parametrize("duration", [float("nan"), float("inf"), -5.0])
    def test_a_non_finite_or_negative_duration_is_zero(self, duration: float) -> None:
        """`RowSummary.duration` accepts NaN and inf, so the case and the root sum both guard it."""
        root = _root(
            [_row("bad", FinalStatus.SUCCESS, duration=duration), _row("ok", FinalStatus.SUCCESS, duration=2.0)]
        )
        suite = _suite(root, "default")
        assert suite is not None
        assert {case.get("name"): case.get("time") for case in suite.findall("testcase")} == {
            "bad[00]": "0.000",
            "ok[00]": "2.000",
        }
        assert root.get("time") == "2.000"

    def test_properties_omit_none_values(self) -> None:
        xml = _xml([_row("t", FinalStatus.SUCCESS, total_cost_usd=None, total_tokens=None, weighted_score=None)])
        names = set(_props(_case(fromstring(xml), "default")))
        assert not names & {"total_cost_usd", "total_tokens", "weighted_score"}
        assert "model_used" in names
        assert "None" not in xml

    def test_parity_real_producer_output_through_writer(self) -> None:
        """The row comes from the real `row_summary`, so a renamed row field breaks this case."""
        key = ReplicateKey(variant_id="v1", task_id="mytask", replicate=0)
        summary = row_summary(
            Replicate(
                factories.task_plan(key=key, task_path="tasks/suiteA/mytask.yaml"),
                factories.execution(
                    identity=Identity(run_id="r", task_id="mytask", variant_id="v1", replicate=0),
                    plan_ref=PlanRef(task_key=key, plan_digest="0" * 64),
                    harness=HarnessInfo(kind="claude-code", applied=Applied(model="claude-haiku-4-5-20251001")),
                    timing=PhaseTiming(total_ms=2500.0),
                    usage=Usage(uncached_input=100, output=50),
                    cost=Cost(usd=0.02, source="rate_card"),
                ),
                factories.trajectory(),
                (
                    factories.grade(
                        weighted_score=Measured(value=0.375),
                        gate=Gate(kind="all", passed=False, threshold=1.0),
                        verdict="FAIL",
                    ),
                ),
            ),
        )
        assert summary.status is FinalStatus.FAILURE
        case = _case(_root([summary]), "v1")
        assert case.get("classname") == "mytask"
        assert case.get("name") == "mytask[00]"
        assert case.get("time") == "2.500"
        assert case.find("failure") is not None
        props = _props(case)
        assert props["model_used"] == str(summary.model_used)
        assert props["weighted_score"] == str(score_value(summary.weighted_score)) == "0.375"
        assert props["total_cost_usd"] == str(summary.total_cost_usd)
        assert props["total_tokens"] == str(summary.total_tokens)
        assert props["visible_turns"] == str(summary.visible_turns)


class TestFailureBodies:
    def test_failure_body_from_the_last_grade(self) -> None:
        summary, grades = _one_failing(
            [
                result(FILE_EXISTS, score=0.0, details="file not found on disk"),
                result(FILE_CONTAINS, score=1.0),
            ]
        )
        body = _body(_root([summary], grades), "v1")
        assert "[FAIL] file_exists: score 0.00 < threshold 0.90 — output.txt must exist" in body
        assert "file not found on disk" in body
        assert "[PASS] file_contains: greeting present" in body

    def test_fallback_body_without_a_grade(self) -> None:
        body = _body(_root([_row("t_fail", FinalStatus.FAILURE, variant_id="v1", weighted_score=0.42)]), "v1")
        assert body == "status=FAILURE weighted_score=0.42"

    def test_dataset_nested_task_id_reads_its_grade(self) -> None:
        summary = _row("activation/row_0", FinalStatus.FAILURE, variant_id="v1")
        skill = SkillTriggeredCriterion(
            description="must engage the target skill", skill_name="flow", expected_skill="flow"
        )
        grades = _grade(summary, [result(skill, score=0.0, details="NESTED_DETAIL_LOADED")])
        body = _body(_root([summary], grades), "v1")
        assert "skill_triggered" in body
        assert "NESTED_DETAIL_LOADED" in body

    def test_informational_criterion_not_rendered_as_failure(self) -> None:
        summary, grades = _one_failing([result(INFORMATIONAL, score=0.1)])
        body = _body(_root([summary], grades), "v1")
        assert "[INFO] commands_efficiency" in body
        assert "[FAIL]" not in body

    def test_passing_informational_criterion_is_info_not_pass(self) -> None:
        summary, grades = _one_failing([result(INFORMATIONAL, score=1.0)])
        body = _body(_root([summary], grades), "v1")
        assert "[INFO]" in body
        assert "[PASS]" not in body

    def test_error_body_labels_post_failure_evidence_as_diagnostic(self) -> None:
        summary = _row("t_error", FinalStatus.ERROR, variant_id="v1", weighted_score=0.0)
        grades = _grade(
            summary,
            diagnostics=[
                result(FileExistsCriterion(description="artifact exists", path="a"), score=1.0),
                result(RUN_COMMAND, score=None, status="not_evaluated"),
            ],
        )
        body = _body(_root([summary], grades), "v1", "error")
        assert "status=ERROR weighted_score=0.00" in body
        assert "diagnostic only; does not affect status or weighted score" in body
        assert "[DIAGNOSTIC PASS] file_exists" in body
        assert "[NOT EVALUATED] run_command" in body

    def test_an_ungraded_error_body_carries_the_rows_error_text(self) -> None:
        refused = row(
            "t",
            FinalStatus.ERROR,
            weighted_score=None,
            outcome=Outcome.REFUSED,
            error_boundary=FailureBoundary.TASK,
            error_message="tasks/bad.yaml TaskDefinitionError: agnet is not a task field",
        )
        body = _body(_root([refused]), "default", "error")
        assert body == (
            f"status=ERROR weighted_score={UNGRADED_SCORE_TEXT}\n"
            "tasks/bad.yaml TaskDefinitionError: agnet is not a task field"
        )

    def test_xml_safety_control_chars_and_markup(self) -> None:
        summary, grades = _one_failing([result(FILE_EXISTS, score=0.0, details="\x1b[31mboom\x00 <tag> & 'quote'")])
        body = _body(_root([summary], grades), "v1")
        assert "boom" in body
        assert "<tag> & 'quote'" in body
        assert "\x00" not in body
        assert "\x1b" not in body

    def test_a_body_over_the_limit_is_truncated_with_the_marker(self) -> None:
        summary, grades = _one_failing([result(FILE_EXISTS, score=0.0, details="x " * _BODY_LIMIT)])
        full = "\n".join(criterion_lines(grades[summary.key].criteria))
        body = _body(_root([summary], grades), "v1")
        marker = f"\n... (truncated, orig {len(full)} chars)"
        assert len(full) > _BODY_LIMIT
        assert body == truncate(full, _BODY_LIMIT)
        assert body.endswith(marker)
        kept = body.removesuffix(marker)
        assert full.startswith(kept)
        assert len(kept) >= _BODY_LIMIT - 1, "the cut moves back to the separator before the limit, no further"


class TestSkipped:
    def test_skipped_tasks_suite(self) -> None:
        root = _root(
            [_row("t", FinalStatus.SUCCESS)],
            skipped=[
                SkippedTask(path="tasks/broken.yaml", reason="ValueError: bad schema"),
                SkippedTask(path="tasks/opt.yaml", reason="skip: true"),
            ],
        )
        assert root.get("skipped") == "2"
        suite = _suite(root, "skipped")
        assert suite is not None
        cases = suite.findall("testcase")
        assert {case.get("name") for case in cases} == {"tasks/broken", "tasks/opt"}
        assert all(case.find("skipped") is not None for case in cases)

    def test_empty_run_all_skipped(self) -> None:
        root = _root([], skipped=[SkippedTask(path="tasks/a.yaml", reason="skip: true")])
        assert _counts(root) == ("1", "0", "0", "1")

    def test_skipped_names_unique_for_same_stem(self) -> None:
        root = _root(
            [],
            skipped=[
                SkippedTask(path="suiteA/task.yaml", reason="skip: true"),
                SkippedTask(path="suiteB/task.yaml", reason="skip: true"),
            ],
        )
        suite = _suite(root, "skipped")
        assert suite is not None
        assert {case.get("name") for case in suite.findall("testcase")} == {"suiteA/task", "suiteB/task"}

    def test_skipped_name_is_platform_independent(self) -> None:
        root = _root([], skipped=[SkippedTask(path=r"tasks\win\task.yaml", reason="skip: true")])
        assert _case(root, "skipped").get("name") == "tasks/win/task"


class TestUngraded:
    """An ungraded row is not a verdict."""

    def test_junit_marks_an_ungraded_row_skipped_not_failed(self) -> None:
        root = _root([_row("t", FinalStatus.NOT_GRADED, weighted_score=None)])
        skipped = root.findall(".//testcase/skipped")
        assert len(skipped) == 1
        assert "not graded" in (skipped[0].get("message") or "")
        assert not root.findall(".//testcase/failure")

    def test_a_row_that_ended_before_the_first_turn_names_why_it_is_skipped(self) -> None:
        """Not `coder-eval execute`: the run graded, and the dialog gave the agent no turn (arch#dialog)."""
        ended = row("t", FinalStatus.NOT_GRADED, weighted_score=None, outcome=Outcome.ENDED_BEFORE_FIRST_TURN)
        (skipped,) = _root([ended]).findall(".//testcase/skipped")
        assert skipped.get("message") == "not graded: the dialog ended before the agent's first turn"

    def test_junit_counts_are_derived_from_the_children(self) -> None:
        suite = _suite(_root([_row("t", FinalStatus.NOT_GRADED, weighted_score=None)]), "default")
        assert suite is not None
        assert (suite.get("skipped"), suite.get("failures"), suite.get("errors")) == ("1", "0", "0")

    def test_an_infra_error_is_an_error_naming_its_boundary(self) -> None:
        infra = row("t", FinalStatus.ERROR, weighted_score=None, error_boundary=FailureBoundary.SANDBOX)
        assert infra.category == "infra_error"
        errors = _root([infra]).findall(".//testcase/error")
        assert [error.get("message") for error in errors] == ["infra (sandbox): ERROR"]

    def test_junit_still_passes_an_ordinary_graded_row(self) -> None:
        root = _root([_row("t", FinalStatus.SUCCESS, weighted_score=1.0)])
        assert not root.findall(".//testcase/skipped")
        assert not root.findall(".//testcase/failure")


class TestSuiteGates:
    def test_suite_gates_failing_and_none_metric(self) -> None:
        """The verdict is the stored record the gate case reads; it is built here, not recomputed."""
        summary = _row("s1/r1", FinalStatus.SUCCESS, variant_id="v1")
        verdict = SuiteVerdict(
            passed=False,
            criterion_aggregates=[
                CriterionAggregate(
                    criterion_type="classification_match",
                    passed=False,
                    threshold_checks=[
                        ThresholdCheck(metric="accuracy", min_value=0.9, actual_value=0.5, passed=False),
                        ThresholdCheck(metric="f1.macro", min_value=0.8, actual_value=None, passed=False),
                    ],
                ),
                CriterionAggregate(
                    criterion_type="skill_triggered", passed=False, error="aggregate() returned no metrics"
                ),
            ],
        )
        tally = {"v1/s1": rollup([summary]).model_copy(update={"suite": verdict})}
        root = _root([summary], by_variant_suite=tally)
        case = _case(root, "suite-gates")
        assert case.get("name") == "v1/s1"
        failure = case.find("failure")
        assert failure is not None
        assert failure.get("message") == "suite gate FAILED"
        assert _body(root, "suite-gates").splitlines() == [
            "accuracy: 0.5 < 0.9",
            "f1.macro: metric not emitted (min 0.8)",
            "skill_triggered: aggregate() returned no metrics",
        ]
        assert root.get("failures") == "1"

    def test_suite_gates_passing_is_plain_case(self) -> None:
        criterion = FileExistsCriterion(description="c", path="a.txt", suite_thresholds={"mean": 0.5})
        rows = [
            row(f"s1/r{i}", FinalStatus.SUCCESS, weighted_score=1.0, variant_id="v1", suite_id="s1") for i in range(2)
        ]
        graded = [
            (summary, factories.grade(criteria=[result(criterion, score=1.0)], weighted_score=as_score(1.0)))
            for summary in rows
        ]
        verdict = grade_suite(graded, [criterion])
        assert verdict.passed
        root = _root(rows, by_variant_suite={"v1/s1": rollup(rows).model_copy(update={"suite": verdict})})
        case = _case(root, "suite-gates")
        assert case.find("failure") is None
        assert root.get("failures") == "0"

    def test_an_ungated_suite_has_no_case(self) -> None:
        criterion = FileExistsCriterion(description="c", path="a.txt")
        rows = [row("s1/r0", FinalStatus.SUCCESS, weighted_score=1.0, variant_id="v1", suite_id="s1")]
        graded = [(rows[0], factories.grade(criteria=[result(criterion, score=1.0)], weighted_score=as_score(1.0)))]
        verdict = grade_suite(graded, [criterion])
        assert verdict.criterion_aggregates
        root = _root(rows, by_variant_suite={"v1/s1": rollup(rows).model_copy(update={"suite": verdict})})
        assert _suite(root, "suite-gates") is None

    def test_a_gate_with_no_graded_row_fails_as_not_evaluated(self) -> None:
        check = ThresholdCheck(metric="accuracy", min_value=0.9, actual_value=None, passed=False)
        aggregate = CriterionAggregate(criterion_type="classification_match", passed=False, threshold_checks=[check])
        verdict = SuiteVerdict(passed=False, criterion_aggregates=[aggregate])
        tally = Tally(rows=1, ungraded=1, graded=0, suite=verdict)
        root = _root([], by_variant_suite={"v1/s1": tally})
        failure = _case(root, "suite-gates").find("failure")
        assert failure is not None
        assert failure.get("message") == "suite gate not evaluated (0 measured rows)"
        assert _body(root, "suite-gates") == "accuracy: metric not emitted (min 0.9)"

    def test_a_mixed_suite_fails_as_not_evaluated_with_its_reason(self) -> None:
        reason = "the graded rows of v1/s1 ran different criteria; re-grade every row of the suite with one task file"
        summary = _row("s1/r1", FinalStatus.SUCCESS, variant_id="v1")
        verdict = SuiteVerdict(passed=False, not_evaluated_reason=reason)
        root = _root([summary], by_variant_suite={"v1/s1": rollup([summary]).model_copy(update={"suite": verdict})})
        failure = _case(root, "suite-gates").find("failure")
        assert failure is not None
        assert failure.get("message") == f"suite gate not evaluated ({reason})"


class TestWriting:
    def test_missing_plan_raises(self, tmp_path: Path) -> None:
        """Was ``test_missing_run_json_raises``: the plan is what the writer reads the skipped tasks from."""
        (tmp_path / "empty").mkdir()
        with pytest.raises(RunStoreError, match=r"plan\.json"):
            RunStore(tmp_path / "empty", redactor=Redactor()).read_plan()

    def test_write_junit_xml_creates_parents_and_returns_path(self, tmp_path: Path) -> None:
        out = tmp_path / "nested" / "deeper" / "junit.xml"
        assert (
            RunStore(tmp_path / "run", redactor=Redactor()).export_file(out, _xml([_row("t", FinalStatus.SUCCESS)]))
            == out
        )
        assert fromstring(out.read_text(encoding="utf-8")).tag == "testsuites"


class TestTheFailLine:
    """A ``<`` is printed only when the score is measured and below the threshold."""

    def test_a_scored_zero_at_threshold_zero_has_no_comparison(self) -> None:
        criterion = FILE_EXISTS.model_copy(update={"pass_threshold": 0.0})
        lines = criterion_lines([scored_zero(criterion, details="missing")])
        assert lines[0] == f"[FAIL] file_exists: score 0.00 — {criterion.description}"
        assert "<" not in "\n".join(lines)

    def test_a_measured_score_below_the_threshold_names_it(self) -> None:
        criterion = FILE_EXISTS.model_copy(update={"pass_threshold": 0.8})
        lines = criterion_lines([result(criterion, score=0.4)])
        assert lines[0] == f"[FAIL] file_exists: score 0.40 < threshold 0.80 — {criterion.description}"

    def test_an_unmeasured_failure_shows_the_dash_without_a_comparison(self) -> None:
        unrunnable = result(FILE_EXISTS, score=None).model_copy(update={"passed": False})
        lines = criterion_lines([unrunnable])
        assert lines[0].startswith(f"[FAIL] file_exists: score {UNGRADED_SCORE_TEXT} — ")
