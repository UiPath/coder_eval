"""`task.html`: the status badge and the criteria, judge, error, settings and environment sections.

The trace and measurement sections, escaping and the parity-fixture cases are in
``test_task_html_trace.py``, which imports the builders below. Every page is built from the four
records through the real row producer, `row_summary`, and read back through `Page`.
`FinalStatus` is a closed enum on a typed row, `JudgeDetail` is typed, and
`RunStore.write_task_report` writes atomically.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

import pytest

from coder_eval.grading.checkers import NO_TRAJECTORY, result, unrunnable
from coder_eval.pipeline.redact import Redactor
from coder_eval.pipeline.run_store import RunStore
from coder_eval.reports.html import render_task_html
from coder_eval.reports.task_view import (
    ENV_TABLE_EXCLUDE,
    UNRUNNABLE_ADVISORY,
    is_env_table_key,
    status_badge,
    task_view,
)
from coder_eval.schema.inputs.criteria.files import FileExistsCriterion
from coder_eval.schema.inputs.criteria.judges import AgentJudgeCriterion
from coder_eval.schema.inputs.criteria.trajectory import RunCommandCriterion
from coder_eval.schema.inputs.task import TaskDefinition
from coder_eval.schema.records.atif import Observation, ObservationResult, Step, ToolCall, Trajectory
from coder_eval.schema.records.common import FailureBoundary, Outcome
from coder_eval.schema.records.execution import (
    CommandResult,
    EnvironmentInfo,
    ExecutionError,
    ExecutionRecord,
    Versions,
)
from coder_eval.schema.records.extension import (
    AgentStepExtension,
    Applied,
    HarnessInfo,
    ObservationExtension,
    ToolCallExtension,
    with_extension,
)
from coder_eval.schema.records.grade import (
    CriterionResult,
    Grade,
    JudgeDetail,
    JudgeTranscript,
    JudgeTranscriptToolCall,
)
from coder_eval.schema.records.index import RowSummary, row_summary
from coder_eval.schema.records.plan import TaskPlan
from coder_eval.schema.records.replicate import Replicate
from coder_eval.schema.status import FinalStatus, report_bucket
from tests import factories
from tests.unit.reports.conftest import row as index_row


KEY = factories.KEY

type Transcripts = Callable[[str], JudgeTranscript | None]


def no_transcripts(_name: str) -> JudgeTranscript | None:
    return None


class Page(HTMLParser):
    """A rendered page as text, split by the ``<h2>`` it sits under, with its stat pairs and table rows.

    Section ``""`` is everything before the first heading: the title, the header badges and the
    top stats. Text inside ``<style>`` and ``<script>`` is not page text.
    """

    def __init__(self, html: str) -> None:
        super().__init__(convert_charrefs=True)
        self.html = html
        self.headings: list[str] = []
        self._text: dict[str, list[str]] = {"": []}
        self._stats: dict[str, dict[str, str]] = {"": {}}
        self._rows: dict[str, list[list[str]]] = {"": []}
        self._section = ""
        self._skip = 0
        self._heading: list[str] | None = None
        self._stat_kind: str | None = None
        self._stat_text: list[str] = []
        self._label = ""
        self._cell: list[str] | None = None
        self.feed(html)
        self.close()

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        classes = (dict(attrs).get("class") or "").split()
        if tag in ("style", "script"):
            self._skip += 1
        elif tag == "h2":
            self._heading = []
        elif tag == "div" and classes in (["label"], ["value"]):
            self._stat_kind, self._stat_text = classes[0], []
        elif tag == "tr":
            self._rows[self._section].append([])
        elif tag == "td":
            self._cell = []

    def handle_endtag(self, tag: str) -> None:
        if tag in ("style", "script"):
            self._skip -= 1
        elif tag == "h2" and self._heading is not None:
            self._section = " ".join("".join(self._heading).split())
            self._heading = None
            self.headings.append(self._section)
            self._text.setdefault(self._section, [self._section])
            self._stats.setdefault(self._section, {})
            self._rows.setdefault(self._section, [])
        elif tag == "div" and self._stat_kind is not None:
            value = "".join(self._stat_text).strip()
            if self._stat_kind == "label":
                self._label = value
            else:
                self._stats[self._section][self._label] = value
            self._stat_kind = None
        elif tag == "td" and self._cell is not None:
            self._rows[self._section][-1].append("".join(self._cell).strip())
            self._cell = None

    def handle_data(self, data: str) -> None:
        if self._skip:
            return
        if self._heading is not None:
            self._heading.append(data)
            return
        self._text[self._section].append(data)
        if self._stat_kind is not None:
            self._stat_text.append(data)
        if self._cell is not None:
            self._cell.append(data)

    @property
    def text(self) -> str:
        return " ".join(part.strip() for parts in self._text.values() for part in parts if part.strip())

    def heading(self, prefix: str) -> str | None:
        return next((h for h in self.headings if h.startswith(prefix)), None)

    def section(self, prefix: str) -> str:
        """The text under the first heading that starts with ``prefix``; ``""`` is the header."""
        name = self._name(prefix)
        return " ".join(part.strip() for part in self._text[name] if part.strip())

    def stat(self, prefix: str, label: str) -> str:
        """The value of the first stat under ``prefix`` whose label starts with ``label``."""
        stats = self._stats[self._name(prefix)]
        found = next((value for name, value in stats.items() if name.startswith(label)), None)
        assert found is not None, f"no stat {label!r} under {prefix!r}: {stats}"
        return found

    def stats(self, prefix: str) -> dict[str, str]:
        return self._stats[self._name(prefix)]

    def rows(self, prefix: str) -> list[list[str]]:
        return [cells for cells in self._rows[self._name(prefix)] if cells]

    def _name(self, prefix: str) -> str:
        if prefix == "":
            return ""
        name = self.heading(prefix)
        assert name is not None, f"no section {prefix!r} in {self.headings}"
        return name


def plan(**task: Any) -> TaskPlan:
    """The plan entry; with ``task`` fields it carries a resolved task, else a load error."""
    if not task:
        return factories.task_plan()
    fields: dict[str, Any] = {
        "task_id": KEY.task_id,
        "description": "Sample description for HTML test",
        "initial_prompt": "go",
        "success_criteria": [{"type": "file_exists", "description": "c", "path": "out.txt"}],
    }
    return factories.task_plan(task=TaskDefinition(**(fields | task)), load_error=None)


def replicate(
    *,
    task_plan: TaskPlan | None = None,
    execution: ExecutionRecord | None = None,
    trajectory: Trajectory | None = None,
    grades: Sequence[Grade] = (),
) -> tuple[Replicate, RowSummary]:
    task_plan = task_plan or plan()
    execution = execution or factories.execution()
    records = Replicate(task_plan=task_plan, execution=execution, trajectory=trajectory, grades=tuple(grades))
    return records, row_summary(records)


def render(transcripts: Transcripts = no_transcripts, **records: Any) -> str:
    return render_task_html(task_view(*replicate(**records), transcripts))


def page(transcripts: Transcripts = no_transcripts, **records: Any) -> Page:
    return Page(render(transcripts, **records))


def passed(*criteria: CriterionResult, **fields: Any) -> Grade:
    return factories.grade(criteria=list(criteria), **fields)


def failed(*criteria: CriterionResult, **fields: Any) -> Grade:
    return factories.grade(criteria=list(criteria), verdict="FAIL", **fields)


def file_exists(
    description: str = "Main.cs exists", *, score: float | None = 1.0, pass_threshold: float = 0.9, **fields: Any
) -> CriterionResult:
    criterion = FileExistsCriterion(description=description, path="Main.cs", pass_threshold=pass_threshold)
    return result(criterion, score=score, **fields)


def call(
    step_id: int,
    *,
    tool: str = "Bash",
    arguments: dict[str, Any] | None = None,
    output: str | None = "ok",
    status: str = "success",
    duration_ms: float | None = 12.0,
    turn: int = 1,
    attempt: int = 1,
) -> Step:
    """One agent step issuing one tool call, with its observation."""
    call_id = f"toolu_{step_id:04d}"
    return Step(
        step_id=step_id,
        source="agent",
        message=f"calling {tool}",
        tool_calls=[
            ToolCall(
                tool_call_id=call_id,
                function_name=tool,
                arguments=arguments if arguments is not None else {"command": "ls"},
                extra=with_extension(None, ToolCallExtension(canonical_name=tool, sequence=step_id)),
            )
        ],
        observation=Observation(
            results=[
                ObservationResult(
                    source_call_id=call_id,
                    content=output,
                    extra=with_extension(None, ObservationExtension(status=status, duration_ms=duration_ms)),
                )
            ]
        ),
        extra=with_extension(None, AgentStepExtension(turn=turn, attempt=attempt)),
    )


def calls(*tools: str, **turns: Any) -> Trajectory:
    """A one-turn trajectory whose agent issued ``tools`` in order."""
    steps = [factories.user_step(1, 1), *(call(n, tool=tool) for n, tool in enumerate(tools, start=2))]
    return factories.trajectory(steps=steps, **turns)


def execution(**fields: Any) -> ExecutionRecord:
    return factories.execution(**fields)


def harness(**applied: Any) -> HarnessInfo:
    return HarnessInfo(kind="claude-code", version="2.1.0", applied=Applied(**applied))


_CATEGORY_TO_CLASS = {
    "succeeded": "success",
    "failed": "failure",
    "error": "error",
    "infra_error": "error",
    "ungraded": "neutral",
}

_EXPECTED_BADGE_CLASS = {
    FinalStatus.SUCCESS: "success",
    FinalStatus.FAILURE: "failure",
    FinalStatus.ERROR: "error",
    FinalStatus.BUILD_FAILED: "error",
    FinalStatus.TIMEOUT: "failure",
    FinalStatus.TOOL_CALLS_EXHAUSTED: "failure",
    FinalStatus.MODEL_TURNS_EXHAUSTED: "failure",
    FinalStatus.TOKEN_BUDGET_EXCEEDED: "failure",
    FinalStatus.COST_BUDGET_EXCEEDED: "failure",
    FinalStatus.NOT_GRADED: "neutral",
}


def test_an_infra_error_renders_with_the_error_tone() -> None:
    infra = index_row(status=FinalStatus.BUILD_FAILED, error_boundary=FailureBoundary.FRAMEWORK)
    assert infra.category == "infra_error"
    assert status_badge(infra).tone == "error"


@pytest.mark.parametrize("status", list(FinalStatus))
def test_status_badge_dispatches_on_category(status: FinalStatus) -> None:
    badge = status_badge(index_row(status=status))
    expected = _CATEGORY_TO_CLASS[report_bucket(status, boundary=None)]
    assert badge.tone == expected
    assert badge.text == status.value


@pytest.mark.parametrize("status", list(FinalStatus))
def test_status_badge_maps_every_member_to_its_category(status: FinalStatus) -> None:
    badge = status_badge(index_row(status=status))
    assert badge.tone == _EXPECTED_BADGE_CLASS[status]
    assert badge.text == status.value


def judge_result(transcript_file: str | None, *findings: str, details: str | None = None) -> CriterionResult:
    criterion = AgentJudgeCriterion(description="grade project", prompt="grade it")
    detail = JudgeDetail(findings=list(findings), transcript_file=transcript_file)
    return result(criterion, score=0.7, details=details, detail=detail)


def written_store(tmp_path: Path, transcript: JudgeTranscript) -> tuple[RunStore, str]:
    store = RunStore(tmp_path / "run", redactor=Redactor())
    return store, store.write_judge_transcript(KEY, 1, 1, transcript)


def test_task_html_renders_judge_section(tmp_path: Path) -> None:
    transcript = JudgeTranscript(
        tool_calls=[
            JudgeTranscriptToolCall(
                tool_name="Bash", detail="xmllint --noout main.xaml", status="success", result_preview="OK"
            ),
            JudgeTranscriptToolCall(tool_name="Read", detail="main.xaml", status="success", result_preview="482 B"),
        ],
        duration_seconds=2.5,
        raw_verdict='{"score": 0.7, "rationale": "ok"}',
    )
    store, name = written_store(tmp_path, transcript)
    judge = judge_result(
        name,
        "main.xaml passes xmllint — correct",
        "tests/ directory missing — issue",
        details="score=0.700\nrationale: workflow looks correct overall",
    )

    html = render(lambda n: store.read_judge_transcript(KEY, n), grades=[failed(judge)])
    text = Page(html).text

    assert 'class="judge-section"' in html
    assert 'class="card judge-card"' in html
    assert "Judge Verdicts (1)" in text
    assert "workflow looks correct overall" in text
    assert "Findings (2)" in text
    assert "main.xaml passes xmllint" in text
    assert "Judge transcript (2 tool calls)" in text
    assert "xmllint --noout main.xaml" in text
    assert "duration: 2.5s" in text
    assert "Raw verdict" in text


def test_task_html_non_judge_criterion_no_judge_section() -> None:
    text = page(grades=[passed(file_exists(details="File exists"))]).text
    assert "Judge Verdicts" not in text
    assert "Judge transcript" not in text
    assert "Findings (" not in text


def test_task_html_minimal_success() -> None:
    trajectory = factories.trajectory(
        steps=[factories.user_step(1, 1, message="Create Main.cs"), call(2, tool="Write", output="File created")]
    )
    rendered = page(task_plan=plan(), trajectory=trajectory, grades=[passed(file_exists(details="File exists"))])

    assert rendered.html.startswith("<!DOCTYPE html>")
    assert "coder_eval · smoke · default" in rendered.section("")
    assert "SUCCESS" in rendered.section("")
    assert "Main.cs exists" in rendered.section("Success Criteria")
    assert "file_exists" in rendered.section("Success Criteria")
    assert rendered.heading("Conversation Trace") is not None
    assert "Write" in rendered.section("Conversation Trace")


def crashed(message: str = "Communication with agent failed", **error: Any) -> ExecutionRecord:
    return execution(outcome=Outcome.CRASHED, error=ExecutionError(message=message, **error), log_tail=None)


def test_task_html_error_case_with_empty_turns() -> None:
    record = crashed(category="agent_api_error", component="orchestrator.iteration_1", retryable=False)
    rendered = page(execution=record)

    assert "ERROR" in rendered.section("")
    assert "Communication with agent failed" in rendered.section("Error")
    assert "agent_api_error" in rendered.section("Error")
    assert "No turn data" in rendered.section("Conversation Trace")
    assert "Logs" not in rendered.section("Error")
    assert "<summary>Logs</summary>" not in rendered.html


def test_task_html_renders_post_failure_evidence_as_diagnostic() -> None:
    evidence = file_exists("artifact exists")
    skipped = result(
        RunCommandCriterion(description="validator runs", command="validate"),
        score=None,
        status="not_evaluated",
        details="Not evaluated after terminal agent failure: unsafe recovery check.",
    )
    grade = failed(diagnostics=[evidence, skipped])
    rendered = page(execution=crashed("Agent turn timed out"), grades=[grade])

    heading = rendered.heading("Post-failure Artifact Evidence")
    assert heading == "Post-failure Artifact Evidence (1/1 evaluated checks passed · 1 not evaluated)"
    evidence_text = rendered.section("Post-failure Artifact Evidence")
    assert "NOT EVALUATED" in evidence_text
    assert "does not change the terminal status, canonical score, or pass/fail gate" in evidence_text
    assert "ERROR" in rendered.section("")


def test_task_html_error_renders_error_log_tail() -> None:
    tail = (
        "2026-01-16 12:00:00 [INFO] coder_eval.orchestrator: starting task\n"
        "2026-01-16 12:00:01 [ERROR] coder_eval.orchestrator: <crashed> & burned\n"
    )
    record = crashed().model_copy(update={"log_tail": tail})
    rendered = page(execution=record)

    assert "<summary>Logs</summary>" in rendered.html
    assert "&lt;crashed&gt; &amp; burned" in rendered.html
    assert "<crashed>" not in rendered.html
    assert "<crashed> & burned" in rendered.section("Error")
    assert "Communication with agent failed" in rendered.section("Error")


def test_task_html_error_falls_back_to_stack_trace() -> None:
    record = crashed(stack_trace="Traceback (most recent call last):\n  RuntimeError: legacy boom")
    rendered = page(execution=record)

    assert "<summary>Logs</summary>" in rendered.html
    assert "RuntimeError: legacy boom" in rendered.section("Error")


def test_task_html_error_log_tail_takes_precedence_over_stack_trace() -> None:
    record = crashed("boom", stack_trace="Traceback: legacy stack frame")
    rendered = page(execution=record.model_copy(update={"log_tail": "agent crashed at iteration 3"}))

    assert "<summary>Logs</summary>" in rendered.html
    assert "agent crashed at iteration 3" in rendered.section("Error")
    assert "legacy stack frame" not in rendered.text


def test_task_html_error_no_logs_when_no_tail_and_no_stack_trace() -> None:
    rendered = page(execution=crashed(retryable=True))

    assert "<summary>Logs</summary>" not in rendered.html
    assert "Communication with agent failed" in rendered.section("Error")


def test_multiline_criterion_details_render_collapsibly() -> None:
    details = (
        "Command: uip rpa get-errors --project-dir .\n"
        "Exit code: 1 (expected: 0)\n"
        "Stdout: (empty)\n"
        "Stderr:\nProject not found: ."
    )
    criterion = RunCommandCriterion(description="uip rpa get-errors", command="uip rpa get-errors")
    rendered = page(grades=[failed(result(criterion, score=0.0, details=details))])

    row_markup = rendered.html[rendered.html.index("uip rpa get-errors</td>") :]
    row_markup = row_markup[: row_markup.index("</tr>")]
    assert '<details><summary class="mono dim">Command: uip rpa get-errors --project-dir .</summary>' in row_markup
    assert "Project not found" in rendered.section("Success Criteria")


def test_singleline_criterion_details_render_inline() -> None:
    rendered = page(grades=[passed(file_exists("hello.txt exists", details="File 'hello.txt' exists"))])

    assert "File 'hello.txt' exists" in rendered.section("Success Criteria")
    row_markup = rendered.html[rendered.html.index("hello.txt exists") :]
    assert "<details>" not in row_markup[: row_markup.index("</tr>")]


def test_write_task_html_creates_file(tmp_path: Path) -> None:
    store = RunStore(tmp_path / "run", redactor=Redactor())
    store.write_plan(factories.plan(tasks=[plan()]))

    written = store.write_task_report(KEY, render())

    assert written == store.replicate_dir(KEY) / "task.html"
    content = written.read_text(encoding="utf-8")
    assert content.startswith("<!DOCTYPE html>")
    assert KEY.task_id in Page(content).section("")


def test_task_html_renders_agent_settings_from_sdk_options() -> None:
    long_prompt = "This is a long system prompt " * 50
    options = {
        "permission_mode": "auto",
        "allowed_tools": ["Bash", "Read"],
        "model": "claude-sonnet-4-6",
        "max_turns": 30,
        "system_prompt": long_prompt,
    }
    rendered = page(execution=execution(harness=harness(launch_options=options)))

    stats = rendered.stats("Agent Settings")
    assert stats["Permission Mode"] == "auto"
    assert stats["Allowed Tools"] == "Bash, Read"
    assert stats["Model"] == "claude-sonnet-4-6"
    assert stats["Max Turns"] == "30"
    assert stats["System Prompt"].endswith("...")
    assert long_prompt not in rendered.text


def test_task_html_renders_agent_settings_from_agent_config_fallback() -> None:
    task_plan = plan(agent={"type": "claude-code", "permission_mode": "acceptEdits", "model": "some-model"})
    stats = page(task_plan=task_plan).stats("Agent Settings")
    assert stats["Permission Mode"] == "acceptEdits"
    assert stats["Model"] == "some-model"


def test_the_recorded_system_prompt_mode_is_shown() -> None:
    options = {"permission_mode": "auto", "system_prompt": "be brief"}
    record = execution(harness=harness(launch_options=options, system_prompt_semantics="append"))
    assert page(execution=record).stat("Agent Settings", "System Prompt Mode") == "append"


def environment(**reported: Any) -> EnvironmentInfo:
    return EnvironmentInfo(
        kind="local",
        isolation="none",
        versions=Versions(coder_eval="0.1.0", installed_tools={"npm/@anthropic-ai/claude-code": "1.2.3"}),
        reported=reported,
    )


def test_task_html_renders_environment_and_installed_tools() -> None:
    record = execution(environment=environment(framework_version="0.1.0", api_routing="anthropic_direct"))
    rendered = page(execution=record)

    stats = rendered.stats("Environment")
    assert stats["framework_version"] == "0.1.0"
    assert stats["api_routing"] == "anthropic_direct"
    assert "installed_tools" not in stats
    assert ["npm/@anthropic-ai/claude-code", "1.2.3"] in rendered.rows("Installed Tools")


_NOISE_KEYS = sorted(ENV_TABLE_EXCLUDE | {"graded_by_api_routing"})


@pytest.mark.parametrize("key", _NOISE_KEYS)
def test_env_table_hides_the_noise_keys(key: str) -> None:
    assert not is_env_table_key(key)
    record = execution(environment=environment(**{key: "noise", "api_routing": "anthropic_direct"}))
    assert key not in page(execution=record).stats("Environment")


def test_env_table_keeps_ordinary_keys() -> None:
    assert is_env_table_key("coder_eval")
    assert is_env_table_key("api_routing")
    stats = page(execution=execution(environment=environment(api_routing="anthropic_direct"))).stats("Environment")
    assert stats["coder_eval"] == "0.1.0"
    assert stats["api_routing"] == "anthropic_direct"


def test_render_criteria_uses_per_criterion_pass_threshold() -> None:
    lenient = file_exists("Some tests pass", score=0.6, pass_threshold=0.5)
    strict = file_exists("Strict threshold", score=0.6, pass_threshold=0.7)
    assert page(grades=[failed(lenient, strict)]).heading("Success Criteria") == "Success Criteria (1/2 passed)"


def test_an_unrunnable_criterion_reads_as_failed() -> None:
    ok = file_exists("Main.cs exists")
    guard = unrunnable(RunCommandCriterion(description="ran the tests", command="pytest"), NO_TRAJECTORY)
    rendered = page(grades=[failed(ok, guard)])

    assert rendered.heading("Success Criteria") == "Success Criteria (1/2 passed)"
    criteria = rendered.section("Success Criteria")
    assert "NOT EVALUATED" not in criteria
    assert "the check did not run" not in criteria
    assert UNRUNNABLE_ADVISORY in criteria
    assert "ERROR" in criteria
    assert NO_TRAJECTORY in criteria


def test_a_missing_transcript_says_so() -> None:
    judge = judge_result("judge/1-1.yaml", "a finding")
    judges = page(grades=[failed(judge)]).section("Judge Verdicts")
    assert "transcript unavailable" in judges
    assert "Judge transcript" not in judges


def test_the_pre_run_and_post_run_commands_are_shown() -> None:
    execution = factories.execution(
        pre_run=[CommandResult(command="make setup", exit_code=0, duration_ms=12.0)],
        post_run=[CommandResult(command="make check", exit_code=None, error="timed out")],
    )
    rendered = page(execution=execution)
    assert rendered.rows("Pre-run and Post-run") == [
        ["pre_run", "make setup", "0", "12ms", ""],
        ["post_run", "make check", "—", "—", "timed out"],
    ]


def test_no_steps_no_section() -> None:
    assert page().heading("Pre-run and Post-run") is None
