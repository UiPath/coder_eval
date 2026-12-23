"""`task.html`: the trace, the run's measurements, and the whole-page cases.

The Conversation Trace, Command Telemetry, Generation Metrics, Token Usage and Commands
Efficiency sections and the cost and limit badges; then escaping and two migrated parity
fixtures, which read every section at once. The page builders and the `Page` reader are in
``test_task_html.py``.

The command statistics and the turn list are derived from the trajectory, so each case writes
the tool calls and turn entries that produce them. The generation buckets are each turn's stored
`Timing`, summed by `views.bucket_sums`: the stored bucket is the only source.
"""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from coder_eval.kernel.timing import unaccounted_ms
from coder_eval.pipeline.legacy.run import migrate_run
from coder_eval.pipeline.redact import Redactor
from coder_eval.pipeline.run_store import RunStore
from coder_eval.reports.html import render_task_html
from coder_eval.reports.row_facts import SLOW_PARAMS_PREVIEW_CHARS
from coder_eval.reports.task_view import task_view
from coder_eval.reports.trace_view import MAX_VALUE_LEN, iterations
from coder_eval.schema.records import views
from coder_eval.schema.records.atif import Step, Trajectory
from coder_eval.schema.records.common import Cost, Outcome, Timing, Usage
from coder_eval.schema.records.execution import DialogInfo, ExecutionError, Identity, PhaseTiming, PlanRef
from coder_eval.schema.records.extension import SimulatorInfo
from coder_eval.schema.records.grade import JudgeTranscript
from coder_eval.schema.records.index import RowSummary, RunIndex
from coder_eval.schema.records.replicate import Replicate
from coder_eval.schema.status import FinalStatus
from tests import factories
from tests.unit.reports.test_task_html import (
    KEY,
    Page,
    call,
    calls,
    execution,
    failed,
    file_exists,
    judge_result,
    page,
    plan,
    render,
    replicate,
    written_store,
)


REPO = Path(__file__).resolve().parents[3]
PARITY_RUNS = REPO / "fixtures" / "legacy" / "runs"


type Attempt = tuple[str, str | None]
"""One attempt of turn 1: the tool it called, and ``None`` when it completed or its crash reason."""

TIMED_OUT = "turn timed out after 300s"
"""The crash reason `trace` writes as a timed-out attempt."""


def trace(*turns: list[Attempt]) -> Trajectory:
    """A trajectory with one entry per attempt; ``turns[n]`` holds turn ``n + 1``'s attempts in order.

    A crash reason of ``""`` is a crashed attempt that recorded none; `TIMED_OUT` is a timed-out one.
    """
    steps: list[Step] = []
    entries = []
    attempts: Counter[int] = Counter()
    for number, turn_attempts in enumerate(turns, start=1):
        for tool, crash in turn_attempts:
            attempts[number] += 1
            attempt = attempts[number]
            steps.append(factories.user_step(len(steps) + 1, number, message="p", attempt=attempt))
            steps.append(call(len(steps) + 1, tool=tool, turn=number, attempt=attempt))
            entries.append(
                factories.turn_entry(
                    number,
                    attempt=attempt,
                    outcome=_outcome(crash),
                    error=crash or None,
                    final_reply="ok" if crash is None else "<partial>",
                )
            )
    return factories.trajectory(steps=steps, turns=entries)


def _outcome(crash: str | None) -> Outcome:
    if crash is None:
        return Outcome.COMPLETED
    return Outcome.TIMEOUT if crash == TIMED_OUT else Outcome.CRASHED


def test_task_html_truncates_long_parameters() -> None:
    arguments = {"file_path": "big.txt", "content": "X" * 2000}
    steps = [factories.user_step(1, 1), call(2, tool="Write", arguments=arguments)]
    text = page(trajectory=factories.trajectory(steps=steps)).section("Conversation Trace")

    assert "X" * 2000 not in text
    assert f"{'X' * MAX_VALUE_LEN}… ({2000 - MAX_VALUE_LEN} more chars)" in text


def test_task_html_command_stats_rendered() -> None:
    steps = [
        factories.user_step(1, 1),
        call(2, tool="Bash"),
        call(3, tool="Bash", status="error"),
        call(4, tool="Bash"),
        call(5, tool="Read"),
        call(6, tool="Read"),
    ]
    rendered = page(trajectory=factories.trajectory(steps=steps))

    rows = rendered.rows("Command Telemetry")
    assert ["Bash", "3", "60.0%"] in rows
    assert ["Read", "2", "40.0%"] in rows
    assert rendered.stat("Command Telemetry", "Total") == "5"


def test_command_stats_skill_callout_and_pattern() -> None:
    text = page(trajectory=calls("Skill", "Skill", "Skill", "Skill", "Bash", "Bash")).section("Command Telemetry")

    assert "Most Common Pattern: Skill → Skill → Skill" in text
    assert "Skill Tool Invoked: 4 time(s)" in text


def test_command_stats_slowest_shows_parameter_preview() -> None:
    steps = [factories.user_step(1, 1), call(2, arguments={"command": "ls -la /tmp"}, duration_ms=800.0)]
    rows = page(trajectory=factories.trajectory(steps=steps)).rows("Command Telemetry")

    assert ["Bash", "800ms", "{'command': 'ls -la /tmp'}"] in rows


_RECOVERED_CLASS = 'class="iteration-group iteration-group--recovered"'
_TERMINAL_CLASS = 'class="iteration-group iteration-group--terminal"'
_RECOVERED_BADGE = '<span class="badge success">recovered</span>'


@pytest.mark.parametrize(
    ("scenario", "attempts", "present", "absent", "markup_present", "markup_absent"),
    [
        (
            "clean",
            [("Write", None)],
            ["Iteration 1"],
            ["Attempt", "recovered after", "terminal failure"],
            [],
            [_RECOVERED_CLASS, _TERMINAL_CLASS],
        ),
        (
            "recovered",
            [("Skill", "boom"), ("Write", None)],
            [
                "Iteration 1 — recovered after 1 crashed attempt",
                "Attempt 1 of 2",
                "Attempt 2 of 2",
                "crashed (partial)",
            ],
            ["terminal failure"],
            [_RECOVERED_CLASS, _RECOVERED_BADGE],
            [_TERMINAL_CLASS],
        ),
        (
            "terminal",
            [("Bash", "boom 1"), ("Bash", "boom 2")],
            ["Iteration 1 — terminal failure (2 crashed attempts)", "Attempt 1 of 2", "Attempt 2 of 2"],
            ["recovered after"],
            [_TERMINAL_CLASS],
            [_RECOVERED_CLASS, _RECOVERED_BADGE],
        ),
    ],
)
def test_iteration_group_rendering(
    scenario: str,
    attempts: list[Attempt],
    present: list[str],
    absent: list[str],
    markup_present: list[str],
    markup_absent: list[str],
) -> None:
    rendered = page(trajectory=trace(attempts))
    text = rendered.section("Conversation Trace")

    for expected in present:
        assert expected in text, f"[{scenario}] expected {expected!r}"
    for unexpected in absent:
        assert unexpected not in text, f"[{scenario}] did not expect {unexpected!r}"
    for expected in markup_present:
        assert expected in rendered.html, f"[{scenario}] expected {expected!r}"
    for unexpected in markup_absent:
        assert unexpected not in rendered.html, f"[{scenario}] did not expect {unexpected!r}"


def test_attempt_transition_marker_and_trace_count() -> None:
    reason = page(trajectory=trace([("Bash", "CLI process failed (exit code 137)"), ("Bash", None)]))
    assert "CLI process failed (exit code 137) · resuming ↓" in reason.text
    assert "retrying" not in reason.text
    assert reason.heading("Conversation Trace") == "Conversation Trace (1 iteration, 2 attempts)"

    fallback = page(trajectory=trace([("Bash", ""), ("Bash", None)]))
    assert "Agent crashed · resuming ↓" in fallback.text

    terminal = page(trajectory=trace([("Bash", "boom 1"), ("Bash", "boom 2")]))
    assert "boom 1" in terminal.text
    assert "boom 2" not in terminal.text
    assert terminal.text.count("resuming") == 1

    clean = page(trajectory=trace([("Bash", None)], [("Bash", None)]))
    assert clean.heading("Conversation Trace") == "Conversation Trace (2 iterations)"


def test_generation_metrics_breaks_down_crashed_partials() -> None:
    trajectory = trace([("Bash", ""), ("Bash", None)], [("Bash", ""), ("Bash", "")])
    assert page(trajectory=trajectory).stat("Generation Metrics", "Crashed Partials") == "3 (1 recovered, 2 terminal)"


def test_a_timed_out_only_attempt_is_not_recovered() -> None:
    alone = page(trajectory=trace([("Bash", TIMED_OUT)]))
    assert alone.stat("Generation Metrics", "Crashed Partials") == "1 (0 recovered, 1 terminal)"

    retried = page(trajectory=trace([("Bash", "boom"), ("Bash", TIMED_OUT)]))
    assert retried.stat("Generation Metrics", "Crashed Partials") == "2 (0 recovered, 2 terminal)"
    assert "Iteration 1 — terminal failure (2 crashed attempts)" in retried.section("Conversation Trace")
    assert "recovered after" not in retried.section("Conversation Trace")


def test_a_timed_out_attempt_shows_the_crashed_badge() -> None:
    rendered = page(trajectory=trace([("Bash", TIMED_OUT)]))
    assert "crashed (partial)" in rendered.section("Conversation Trace")
    assert rendered.heading("Conversation Trace") == "Conversation Trace (1 iteration, 1 attempt)"


_UNACCOUNTED = "Unaccounted (incl. setup)"


class TestGenerationMetricsBuckets:
    """The four wall-clock buckets and the residual they leave, in the Generation Metrics grid."""

    @staticmethod
    def _timed(*timings: Timing, total_ms: float | None = 90_000.0) -> tuple[Page, RowSummary]:
        """The page and row of a replicate whose turn ``n`` recorded ``timings[n - 1]``."""
        entries = [factories.turn_entry(n, timing=timing) for n, timing in enumerate(timings, start=1)]
        records: dict[str, Any] = {
            "execution": execution(timing=PhaseTiming(total_ms=total_ms)),
            "trajectory": factories.trajectory(turns=entries),
        }
        _, row = replicate(**records)
        return Page(render(**records)), row

    @staticmethod
    def _grid(rendered: Page) -> dict[str, str]:
        return rendered.stats("Generation Metrics")

    def test_each_bucket_is_summed_across_turns(self) -> None:
        rendered, row = self._timed(
            Timing(head_ms=500.0, generation_ms=800.0, tool_ms=200.0, tail_ms=100.0),
            Timing(head_ms=300.0, generation_ms=1000.0, tool_ms=300.0, tail_ms=50.0),
        )
        assert (row.startup_ms, row.generation_ms, row.tool_ms, row.teardown_ms) == (800.0, 1800.0, 500.0, 150.0)
        grid = self._grid(rendered)
        assert (grid["Startup"], grid["Generation"], grid["Tool exec"], grid["Teardown"]) == (
            "800ms",
            "1.80s",
            "500ms",
            "150ms",
        )

    def test_each_label_renders_its_own_value(self) -> None:
        """Five distinct numbers, so a label wired to the wrong bucket cannot hide."""
        rendered, _ = self._timed(Timing(head_ms=500.0, generation_ms=800.0, tool_ms=200.0, tail_ms=100.0))
        grid = self._grid(rendered)
        assert grid["Startup"] == "500ms"
        assert grid["Generation"] == "800ms"
        assert grid["Tool exec"] == "200ms"
        assert grid["Teardown"] == "100ms"
        assert grid[_UNACCOUNTED] == "88.40s"

    def test_an_unmeasured_bucket_renders_a_dash_not_zero(self) -> None:
        rendered, row = self._timed(Timing(generation_ms=800.0))
        assert row.startup_ms is None
        assert row.teardown_ms is None
        grid = self._grid(rendered)
        assert grid["Startup"] == "—"
        assert grid["Teardown"] == "—"

    def test_a_measured_zero_still_renders_as_zero(self) -> None:
        rendered, row = self._timed(Timing(head_ms=0.0, generation_ms=800.0, tail_ms=0.0))
        assert row.startup_ms == 0.0
        grid = self._grid(rendered)
        assert grid["Startup"] == "0ms"
        assert grid["Teardown"] == "0ms"

    def test_an_unmeasured_bucket_still_counts_as_zero_in_the_residual(self) -> None:
        rendered, row = self._timed(Timing(generation_ms=800.0))
        buckets = (row.startup_ms, row.generation_ms, row.tool_ms, row.teardown_ms)
        assert unaccounted_ms(90_000.0, buckets) == pytest.approx(90_000.0 - 800.0)
        assert self._grid(rendered)[_UNACCOUNTED] == "89.20s"

    def test_a_negative_residual_is_rendered_signed_not_clamped(self) -> None:
        """A 60 s generation and a 60 s tool inside a 90 s run overlapped in wall clock."""
        rendered, row = self._timed(Timing(head_ms=0.0, generation_ms=60_000.0, tool_ms=60_000.0, tail_ms=0.0))
        assert row.generation_ms == pytest.approx(60_000.0)
        assert row.tool_ms == pytest.approx(60_000.0)
        assert self._grid(rendered)[_UNACCOUNTED] == "-30.00s"

    def test_the_existing_four_stats_are_unchanged(self) -> None:
        rendered, _ = self._timed(Timing(head_ms=500.0, generation_ms=800.0, tail_ms=100.0))
        grid = self._grid(rendered)
        assert (grid["Total Latency"], grid["Turns"], grid["Assistant Turns"], grid["Avg Turn Latency"]) == (
            "90.0s",
            "1",
            "2",
            "0.4s",
        )

    def test_the_agent_setup_and_grading_lines_read_the_row(self) -> None:
        """The turns' own wall clock; setup and grading are unmeasured here, so a dash, never zero."""
        rendered, row = self._timed(Timing(head_ms=500.0), Timing(head_ms=300.0))
        assert row.agent_wall_ms == 800.0
        grid = self._grid(rendered)
        assert (grid["Agent Wall"], grid["Setup"], grid["Grading"]) == ("800ms", "—", "—")

    def test_a_turn_that_recorded_no_tool_span_has_no_tool_total(self) -> None:
        rendered, row = self._timed(Timing(head_ms=500.0, generation_ms=800.0, tail_ms=100.0))
        assert row.tool_ms is None
        assert self._grid(rendered)["Tool exec"] == "—"

    def test_a_run_with_no_duration_has_no_residual(self) -> None:
        """An unmeasured total is ``None``, never a ``0.0`` sentinel."""
        rendered, _ = self._timed(Timing(head_ms=500.0, generation_ms=800.0, tail_ms=100.0), total_ms=None)
        assert self._grid(rendered)[_UNACCOUNTED] == "—"

    def test_a_run_with_no_turns_does_not_raise(self) -> None:
        rendered, row = self._timed()
        assert row.generation_ms is None
        assert row.tool_ms is None
        assert self._grid(rendered)["Turns"] == "0"


class TestSlowestCommandsTruncationHtml:
    """The Slowest table cuts a call's parameters at `SLOW_PARAMS_PREVIEW_CHARS`."""

    @staticmethod
    def _params_cell(param_len: int) -> str:
        overhead = len(str({"command": ""}))
        arguments = {"command": "x" * (param_len - overhead)}
        steps = [factories.user_step(1, 1), call(2, arguments=arguments, duration_ms=1234.0)]
        rows = page(trajectory=factories.trajectory(steps=steps)).rows("Command Telemetry")
        cell = next((cells[2] for cells in rows if cells[1:2] == ["1234ms"]), None)
        assert cell is not None, "the slowest-commands row did not render"
        return cell

    def test_longer_than_the_cap_is_truncated_with_an_ellipsis(self) -> None:
        cell = self._params_cell(SLOW_PARAMS_PREVIEW_CHARS + 40)
        assert cell.endswith("...")
        assert len(cell) == SLOW_PARAMS_PREVIEW_CHARS + len("...")

    def test_exactly_the_cap_is_not_truncated(self) -> None:
        cell = self._params_cell(SLOW_PARAMS_PREVIEW_CHARS)
        assert "..." not in cell
        assert len(cell) == SLOW_PARAMS_PREVIEW_CHARS


def test_the_attempt_badge_shows_the_last_calls_prompt_size_when_measured() -> None:
    step = factories.agent_step(2, 1, usage=Usage(uncached_input=10, output=5, cache_read=300, cache_creation=20))
    trajectory = factories.trajectory([factories.user_step(1, 1), step])
    assert "cache — · ctx 330" in page(trajectory=trajectory).text


def test_the_attempt_badge_leaves_ctx_out_when_unmeasured() -> None:
    trajectory = factories.trajectory([factories.user_step(1, 1), factories.agent_step(2, 1)])
    assert "ctx" not in page(trajectory=trajectory).text


def test_task_html_renders_token_usage() -> None:
    usage = Usage(uncached_input=1000, output=500, cache_creation=200, cache_read=300)
    rendered = page(execution=execution(usage=usage, cost=Cost(usd=0.0123, source="rate_card")))

    stats = rendered.stats("Token Usage")
    assert stats["Input (uncached)"] == "1,000"
    assert stats["Output"] == "500"
    assert stats["Cost"] == "$0.0123"


def test_task_html_omits_token_usage_when_absent() -> None:
    assert page().heading("Token Usage") is None


def test_task_html_renders_commands_efficiency() -> None:
    entry = factories.task_plan(task=factories.task(expected_commands=10), load_error=None)
    rendered = page(task_plan=entry, trajectory=calls(*["Bash"] * 12))

    assert rendered.stat("Commands Efficiency", "Efficiency") == "83.3%"
    assert rendered.stat("Commands Efficiency", "Expected / Actual") == "10/12"


def test_task_html_omits_commands_efficiency_when_absent() -> None:
    assert page().heading("Commands Efficiency") is None


def test_task_html_renders_cost_badge_in_header() -> None:
    record = execution(usage=Usage(uncached_input=100, output=50), cost=Cost(usd=0.5, source="rate_card"))
    assert "$0.5000" in page(execution=record).section("")


def limited(*, model_turns: int | None = None, trajectory: Trajectory | None = None, **limits: int) -> Page:
    record = execution(model_turns=model_turns)
    return page(task_plan=plan(run_limits=limits), execution=record, trajectory=trajectory)


def test_task_html_renders_expected_turns_badge_when_exceeded() -> None:
    assert "expected_turns exceeded (5/3)" in limited(expected_turns=3, model_turns=5).section("")


def test_task_html_no_expected_turns_badge_when_under() -> None:
    assert "expected_turns exceeded" not in limited(expected_turns=5, model_turns=5).text


def test_task_html_renders_expected_tool_calls_badge_when_exceeded() -> None:
    header = limited(expected_tool_calls=5, trajectory=calls(*["Bash"] * 6)).section("")
    assert "expected_tool_calls exceeded (7/5)" in header


def test_task_html_no_expected_tool_calls_badge_when_under() -> None:
    assert "expected_tool_calls exceeded" not in limited(expected_tool_calls=10, trajectory=calls(*["Bash"] * 6)).text


def test_task_html_no_expected_tool_calls_badge_when_unset() -> None:
    assert "expected_tool_calls exceeded" not in limited(max_turns=10, trajectory=calls(*["Bash"] * 7)).text


def test_task_html_omits_cost_badge_when_cost_is_none() -> None:
    record = execution(usage=Usage(uncached_input=100, output=50), cost=Cost(usd=None))
    assert "$" not in page(execution=record).section("")


def test_task_html_token_usage_cost_na_when_absent() -> None:
    record = execution(usage=Usage(uncached_input=100, output=50), cost=Cost(usd=None))
    assert page(execution=record).stat("Token Usage", "Cost") == "N/A"


EVIL = "<script>alert(1)</script>"
QUOTED = "x\" onmouseover=\"alert('1') & y"


@pytest.mark.parametrize("evil", [EVIL, QUOTED], ids=["script", "quotes"])
def test_untrusted_text_is_escaped_everywhere(tmp_path: Path, evil: str) -> None:
    """Every free-text field a record carries reaches the page as text, never as markup."""
    store, name = written_store(tmp_path, JudgeTranscript(judge_prompt=f"judge prompt {evil}"))
    identity = Identity(run_id="r", task_id=f"task {evil}", variant_id=KEY.variant_id, replicate=0)
    plan_ref = PlanRef(task_key=KEY.model_copy(update={"task_id": identity.task_id}), plan_digest="0" * 64)
    dialog = DialogInfo(n_trials=1, trial_index=0, total_turns=1, stop_reason="stop_token", simulator_model=evil)
    record = execution(
        identity=identity, plan_ref=plan_ref, error=ExecutionError(message=f"error {evil}"), dialog=dialog
    )
    steps = [
        factories.user_step(1, 1, message=f"prompt {evil}"),
        call(2, arguments={"command": f"param {evil}"}, output=f"result {evil}"),
    ]
    trajectory = factories.trajectory(steps=steps, turns=[factories.turn_entry(final_reply=f"reply {evil}")])
    judge = judge_result(name, f"finding {evil}")
    grade = failed(file_exists(details=f"details {evil}"), judge)

    html = render(
        lambda n: store.read_judge_transcript(KEY, n), execution=record, trajectory=trajectory, grades=[grade]
    )
    text = Page(html).text

    assert "<script>alert" not in html
    assert 'onmouseover="' not in html
    for field in ("task", "error", "prompt", "judge prompt", "result", "reply", "details", "finding"):
        assert f"{field} {evil}" in text, field
    assert json.dumps(f"param {evil}", ensure_ascii=False) in text
    assert evil in Page(html).stat("Simulation", "Simulator model")
    if evil == EVIL:
        assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html
    else:
        assert "&amp; y" in html
        assert "&#34;" in html or "&quot;" in html


@pytest.fixture(scope="module")
def migrated(tmp_path_factory: pytest.TempPathFactory) -> Callable[[str, str], tuple[Replicate, RowSummary, Page]]:
    """Migrate a parity fixture run once per module, then render one of its replicates."""
    root = tmp_path_factory.mktemp("migrated")
    indexes: dict[str, RunIndex] = {}

    def load(run_id: str, task_id: str) -> tuple[Replicate, RowSummary, Page]:
        out = root / run_id
        if run_id not in indexes:
            indexes[run_id] = migrate_run(PARITY_RUNS / run_id, out, redactor=Redactor()).index
        index = indexes[run_id]
        row = next(r for r in index.rows if r.task_id == task_id and r.key.replicate == 0)
        store = RunStore(out, redactor=Redactor())
        records = store.load(row.key)
        view = task_view(records, row, lambda n: store.read_judge_transcript(row.key, n))
        return records, row, Page(render_task_html(view))

    return load


def test_a_fixture_dialog_replicate_renders(migrated: Callable[[str, str], tuple[Replicate, RowSummary, Page]]) -> None:
    records, row, rendered = migrated("2026-02-22_04-18-06", "skill-flow-interactive-customer-escalation-triage")

    for heading in (
        "Simulation",
        "Success Criteria",
        "Conversation Trace",
        "Command Telemetry",
        "Generation Metrics",
        "Token Usage",
        "Agent Settings",
        "Environment",
        "Grader",
    ):
        assert rendered.heading(heading) is not None, heading
    assert row.status is FinalStatus.FAILURE
    header = rendered.section("")
    assert "FAILURE" in header
    assert "0.379" in header
    assert records.trajectory is not None
    names = {c.tool_name for c in views.tool_calls(records.trajectory)}
    assert names == {"Bash", "Write"}
    trace = rendered.section("Conversation Trace")
    for name in names:
        assert name in trace
    assert rendered.stat("Simulation", "Stop reason") == "simulator ended dialog (stop_token)"


def test_a_fixture_docker_replicate_renders(migrated: Callable[[str, str], tuple[Replicate, RowSummary, Page]]) -> None:
    """The container never started, so there is no trajectory, no score and no environment facts."""
    records, row, rendered = migrated("2026-02-27_20-16-41", "byod_smoke_test")

    for heading in ("Success Criteria", "Error", "Conversation Trace", "Generation Metrics", "Environment", "Grader"):
        assert rendered.heading(heading) is not None, heading
    for absent in ("Simulation", "Command Telemetry", "Token Usage", "Agent Settings"):
        assert rendered.heading(absent) is None, absent
    assert row.status is FinalStatus.ERROR
    assert "ERROR" in rendered.section("")
    assert 'class="badge score-' not in rendered.html[: rendered.html.index("<h2")]
    assert records.trajectory is None
    assert "No turn data" in rendered.section("Conversation Trace")
    assert "Container exited with code 125" in rendered.section("Error")


@pytest.mark.xfail(
    strict=True,
    reason="migrate records a docker replicate that crashed before task.json as kind 'local'",
)
def test_a_fixture_docker_replicate_names_its_environment(
    migrated: Callable[[str, str], tuple[Replicate, RowSummary, Page]],
) -> None:
    _, _, rendered = migrated("2026-02-27_20-16-41", "byod_smoke_test")
    assert rendered.stat("Environment", "kind") == "docker"


def test_the_trace_prompt_is_the_attempts_first_user_step() -> None:
    steps = [
        factories.user_step(1, 1, message="opener"),
        factories.user_step(2, 1, message="a later note"),
        factories.agent_step(3, 1),
        factories.user_step(4, 2, message="from the simulator", simulator=SimulatorInfo(model="sim")),
        factories.agent_step(5, 2),
    ]
    turns = [factories.turn_entry(1), factories.turn_entry(2)]
    groups = iterations(Replicate(factories.task_plan(), None, factories.trajectory(steps, turns=turns), ()))
    assert [attempt.prompt for group in groups for attempt in group.attempts] == ["opener", "from the simulator"]
