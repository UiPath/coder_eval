"""`run.md`'s ``## Experiment Report`` section, over typed rows.

Every number derives from rows, so a variant of ``replicate_count`` n is n rows, split so the
fold reproduces its numbers. The section renders for two or more variants only
(arch#run-md-junit-publish), so a single-variant case has a second variant.
`grading.stats` has its own tests.
"""

from __future__ import annotations

import pytest

from coder_eval.grading.stats import wilson_interval
from coder_eval.grading.suite import with_verdicts
from coder_eval.reports.experiment_view import (
    MIXED_DRIVERS_WARNING,
    STATUS_ICONS,
    fmt_mean_sd,
    fmt_p,
    paired_comparison,
)
from coder_eval.reports.markdown import render_run_md
from coder_eval.reports.row_facts import NO_ISOLATION_LABEL
from coder_eval.reports.run_view import run_view
from coder_eval.reports.templating import MISSING, NOT_AVAILABLE, UNGRADED_SCORE_TEXT, score_text
from coder_eval.schema.records.common import FailureBoundary, Measured, Outcome, ReplicateKey, Unmeasured
from coder_eval.schema.records.index import RowSummary, Tally
from coder_eval.schema.records.plan import LineageEntry, Plan
from coder_eval.schema.records.suite import TaskComparison
from coder_eval.schema.status import FinalStatus
from tests import factories
from tests.unit.reports.conftest import (
    NO_EXPERIMENT,
    extract,
    index,
    loaded_task_plan,
    refused_extract,
    render,
    row,
    turn,
)
from tests.unit.reports.snapshots._snapshot import assert_matches_snapshot


type PerReplicate = dict[str, dict[str, list[float]]]

_HEADING = "## Experiment Report:"


def _experiment(md: str) -> str:
    assert _HEADING in md, "no Experiment Report section"
    return md[md.index(_HEADING) :]


def _cells(line: str) -> list[str]:
    return [cell.strip() for cell in line.strip().split("|")[1:-1]]


def _metric(md: str, label: str) -> list[str]:
    """The cells of the Aggregate Metrics row named ``label``."""
    return _cells(next(line for line in _experiment(md).splitlines() if line.startswith(f"| {label} |")))


def _per_task(md: str, task_id: str) -> list[str]:
    section = _experiment(md).split("### Per-Task Comparison", 1)[1]
    return _cells(next(line for line in section.splitlines() if line.startswith(f"| {task_id} |")))


def _replicate_rows(per_replicate: PerReplicate) -> list[RowSummary]:
    """One SUCCESS row per replicate score; an empty list is one ungraded row."""
    rows: list[RowSummary] = []
    for variant, per_task in per_replicate.items():
        for task_id, scores in per_task.items():
            if not scores:
                rows.append(row(task_id, FinalStatus.NOT_GRADED, variant_id=variant))
            rows.extend(
                row(task_id, FinalStatus.SUCCESS, weighted_score=score, variant_id=variant, replicate=replicate)
                for replicate, score in enumerate(scores)
            )
    return rows


def _pinned(rows: int, succeeded: int, failed: int, **counts: int) -> Tally:
    graded = succeeded + failed
    return Tally(
        rows=rows,
        succeeded=succeeded,
        failed=failed,
        measured=graded,
        graded=graded,
        pass_rate=Measured(value=succeeded / graded),
        **counts,
    )


_TWO_VARIANT_CASES = (
    ("task-a", "baseline", 0.9, FinalStatus.SUCCESS, 30.0, 1000, 5),
    ("task-a", "mutated", 0.7, FinalStatus.FAILURE, 60.0, 2000, 8),
    ("task-b", "baseline", 0.5, FinalStatus.FAILURE, 40.0, 1200, 6),
    ("task-b", "mutated", 0.95, FinalStatus.SUCCESS, 50.0, 1800, 7),
)
"""The ``experiment_2variant.md`` inputs: task, variant, score, status, duration, tokens, turns."""

_TWO_VARIANT_TALLIES = {
    "baseline": _pinned(2, 1, 1, token_budget_exceeded=1),
    "mutated": _pinned(2, 1, 1, cost_budget_exceeded=1),
}

_PREFIX = LineageEntry(value="(mutated)", source="mutation", source_detail="1 ops (prefix) from variant 'mutated'")


def _two_variant_rows() -> list[RowSummary]:
    return [
        row(
            task_id,
            status,
            weighted_score=score,
            variant_id=variant,
            duration=duration,
            total_tokens=tokens,
            iterations=[turn(1, assistant_turn_count=turns)],
        )
        for task_id, variant, score, status, duration, tokens, turns in _TWO_VARIANT_CASES
    ]


def _plan(description: str | None = None, **lineage: dict[str, LineageEntry]) -> Plan:
    """A plan with one task per variant, each with its ``lineage``."""
    tasks = [loaded_task_plan(variant, entries) for variant, entries in lineage.items()]
    return factories.plan(experiment_id="exp", experiment_description=description, tasks=tasks)


_TWO_VARIANT_PLAN = _plan("Compare baseline vs mutated", baseline={}, mutated={"initial_prompt": _PREFIX})


class TestExperimentReportGenerator:
    @pytest.fixture
    def sample_rows(self) -> list[RowSummary]:
        return [
            row(
                "task-a", FinalStatus.SUCCESS, weighted_score=0.9, variant_id="sonnet", duration=30.0, total_tokens=1000
            ),
            row("task-a", FinalStatus.FAILURE, weighted_score=0.7, variant_id="opus", duration=60.0, total_tokens=2000),
            row(
                "task-b", FinalStatus.FAILURE, weighted_score=0.5, variant_id="sonnet", duration=40.0, total_tokens=1200
            ),
            row(
                "task-b", FinalStatus.SUCCESS, weighted_score=0.95, variant_id="opus", duration=50.0, total_tokens=1800
            ),
        ]

    def test_generate_experiment_report_md(self, sample_rows: list[RowSummary]) -> None:
        section = _experiment(render(sample_rows, experiment_id="model-comparison"))
        assert "model-comparison" in section
        assert "sonnet" in section
        assert "opus" in section

    def test_experiment_report_shows_errors_row(self) -> None:
        rows = [
            row("t1", FinalStatus.SUCCESS, weighted_score=0.9, variant_id="v", duration=10.0),
            row("t2", FinalStatus.ERROR, weighted_score=0.0, variant_id="v", duration=5.0),
            row("t1", FinalStatus.SUCCESS, weighted_score=0.9, variant_id="w", duration=10.0),
            row("t2", FinalStatus.SUCCESS, weighted_score=0.9, variant_id="w", duration=10.0),
        ]
        assert _metric(render(rows, experiment_id="error-test"), "Errors") == ["Errors", "1", "0", "—"]

    def test_experiment_report_variant_summary_shows_errors(self) -> None:
        rows = [
            row("t1", FinalStatus.ERROR, weighted_score=0.0, variant_id="v", duration=5.0),
            row("t1", FinalStatus.SUCCESS, weighted_score=0.9, variant_id="w", duration=5.0),
        ]
        md = render(rows, experiment_id="error-variant-test")
        assert _metric(md, "Errors")[1] == "1"
        assert _per_task(md, "t1")[1] == "0.000 (!)"

    def test_a_verdict_outranks_an_infra_error_in_the_fold(self) -> None:
        """An infrastructure error says nothing about the agent, so a failed replicate names the task."""
        rows = [
            row("t1", FinalStatus.ERROR, variant_id="v", error_boundary=FailureBoundary.SANDBOX),
            row("t1", FinalStatus.FAILURE, weighted_score=0.0, variant_id="v", replicate=1),
            row("t1", FinalStatus.SUCCESS, weighted_score=0.9, variant_id="w"),
        ]
        md = render(rows, experiment_id="infra-fold")
        assert _per_task(md, "t1")[1] == "0.000 (-)"
        assert _metric(md, "Infra Errors") == ["Infra Errors", "1", "0", "—"]
        assert _metric(md, "Errors") == ["Errors", "0", "0", "—"]

    def test_task_detail_table_shows_timeout_icon(self) -> None:
        rows = [
            row("t-timeout", FinalStatus.TIMEOUT, weighted_score=0.0, variant_id="v", duration=60.0),
            row("t-exhausted", FinalStatus.TOOL_CALLS_EXHAUSTED, weighted_score=0.0, variant_id="v", duration=30.0),
            row("t-timeout", FinalStatus.SUCCESS, weighted_score=0.9, variant_id="w", duration=60.0),
            row("t-exhausted", FinalStatus.SUCCESS, weighted_score=0.9, variant_id="w", duration=30.0),
        ]
        md = render(rows, experiment_id="icon-test")
        assert "(?)" not in _experiment(md)
        assert _per_task(md, "t-timeout")[1] == "0.000 (T)"
        assert _per_task(md, "t-exhausted")[1] == "0.000 (C)"

    def test_experiment_report_shows_ties(self) -> None:
        rows = [
            row("task-tied", FinalStatus.SUCCESS, weighted_score=0.8, variant_id="a", duration=10.0),
            row("task-tied", FinalStatus.SUCCESS, weighted_score=0.8, variant_id="b", duration=10.0),
            row("task-clear", FinalStatus.SUCCESS, weighted_score=0.9, variant_id="a", duration=10.0),
            row("task-clear", FinalStatus.FAILURE, weighted_score=0.5, variant_id="b", duration=10.0),
        ]
        section = _experiment(render(rows, experiment_id="tie-test"))
        assert "**a**: 1/2" in section
        assert "**b**: 0/2" in section
        assert "**Ties**: 1/2" in section


class TestAggregateMetrics:
    def test_experiment_report_has_aggregate_metrics(self) -> None:
        rows = [
            row("task-1", FinalStatus.SUCCESS, weighted_score=0.9, variant_id="a", duration=30.0, total_tokens=1000),
            row("task-1", FinalStatus.FAILURE, weighted_score=0.7, variant_id="b", duration=50.0, total_tokens=1500),
            row("task-2", FinalStatus.SUCCESS, weighted_score=0.8, variant_id="a", duration=40.0, total_tokens=1200),
            row("task-2", FinalStatus.FAILURE, weighted_score=0.6, variant_id="b", duration=60.0, total_tokens=1800),
        ]
        section = _experiment(render(rows, experiment_id="test"))
        assert "### Aggregate Metrics" in section
        for label in ("Score", "Avg Duration (s)", "Tokens", "Tasks Run", "Pass Rate"):
            assert f"| {label} |" in section
        assert "p-value" in section
        assert "±" in section

    def test_experiment_report_no_p_values_with_three_variants(self) -> None:
        rows = [
            row("task-1", FinalStatus.SUCCESS, weighted_score=0.9, variant_id="a", duration=30.0),
            row("task-1", FinalStatus.SUCCESS, weighted_score=0.8, variant_id="b", duration=40.0),
            row("task-1", FinalStatus.FAILURE, weighted_score=0.7, variant_id="c", duration=50.0),
        ]
        md = render(rows, experiment_id="multi")
        assert "### Aggregate Metrics" in _experiment(md)
        assert "p-value" not in md


class TestTheOtherWelchRows:
    """Duration, turns and tokens carry a Welch p-value with two variants."""

    def test_duration_turns_and_tokens_carry_a_welch_p_value_with_two_variants(self) -> None:
        md = render(_two_variant_rows(), experiment_id="model-comparison", by_variant=_TWO_VARIANT_TALLIES)
        assert _metric(md, "Avg Duration (s)")[-1] == "0.106"
        assert _metric(md, "Assistant Turns")[-1] == "0.106"
        assert _metric(md, "Tokens")[-1] == "0.030"
        assert _metric(md, "Score")[-1] == "0.658"

    def test_a_series_with_one_value_has_no_p_value(self) -> None:
        rows = [
            row("t1", FinalStatus.SUCCESS, weighted_score=0.9, variant_id="a", duration=30.0, total_tokens=100),
            row("t1", FinalStatus.SUCCESS, weighted_score=0.8, variant_id="b", duration=40.0, total_tokens=200),
            row("t2", FinalStatus.SUCCESS, weighted_score=0.7, variant_id="b", duration=50.0, total_tokens=300),
        ]
        md = render(rows, experiment_id="one-value")
        assert _metric(md, "Avg Duration (s)") == ["Avg Duration (s)", "30.0", "45.0 ± 7.1", MISSING]
        assert _metric(md, "Tokens")[-1] == MISSING

    def test_zero_variance_in_both_series_is_p_one(self) -> None:
        rows = [
            row(t, FinalStatus.SUCCESS, weighted_score=0.9, variant_id=v, duration=10.0)
            for t in ("t1", "t2")
            for v in "ab"
        ]
        assert _metric(render(rows, experiment_id="flat"), "Avg Duration (s)")[-1] == "1.000"


_BEDROCK_HAIKU = "us.anthropic.claude-haiku-4-5-20251001-v1:0"
_HAIKU = "claude-haiku-4-5-20251001"
_SONNET = "claude-sonnet-4-5-20250929"


def _turn_rows(models: dict[str, str | None]) -> list[RowSummary]:
    """Two tasks per variant, each with a turn count, run by that variant's model."""
    return [
        row(
            task_id,
            FinalStatus.SUCCESS,
            weighted_score=0.9,
            variant_id=variant,
            model_used=model,
            iterations=[turn(1, assistant_turn_count=turns)],
        )
        for variant, model in models.items()
        for task_id, turns in (("t1", 4), ("t2", 6 if variant == "a" else 9))
    ]


class TestTheCrossModelTurns:
    """A turn count measures the model's batching, so a turns comparison across models has no p-value."""

    @pytest.mark.parametrize(
        "models",
        [
            {"a": _HAIKU, "b": _HAIKU},
            {"a": _BEDROCK_HAIKU, "b": _HAIKU},
            {"a": _HAIKU, "b": None},
            {"a": _HAIKU, "b": "claude-haiku-4-5"},
        ],
        ids=["same-model", "bedrock-id-is-its-bare-alias", "unknown-model-compares-with-any", "snapshot-is-its-alias"],
    )
    def test_one_model_keeps_the_turns_p_value(self, models: dict[str, str | None]) -> None:
        md = render(_turn_rows(models), experiment_id="one-model")
        assert _metric(md, "Assistant Turns")[-1] == "0.657"
        assert "(cross-model)" not in md

    def test_two_models_mark_the_turns_row_and_drop_its_p_value(self) -> None:
        md = render(_turn_rows({"a": _HAIKU, "b": _SONNET}), experiment_id="two-models")
        assert _metric(md, "Assistant Turns (cross-model)") == [
            "Assistant Turns (cross-model)",
            "5.0 ± 1.4",
            "6.5 ± 3.5",
            MISSING,
        ]

    def test_the_model_row_names_each_variants_bare_model(self) -> None:
        md = render(_turn_rows({"a": _BEDROCK_HAIKU, "b": None}), experiment_id="models")
        assert _metric(md, "Model") == ["Model", "claude-haiku-4-5", MISSING, MISSING]

    def test_a_variant_with_two_models_lists_both_sorted(self) -> None:
        rows = [
            *_turn_rows({"a": _SONNET, "b": _HAIKU}),
            row("t3", FinalStatus.SUCCESS, weighted_score=0.9, variant_id="a", model_used=_HAIKU),
        ]
        assert _metric(render(rows, experiment_id="mixed"), "Model")[1] == "claude-haiku-4-5, claude-sonnet-4-5"

    def test_no_model_row_when_no_row_names_a_model(self) -> None:
        md = render(_turn_rows({"a": None, "b": None}), experiment_id="no-model")
        assert "| Model |" not in md


_TEMPDIR = NO_ISOLATION_LABEL


class TestTheDriverRow:
    """Each variant's ``Driver`` cell, and the warning when the rows ran both bare and in a container."""

    @staticmethod
    def _md(drivers: dict[tuple[str, str], str | None]) -> str:
        """One row per ``(variant, task)``, with an extract of that driver; ``None`` is a row with no extract."""
        rows = [row(task, FinalStatus.SUCCESS, weighted_score=0.9, variant_id=variant) for variant, task in drivers]
        extracts = [
            extract(summary.key, driver=label)
            for summary, label in zip(rows, drivers.values(), strict=True)
            if label is not None
        ]
        return render(rows, extracts=extracts, experiment_id="drivers")

    def test_a_docker_and_a_tempdir_variant_show_the_warning(self) -> None:
        md = self._md({("a", "t"): "docker", ("b", "t"): _TEMPDIR})
        assert _metric(md, "Driver") == ["Driver", "docker", _TEMPDIR, MISSING]
        assert f"### Aggregate Metrics\n\n> **WARNING:** {MIXED_DRIVERS_WARNING}\n\n| Metric |" in _experiment(md)

    def test_two_docker_variants_have_no_warning(self) -> None:
        md = self._md({("a", "t"): "docker", ("b", "t"): "docker"})
        assert _metric(md, "Driver") == ["Driver", "docker", "docker", MISSING]
        assert MIXED_DRIVERS_WARNING not in md

    def test_a_docker_and_a_harbor_variant_have_no_warning(self) -> None:
        md = self._md({("a", "t"): "docker", ("b", "t"): "harbor"})
        assert _metric(md, "Driver") == ["Driver", "docker", "harbor", MISSING]
        assert MIXED_DRIVERS_WARNING not in md

    def test_a_mixed_variant_counts_its_labels_and_shows_the_warning(self) -> None:
        md = self._md({("a", "t1"): "docker", ("a", "t2"): _TEMPDIR, ("b", "t1"): "docker"})
        assert _metric(md, "Driver")[1] == f"mixed: docker 1, {_TEMPDIR} 1"
        assert MIXED_DRIVERS_WARNING in md

    def test_a_container_only_mix_inside_a_variant_has_no_warning(self) -> None:
        md = self._md({("a", "t1"): "docker", ("a", "t2"): "harbor", ("b", "t1"): "docker"})
        assert _metric(md, "Driver")[1] == "mixed: docker 1, harbor 1"
        assert MIXED_DRIVERS_WARNING not in md

    def test_a_variant_with_no_executed_row_adds_no_label(self) -> None:
        md = self._md({("a", "t"): _TEMPDIR, ("b", "t"): None})
        assert _metric(md, "Driver") == ["Driver", _TEMPDIR, MISSING, MISSING]
        assert MIXED_DRIVERS_WARNING not in md

    def test_a_refused_row_adds_no_label(self) -> None:
        rows = [
            row("t1", FinalStatus.SUCCESS, weighted_score=0.9, variant_id="a"),
            row("t2", FinalStatus.ERROR, variant_id="a", outcome=Outcome.REFUSED),
            row("t1", FinalStatus.SUCCESS, weighted_score=0.9, variant_id="b"),
        ]
        extracts = [extract(rows[0].key), refused_extract(rows[1].key), extract(rows[2].key)]
        md = render(rows, extracts=extracts, experiment_id="drivers")
        assert _metric(md, "Driver") == ["Driver", "docker", "docker", MISSING]
        assert MIXED_DRIVERS_WARNING not in md


class TestTheDescriptionAndThePromptConfiguration:
    """The two context lines that the 0.12.7 ``experiment.md`` opens with."""

    _ROWS = (
        row("t", FinalStatus.SUCCESS, weighted_score=0.9, variant_id="A"),
        row("t", FinalStatus.SUCCESS, weighted_score=0.8, variant_id="B"),
        row("t", FinalStatus.SUCCESS, weighted_score=0.7, variant_id="C"),
    )

    def test_the_description_is_rendered_when_the_plan_has_one(self) -> None:
        section = _experiment(render(self._ROWS, experiment_id="exp", plan=_plan("Compare three prompts")))
        assert "**Description**: Compare three prompts\n**Variants**: A, B, C" in section

    def test_no_description_line_without_one(self) -> None:
        assert "**Description**" not in render(self._ROWS, experiment_id="exp", plan=_plan())

    def test_a_description_with_a_pipe_does_not_break_the_line(self) -> None:
        md = render(self._ROWS, experiment_id="exp", plan=_plan("a | b\nc"))
        assert "**Description**: a \\| b c\n" in md

    def test_prompt_configuration_names_an_override_and_a_mutation(self) -> None:
        override = LineageEntry(value="(overridden)", source="variant", source_detail="initial_prompt override")
        mutation = LineageEntry(value="(mutated)", source="mutation", source_detail="1 ops (prefix) from variant")
        plan = _plan(A={}, B={"initial_prompt": override}, C={"initial_prompt": mutation})
        section = _experiment(render(self._ROWS, experiment_id="exp", plan=plan))
        block = section.split("### Prompt Configuration\n\n", 1)[1].split("\n\n", 1)[0]
        assert block.splitlines() == [
            "- **A**: (base prompt)",
            "- **B**: (prompt override)",
            "- **C**: (1 ops (prefix) from variant)",
        ]
        assert section.index("**Variants**") < section.index("### Prompt Configuration")
        assert section.index("### Prompt Configuration") < section.index("### Aggregate Metrics")

    def test_a_task_that_failed_to_load_does_not_hide_the_variant_prompt(self) -> None:
        failed = factories.task_plan(key=ReplicateKey(variant_id="B", task_id="broken", replicate=0))
        tasks = [
            failed,
            loaded_task_plan("A"),
            loaded_task_plan("B", {"initial_prompt": _PREFIX}),
            loaded_task_plan("C"),
        ]
        plan = factories.plan(experiment_id="exp", tasks=tasks)
        assert "- **B**: (1 ops (prefix) from variant 'mutated')" in render(self._ROWS, experiment_id="exp", plan=plan)

    def test_a_mutation_without_a_detail_is_a_mutated_prompt(self) -> None:
        plan = _plan(A={}, B={"initial_prompt": LineageEntry(value="x", source="mutation")}, C={})
        assert "- **B**: (mutated prompt)" in render(self._ROWS, experiment_id="exp", plan=plan)

    def test_a_task_lineage_is_the_base_prompt(self) -> None:
        authored = LineageEntry(value="x", source="task")
        plan = _plan(A={"initial_prompt": authored}, B={"initial_prompt": _PREFIX}, C={})
        assert "- **A**: (base prompt)" in render(self._ROWS, experiment_id="exp", plan=plan)

    def test_no_prompt_configuration_when_every_variant_uses_the_base_prompt(self) -> None:
        authored = LineageEntry(value="x", source="task")
        plan = _plan("d", A={"initial_prompt": authored}, B={}, C={})
        assert "Prompt Configuration" not in render(self._ROWS, experiment_id="exp", plan=plan)

    def test_no_prompt_configuration_when_the_plan_has_no_task(self) -> None:
        plan = factories.plan(experiment_description="d", tasks=[])
        assert "Prompt Configuration" not in render(self._ROWS, experiment_id="exp", plan=plan)


class TestStatisticalHelpers:
    def test_fmt_mean_sd(self) -> None:
        result = fmt_mean_sd([1.0, 2.0, 3.0])
        assert "2.000" in result
        assert "±" in result
        assert fmt_mean_sd([]) == "N/A"

    def test_fmt_p(self) -> None:
        assert fmt_p(None) == "—"
        assert fmt_p(0.0005) == "<0.001"
        assert fmt_p(0.1234) == "0.123"


class TestReplicateStatistics:
    """The ``### Replicate Statistics`` section, and the paired line it once carried."""

    def test_the_aggregate_shows_pass_at_k_at_the_largest_shared_k(self) -> None:
        statuses = {
            "a": (FinalStatus.SUCCESS, FinalStatus.FAILURE, FinalStatus.FAILURE),
            "b": (FinalStatus.SUCCESS, FinalStatus.SUCCESS),
        }
        rows = [
            row("t", status, variant_id=variant, replicate=index)
            for variant, outcomes in statuses.items()
            for index, status in enumerate(outcomes)
        ]
        md = render(rows, experiment_id="rep-test")
        assert _metric(md, "Pass@2") == ["Pass@2", "66.7%", "100.0%", "—"]
        assert _metric(md, "Pass^2") == ["Pass^2", "0.0%", "100.0%", "—"]

    def test_no_pass_at_k_rows_for_one_replicate(self) -> None:
        md = render(_replicate_rows({"a": {"task-1": [0.8]}, "b": {"task-1": [0.8]}}), experiment_id="rep-test")
        assert "Pass@" not in _experiment(md)

    def test_no_section_when_replicate_count_is_one(self) -> None:
        md = render(_replicate_rows({"a": {"task-1": [0.8]}, "b": {"task-1": [0.8]}}), experiment_id="rep-test")
        assert "### Replicate Statistics" not in _experiment(md)

    def test_section_renders_when_replicate_count_gt_one(self) -> None:
        per_rep = {"a": {"task-1": [0.7, 0.8, 0.9]}, "b": {"task-1": [0.6, 0.75, 0.85]}}
        section = _experiment(render(_replicate_rows(per_rep), experiment_id="rep-test"))
        assert "### Replicate Statistics" in section
        assert "| Variant |" in section
        assert "| a |" in section
        assert "| b |" in section

    def test_section_contains_per_variant_ci_columns(self) -> None:
        per_rep = {"a": {"task-1": [0.7, 0.8, 0.9]}, "b": {"task-1": [0.6, 0.75, 0.85]}}
        section = _experiment(render(_replicate_rows(per_rep), experiment_id="rep-test"))
        assert "95% CI" in section
        assert "Pass-rate" in section

    def test_paired_diff_line_for_two_variants_equal_counts(self) -> None:
        per_rep = {
            "a": {"task-1": [0.9, 0.85, 0.95], "task-2": [0.7, 0.75, 0.8]},
            "b": {"task-1": [0.6, 0.65, 0.7], "task-2": [0.5, 0.55, 0.6]},
        }
        section = _experiment(render(_replicate_rows(per_rep), experiment_id="rep-test"))
        assert "Paired mean diff" in section
        assert "Cohen's d" in section

    def test_paired_diff_needs_two_common_tasks(self) -> None:
        per_rep = {"a": {"task-1": [0.9, 0.85, 0.95]}, "b": {"task-1": [0.6, 0.65, 0.7, 0.75, 0.8]}}
        section = _experiment(render(_replicate_rows(per_rep), experiment_id="rep-test"))
        assert "needs at least 2 tasks" in section
        assert "Paired mean diff" not in section

    def test_no_paired_diff_for_single_variant(self) -> None:
        rows = _replicate_rows({"only": {"task-1": [0.7, 0.8, 0.9]}})
        md = render(rows, experiment_id="rep-test")
        assert _HEADING not in md
        assert "Paired mean diff" not in md
        assert index(rows).tallies.experiment is None
        assert paired_comparison(("only",), []) is None


class TestCollectVariantSeries:
    def test_duration_is_per_run_not_replicate_inflated(self) -> None:
        rows = [
            row("t1", FinalStatus.SUCCESS, weighted_score=0.8, variant_id=variant, replicate=replicate, duration=30.0)
            for variant in ("a", "b")
            for replicate in range(3)
        ]
        assert _metric(render(rows, experiment_id="exp"), "Avg Duration (s)")[1] == "30.0"


class TestPairedComparisonSection:
    """The ``### Paired Comparison`` section."""

    def test_paired_comparison_section_two_variants_single_replicate(self) -> None:
        per_rep = {"a": {"t1": [0.9], "t2": [0.5], "t3": [0.8]}, "b": {"t1": [0.7], "t2": [0.55], "t3": [0.6]}}
        section = _experiment(render(_replicate_rows(per_rep), experiment_id="exp"))
        assert "### Paired Comparison" in section
        assert "**Paired mean diff (a - b)**" in section
        assert ", p = " in section
        assert "Cohen's d" in section
        assert "### Replicate Statistics" not in section

    def test_paired_comparison_section_absent(self) -> None:
        three = _replicate_rows({"a": {"t1": [0.9]}, "b": {"t1": [0.7]}, "c": {"t1": [0.6]}})
        assert "### Paired Comparison" not in _experiment(render(three, experiment_id="exp"))

        unscored = _replicate_rows({"a": {"t1": []}, "b": {"t1": []}})
        assert "### Paired Comparison" not in _experiment(render(unscored, experiment_id="exp"))

    def test_paired_comparison_averages_replicates_per_task(self) -> None:
        per_rep = {"a": {"t1": [0.8, 1.0], "t2": [0.4, 0.6]}, "b": {"t1": [0.5, 0.7], "t2": [0.2, 0.4]}}
        section = _experiment(render(_replicate_rows(per_rep), experiment_id="exp"))
        assert "per-task mean score of 2 task(s) common to both variants" in section
        assert "**Paired mean diff (a - b)**: +0.250" in section

    def test_paired_comparison_single_common_task(self) -> None:
        per_rep = {"a": {"t1": [0.9, 0.85, 0.95]}, "b": {"t1": [0.6, 0.65, 0.7]}}
        section = _experiment(render(_replicate_rows(per_rep), experiment_id="exp"))
        assert "### Paired Comparison" in section
        assert "*A paired comparison needs at least 2 tasks common to a and b; found 1.*" in section
        assert "Paired mean diff" not in section

    def test_paired_comparison_keeps_tasks_with_unequal_replicate_counts(self) -> None:
        per_rep = {"a": {"t1": [0.5, 0.7], "t2": [0.4], "t3": [0.8]}, "b": {"t1": [0.5], "t2": [0.45], "t3": [0.7]}}
        section = _experiment(render(_replicate_rows(per_rep), experiment_id="exp"))
        assert "per-task mean score of 3 task(s) common to both variants" in section
        assert "excluded" not in section
        assert "**Paired mean diff (a - b)**: +0.050" in section

    def test_paired_ci_agrees_with_p_value(self) -> None:
        per_rep = {
            "a": {"t1": [0.9], "t2": [0.85], "t3": [0.95], "t4": [0.9]},
            "b": {"t1": [0.2], "t2": [0.25], "t3": [0.15], "t4": [0.3]},
        }
        section = _experiment(render(_replicate_rows(per_rep), experiment_id="exp"))
        assert "p = <0.001" in section
        assert "[95% CI +0." in section

    def test_paired_comparison_ignores_tasks_with_no_scores(self) -> None:
        per_rep = {"a": {"t1": [0.9], "t2": [0.5], "t3": []}, "b": {"t1": [0.7], "t2": [0.6], "t3": [0.4]}}
        section = _experiment(render(_replicate_rows(per_rep), experiment_id="exp"))
        assert "per-task mean score of 2 task(s) common to both variants" in section
        assert "(1 task(s) excluded — not scored by both variants)" in section


class TestExperimentReportSnapshots:
    """Byte-equal to the committed snapshots; the bootstrap CI has a fixed seed."""

    def test_experiment_report_snapshot_2variant(self) -> None:
        md = render(
            _two_variant_rows(),
            experiment_id="model-comparison",
            by_variant=_TWO_VARIANT_TALLIES,
            plan=_TWO_VARIANT_PLAN,
        )
        assert_matches_snapshot(_experiment(md), "experiment_2variant.md")

    def test_experiment_report_snapshot_3variant(self) -> None:
        """The old aggregate gave ``c`` one success though both its rows failed; the counts are pinned."""
        cases = [
            ("task-1", "a", 0.9, 20.0, 900, 4),
            ("task-1", "b", 0.6, 25.0, 1100, 5),
            ("task-1", "c", 0.8, 30.0, 1300, 6),
            ("task-2", "a", 0.4, 22.0, 950, 3),
            ("task-2", "b", 0.95, 28.0, 1150, 7),
            ("task-2", "c", 0.5, 33.0, 1350, 5),
        ]
        rows = [
            row(
                task_id,
                FinalStatus.SUCCESS if score >= 0.9 else FinalStatus.FAILURE,
                weighted_score=score,
                variant_id=variant,
                duration=duration,
                total_tokens=tokens,
                iterations=[turn(1, assistant_turn_count=turns)],
            )
            for task_id, variant, score, duration, tokens, turns in cases
        ]
        by_variant = {variant: _pinned(2, 1, 1) for variant in ("a", "b", "c")}
        md = render(rows, experiment_id="three-way", by_variant=by_variant)
        assert_matches_snapshot(_experiment(md), "experiment_3variant.md")

    def test_experiment_report_snapshot_replicates(self) -> None:
        """Each variant's three replicates sum to the old 10 s and 1,000 tokens.

        The tallies are the rows' own: ``a`` is 3 SUCCESS, ``b`` is 1 SUCCESS and 2 FAILURE. The
        verdict-based Wilson cells are ``3/3`` and ``1/3``; the old score >= 0.9 rule gave ``2/3``
        and ``0/3``.
        """
        per_rep = {"a": [0.9, 0.85, 0.95], "b": [0.6, 0.65, 0.7]}
        statuses = {
            "a": (FinalStatus.SUCCESS, FinalStatus.SUCCESS, FinalStatus.SUCCESS),
            "b": (FinalStatus.FAILURE, FinalStatus.FAILURE, FinalStatus.SUCCESS),
        }
        rows = [
            row(
                "task-1",
                statuses[variant][replicate],
                weighted_score=score,
                variant_id=variant,
                replicate=replicate,
                duration=(3.0, 3.0, 4.0)[replicate],
                total_tokens=(300, 300, 400)[replicate],
            )
            for variant, scores in per_rep.items()
            for replicate, score in enumerate(scores)
        ]
        md = render(rows, experiment_id="rep-test")
        assert_matches_snapshot(_experiment(md), "experiment_replicates.md")


class TestTheWilsonCell:
    """The replicate pass rate is the variant's verdicts, ``Tally.succeeded / Tally.graded``."""

    @staticmethod
    def _wilson(md: str, variant: str) -> str:
        section = _experiment(md).split("### Replicate Statistics", 1)[1]
        return _cells(next(line for line in section.splitlines() if line.startswith(f"| {variant} |")))[-1]

    def test_the_wilson_cell_counts_verdicts_not_scores(self) -> None:
        """``a``: a SUCCESS at 0.8 passes and a FAILURE at 0.95 does not, so 1 of 2 graded.

        ``b``: 2 SUCCESS at 0.5, so 2 of 2, though no score reaches the old 0.9 bar.
        """
        rows = [
            row("t", FinalStatus.SUCCESS, weighted_score=0.8, variant_id="a", replicate=0),
            row("t", FinalStatus.FAILURE, weighted_score=0.95, variant_id="a", replicate=1),
            row("t", FinalStatus.SUCCESS, weighted_score=0.5, variant_id="b", replicate=0),
            row("t", FinalStatus.SUCCESS, weighted_score=0.5, variant_id="b", replicate=1),
        ]
        md = render(rows, experiment_id="wilson")
        low, high = wilson_interval(1, 2)
        assert self._wilson(md, "a") == f"1/2 [{low:.2f}, {high:.2f}]"
        low, high = wilson_interval(2, 2)
        assert self._wilson(md, "b") == f"2/2 [{low:.2f}, {high:.2f}]"

    def test_the_pool_leaves_out_an_ungraded_or_infra_row(self) -> None:
        """``a``: 1 SUCCESS, 1 NOT_GRADED and 1 provider ERROR are 1 of 1 graded."""
        rows = [
            row("t", FinalStatus.SUCCESS, weighted_score=1.0, variant_id="a", replicate=0),
            row("t", FinalStatus.NOT_GRADED, variant_id="a", replicate=1),
            row("t", FinalStatus.ERROR, variant_id="a", replicate=2, error_boundary=FailureBoundary.PROVIDER),
            row("t", FinalStatus.SUCCESS, weighted_score=1.0, variant_id="b", replicate=0),
            row("t", FinalStatus.SUCCESS, weighted_score=1.0, variant_id="b", replicate=1),
        ]
        low, high = wilson_interval(1, 1)
        assert self._wilson(render(rows, experiment_id="wilson"), "a") == f"1/1 [{low:.2f}, {high:.2f}]"

    def test_a_variant_with_no_graded_row_has_no_wilson_interval(self) -> None:
        """No graded row leaves the interval unmeasured, so the cell is the missing marker, never 0 (R04)."""
        rows = [
            row("t", FinalStatus.NOT_GRADED, variant_id="a", replicate=0),
            row("t", FinalStatus.NOT_GRADED, variant_id="a", replicate=1),
            row("t", FinalStatus.SUCCESS, weighted_score=1.0, variant_id="b", replicate=0),
            row("t", FinalStatus.SUCCESS, weighted_score=1.0, variant_id="b", replicate=1),
        ]
        assert self._wilson(render(rows, experiment_id="wilson"), "a") == MISSING


class TestNotComparedTasks:
    """A task is compared only when every variant that ran it scored it."""

    @staticmethod
    def _section(md: str, heading: str) -> str:
        return _experiment(md).split(f"### {heading}", 1)[1].split("###", 1)[0]

    @staticmethod
    def _infra(task_id: str, variant: str, replicate: int = 0) -> RowSummary:
        return row(
            task_id, FinalStatus.ERROR, variant_id=variant, replicate=replicate, error_boundary=FailureBoundary.PROVIDER
        )

    def _rows(self) -> list[RowSummary]:
        return [
            row("t1", FinalStatus.SUCCESS, weighted_score=0.9, variant_id="a"),
            row("t1", FinalStatus.FAILURE, weighted_score=0.5, variant_id="b"),
            row("t2", FinalStatus.SUCCESS, weighted_score=0.9, variant_id="a"),
            self._infra("t2", "b"),
        ]

    def test_win_rates_leave_a_not_compared_task_out(self) -> None:
        wins = self._section(render(self._rows(), experiment_id="nc"), "Win Rates")
        assert "**a**: 1/1 tasks (100%)" in wins
        assert "**b**: 0/1 tasks (0%)" in wins
        assert "**Not compared**: 1 task(s)" in wins

    def test_the_per_task_row_of_a_not_compared_task_is_missing(self) -> None:
        md = render(self._rows(), experiment_id="nc")
        assert _per_task(md, "t2")[-2:] == [MISSING, MISSING]
        assert _per_task(md, "t1")[-2:] == ["a", "0.400"]

    def test_no_task_compared_still_shows_the_per_task_table(self) -> None:
        rows = [row("t", FinalStatus.SUCCESS, weighted_score=0.9, variant_id="a"), self._infra("t", "b")]
        md = render(rows, experiment_id="nc")
        wins = self._section(md, "Win Rates")
        assert "**Not compared**: 1 task(s)" in wins
        assert "**a**" not in wins
        assert _per_task(md, "t")[-2:] == [MISSING, MISSING]

    def test_the_divergent_list_skips_a_not_compared_task(self) -> None:
        divergent = self._section(render(self._rows(), experiment_id="nc"), "Most Divergent Tasks")
        assert "**t1**: spread=0.400, best=a" in divergent
        assert "t2" not in divergent

    def test_a_variant_with_no_measured_rows_has_no_mean_or_ci(self) -> None:
        rows = [
            self._infra("t", "a", 0),
            self._infra("t", "a", 1),
            row("t", FinalStatus.SUCCESS, weighted_score=1.0, variant_id="b", replicate=0),
            row("t", FinalStatus.SUCCESS, weighted_score=0.5, variant_id="b", replicate=1),
        ]
        section = self._section(render(rows, experiment_id="nc"), "Replicate Statistics")
        cells = {line.split("|")[1].strip(): _cells(line) for line in section.splitlines() if line.startswith("| ")}
        assert cells["a"][2:5] == [MISSING, MISSING, MISSING]
        assert cells["b"][2] == "0.750"


class TestUngradedRenderingInMarkdown:
    """An execute run, not yet graded: the fourth bucket is named and no score reads as zero."""

    @staticmethod
    def _ungraded_md() -> str:
        rows = [
            row("t", FinalStatus.NOT_GRADED, variant_id=variant, duration=12.0, total_tokens=900)
            for variant in ("a", "b")
        ]
        return render(rows, experiment_id="exec-only")

    def test_the_report_names_the_fourth_bucket_and_publishes_no_zero(self) -> None:
        md = self._ungraded_md()
        assert "Not Graded" in _experiment(md), "the fourth bucket must be named, or an execute run reads as 0 of 1"
        score_cell = _per_task(md, "t")[1]
        assert "n/a" in score_cell, score_cell
        assert "0.000" not in score_cell, "an unmeasured row rendered as a scored zero"

    def test_duration_and_tokens_survive_an_ungraded_row(self) -> None:
        md = self._ungraded_md()
        assert _metric(md, "Score")[1] == "N/A"
        assert _metric(md, "Avg Duration (s)")[1] == "12.0"
        assert _metric(md, "Tokens")[1] == "900"

    def test_format_score_distinguishes_unmeasured_from_zero(self) -> None:
        assert score_text(Unmeasured()) == UNGRADED_SCORE_TEXT
        assert score_text(Measured(value=0.0)) == "0.000"
        assert score_text(Unmeasured()) != score_text(Measured(value=0.0))


class TestAVariantNothingMeasured:
    """Variant ``a`` crashed under `execute` beside ungraded rows in each task: no score is measured."""

    @staticmethod
    def _rows() -> list[RowSummary]:
        return [
            summary
            for task_id, score in (("t1", 1.0), ("t2", 0.5))
            for summary in (
                row(task_id, FinalStatus.ERROR, variant_id="a", has_grade=False),
                row(task_id, FinalStatus.NOT_GRADED, variant_id="a", replicate=1),
                row(task_id, FinalStatus.SUCCESS, weighted_score=score, variant_id="b"),
            )
        ]

    def test_its_score_cell_is_not_a_zero(self) -> None:
        assert _metric(render(self._rows()), "Score")[1:3] == [NOT_AVAILABLE, "0.750 ± 0.354"]

    def test_the_stored_score_p_value_is_missing(self) -> None:
        rows = self._rows()
        counted = index(rows)
        stored = with_verdicts(counted.tallies, [(summary, None) for summary in rows], NO_EXPERIMENT)
        md = render_run_md(run_view(counted.model_copy(update={"tallies": stored}), (), plan=NO_EXPERIMENT))
        assert _metric(md, "Score")[-1] == MISSING

    @staticmethod
    def _replicated_rows() -> list[RowSummary]:
        """Per task, ``a`` has two crashes and one ungraded row; ``b`` scores 1.0 on t1 and 0.5 on t2, twice."""
        return [
            summary
            for task_id, score in (("t1", 1.0), ("t2", 0.5))
            for summary in (
                row(task_id, FinalStatus.ERROR, variant_id="a", has_grade=False),
                row(task_id, FinalStatus.ERROR, variant_id="a", replicate=1, has_grade=False),
                row(task_id, FinalStatus.NOT_GRADED, variant_id="a", replicate=2),
                row(task_id, FinalStatus.SUCCESS, weighted_score=score, variant_id="b"),
                row(task_id, FinalStatus.SUCCESS, weighted_score=score, variant_id="b", replicate=1),
            )
        ]

    def test_no_paired_comparison_over_its_crashes(self) -> None:
        section = _experiment(render(self._replicated_rows(), experiment_id="blind"))
        assert "### Paired Comparison" not in section
        assert "Paired mean diff" not in section

    def test_its_replicate_statistics_are_missing(self) -> None:
        section = _experiment(render(self._replicated_rows(), experiment_id="blind")).split(
            "### Replicate Statistics", 1
        )[1]
        cells = {line.split("|")[1].strip(): _cells(line) for line in section.splitlines() if line.startswith("| ")}
        assert cells["a"] == ["a", "3", MISSING, MISSING, MISSING]
        assert cells["b"][2] == "0.750"


class TestTheFoldedStatusIcon:
    """A (task, variant) cell shows its worst replicate: error, then failed, then succeeded, then ungraded."""

    @staticmethod
    def _icon(*statuses: FinalStatus) -> str:
        rows = [row("t", status, weighted_score=0.0, variant_id="a", replicate=n) for n, status in enumerate(statuses)]
        rows.append(row("t", FinalStatus.SUCCESS, weighted_score=1.0, variant_id="b"))
        return _per_task(render(rows), "t")[1]

    def test_an_error_outranks_a_failure(self) -> None:
        assert self._icon(FinalStatus.FAILURE, FinalStatus.ERROR).endswith("(!)")

    def test_a_failure_outranks_a_success(self) -> None:
        assert self._icon(FinalStatus.SUCCESS, FinalStatus.FAILURE).endswith("(-)")

    def test_any_verdict_outranks_ungraded(self) -> None:
        assert self._icon(FinalStatus.NOT_GRADED, FinalStatus.SUCCESS).endswith("(+)")


class TestTheFoldEdges:
    def test_a_not_started_replicate_does_not_lower_the_duration(self) -> None:
        rows = [
            row("t", FinalStatus.SUCCESS, weighted_score=1.0, variant_id="a", duration=10.0),
            row("t", FinalStatus.NOT_GRADED, variant_id="a", replicate=1, outcome=None),
            row("t", FinalStatus.SUCCESS, weighted_score=1.0, variant_id="b", duration=4.0),
        ]
        assert _metric(render(rows), "Avg Duration (s)")[1:3] == ["10.0", "4.0"]

    def test_a_variant_with_no_measured_duration_shows_n_a_not_zero(self) -> None:
        rows = [
            row("t", FinalStatus.NOT_GRADED, variant_id="a", outcome=None),
            row("t", FinalStatus.SUCCESS, weighted_score=1.0, variant_id="b", duration=4.0),
        ]
        assert _metric(render(rows), "Avg Duration (s)")[1] == "N/A"

    def test_an_error_replicate_is_out_of_the_duration(self) -> None:
        rows = [
            row("t1", FinalStatus.SUCCESS, weighted_score=0.9, variant_id="v", duration=10.0),
            row("t1", FinalStatus.ERROR, weighted_score=0.0, variant_id="v", replicate=1, duration=5.0),
            row("t1", FinalStatus.SUCCESS, weighted_score=0.9, variant_id="w", duration=7.0),
        ]
        assert _metric(render(rows, experiment_id="duration-test"), "Avg Duration (s)")[1] == "10.0"

    def test_a_variant_with_only_error_replicates_has_no_duration(self) -> None:
        rows = [
            row("t1", FinalStatus.ERROR, weighted_score=0.0, variant_id="v", duration=5.0),
            row("t1", FinalStatus.SUCCESS, weighted_score=0.9, variant_id="w", duration=7.0),
        ]
        assert _metric(render(rows, experiment_id="duration-test"), "Avg Duration (s)")[1] == NOT_AVAILABLE

    def test_a_non_finite_score_makes_the_pairing_not_computable(self) -> None:
        tasks = [
            TaskComparison(
                task_id=f"t{n}",
                best_variant="a",
                is_tie=False,
                score_spread=0.0,
                replicate_count=1,
                per_variant_scores={"a": [score], "b": [0.5]},
            )
            for n, score in enumerate([0.9, float("nan"), 0.7])
        ]
        paired = paired_comparison(("a", "b"), tasks)
        assert paired is not None
        assert paired.result is None
        assert "not computable" in paired.note

    def test_every_status_has_an_icon(self) -> None:
        assert set(STATUS_ICONS) == set(FinalStatus)
