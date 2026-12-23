"""`run.html`: the run view through the HTML template, read back as text, tiles, tables and links.

The run page is one page over `RunView` (arch#html-reports), so each case builds
typed rows and renders the page; a variant comparison shows for two or more variants only.
``variant.html`` is the same page over one variant's index (ADR 0016);
``tests/unit/reports/test_variant_pages.py`` tests it. The store writes the page. No experiment
definition reaches it: the title is the run id and the section names the index's experiment id.
The rich sections of ``variant.html`` come from the index and the extracts, never from a run
directory.
"""

from __future__ import annotations

from collections.abc import Sequence
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

from coder_eval.grading.checkers import result
from coder_eval.pipeline.legacy.run import migrate_run
from coder_eval.pipeline.redact import Redactor
from coder_eval.pipeline.run_store import RunStore
from coder_eval.reports.experiment_view import MIXED_DRIVERS_WARNING
from coder_eval.reports.extract import ReplicateExtract, extracts
from coder_eval.reports.html import render_run_html
from coder_eval.reports.markdown import render_run_md
from coder_eval.reports.row_facts import NO_ISOLATION_LABEL
from coder_eval.reports.run_view import run_view
from coder_eval.reports.templating import task_link
from coder_eval.schema.inputs.criteria import FileExistsCriterion
from coder_eval.schema.inputs.criteria.judges import LLMJudgeCriterion
from coder_eval.schema.records.common import Outcome, ReplicateKey
from coder_eval.schema.records.grade import CriterionResult, JudgeDetail
from coder_eval.schema.records.index import RowSummary
from coder_eval.schema.records.plan import LineageEntry, Plan
from coder_eval.schema.status import FinalStatus
from tests import factories
from tests.unit.reports.conftest import NO_EXPERIMENT, RUN_ID, extract, index, loaded_task_plan, row, turn
from tests.unit.reports.test_run_md_experiment import _metric, _replicate_rows
from tests.unit.reports.test_run_md_suite import FILE_EXISTS, _by_variant_suite, _extracts, _graded, _scored


SCRIPT = "<script>alert(1)</script>"


class _Page(HTMLParser):
    """The visible text of a page, its stat tiles, its table rows, its links and its headings."""

    _CAPTURED = frozenset({"td", "th", "a", "h1", "h2", "h3", "h4"})

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.chunks: list[str] = []
        self.tiles: list[tuple[str, str]] = []
        self.rows: list[list[str]] = []
        self.links: list[tuple[str, str]] = []
        self.headings: list[str] = []
        self._skip = False
        self._open: list[tuple[str, str, list[str]]] = []
        self._label = ""

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attributes = dict(attrs)
        kind = attributes.get("class") if tag == "div" else tag
        if tag in ("style", "script"):
            self._skip = True
        elif tag == "tr":
            self.rows.append([])
        elif tag in self._CAPTURED or kind in ("label", "value"):
            self._open.append((kind or tag, attributes.get("href") or "", []))

    def handle_endtag(self, tag: str) -> None:
        if tag in ("style", "script"):
            self._skip = False
            return
        if not self._open or tag != ("div" if self._open[-1][0] in ("label", "value") else self._open[-1][0]):
            return
        kind, href, buffer = self._open.pop()
        text = " ".join("".join(buffer).split())
        match kind:
            case "td" | "th":
                self.rows[-1].append(text)
            case "a":
                self.links.append((href, text))
            case "label":
                self._label = text
            case "value":
                self.tiles.append((self._label, text))
            case _:
                self.headings.append(text)

    def handle_data(self, data: str) -> None:
        if self._skip:
            return
        self.chunks.append(data)
        for _, _, buffer in self._open:
            buffer.append(data)

    @property
    def text(self) -> str:
        return " ".join("".join(self.chunks).split())

    def tile(self, label: str) -> str:
        return next(value for name, value in self.tiles if name == label)

    def row(self, first: str) -> list[str]:
        return self.rows_of(first)[0]

    def rows_of(self, first: str) -> list[list[str]]:
        return [cells for cells in self.rows if cells and cells[0] == first]


def _html(
    rows: Sequence[RowSummary], extracts: Sequence[ReplicateExtract] = (), *, plan: Plan = NO_EXPERIMENT, **fields: Any
) -> str:
    return render_run_html(run_view(index(rows, **fields), extracts, plan=plan))


def _page(rows: Sequence[RowSummary], extracts: Sequence[ReplicateExtract] = (), **fields: Any) -> _Page:
    return _parse(_html(rows, extracts, **fields))


def _parse(html: str) -> _Page:
    page = _Page()
    page.feed(html)
    page.close()
    return page


def _executed(rows: Sequence[RowSummary]) -> list[ReplicateExtract]:
    return [extract(summary.key) for summary in rows]


def _per_task(scores: dict[str, list[float]], *, tasks: int) -> list[RowSummary]:
    """One row per (task, variant): ``scores[variant][i]`` is task ``t<i+1>``; 0.9 or more succeeds."""
    return [
        row(
            f"t{i + 1}",
            FinalStatus.SUCCESS if variant_scores[i] >= 0.9 else FinalStatus.FAILURE,
            weighted_score=variant_scores[i],
            variant_id=variant,
            duration=1.0,
            total_tokens=100,
        )
        for i in range(tasks)
        for variant, variant_scores in scores.items()
    ]


def _all_ungraded(variants: Sequence[str]) -> list[RowSummary]:
    return [
        row(f"t{i}", FinalStatus.NOT_GRADED, variant_id=variant, duration=12.0, total_tokens=100)
        for variant in variants
        for i in range(3)
    ]


def _experiment(page: _Page) -> str:
    text = page.text
    return text[text.index("Experiment Report:") :]


class TestRunPage:
    def test_run_html_basic_single_variant(self) -> None:
        rows = [
            row("t1", FinalStatus.SUCCESS, weighted_score=1.0, variant_id="v1"),
            row("t2", FinalStatus.SUCCESS, weighted_score=0.5, variant_id="v1"),
            row("t3", FinalStatus.FAILURE, weighted_score=0.45, variant_id="v1"),
        ]
        html = _html(rows, _executed(rows))
        page = _parse(html)
        assert html.startswith("<!DOCTYPE html>")
        assert f"Run {RUN_ID}" in page.headings
        assert page.tile("Total Tasks") == "3"
        assert page.tile("Succeeded") == "2"
        assert page.tile("Avg score of graded rows") == "0.650"
        for task in ("t1", "t2", "t3"):
            assert (f"./v1/{task}/00/task.html", task) in page.links
        assert "Experiment Report" not in page.text

    def test_run_html_basic_two_variants(self) -> None:
        rows = _per_task({"v1": [0.9, 0.5], "v2": [0.4, 0.95]}, tasks=2)
        page = _page(rows, _executed(rows), experiment_id="exp-1")
        assert "Experiment Report: exp-1" in page.headings
        assert page.row("Metric")[:3] == ["Metric", "v1", "v2"]
        for variant in ("v1", "v2"):
            for task in ("t1", "t2"):
                assert f"./{variant}/{task}/00/task.html" in {href for href, _ in page.links}

    def test_generate_variant_html_with_zero_average_renders_digits(self) -> None:
        """A measured 0.0 renders as digits, never as a placeholder."""
        page = _page([row("t1", FinalStatus.FAILURE, weighted_score=0.0)])
        assert page.tile("Avg score of graded rows") == "0.000"

    def test_the_mean_score_tile_counts_a_crashed_row_as_zero(self) -> None:
        crashed = row("t1", FinalStatus.ERROR, outcome=Outcome.CRASHED)
        page = _page([crashed, row("t2", weighted_score=0.8)])
        assert page.tile("Avg score of graded rows") == "0.400"

    def test_the_html_task_table_shows_the_variant_and_keeps_the_task_link(self) -> None:
        rows = [
            row("t1", weighted_score=1.0, variant_id=variant, iterations=[turn()], total_tokens=10)
            for variant in ("base", "mutated")
        ]
        html = _html(rows, _executed(rows))
        headers = [cells for cells in _parse(html).rows if cells[:1] == ["Task ID"]]
        assert headers == [
            ["Task ID", "Variant", "Status", "Driver", "Reliability Score", "Latency", "Agent Wall", "Grading"],
            [
                "Task ID",
                "Variant",
                "Total Latency",
                "Agent Wall",
                "Turns",
                "Asst Turns",
                "Avg Turn Latency",
                "Startup",
                "Generation",
                "Tool exec",
                "Teardown",
            ],
            ["Task ID", "Variant", "Input (uncached)", "Output", "Cache Write", "Cache Read", "Total", "Cost"],
        ]
        for variant in ("base", "mutated"):
            assert f'<td><a href="./{variant}/t1/00/task.html">t1</a></td><td>{variant}</td>' in html


class TestExperimentSection:
    def test_experiment_html_aggregate_metrics_no_p_values_for_three_variants(self) -> None:
        rows = _per_task({"v1": [0.9, 0.8, 0.95], "v2": [0.85, 0.7, 0.9], "v3": [0.8, 0.6, 0.85]}, tasks=3)
        page = _page(rows)
        assert page.row("Metric") == ["Metric", "v1", "v2", "v3"]
        assert "p-value" not in page.text

    def test_experiment_html_aggregate_metrics_with_p_value_for_two_variants(self) -> None:
        rows = _per_task({"v1": [0.9, 0.85, 0.95], "v2": [0.5, 0.55, 0.6]}, tasks=3)
        page = _page(rows)
        assert page.row("Metric") == ["Metric", "v1", "v2", "p-value"]

    def test_experiment_html_win_rates_and_per_task_comparison(self) -> None:
        rows = _per_task({"v1": [1.0, 0.9, 0.3], "v2": [0.5, 0.4, 0.8]}, tasks=3)
        page = _page(rows)
        assert "Win Rates" in page.headings
        assert page.tile("v1") == "2/3 tasks (67%)"
        assert page.tile("v2") == "1/3 tasks (33%)"
        assert "Per-Task Comparison" in page.headings
        per_task = [page.rows_of(task)[-1] for task in ("t1", "t2", "t3")]
        assert [cells[3] for cells in per_task] == ["v1", "v1", "v2"]

    def test_experiment_html_most_divergent_tasks_omitted_when_zero_spread(self) -> None:
        rows = _per_task({"v1": [0.7, 0.5], "v2": [0.7, 0.5]}, tasks=2)
        page = _page(rows)
        assert "Experiment Report: default" in page.headings
        assert "Most Divergent Tasks" not in page.text

    def test_experiment_html_shows_the_description_and_the_prompt_configuration(self) -> None:
        """A run with mutations shows the prompt configuration."""
        mutation = LineageEntry(value="(mutated)", source="mutation", source_detail="1 ops (prefix) from variant 'v2'")
        tasks = [loaded_task_plan("v1"), loaded_task_plan("v2", {"initial_prompt": mutation})]
        plan = factories.plan(experiment_description=f"compare {SCRIPT}", tasks=tasks)
        html = _html(_per_task({"v1": [0.9], "v2": [0.5]}, tasks=1), plan=plan)
        page = _parse(html)
        assert "<script>alert" not in html
        assert f"Description: compare {SCRIPT}" in page.text
        assert "Prompt Configuration" in page.headings
        assert "Prompt Configurationv1: (base prompt)v2: (1 ops (prefix) from variant 'v2')Aggregate" in page.text

    def test_the_mixed_driver_warning_renders_above_the_aggregate(self) -> None:
        rows = _per_task({"v1": [0.9], "v2": [0.5]}, tasks=1)
        drivers = [extract(rows[0].key, driver="docker"), extract(rows[1].key, driver=NO_ISOLATION_LABEL)]
        html = _html(rows, drivers)
        page = _parse(html)
        assert '<div class="card"><span class="badge warning">WARNING</span> some rows ran' in html
        assert f"Aggregate MetricsWARNING {MIXED_DRIVERS_WARNING} Metricv1v2" in page.text
        assert page.row("Driver") == ["Driver", "docker", NO_ISOLATION_LABEL, "—"]


class TestUngradedRenderingInHtml:
    """An execute run, not yet graded: the fourth bucket is named and nothing reads as zero."""

    def test_the_variant_tile_names_the_fourth_bucket(self) -> None:
        """Rendered only when non-zero, so an off-by-one on ``> 0`` shows only here."""
        assert _page(_all_ungraded(["v1"])).tile("Not Graded") == "3"

    def test_a_graded_run_does_not_grow_the_tile(self) -> None:
        page = _page(_per_task({"v1": [0.9, 0.5]}, tasks=2))
        assert "Not Graded" not in page.text

    def test_the_aggregate_table_accounts_for_every_task(self) -> None:
        page = _page(_all_ungraded(["v1", "v2"]))
        buckets = [page.row(label) for label in ("Succeeded", "Failed", "Errors", "Not Graded")]
        assert page.row("Not Graded") == ["Not Graded", "3", "3", "—"]
        for column in (1, 2):
            assert sum(int(cells[column]) for cells in buckets) == int(page.row("Tasks Run")[column]) == 3

    def test_no_surface_publishes_a_fabricated_zero(self) -> None:
        """A run nothing measured reads ``n/a``, never ``0.0`` or ``0.0%``."""
        page = _page(_all_ungraded(["v1", "v2"]))
        assert page.tile("Pass Rate") == "n/a — 6 task(s) not graded"
        assert page.row("Pass Rate") == ["Pass Rate", "n/a", "n/a", "—"]
        assert "0.0%" not in page.text
        assert [page.rows_of(task)[-1][1:3] for task in ("t0", "t1", "t2")] == [["n/a (?)", "n/a (?)"]] * 3

    def test_an_unscored_task_has_no_spread(self) -> None:
        page = _page(_all_ungraded(["v1", "v2"]))
        assert "0.000" not in page.text


class TestVariantTokenUsageTotal:
    """The Total Tokens tile sums the stored ``total_tokens``; it never re-derives the formula."""

    def test_total_equals_the_sum_of_total_tokens(self) -> None:
        rows = [
            row(
                "t0",
                input_tokens=100,
                output_tokens=200,
                cache_creation_input_tokens=300,
                cache_read_input_tokens=400,
                total_tokens=1000,
            ),
            row(
                "t1",
                input_tokens=7,
                output_tokens=11,
                cache_creation_input_tokens=13,
                cache_read_input_tokens=17,
                total_tokens=48,
            ),
        ]
        page = _page(rows)
        assert "Token Usage" in page.headings
        assert page.tile("Total Tokens") == "1,048 (input: 107, output: 211)"

    def test_no_usages_renders_nothing(self) -> None:
        assert "Token Usage" not in _page([row("t0")]).text


class TestTheSameNumbersAsMarkdown:
    """`run.md` and `run.html` render one view, so they cannot disagree."""

    def test_html_and_markdown_report_the_same_duration(self) -> None:
        rows = [
            row("t1", FinalStatus.SUCCESS, weighted_score=0.8, variant_id=variant, replicate=replicate, duration=30.0)
            for variant in ("a", "b")
            for replicate in range(3)
        ]
        view = run_view(index(rows, experiment_id="exp"), [], plan=NO_EXPERIMENT)
        page = _parse(render_run_html(view))
        assert page.row("Avg Duration (s)")[1:3] == _metric(render_run_md(view), "Avg Duration (s)")[1:3]
        assert page.row("Avg Duration (s)")[1:3] == ["30.0", "30.0"]
        assert "90.0" not in _experiment(page)

    def test_html_renders_the_same_paired_numbers_as_markdown(self) -> None:
        per_rep = {"a": {"t1": [0.9], "t2": [0.5], "t3": [0.8]}, "b": {"t1": [0.7], "t2": [0.55], "t3": [0.6]}}
        view = run_view(index(_replicate_rows(per_rep), experiment_id="exp"), [], plan=NO_EXPERIMENT)
        page = _parse(render_run_html(view))
        numbers = "+0.117 [95% CI -0.242, +0.475], Cohen's d = 0.81, p = 0.296"
        assert "Paired Comparison" in page.headings
        assert f"Paired mean diff (a - b): {numbers}" in page.text
        assert f"**Paired mean diff (a - b)**: {numbers}" in render_run_md(view)

    def test_html_paired_section_absent_for_three_variants(self) -> None:
        page = _page(_replicate_rows({"a": {"t1": [0.9]}, "b": {"t1": [0.7]}, "c": {"t1": [0.6]}}))
        assert "Experiment Report: default" in page.headings
        assert "Paired Comparison" not in page.text

    def test_variant_html_task_links_include_replicate_segment(self, tmp_path: Path) -> None:
        store = RunStore(tmp_path / "run", redactor=Redactor())
        rows = [
            row(task, FinalStatus.SUCCESS, weighted_score=0.9, variant_id="sonnet") for task in ("task-a", "task-b")
        ]
        stored = [
            ReplicateExtract(
                key=r.key, href=task_link(store.task_report_href(r.key)), calls=(), grade=None, driver="docker"
            )
            for r in rows
        ]
        html = _html(rows, stored)
        assert 'href="./sonnet/task-a/00/task.html"' in html
        assert 'href="./sonnet/task-b/00/task.html"' in html
        assert 'href="./sonnet/task-a/task.html"' not in html
        assert 'href="./sonnet/task-b/task.html"' not in html


class TestTheSuiteGateInHtml:
    """The suite gate badge reads `gate_text` of `gate_verdict`, as `run.md` and the console do."""

    def test_a_passed_gate_is_a_success_badge(self) -> None:
        """The template picks the tone by comparing the gate text, so a change of words must fail here."""
        criterion = FileExistsCriterion(description="c", path="a.txt", suite_thresholds={"mean": 0.5})
        graded = [_graded("r1", FinalStatus.SUCCESS, 1.0, [_scored(criterion, 1.0)])]
        rows = [summary for summary, _ in graded]
        html = _html(rows, _extracts(graded), by_variant_suite=_by_variant_suite(graded, [criterion]))
        assert '<span class="badge success">PASSED</span>' in html

    def test_a_gate_with_no_graded_row_is_a_not_evaluated_failure_badge(self) -> None:
        criterion = FileExistsCriterion(description="c", path="a.txt", suite_thresholds={"mean": 0.5})
        graded = [_graded("r1", FinalStatus.NOT_GRADED, None)]
        rows = [summary for summary, _ in graded]
        html = _html(rows, _extracts(graded), by_variant_suite=_by_variant_suite(graded, [criterion]))
        assert '<span class="badge failure">not evaluated (0 measured rows)</span>' in html
        assert "Suite gate: not evaluated (0 measured rows)" in _parse(html).text

    def test_an_ungated_suite_has_no_gate(self) -> None:
        graded = [_graded("r1", FinalStatus.SUCCESS, 1.0, [_scored(FILE_EXISTS, 1.0)])]
        rows = [summary for summary, _ in graded]
        page = _page(rows, _extracts(graded), by_variant_suite=_by_variant_suite(graded, [FILE_EXISTS]))
        assert "Suite Rollup: s (v1)" in page.headings
        assert "Suite gate" not in page.text


class TestLinksAndEscaping:
    def test_a_not_executed_row_has_no_link(self) -> None:
        rows = [row("ran"), row("skipped", FinalStatus.NOT_GRADED, outcome=None)]
        page = _page(rows, [extract(rows[0].key)])
        assert page.links == [("./default/ran/00/task.html", "ran")]
        assert page.row("skipped")[0] == "skipped"

    def test_a_hostile_variant_id_is_still_a_relative_link(self) -> None:
        key = ReplicateKey(variant_id="javascript:alert(1)", task_id="t", replicate=0)
        hostile = ReplicateExtract(
            key=key, href=task_link("javascript:alert(1)/t/00/task.html"), calls=(), grade=None, driver="docker"
        )
        html = _html([row("t", variant_id="javascript:alert(1)")], [hostile])
        ((href, text),) = _parse(html).links
        assert href.startswith("./")
        assert text == "t"
        assert 'href="javascript:' not in html

    def test_untrusted_text_is_escaped_on_the_run_page(self) -> None:
        hostile = row(SCRIPT, FinalStatus.FAILURE, weighted_score=0.0, tool_calls_exhausted=True)
        judged = factories.grade(criteria=[_judged(SCRIPT)])
        summary, grade = _graded("r1", FinalStatus.ERROR, 0.0, [_scored(FILE_EXISTS, 0.0)], suite_id=SCRIPT)
        summary = summary.model_copy(update={"error_message": SCRIPT})
        graded = [(summary, grade)]
        extracts = [extract(hostile.key, grade=judged), *_extracts(graded)]
        html = _html([hostile, summary], extracts, by_variant_suite=_by_variant_suite(graded, [FILE_EXISTS]))
        page = _parse(html)
        assert "<script>alert" not in html
        assert page.row(SCRIPT)[0] == SCRIPT
        assert f"[{SCRIPT}] tool-call cap reached" in page.text
        assert f"Suite Rollup: {SCRIPT} (v1)" in page.headings
        assert f"error: {SCRIPT}" in page.text
        assert SCRIPT in _findings(page)


def _judged(*findings: str) -> CriterionResult:
    criterion = LLMJudgeCriterion(description="is it good", prompt="grade it")
    return result(criterion, score=0.8, detail=JudgeDetail(findings=list(findings)))


def _findings(page: _Page) -> str:
    text = page.text
    return text[text.index("Judge Findings") :]


class TestSuiteAndJudgeSections:
    def test_run_html_shows_the_suite_rollup_and_judge_findings(self) -> None:
        graded = [
            _graded("r1", FinalStatus.SUCCESS, 1.0, [_scored(FILE_EXISTS, 1.0)], suite_id="my-suite"),
            _graded("r2", FinalStatus.FAILURE, 0.0, [_scored(FILE_EXISTS, 0.0)], suite_id="my-suite"),
        ]
        judge = row("judged", replicate=1)
        judge_extract = extract(judge.key, grade=factories.grade(criteria=[_judged("the tests pass", "stale README")]))
        rows = [summary for summary, _ in graded] + [judge]
        page = _page(
            rows, [*_extracts(graded), judge_extract], by_variant_suite=_by_variant_suite(graded, [FILE_EXISTS])
        )
        assert "Suite Rollup: my-suite (v1)" in page.headings
        assert page.tile("Rows") == "2 total — 1 passed, 1 failed, 0 errored"
        assert page.tile("Pass rate") == "50.0% (1/2)"
        assert page.row("file_exists")[:4] == ["file_exists", "c", "2", "0.500"]
        assert ("./v1/my-suite/r2/00/task.html", "my-suite/r2") in page.links
        assert "judged [01] — llm_judge: is it good — score 0.800" in page.headings
        findings = _findings(page)
        assert findings.index("the tests pass") < findings.index("stale README")


def test_run_html_over_the_fixture_runs_links_every_executed_replicate(tmp_path: Path) -> None:
    """The rendering test for `run.html` over the migrated dialog and docker runs."""
    fixtures = Path(__file__).resolve().parents[3] / "fixtures" / "legacy" / "runs"
    for name in ("2026-02-22_04-18-06", "2026-02-27_20-16-41"):
        out = tmp_path / name
        run_index = migrate_run(fixtures / name, out, redactor=Redactor()).index
        store = RunStore(out, redactor=Redactor())
        html = render_run_html(run_view(run_index, extracts(store, run_index), plan=store.read_plan()))
        parsed = _Page()
        parsed.feed(html)
        executed = [r for r in run_index.rows if r.outcome is not None]
        assert executed, name
        for heading in ("Summary", "Task Details"):
            assert heading in parsed.text, (name, heading)
        for r in executed:
            href = task_link(store.task_report_href(r.key))
            assert f'href="{href}"' in html, (name, r.task_id)
        assert "<script>alert" not in html
