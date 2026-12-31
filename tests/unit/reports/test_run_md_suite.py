"""`run.md` ``## Suite Rollup``: a suite's stored verdict, its criterion stats and failed samples.

The verdict comes from `grade_suite`, pinned on the suite's tally as `reindex` stores it. A
failed sample links to the store's ``task.html`` href, not to ``task.json``
(arch#run-md-junit-publish; arch#html-reports). The verdict and tally
tests are ``tests/unit/grading/test_suite.py`` and ``tests/contract/schema/test_tally.py``.
"""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

import pytest

from coder_eval.grading.checkers import result
from coder_eval.grading.suite import grade_suite
from coder_eval.pipeline.redact import Redactor
from coder_eval.pipeline.run_store import RunStore
from coder_eval.reports.extract import ReplicateExtract, replicate_extract
from coder_eval.reports.row_facts import NO_ISOLATION_LABEL
from coder_eval.reports.suite_view import FAILED_SAMPLE_LIMIT, SuiteView, suite_views
from coder_eval.schema.inputs.criteria import FileExistsCriterion, RunCommandCriterion
from coder_eval.schema.inputs.criteria.base import BaseSuccessCriterion
from coder_eval.schema.records.common import FailureBoundary, ReplicateKey, as_score
from coder_eval.schema.records.execution import DialogInfo, DialogStopReason, EnvironmentInfo
from coder_eval.schema.records.grade import CriterionResult, Grade
from coder_eval.schema.records.index import RowSummary, Tally
from coder_eval.schema.records.replicate import Replicate
from coder_eval.schema.records.suite import SuiteVerdict
from coder_eval.schema.records.tally import rollup, variant_suite_key
from coder_eval.schema.status import FinalStatus
from tests import factories
from tests.unit.reports.conftest import extract, index, render, row


type Graded = tuple[RowSummary, Grade | None]

FILE_EXISTS = FileExistsCriterion(description="c", path="a.txt")
RUN_COMMAND = RunCommandCriterion(description="c", command="true")


def _scored(criterion: BaseSuccessCriterion, score: float, error: str | None = None) -> CriterionResult:
    return result(criterion, score=score, error=error)


def _graded(
    row_id: str,
    status: FinalStatus,
    weighted_score: float | None,
    results: Sequence[CriterionResult] = (),
    *,
    suite_id: str = "s",
    variant_id: str = "v1",
    replicate: int = 0,
    error_message: str | None = None,
    error_boundary: FailureBoundary | None = None,
) -> Graded:
    """One suite row and its last grade; an unscored row has no grade, as `execute` or an error leaves it."""
    summary = row(
        f"{suite_id}/{row_id}",
        status,
        weighted_score=weighted_score,
        variant_id=variant_id,
        replicate=replicate,
        suite_id=suite_id,
        error_message=error_message,
        error_boundary=error_boundary,
    )
    if weighted_score is None and not results:
        return summary, None
    return summary, factories.grade(criteria=list(results), weighted_score=as_score(weighted_score))


def _by_variant_suite(graded: Sequence[Graded], criteria: Sequence[BaseSuccessCriterion]) -> dict[str, Tally]:
    """Each (variant, suite) tally with the verdict `grade_suite` gives it, as `reindex` stores it."""
    groups: dict[str, list[Graded]] = {}
    for pair in graded:
        name = variant_suite_key(pair[0])
        if name is not None:
            groups.setdefault(name, []).append(pair)
    return {
        name: rollup([r for r, _ in group]).model_copy(update={"suite": grade_suite(group, criteria)})
        for name, group in sorted(groups.items())
    }


def _extracts(graded: Sequence[Graded]) -> list[ReplicateExtract]:
    return [extract(summary.key, grade=grade) for summary, grade in graded]


def _md(graded: Sequence[Graded], criteria: Sequence[BaseSuccessCriterion] = (FILE_EXISTS,)) -> str:
    rows = [summary for summary, _ in graded]
    return render(rows, extracts=_extracts(graded), by_variant_suite=_by_variant_suite(graded, criteria))


def _views(
    graded: Sequence[Graded],
    criteria: Sequence[BaseSuccessCriterion] = (FILE_EXISTS,),
    extracts: Sequence[ReplicateExtract] | None = None,
) -> tuple[SuiteView, ...]:
    rows = [summary for summary, _ in graded]
    run_index = index(rows, by_variant_suite=_by_variant_suite(graded, criteria))
    return suite_views(run_index, _extracts(graded) if extracts is None else extracts)


def _view(
    graded: Sequence[Graded],
    criteria: Sequence[BaseSuccessCriterion] = (FILE_EXISTS,),
    extracts: Sequence[ReplicateExtract] | None = None,
) -> SuiteView:
    (view,) = _views(graded, criteria, extracts)
    return view


def _section(md: str) -> str:
    """The first ``## Suite Rollup`` section, up to the next ``## `` heading."""
    return "## Suite Rollup:" + md.split("## Suite Rollup:", 1)[1].split("\n## ", 1)[0]


def _store_href(tmp_path: Path, key: ReplicateKey) -> str:
    return RunStore(tmp_path / "run", redactor=Redactor()).task_report_href(key)


class TestRenderSuiteMarkdown:
    def test_contains_headline_and_summary(self) -> None:
        graded = [
            _graded(
                f"r{i}",
                FinalStatus.SUCCESS if i < 2 else FinalStatus.FAILURE,
                1.0 if i < 2 else 0.0,
                [_scored(FILE_EXISTS, 1.0 if i < 2 else 0.0)],
                suite_id="my-suite",
                variant_id="v-prod",
            )
            for i in range(3)
        ]
        md = _md(graded)
        assert "\n## Suite Rollup: my-suite\n" in md
        section = _section(md)
        assert "**Variant**: `v-prod`" in section
        assert "**Rows**: 3 total — 2 passed, 1 failed, 0 errored" in section
        assert "**Pass rate**: 66.7% (2/3)" in section
        assert "**Average weighted score**: 0.667" in section

    def test_criterion_table_rendered(self) -> None:
        graded = [
            _graded("r1", FinalStatus.SUCCESS, 1.0, [_scored(FILE_EXISTS, 1.0), _scored(RUN_COMMAND, 1.0)]),
        ]
        section = _section(_md(graded, (FILE_EXISTS, RUN_COMMAND)))
        assert "### Criterion stats" in section
        assert "| Criterion | Description | Rows | Avg score | Errors |" in section
        assert "| `file_exists` | c | 1 | 1.000 | 0 |" in section
        assert "| `run_command` | c | 1 | 1.000 | 0 |" in section

    def test_failed_samples_section_rendered(self) -> None:
        graded = [
            _graded("r1", FinalStatus.FAILURE, 0.2, [_scored(FILE_EXISTS, 0.0)]),
            _graded("r2", FinalStatus.ERROR, None, error_message="the sandbox exploded"),
        ]
        section = _section(_md(graded))
        assert "### Failed/errored samples (up to 20)" in section
        assert "#### `s/r1` — FAILURE" in section
        assert "#### `s/r2` — ERROR" in section
        assert "- error: the sandbox exploded" in section
        assert "- [task.html](./v1/s/r1/00/task.html)" in section

    def test_a_gating_not_evaluated_result_is_not_a_failure_reason(self) -> None:
        skipped = result(FILE_EXISTS, score=None, status="not_evaluated", details="(skipped: enabled=false)")
        graded = [_graded("r1", FinalStatus.FAILURE, 0.0, [skipped, _scored(RUN_COMMAND, 0.0, error="exit 1")])]
        section = _section(_md(graded, (FILE_EXISTS, RUN_COMMAND)))
        assert "- exit 1" in section
        assert "skipped: enabled=false" not in section

    def test_an_infra_error_is_counted_and_listed_with_the_failures(self) -> None:
        graded = [
            _graded("r1", FinalStatus.SUCCESS, 1.0, [_scored(FILE_EXISTS, 1.0)]),
            _graded("r2", FinalStatus.BUILD_FAILED, None, error_boundary=FailureBoundary.SANDBOX),
        ]
        section = _section(_md(graded))
        assert "**Rows**: 2 total — 1 passed, 0 failed, 0 errored, 1 infra" in section
        assert "**Pass rate**: 100.0% (1/1)" in section
        assert "#### `s/r2` — BUILD_FAILED" in section

    def test_no_failed_section_when_all_pass(self) -> None:
        graded = [_graded(f"r{i}", FinalStatus.SUCCESS, 1.0, [_scored(FILE_EXISTS, 1.0)]) for i in range(2)]
        assert "Failed/errored samples" not in _md(graded)

    def test_renders_when_relpath_not_under_variant(self) -> None:
        """The link is the extract's href verbatim: the view never rewrites it against the variant."""
        summary, grade = _graded("r1", FinalStatus.FAILURE, 0.0, [_scored(FILE_EXISTS, 0.0)])
        href = "/abs/path/s/r1/00/task.html"
        odd = ReplicateExtract(key=summary.key, href=href, calls=(), grade=grade, driver="docker")
        md = render([summary], extracts=[odd], by_variant_suite=_by_variant_suite([(summary, grade)], [FILE_EXISTS]))
        assert f"- [task.html]({href})" in _section(md)

    def test_omits_avg_score_when_none(self) -> None:
        """No row was graded. An errored row is a measured 0.0 now, so it would show one."""
        md = _md([_graded("r1", FinalStatus.NOT_GRADED, None)])
        assert "## Suite Rollup: s" in md
        assert "Average weighted score" not in md

    def test_a_fully_ungraded_suite_has_no_pass_rate(self) -> None:
        """The render half of the old case; `test_a_fully_ungraded_suite_has_no_average` holds the verdict half."""
        section = _section(_md([_graded(f"r{i}", FinalStatus.NOT_GRADED, None) for i in range(3)]))
        assert "**Pass rate**: n/a (no rows were graded)" in section


class TestRowAccounting:
    def test_render_includes_denominator_line_when_excluded(self) -> None:
        criterion = FILE_EXISTS
        graded = [_graded(f"r{i}", FinalStatus.SUCCESS, 1.0, [_scored(criterion, 1.0)]) for i in range(3)]
        graded.append(_graded("r3", FinalStatus.NOT_GRADED, None))
        section = _section(_md(graded, (criterion,)))
        assert (
            "_Denominator: 3/4 rows (1 excluded — ungraded, an infrastructure error, or a misaligned grade)_" in section
        )

    def test_an_errored_row_is_in_the_denominator(self) -> None:
        """A terminal agent failure counts as a 0.0 in the aggregate, so nothing is excluded."""
        graded = [_graded(f"r{i}", FinalStatus.SUCCESS, 1.0, [_scored(FILE_EXISTS, 1.0)]) for i in range(3)]
        graded.append(_graded("r3", FinalStatus.ERROR, None, error_message="boom"))
        section = _section(_md(graded))
        assert "Denominator:" not in section
        assert "Average weighted score**: 0.750" in section

    def test_render_omits_denominator_line_when_no_exclusions(self) -> None:
        graded = [_graded(f"r{i}", FinalStatus.SUCCESS, 1.0, [_scored(FILE_EXISTS, 1.0)]) for i in range(4)]
        section = _section(_md(graded))
        assert "### Aggregate metrics — `file_exists` (PASSED)" in section
        assert "Denominator:" not in section


class TestSuiteGrouping:
    """The render counterpart of the old writer's grouping: one section per (variant, suite)."""

    def test_groups_by_variant_and_suite(self) -> None:
        graded = [
            _graded("r1", FinalStatus.SUCCESS, 1.0, [_scored(FILE_EXISTS, 1.0)], suite_id="s1", variant_id="vA"),
            _graded("r1", FinalStatus.SUCCESS, 1.0, [_scored(FILE_EXISTS, 1.0)], suite_id="s1", variant_id="vB"),
            _graded("r1", FinalStatus.SUCCESS, 1.0, [_scored(FILE_EXISTS, 1.0)], suite_id="s2", variant_id="vA"),
        ]
        assert {(view.variant_id, view.suite_id) for view in _views(graded)} == {
            ("vA", "s1"),
            ("vB", "s1"),
            ("vA", "s2"),
        }
        assert _md(graded).count("\n## Suite Rollup: ") == 3

    def test_skips_non_dataset_tasks(self) -> None:
        plain = row("plain", FinalStatus.SUCCESS, weighted_score=1.0, variant_id="v1")
        assert suite_views(index([plain]), [extract(plain.key)]) == ()
        assert "Suite Rollup" not in render([plain])


class TestSuiteViewLogic:
    def test_per_criterion_stats_averaging(self) -> None:
        graded = [
            _graded("r1", FinalStatus.FAILURE, 0.5, [_scored(FILE_EXISTS, 1.0), _scored(RUN_COMMAND, 0.0)]),
            _graded("r2", FinalStatus.SUCCESS, 1.0, [_scored(FILE_EXISTS, 1.0), _scored(RUN_COMMAND, 1.0)]),
        ]
        stats = _view(graded, criteria=(FILE_EXISTS, RUN_COMMAND)).criterion_stats
        assert stats is not None
        by_type = {line[0]: line for line in stats.rows}
        assert by_type["file_exists"] == ("file_exists", "c", "2", "1.000", "0")
        assert by_type["run_command"] == ("run_command", "c", "2", "0.500", "0")

    def test_error_count_per_criterion(self) -> None:
        graded = [
            _graded("r1", FinalStatus.FAILURE, 0.0, [_scored(RUN_COMMAND, 0.0, error="checker blew up")]),
            _graded("r2", FinalStatus.SUCCESS, 1.0, [_scored(RUN_COMMAND, 1.0)]),
        ]
        stats = _view(graded, criteria=(RUN_COMMAND,)).criterion_stats
        assert stats is not None
        (stat,) = (line for line in stats.rows if line[0] == "run_command")
        assert stat[4] == "1"

    def test_failed_samples_capped(self) -> None:
        graded = [
            _graded(f"r{i:03d}", FinalStatus.FAILURE, 0.0, [_scored(FILE_EXISTS, 0.0)], suite_id="big")
            for i in range(FAILED_SAMPLE_LIMIT + 5)
        ]
        view = _view(graded)
        assert len(view.failed) == FAILED_SAMPLE_LIMIT
        assert _section(_md(graded)).count("\n#### `big/") == FAILED_SAMPLE_LIMIT

    def test_failed_row_summary_carries_replicate_index(self) -> None:
        """A sample's replicate is in its link: the heading names the task only."""
        graded = [
            _graded("r1", FinalStatus.FAILURE, 0.0, [_scored(FILE_EXISTS, 0.0)], replicate=2),
            _graded("r2", FinalStatus.FAILURE, 0.0, [_scored(FILE_EXISTS, 0.0)], replicate=0),
        ]
        by_task = {sample.task_id: sample.href for sample in _view(graded).failed}
        assert by_task == {"s/r1": "./v1/s/r1/02/task.html", "s/r2": "./v1/s/r2/00/task.html"}

    def test_ungraded_rows_are_not_collected_as_failed_samples(self) -> None:
        graded = [
            _graded("r1", FinalStatus.FAILURE, 0.0, [_scored(FILE_EXISTS, 0.0)]),
            _graded("r2", FinalStatus.NOT_GRADED, None),
        ]
        assert [sample.task_id for sample in _view(graded).failed] == ["s/r1"]

    def test_informational_criterion_is_not_a_failure_reason(self) -> None:
        """A weight-0 criterion cannot fail a row, so it must not explain one."""
        informational = FileExistsCriterion(description="i", path="b.txt", weight=0.0)
        results = [
            result(FILE_EXISTS, score=0.0, details="gating miss"),
            result(informational, score=0.0, details="informational miss"),
        ]
        (sample,) = _view(
            [_graded("r1", FinalStatus.FAILURE, 0.0, results)], criteria=(FILE_EXISTS, informational)
        ).failed
        assert sample.lines == ("score: 0.000", "gating miss")

    def test_failed_sample_link_is_the_store_href(self, tmp_path: Path) -> None:
        summary, grade = _graded("r1", FinalStatus.FAILURE, 0.0, [_scored(FILE_EXISTS, 0.0)], suite_id="suite")
        href = _store_href(tmp_path, summary.key)
        stored = ReplicateExtract(key=summary.key, href=href, calls=(), grade=grade, driver="docker")
        (sample,) = _view([(summary, grade)], extracts=[stored]).failed
        assert href == "v1/suite/r1/00/task.html"
        assert sample.href == href

    def test_failed_sample_link_names_the_replicate(self, tmp_path: Path) -> None:
        summary, grade = _graded("r1", FinalStatus.FAILURE, 0.0, [_scored(FILE_EXISTS, 0.0)], replicate=3)
        stored = ReplicateExtract(
            key=summary.key, href=_store_href(tmp_path, summary.key), calls=(), grade=grade, driver="docker"
        )
        (sample,) = _view([(summary, grade)], extracts=[stored]).failed
        assert sample.href == "v1/s/r1/03/task.html"


class TestTheGateLine:
    """The gate line prints `gate_text` of `gate_verdict`, the console's words; an ungated suite has none."""

    @staticmethod
    def _md(threshold: float) -> str:
        criterion = FileExistsCriterion(description="c", path="a.txt", suite_thresholds={"mean": threshold})
        graded = [_graded("r1", FinalStatus.SUCCESS, 1.0, [_scored(criterion, 1.0)])]
        graded.append(_graded("r2", FinalStatus.FAILURE, 0.0, [_scored(criterion, 0.0)]))
        return render([r for r, _ in graded], by_variant_suite=_by_variant_suite(graded, [criterion]))

    def test_a_passing_verdict_prints_passed(self) -> None:
        assert "**Suite gate**: PASSED" in self._md(0.5)

    def test_a_failing_verdict_prints_failed(self) -> None:
        md = self._md(0.9)
        assert "**Suite gate**: FAILED" in md
        assert "PASSED" not in md.split("**Suite gate**")[1]

    def test_a_suite_without_a_verdict_has_no_gate_line(self) -> None:
        graded = [_graded("r1", FinalStatus.SUCCESS, 1.0, [_scored(FILE_EXISTS, 1.0)])]
        tally = {"v1/s": rollup([r for r, _ in graded])}
        assert "Suite gate" not in render([r for r, _ in graded], by_variant_suite=tally)

    def test_an_ungated_suite_with_aggregates_has_no_gate_line(self) -> None:
        graded = [_graded("r1", FinalStatus.SUCCESS, 1.0, [_scored(FILE_EXISTS, 1.0)])]
        tallies = _by_variant_suite(graded, [FILE_EXISTS])
        verdict = next(iter(tallies.values())).suite
        assert verdict is not None
        assert verdict.criterion_aggregates
        assert "Suite gate" not in render([r for r, _ in graded], by_variant_suite=tallies)

    def test_a_gate_with_no_graded_row_prints_not_evaluated(self) -> None:
        criterion = FileExistsCriterion(description="c", path="a.txt", suite_thresholds={"mean": 0.5})
        graded = [_graded("r1", FinalStatus.NOT_GRADED, None)]
        tallies = _by_variant_suite(graded, [criterion])
        assert "**Suite gate**: not evaluated (0 measured rows)" in render(
            [r for r, _ in graded], by_variant_suite=tallies
        )

    def test_a_suite_graded_with_different_criteria_prints_why(self) -> None:
        reason = "the graded rows of v1/s ran different criteria; re-grade every row of the suite with one task file"
        graded = [_graded("r1", FinalStatus.SUCCESS, 1.0, [_scored(FILE_EXISTS, 1.0)])]
        mixed = SuiteVerdict(passed=False, not_evaluated_reason=reason)
        tally = rollup([r for r, _ in graded]).model_copy(update={"suite": mixed})
        md = render([r for r, _ in graded], by_variant_suite={"v1/s": tally})
        assert f"**Suite gate**: not evaluated ({reason})" in md


class TestTheDriverLine:
    """The suite names where its executed rows ran; a row with no read execution record adds nothing."""

    @staticmethod
    def _passed(count: int) -> list[Graded]:
        return [_graded(f"r{i}", FinalStatus.SUCCESS, 1.0, [_scored(FILE_EXISTS, 1.0)]) for i in range(count)]

    def test_an_unread_execution_record_has_no_driver(self) -> None:
        replicate = Replicate(task_plan=factories.task_plan(), execution=None, trajectory=None, grades=())
        assert replicate_extract(replicate, "x").driver is None

    def test_a_read_execution_record_names_its_driver(self) -> None:
        docker = factories.execution(environment=EnvironmentInfo(kind="docker", isolation="container"))
        replicate = Replicate(task_plan=factories.task_plan(), execution=docker, trajectory=None, grades=())
        assert replicate_extract(replicate, "x").driver == "docker"

    @pytest.mark.parametrize("stop", ["budget", None])
    def test_a_read_execution_record_says_why_its_dialog_ended(self, stop: DialogStopReason | None) -> None:
        dialog = DialogInfo(n_trials=1, trial_index=0, total_turns=1, stop_reason=stop) if stop else None
        execution = factories.execution(dialog=dialog)
        replicate = Replicate(task_plan=factories.task_plan(), execution=execution, trajectory=None, grades=())
        assert replicate_extract(replicate, "x").dialog_stop == stop

    def test_a_suite_of_docker_rows_names_docker(self) -> None:
        assert "\n**Driver**: docker\n" in _section(_md(self._passed(2)))

    def test_an_unread_record_adds_no_label(self) -> None:
        graded = self._passed(2)
        extracts = [
            extract(summary.key, grade=grade, driver=label)
            for (summary, grade), label in zip(graded, ("docker", None), strict=True)
        ]
        md = render(
            [r for r, _ in graded], extracts=extracts, by_variant_suite=_by_variant_suite(graded, [FILE_EXISTS])
        )
        assert "\n**Driver**: docker\n" in _section(md)

    def test_each_suite_names_only_the_drivers_of_its_own_rows(self) -> None:
        graded = [
            _graded("r1", FinalStatus.SUCCESS, 1.0, [_scored(FILE_EXISTS, 1.0)], suite_id="boxed"),
            _graded("r1", FinalStatus.SUCCESS, 1.0, [_scored(FILE_EXISTS, 1.0)], suite_id="bare"),
        ]
        extracts = [
            extract(summary.key, grade=grade, driver=label)
            for (summary, grade), label in zip(graded, ("docker", NO_ISOLATION_LABEL), strict=True)
        ]
        views = _views(graded, extracts=extracts)
        assert {view.suite_id: dict(view.summary)["Driver"] for view in views} == {
            "boxed": "docker",
            "bare": NO_ISOLATION_LABEL,
        }

    def test_a_suite_with_no_executed_row_has_no_driver_line(self) -> None:
        graded = self._passed(2)
        md = render([r for r, _ in graded], by_variant_suite=_by_variant_suite(graded, [FILE_EXISTS]))
        assert "**Driver**" not in _section(md)
