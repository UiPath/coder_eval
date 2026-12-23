"""`run.md`: the markdown renderings of a run, from typed rows and replicate extracts.

The Agent Settings and Installed Tools cases are in ``test_run_md_settings.py``. No case asserts
the ``**Duration**`` or ``## Environment`` lines (arch#run-md-junit-publish). `RunStore` writes
`run.md`, a row is a typed `RowSummary`, the telemetry comes from extracts, `run_view` is the one
entry point, `tallies()` owns the pass rate, and the view reads row fields only.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime

import pytest

from coder_eval.reports.row_facts import NO_ISOLATION_LABEL, SLOW_PARAMS_PREVIEW_CHARS
from coder_eval.reports.run_view import MEAN_SCORE_LABEL
from coder_eval.schema.records import views
from coder_eval.schema.records.common import FailureBoundary, Measured, Outcome, ReplicateKey
from coder_eval.schema.records.index import IterationDigest, RowSummary, Tally
from coder_eval.schema.status import FinalStatus
from tests.factories import tool_step, trajectory, user_step
from tests.unit.reports.conftest import extract, refused_extract, render, row, turn
from tests.unit.reports.snapshots._snapshot import assert_matches_snapshot


_UNESCAPED_PIPE = re.compile(r"(?<!\\)\|")


def _cells(line: str) -> list[str]:
    return [cell.strip() for cell in _UNESCAPED_PIPE.split(line.strip())[1:-1]]


def _task_header(md: str) -> str:
    return next(line for line in md.split("\n") if line.startswith("| Task ID"))


def _section(md: str, heading: str) -> str:
    """The text under ``heading`` up to the next ``## `` heading."""
    return md.split(heading, 1)[1].split("\n## ", 1)[0]


def _table(md: str, heading: str) -> list[list[str]]:
    """The header and body cells of the table under ``heading``."""
    lines = [line for line in _section(md, heading).split("\n") if line.startswith("|")]
    return [_cells(line) for line in lines[:1] + lines[2:]]


def _pass_rate_text(rows: list[RowSummary]) -> str:
    md = render(rows)
    return "\n".join(line for line in md.split("\n") if line.startswith(("- **Pass Rate**", "- **Error Share**")))


def _calls(*durations: float | None, tool: str = "Bash") -> list[views.ToolCallView]:
    steps = [user_step(1, 1)] + [
        tool_step(index, 1, tool=tool, call_id=f"toolu_{index:02d}", duration_ms=duration)
        for index, duration in enumerate(durations, start=2)
    ]
    return views.tool_calls(trajectory(steps))


def _commands_md(calls: list[views.ToolCallView]) -> str:
    return render([row()], extracts=[extract(calls=calls)])


def test_generate_markdown_snapshot_full() -> None:
    alpha = row(
        "alpha",
        FinalStatus.SUCCESS,
        weighted_score=0.95,
        reference_similarity=0.88,
        commands_efficiency=0.75,
        duration=12.5,
        model_used="claude-haiku-4-5",
        tags=["smoke", "fast"],
        expected_commands=4,
        actual_commands=6,
        tool_calls_exhausted=True,
        iterations=[turn(1, duration_seconds=4.2, assistant_turn_count=3)],
        total_tokens=1500,
        input_tokens=1000,
        output_tokens=500,
        cache_creation_input_tokens=200,
        cache_read_input_tokens=300,
        total_cost_usd=0.0123,
        installed_tools={"node": "20.1.0"},
        sdk_options={"model": "claude-haiku-4-5", "max_turns": 30},
    )
    beta = row(
        "beta",
        FinalStatus.FAILURE,
        weighted_score=0.30,
        reference_similarity=0.55,
        commands_efficiency=1.0,
        duration=8.0,
        model_used="claude-sonnet-4-6",
        tags=["regression"],
        expected_commands=3,
        actual_commands=3,
        expected_tool_calls_overage=[10, 5],
        iterations=[turn(1, duration_seconds=2.0, assistant_turn_count=1, crashed=True)],
        total_tokens=800,
        input_tokens=600,
        output_tokens=200,
        cache_creation_input_tokens=0,
        cache_read_input_tokens=0,
        total_cost_usd=0.0077,
    )
    run = Tally(
        rows=2,
        succeeded=1,
        failed=1,
        graded=2,
        measured=2,
        token_budget_exceeded=1,
        pass_rate=Measured(value=0.5),
        total_cost_usd=0.02,
    )

    assert_matches_snapshot(render([alpha, beta], run=run), "run_full.md")


def test_generate_markdown_snapshot_minimal() -> None:
    md = render([], run_id="2025-10-11_00-00-00", created_at=datetime(2025, 10, 11, 0, 0, 0, tzinfo=UTC))

    assert_matches_snapshot(md, "run_minimal.md")


def test_generate_markdown_basic() -> None:
    rows = [
        row(
            "task1",
            weighted_score=1.0,
            reference_similarity=0.85,
            duration=120.5,
            iterations=[turn(1, duration_seconds=120.5, command_count=5)],
        ),
        row(
            "task2",
            weighted_score=0.95,
            reference_similarity=0.72,
            duration=100.3,
            iterations=[turn(1, duration_seconds=60.0, command_count=3), turn(2, duration_seconds=40.3)],
        ),
        row(
            "task3",
            FinalStatus.FAILURE,
            weighted_score=0.5,
            duration=109.2,
            iterations=[turn(i, duration_seconds=d) for i, d in ((1, 35.0), (2, 38.0), (3, 36.2))],
        ),
    ]

    md = render(rows)

    assert "# Evaluation Run Report" in md
    assert "2025-10-11_12-00-00" in md
    assert "Total Tasks**: 3" in md
    assert "Succeeded**: 2" in md
    assert "Failed**: 1" in md
    assert "Errors**: 0" in md
    assert "Pass Rate**: 66.7% (2/3)" in md
    assert "Error Share" not in md
    assert "Avg score of graded rows**:" in md
    assert "Avg Generation Latency**:" in md
    assert "Avg Ground Truth Similarity**:" in md
    assert "Reliability Score" in md
    assert "Similarity" in md
    for text in ("task1", "task2", "task3", "1.000", "0.950", "0.500"):
        assert text in md
    assert "## Generation Metrics" in md


def test_generate_markdown_empty_tasks() -> None:
    md = render([])

    assert "Total Tasks**: 0" in md
    assert "Pass Rate**: n/a (0/0)" in md, "a run with no tasks has no pass rate; 0.0% would read as all failed"
    assert "Avg score of graded rows" not in md
    assert "Generation Metrics" not in md


def test_generate_markdown_with_null_scores() -> None:
    md = render([row("task_error", FinalStatus.ERROR, duration=60.0)])

    assert "task_error" in md
    assert "ERROR" in md
    assert "N/A" in md


def test_generate_markdown_no_similarity_column() -> None:
    md = render([row("task1", weighted_score=0.9, duration=30.0)])

    assert "Similarity" not in _task_header(md)
    assert "Avg Ground Truth Similarity" not in md


def test_generate_markdown_with_similarity_column() -> None:
    md = render(
        [
            row("task1", weighted_score=0.9, reference_similarity=0.85, duration=30.0),
            row("task2", weighted_score=0.8, duration=25.0),
        ]
    )

    assert "Similarity" in _task_header(md)
    assert "0.850" in md
    assert "Avg Ground Truth Similarity**: 0.850" in md


def test_generate_markdown_generation_metrics_section() -> None:
    rows = [
        row(
            "task1",
            weighted_score=1.0,
            duration=50.0,
            iterations=[turn(1, duration_seconds=50.0, assistant_turn_count=None)],
        ),
        row(
            "task2",
            weighted_score=0.9,
            duration=70.0,
            iterations=[
                turn(i, duration_seconds=d, assistant_turn_count=None) for i, d in ((1, 25.0), (2, 22.0), (3, 23.0))
            ],
        ),
    ]

    md = render(rows)

    assert "## Generation Metrics" in md
    assert "| task1 | 50.0s | — | 1 | — | 50.0s |" in md
    assert "| task2 | 70.0s | — | 3 | — | 23.3s |" in md
    assert "Total Assistant Turns" not in md


def test_a_genuine_zero_assistant_turn_count_shows_0() -> None:
    md = render([row("task1", duration=5.0, iterations=[turn(1, duration_seconds=5.0, assistant_turn_count=0)])])

    assert "| task1 | 5.0s | — | 1 | 0 | 5.0s |" in md
    assert "Total Assistant Turns" not in md


def test_generate_markdown_no_generation_metrics_without_turns() -> None:
    assert "Generation Metrics" not in render([row("task_error", FinalStatus.ERROR, duration=0.0)])


def test_generate_markdown_aggregate_metrics() -> None:
    md = render([row("task1", weighted_score=0.8, duration=40.0), row("task2", weighted_score=0.6, duration=60.0)])

    assert "Avg score of graded rows**: 0.700" in md
    assert "Avg Generation Latency**: 50.0s" in md


def test_the_mean_score_counts_a_crashed_row_as_zero() -> None:
    """The experiment's rule: a crashed row is a graded miss, so it pulls the line down to 0.4."""
    crashed = row("crashed", FinalStatus.ERROR, outcome=Outcome.CRASHED, duration=5.0)
    md = render([crashed, row("graded", weighted_score=0.8, duration=5.0)])

    assert "Avg score of graded rows**: 0.400" in md


@pytest.mark.parametrize(
    "left_out",
    [
        row("infra", FinalStatus.ERROR, error_boundary=FailureBoundary.SANDBOX),
        row("ungraded", FinalStatus.NOT_GRADED),
    ],
    ids=["infra_error", "ungraded"],
)
def test_an_infra_error_or_ungraded_row_leaves_the_mean_score(left_out: RowSummary) -> None:
    md = render([left_out, row("graded", weighted_score=0.8)])

    assert "Avg score of graded rows**: 0.800" in md


def test_an_all_error_run_shows_a_zero_mean_score() -> None:
    md = render([row("crashed", FinalStatus.ERROR, outcome=Outcome.CRASHED)])

    assert "Avg score of graded rows**: 0.000" in md


def test_an_all_ungraded_run_has_no_mean_score() -> None:
    md = render([row("ungraded", FinalStatus.NOT_GRADED)])

    assert "Avg score of graded rows" not in md


def test_the_agent_and_grading_averages_skip_the_unmeasured_rows() -> None:
    md = render(
        [
            row("task1", weighted_score=1.0, agent_wall_ms=1000.0),
            row("task2", weighted_score=1.0, agent_wall_ms=None),
            row("task3", weighted_score=1.0, agent_wall_ms=3000.0),
        ]
    )
    assert "Avg Agent Wall**: 2.00s" in md
    assert "Avg Grading" not in md, "no row measured grading, so there is no average to show"


def test_generate_markdown_with_model_info() -> None:
    model = "claude-sonnet-4-5-20250514"
    md = render(
        [row("task1", weighted_score=1.0, model_used=model), row("task2", weighted_score=0.9, model_used=model)]
    )

    assert f"**Model**: `{model}`" in md
    assert "Model" in _task_header(md)
    assert model in md


def test_generate_markdown_no_model_info() -> None:
    md = render([row("task1", weighted_score=0.9)])

    assert "**Model**:" not in md
    assert "**Models**:" not in md
    assert "Model" not in _task_header(md)


def test_generate_markdown_multiple_models() -> None:
    md = render(
        [
            row("task1", weighted_score=1.0, model_used="claude-sonnet-4-5-20250514"),
            row("task2", weighted_score=0.9, model_used="claude-opus-4-20250514"),
        ]
    )

    assert "**Models**:" in md
    assert "`claude-opus-4-20250514`" in md
    assert "`claude-sonnet-4-5-20250514`" in md
    assert "Model" in _task_header(md)


@pytest.mark.parametrize(
    ("task_turns", "expected_line"),
    [
        (
            [
                [turn(1, duration_seconds=5.0, crashed=True), turn(1, duration_seconds=25.0)],
                [turn(1, duration_seconds=10.0, crashed=True), turn(1, duration_seconds=10.0, crashed=True)],
            ],
            "Crashed Partials**: 3 (1 recovered, 2 terminal)",
        ),
        ([[turn(1, duration_seconds=30.0)]], None),
    ],
)
def test_markdown_summary_crashed_partials_breakdown(
    task_turns: list[list[IterationDigest]], expected_line: str | None
) -> None:
    md = render([row(f"task{i}", weighted_score=1.0, iterations=turns) for i, turns in enumerate(task_turns, start=1)])

    if expected_line is None:
        assert "Crashed Partials" not in md
    else:
        assert expected_line in md


def _with_notes(
    *,
    tool_calls_exhausted: bool = False,
    max_turns_exhausted: bool = False,
    expected_tool_calls_overage: list[int] | None = None,
    expected_turns_overage: list[int] | None = None,
) -> str:
    return render(
        [
            row(
                "t1",
                weighted_score=1.0,
                duration=10.0,
                tool_calls_exhausted=tool_calls_exhausted,
                max_turns_exhausted=max_turns_exhausted,
                expected_tool_calls_overage=expected_tool_calls_overage,
                expected_turns_overage=expected_turns_overage,
            )
        ]
    )


def test_the_model_turn_cap_has_its_own_note() -> None:
    md = _with_notes(max_turns_exhausted=True)
    assert "max_turns exhausted" in md
    assert "tool-call cap reached" not in md


def test_generate_markdown_renders_expected_tool_calls_marker_when_exceeded() -> None:
    md = _with_notes(expected_tool_calls_overage=[7, 5])
    assert "## Run-time Notes" in md
    assert "expected_tool_calls exceeded" in md
    assert "7/5" in md


def test_generate_markdown_renders_expected_turns_marker_when_exceeded() -> None:
    md = _with_notes(expected_turns_overage=[5, 3])
    assert "## Run-time Notes" in md
    assert "expected_turns exceeded: 5/3 (cumulative model turns)" in md


def test_generate_markdown_no_expected_tool_calls_marker_when_under() -> None:
    assert "expected_tool_calls exceeded" not in _with_notes(expected_tool_calls_overage=None)


def test_generate_markdown_no_expected_tool_calls_marker_when_unset() -> None:
    md = _with_notes()
    assert "expected_tool_calls exceeded" not in md
    assert "## Run-time Notes" not in md


def test_generate_markdown_renders_tool_calls_exhausted_marker() -> None:
    md = _with_notes(tool_calls_exhausted=True)
    assert "## Run-time Notes" in md
    assert "tool-call cap reached" in md


def test_generate_markdown_no_max_turns_marker_when_not_exhausted() -> None:
    assert "tool-call cap reached" not in _with_notes(tool_calls_exhausted=False)


def test_generate_markdown_renders_both_markers_when_both_fire() -> None:
    md = _with_notes(tool_calls_exhausted=True, expected_tool_calls_overage=[7, 5])
    assert "tool-call cap reached" in md
    assert "expected_tool_calls exceeded" in md
    assert "7/5" in md


class TestAnUnmeasuredRunPublishesNoRate:
    """Under `execute` no criterion runs, yet a crashed row lands in the error bucket: an execute
    night with 5 crashes must not publish a measured-looking 0.0% pass rate."""

    @staticmethod
    def _rows() -> list[RowSummary]:
        return [row(f"e{i}", FinalStatus.ERROR, has_grade=False) for i in range(5)] + [
            row(f"n{i}", FinalStatus.NOT_GRADED) for i in range(95)
        ]

    def test_the_markdown_says_so_rather_than_rendering_zero_percent(self) -> None:
        md = render(self._rows())

        assert "n/a" in md
        assert "0.0%" not in md, "a never-measured run rendered a measured-looking 0.0% pass rate"

    def test_the_markdown_has_no_mean_score(self) -> None:
        assert MEAN_SCORE_LABEL not in render(self._rows())


def test_markdown_pass_rate_uses_the_graded_denominator() -> None:
    text = _pass_rate_text([row("a", weighted_score=1.0), row("b", FinalStatus.NOT_GRADED)])

    assert "1/1" in text, "the denominator is the graded rows, not every row"
    assert "1/2" not in text


def test_markdown_reports_no_rate_at_all_for_a_fully_ungraded_run() -> None:
    text = _pass_rate_text([row("a", FinalStatus.NOT_GRADED), row("b", FinalStatus.NOT_GRADED)])

    assert "n/a" in text
    assert "0.0%" not in text, "a run that was never measured has no rate, not a 0% one"


def test_markdown_reports_no_rate_change_for_an_ordinary_graded_run() -> None:
    text = _pass_rate_text([row("a", weighted_score=1.0), row("b", FinalStatus.FAILURE, weighted_score=0.0)])

    assert "1/2" in text
    assert "n/a" not in text


class TestTheGenerationMetricsBuckets:
    """The four bucket columns, read off the row: the view neither sums nor validates them."""

    @staticmethod
    def _cells(**buckets: float) -> list[str]:
        alpha = row(
            "alpha",
            duration=12.5,
            iterations=[turn(1, duration_seconds=12.5, assistant_turn_count=3)],
            **buckets,
        )
        section = _section(render([alpha]), "## Generation Metrics")
        return _cells(next(line for line in section.split("\n") if line.startswith("| alpha |")))

    def test_a_measured_run_renders_every_bucket(self) -> None:
        cells = self._cells(startup_ms=500.0, generation_ms=1800.0, tool_ms=200.0, teardown_ms=100.0)
        assert cells[-4:] == ["500ms", "1.80s", "200ms", "100ms"]

    def test_an_unmeasured_bucket_renders_a_dash_not_zero(self) -> None:
        """``0ms`` would claim a measurement nobody took."""
        assert self._cells()[-4:] == ["—", "—", "—", "—"]

    def test_a_measured_zero_still_renders_as_zero(self) -> None:
        assert self._cells(startup_ms=0.0)[-4] == "0ms"

    def test_each_column_carries_its_own_value(self) -> None:
        """Four distinct numbers, so a swapped column shows."""
        cells = self._cells(startup_ms=1.0, generation_ms=2.0, tool_ms=3.0, teardown_ms=4.0)
        assert cells[-4:] == ["1ms", "2ms", "3ms", "4ms"]


class TestThePerformanceSectionRendersAMeasuredZero:
    """``None`` is "nothing timed"; a measured 0.0 average (every call under the clock's
    resolution) still renders the section."""

    def test_a_measured_zero_average_still_renders(self) -> None:
        md = _commands_md(_calls(0.0, 0.0, 0.0))
        assert "### Performance" in md
        assert "**Average Command Time**: 0.0ms" in md

    def test_an_unmeasured_average_is_omitted(self) -> None:
        assert "### Performance" not in _commands_md(_calls(None, None, None))

    def test_an_ordinary_average_is_unchanged(self) -> None:
        assert "**Average Command Time**: 150.0ms" in _commands_md(_calls(100.0, 150.0, 200.0))


class TestSlowestCommandsTruncation:
    """The Parameters cell is cut at `SLOW_PARAMS_PREVIEW_CHARS`, asserted against the constant."""

    @staticmethod
    def _row(param_len: int) -> str:
        overhead = len(str({"cmd": ""}))
        call = _calls(1234.0)[0]._replace(parameters={"cmd": "x" * (param_len - overhead)})
        return next(line for line in _commands_md([call]).split("\n") if line.startswith("| Bash | 1234ms |"))

    def test_longer_than_the_cap_is_truncated_with_an_ellipsis(self) -> None:
        line = self._row(SLOW_PARAMS_PREVIEW_CHARS + 40)
        assert "..." in line
        assert len(line.split("|")[3].strip()) == SLOW_PARAMS_PREVIEW_CHARS + len("...")

    def test_exactly_the_cap_is_not_truncated(self) -> None:
        line = self._row(SLOW_PARAMS_PREVIEW_CHARS)
        assert "..." not in line
        assert len(line.split("|")[3].strip()) == SLOW_PARAMS_PREVIEW_CHARS


def test_a_pipe_and_a_newline_in_a_task_id_stay_inside_their_cell() -> None:
    task_id = "a|b\nc"
    key = ReplicateKey(variant_id="default", task_id=task_id, replicate=0)

    md = render([row(task_id, weighted_score=1.0, duration=1.0, key=key)])

    line = next(line for line in md.split("\n") if line.startswith("| a\\|b c |"))
    assert len(_cells(line)) == len(_cells(_task_header(md)))
    assert _cells(line)[0] == "a\\|b c"


def test_a_pipe_in_slowest_command_parameters_stays_inside_its_cell() -> None:
    call = _calls(1234.0)[0]._replace(parameters={"command": "ls | wc -l"})

    md = _commands_md([call])

    line = next(line for line in _section(md, "### Slowest Commands").split("\n") if line.startswith("| Bash |"))
    assert _cells(line) == ["Bash", "1234ms", "{'command': 'ls \\| wc -l'}"]


def test_a_newline_in_slowest_command_parameters_stays_inside_its_cell() -> None:
    call = _calls(1234.0)[0]._replace(parameters={"c": "a\nb"})

    md = _commands_md([call])

    rows = [line for line in _section(md, "### Slowest Commands").split("\n") if line.startswith("| Bash |")]
    assert [_cells(line) for line in rows] == [["Bash", "1234ms", "{'c': 'a\\nb'}"]]


def test_the_pooled_command_telemetry_is_the_statistics_of_every_replicates_calls() -> None:
    calls_a = _calls(10.0, 20.0) + _calls(30.0, tool="Read")
    calls_b = _calls(40.0)
    key_b = ReplicateKey(variant_id="default", task_id="t", replicate=1)
    stats = views.statistics_of([calls_a, calls_b])

    md = render([row(), row(replicate=1)], extracts=[extract(calls=calls_a), extract(key_b, calls_b)])

    assert f"**Total Commands**: {stats.total_commands}" in md
    assert stats.total_commands == 4
    by_tool = _section(md, "### Commands by Tool")
    for tool, count in stats.commands_by_tool.items():
        assert f"| {tool} | {count} |" in by_tool


def test_the_summary_shows_pass_at_k_once_a_task_has_replicates() -> None:
    rows = [
        row("t", status, replicate=index) for index, status in enumerate((FinalStatus.SUCCESS, FinalStatus.FAILURE))
    ]
    md = render(rows)
    assert "- **Pass@k**: k=1 50.0% · k=2 100.0%" in md
    assert "- **Pass^k**: k=1 50.0% · k=2 0.0%" in md


def test_the_summary_has_no_pass_at_k_for_one_replicate() -> None:
    assert "Pass@k" not in render([row("t", FinalStatus.SUCCESS)])


def _tables(md: str) -> dict[str, list[list[str]]]:
    """The header and body cells of the Task Details, Generation Metrics and Token Usage tables."""
    return {heading: _table(md, heading) for heading in ("## Task Details", "## Generation Metrics", "## Token Usage")}


def _variant_rows(variants: tuple[str, ...]) -> list[RowSummary]:
    """Task ``t1`` in every variant and ``t2`` in the first one only, each with turns and tokens."""
    keys = [(variant, "t1") for variant in variants] + [(variants[0], "t2")]
    return [
        row(task, weighted_score=1.0, duration=2.0, variant_id=variant, iterations=[turn()], total_tokens=10)
        for variant, task in keys
    ]


def test_the_task_tables_show_the_variant_with_two_variants() -> None:
    rows = _variant_rows(("base", "mutated"))

    tables = _tables(render(rows))

    assert tables["## Task Details"][0] == [
        "Task ID",
        "Variant",
        "Status",
        "Driver",
        "Reliability Score",
        "Latency",
        "Agent Wall",
        "Grading",
    ]
    assert tables["## Generation Metrics"][0] == [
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
    ]
    assert tables["## Token Usage"][0] == [
        "Task ID",
        "Variant",
        "Input (uncached)",
        "Output",
        "Cache Write",
        "Cache Read",
        "Total",
        "Cost",
    ]
    expected = [[summary.task_id, summary.key.variant_id] for summary in rows]
    for heading, table in tables.items():
        assert [cells[:2] for cells in table[1:]] == expected, heading


def test_no_variant_column_with_one_variant() -> None:
    rows = [
        row(task, weighted_score=1.0, duration=2.0, replicate=replicate, iterations=[turn()], total_tokens=10)
        for task in ("t1", "t2")
        for replicate in (0, 1)
    ]

    tables = _tables(render(rows))

    assert tables["## Task Details"][0] == [
        "Task ID",
        "Status",
        "Driver",
        "Reliability Score",
        "Latency",
        "Agent Wall",
        "Grading",
    ]
    assert tables["## Generation Metrics"][0][:2] == ["Task ID", "Total Latency"]
    assert tables["## Token Usage"][0][:2] == ["Task ID", "Input (uncached)"]


def test_the_driver_column_names_where_each_row_ran() -> None:
    rows = [row("boxed"), row("bare"), row("skipped", FinalStatus.NOT_GRADED, outcome=None)]
    extracts = [extract(rows[0].key, driver="docker"), extract(rows[1].key, driver=NO_ISOLATION_LABEL)]

    header, *body = _table(render(rows, extracts=extracts), "## Task Details")

    assert header[1:3] == ["Status", "Driver"]
    assert [(cells[0], cells[2]) for cells in body] == [
        ("boxed", "docker"),
        ("bare", "tempdir (no isolation)"),
        ("skipped", "N/A"),
    ]


def test_a_refused_row_has_no_driver() -> None:
    rows = [row("boxed"), row("refused", FinalStatus.ERROR, outcome=Outcome.REFUSED)]
    extracts = [extract(rows[0].key, driver="docker"), refused_extract(rows[1].key)]

    _, *body = _table(render(rows, extracts=extracts), "## Task Details")

    assert [(cells[0], cells[2]) for cells in body] == [("boxed", "docker"), ("refused", "N/A")]


class TestTheTokenTableDashesAnUnmeasuredCount:
    """A count no harness reported reads ``—``; ``0`` would claim a measurement (R04)."""

    def test_an_unmeasured_bucket_prints_a_dash_and_a_measured_zero_prints_zero(self) -> None:
        unmeasured = row("alpha", total_tokens=10)
        measured = row(
            "beta",
            total_tokens=10,
            input_tokens=10,
            output_tokens=0,
            cache_creation_input_tokens=0,
            cache_read_input_tokens=0,
        )

        _, alpha, beta = _table(render([unmeasured, measured]), "## Token Usage")

        assert alpha[1:6] == ["—", "—", "—", "—", "10"]
        assert beta[1:6] == ["10", "0", "0", "0", "10"]

    def test_the_totals_print_a_dash_when_no_row_measured_the_bucket(self) -> None:
        section = _section(render([row("alpha", total_tokens=10, cache_read_input_tokens=4)]), "## Token Usage")

        assert "**Total Tokens**: 10 (input: —, output: —)" in section
        assert "**Cache Tokens**: write: —, read: 4" in section
