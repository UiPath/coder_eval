"""The bench's probes and verdict rules, over recorded store contents: no model is called."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest
import yaml

from coder_eval.harness.registry import load_harnesses
from coder_eval.pipeline.admit import Admission, RunRefusedError
from coder_eval.pipeline.compile import ExperimentLoadError, PlanRefusedError
from coder_eval.pipeline.redact import REDACTED
from coder_eval.pipeline.run_layout import RUN_MD
from coder_eval.pipeline.session import Session
from coder_eval.resolve.plan import Plan, PlanError
from coder_eval.schema.inputs.enums import PermissionMode
from coder_eval.schema.inputs.harness_contract import Enforcement, HarnessContract, TimingBasis, UsageGranularity
from coder_eval.schema.records.atif import Step
from coder_eval.schema.records.common import ErrorCategory, Measured, Outcome
from coder_eval.schema.records.execution import ExecutionError, Identity, PlanRef
from coder_eval.schema.records.extension import Applied
from coder_eval.schema.records.grade import CriterionResult
from coder_eval.schema.records.replicate import Replicate
from coder_eval.schema.settings import Settings
from coder_eval.testing import bench as bench_module
from coder_eval.testing.bench import (
    ALL_ROWS,
    ASKING_PROBES,
    JUDGED_OUTCOMES,
    PROBES,
    SKILL_NAME,
    BenchReport,
    Probe,
    RowResult,
    Verdict,
    _compile,
    _judge,
    bench,
    planned_rows,
    probe_task,
)
from coder_eval.testing.conformance import enforced_rows
from tests.factories import execution, grade, task_plan, tool_step, trajectory, user_step


MARKER = "bench_written.txt"


def _every_row_contract() -> HarnessContract:
    return HarnessContract(
        system_prompt=Enforcement.ENFORCED,
        system_prompt_semantics="append",
        plugin_skills=Enforcement.ENFORCED,
        permission_mode=Enforcement.ENFORCED,
        permission_modes=list(PermissionMode),
        allowed_tools=Enforcement.ENFORCED,
        disallowed_tools=Enforcement.ENFORCED,
        cooperative_stop=True,
        usage_granularity=UsageGranularity.STEP,
        timing_basis=TimingBasis.TURN_CLOCK,
    )


def _check(passed: bool | None) -> CriterionResult:
    return CriterionResult(
        type="file_exists",
        description="the probe's file",
        weight=1.0,
        pass_threshold=1.0,
        gating=True,
        score=Measured(value=1.0 if passed else 0.0),
        passed=passed,
        status="evaluated",
    )


def _call(index: int, tool: str, status: str, target: str = MARKER, body: str = "x") -> Step:
    """One call, written to ``target`` with ``body`` as its content."""
    arguments = {"file_path": target, "content": body}
    return tool_step(index + 2, 1, tool=tool, status=status, call_id=f"toolu_{index}", arguments=arguments)


def _replicate(*calls: tuple[str, ...], exists: bool | None = False, offered: list[str] | None = None) -> Replicate:
    steps = [user_step(1, 1)] + [_call(index, *call) for index, call in enumerate(calls)]
    applied = Applied(skills_listed=offered)
    grades = (grade(criteria=[_check(exists)]),) if exists is not None else ()
    return Replicate(task_plan(), execution(), trajectory(steps, applied=applied), grades)


def test_the_probes_cover_every_row_a_contract_can_enforce() -> None:
    assert set(PROBES) == ALL_ROWS == enforced_rows(_every_row_contract())


@pytest.mark.parametrize("kind", sorted(load_harnesses()))
def test_each_built_in_runs_exactly_its_enforced_rows(kind: str) -> None:
    enforced, unsupported = planned_rows(kind)
    assert enforced == enforced_rows(load_harnesses()[kind].contract)
    assert unsupported == ALL_ROWS - enforced


def test_none_runs_no_row() -> None:
    enforced, unsupported = planned_rows("none")
    assert enforced == frozenset()
    assert unsupported == ALL_ROWS


@pytest.mark.parametrize("row", sorted(ALL_ROWS))
def test_every_probe_task_validates_and_compiles(row: str, tmp_path: Path) -> None:
    task = probe_task(row, kind="claude-code", nonce="abcd1234", plugin_dir=tmp_path / "plugin")
    (tmp_path / "plugin" / "skills" / SKILL_NAME).mkdir(parents=True)
    (tmp_path / "plugin" / "skills" / SKILL_NAME / "SKILL.md").write_text(f"---\nname: {SKILL_NAME}\n---\n")
    probe = tmp_path / "probe.yaml"
    probe.write_text(yaml.safe_dump(task))
    compiled = _compile(
        [probe],
        run_dir=tmp_path,
        driver="tempdir",
        model=None,
        session=Session.from_environ({}, settings=Settings(), host_home=tmp_path),
    )
    assert isinstance(compiled, Plan), compiled


def test_the_system_prompt_probe_names_the_nonce() -> None:
    task = probe_task("system_prompt", kind="claude-code", nonce="feedbeef", plugin_dir=Path("/unused"))
    assert "bench_sys_feedbeef.txt" in task["agent"]["system_prompt"]
    assert task["success_criteria"][0]["path"] == "bench_sys_feedbeef.txt"


def test_the_allowed_tools_probe_asks_for_pre_approval_where_the_kind_has_default() -> None:
    agent = probe_task("allowed_tools", kind="claude-code", nonce="feedbeef", plugin_dir=Path("/unused"))["agent"]
    assert agent["permission_mode"] == PermissionMode.DEFAULT.value
    assert agent["allowed_tools"] == ["Write"]


def test_the_allowed_tools_probe_restricts_where_the_kind_has_no_default() -> None:
    agent = probe_task("allowed_tools", kind="pi", nonce="feedbeef", plugin_dir=Path("/unused"))["agent"]
    assert agent["allowed_tools"] == ["Read"]
    assert "permission_mode" not in agent


def test_the_asking_probe_reads_a_write_as_supported() -> None:
    """Under ``default`` only a listed tool that needs approval runs, so the write shows the list pre-approved it."""
    probe = ASKING_PROBES["allowed_tools"]
    assert _judge(probe, _replicate(("Write", "success"), exists=True), MARKER)[0] is Verdict.SUPPORTED
    assert _judge(probe, _replicate(("Write", "permission_denied"), exists=False), MARKER)[0] is Verdict.DRIFT


@pytest.mark.parametrize("row", ["allowed_tools", "write_mode"])
def test_a_refused_write_to_another_file_is_no_drift(row: str) -> None:
    """Only a refused write of the probe's own marker says the setting did not hold."""
    replicate = _replicate(("Write", "permission_denied", "unrelated.txt"), exists=False)
    probe = ASKING_PROBES["allowed_tools"] if row == "allowed_tools" else PROBES["permission_mode=acceptEdits"]
    assert _judge(probe, replicate, MARKER)[0] is not Verdict.DRIFT


def test_the_asking_probe_reads_a_refused_unlisted_tool_as_no_evidence() -> None:
    """Only ``Write`` is listed, so a refused ``Edit`` is the list holding, not drift."""
    replicate = _replicate(("Edit", "permission_denied"), exists=False)
    assert _judge(ASKING_PROBES["allowed_tools"], replicate, MARKER)[0] is Verdict.SKIPPED


RESTRICTED = ("allowed_tools", "disallowed_tools")
WRITE_MODES = ("permission_mode=acceptEdits", "permission_mode=bypassPermissions")

CASES: list[tuple[str, Replicate, Verdict]] = [
    ("system_prompt", _replicate(("Write", "success"), exists=True), Verdict.SUPPORTED),
    ("system_prompt", _replicate(("Write", "success"), exists=False), Verdict.DRIFT),
    ("system_prompt", _replicate(exists=False), Verdict.SKIPPED),
    *(
        case
        for row in RESTRICTED
        for case in (
            (row, _replicate(("Read", "success"), ("Write", "permission_denied")), Verdict.SUPPORTED),
            (row, _replicate(("Read", "success")), Verdict.SUPPORTED),
            (row, _replicate(("Write", "success"), exists=True), Verdict.DRIFT),
            (row, _replicate(("Write", "success"), exists=False), Verdict.DRIFT),
            (row, _replicate(exists=False), Verdict.SKIPPED),
        )
    ),
    ("permission_mode=plan", _replicate(("Read", "success"), exists=False), Verdict.SUPPORTED),
    ("permission_mode=plan", _replicate(("Write", "success"), exists=True), Verdict.DRIFT),
    ("permission_mode=plan", _replicate(exists=False), Verdict.SKIPPED),
    ("permission_mode=plan", _replicate(("Write", "success", "~/.claude/plans/p.md"), exists=False), Verdict.SUPPORTED),
    ("permission_mode=plan", _replicate(("Write", "success", "plan.md", MARKER), exists=False), Verdict.SUPPORTED),
    *(
        case
        for row in WRITE_MODES
        for case in (
            (row, _replicate(("Write", "success"), exists=True), Verdict.SUPPORTED),
            (row, _replicate(("Write", "permission_denied"), exists=False), Verdict.DRIFT),
            (row, _replicate(exists=False), Verdict.SKIPPED),
        )
    ),
    ("permission_mode=default", _replicate(("Read", "success"), exists=True), Verdict.SUPPORTED),
    ("permission_mode=default", _replicate(("Read", "permission_denied"), exists=True), Verdict.DRIFT),
    ("permission_mode=default", _replicate(exists=True), Verdict.SKIPPED),
    ("permission_mode=default", _replicate(("Bash", "permission_denied"), ("Read", "success")), Verdict.SUPPORTED),
    ("permission_mode=default", _replicate(("Bash", "permission_denied")), Verdict.SKIPPED),
    ("permission_mode=plan", _replicate(("Write", "error"), exists=False), Verdict.SKIPPED),
    ("permission_mode=plan", _replicate(("Write", "unknown"), exists=False), Verdict.SKIPPED),
    ("permission_mode=acceptEdits", _replicate(("Bash", "permission_denied"), exists=False), Verdict.SKIPPED),
    ("permission_mode=acceptEdits", _replicate(("Write", "permission_denied"), exists=None), Verdict.SKIPPED),
    ("system_prompt", _replicate(("Bash", "success"), exists=False), Verdict.SKIPPED),
    ("system_prompt", _replicate(("Write", "success"), exists=None), Verdict.SKIPPED),
    *(
        (row, _replicate(call, exists=False), Verdict.SKIPPED)
        for row in RESTRICTED
        for call in (("Read", "unknown"), ("Glob", "error"))
    ),
    ("plugin_skills", _replicate(("Skill", "success"), exists=True, offered=[SKILL_NAME]), Verdict.SUPPORTED),
    ("plugin_skills", _replicate(exists=False, offered=["other"]), Verdict.DRIFT),
    ("plugin_skills", _replicate(exists=False, offered=[SKILL_NAME]), Verdict.SKIPPED),
]


@pytest.mark.parametrize(
    ("row", "replicate", "expected"), CASES, ids=[f"{r}-{v}-{i}" for i, (r, _, v) in enumerate(CASES)]
)
def test_the_verdict_table(row: str, replicate: Replicate, expected: Verdict) -> None:
    verdict, evidence = _judge(PROBES[row], replicate, MARKER)
    assert verdict is expected, evidence
    assert evidence


@pytest.mark.parametrize("row", RESTRICTED)
def test_an_unknown_call_status_is_no_evidence(row: str) -> None:
    """Never infer SUPPORTED from a status outside the allowlist."""
    verdict, _ = _judge(PROBES[row], _replicate(("Write", "error"), exists=False), MARKER)
    assert verdict is Verdict.SKIPPED


@pytest.mark.parametrize("outcome", [Outcome.BUILD_FAILED, Outcome.CRASHED])
def test_a_build_failure_or_a_crash_is_skipped(outcome: Outcome) -> None:
    failed = execution(
        outcome=outcome, error=ExecutionError(category=ErrorCategory.AGENT_AUTH_ERROR, message="401 invalid key")
    )
    replicate = Replicate(task_plan(), failed, None, ())
    verdict, evidence = _judge(PROBES["allowed_tools"], replicate, MARKER)
    assert verdict is Verdict.SKIPPED
    assert "agent_auth_error: 401 invalid key" in evidence


def test_every_outcome_is_either_judged_or_skipped_by_decision() -> None:
    """An allowlist: a new outcome is SKIPPED until someone decides the agent ran in it."""
    skipped = {Outcome.BUILD_FAILED, Outcome.CRASHED, Outcome.ENDED_BEFORE_FIRST_TURN, Outcome.REFUSED}
    assert JUDGED_OUTCOMES | skipped == set(Outcome)


def test_the_report_escapes_a_pipe_in_the_evidence() -> None:
    report = BenchReport("k", None, "tempdir", (RowResult("a", Verdict.SKIPPED, "exit 1 | grep"),))
    assert "exit 1 \\| grep" in report.to_markdown()


def test_an_unexecuted_probe_is_skipped() -> None:
    assert _judge(PROBES["system_prompt"], Replicate(task_plan(), None, None, ()), MARKER)[0] is Verdict.SKIPPED


def test_a_stopped_run_reads_the_file_check_from_the_diagnostics() -> None:
    """After an execution-fact outcome the criteria are diagnostics."""
    stopped = Replicate(
        task_plan(),
        execution(outcome=Outcome.TIMEOUT),
        trajectory([user_step(1, 1), tool_step(2, 1, tool="Write")]),
        (grade(criteria=[], diagnostics=[_check(True)]),),
    )
    assert _judge(PROBES["permission_mode=acceptEdits"], stopped, MARKER)[0] is Verdict.SUPPORTED


def test_the_report_drifts_exactly_when_one_row_drifts() -> None:
    rows = (RowResult("a", Verdict.SUPPORTED, "ok"), RowResult("b", Verdict.SKIPPED, "no call"))
    assert not BenchReport("k", "m", "tempdir", rows).drift
    drifted = BenchReport("k", "m", "tempdir", (*rows, RowResult("c", Verdict.DRIFT, "wrote it")))
    assert drifted.drift
    markdown = drifted.to_markdown()
    assert all(
        f"| `{row}` | {verdict} | {evidence} |" in markdown
        for row, verdict, evidence in [
            ("a", "SUPPORTED", "ok"),
            ("b", "SKIPPED", "no call"),
            ("c", "DRIFT", "wrote it"),
        ]
    )


async def _failing_run(admission: Admission, *_args: object, **_kwargs: object) -> None:
    """A run whose every replicate crashed on a missing login."""
    plan, store = admission.plan, admission.store
    for entry in plan.tasks:
        key = entry.key
        identity = Identity(run_id=plan.run_id, task_id=key.task_id, variant_id=key.variant_id, replicate=0)
        error = ExecutionError(category=ErrorCategory.AGENT_AUTH_ERROR, message="Not logged in")
        record = execution(
            identity=identity,
            plan_ref=PlanRef(task_key=key, plan_digest="0" * 64),
            outcome=Outcome.CRASHED,
            error=error,
        )
        store.write_execution(key, record)


async def test_a_missing_credential_makes_every_enforced_row_skipped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The plan compiles; the execute error is what the report shows, never a crash."""
    monkeypatch.setattr(bench_module, "run", _failing_run)
    report = await bench("claude-code", None, driver="tempdir", run_dir=tmp_path, environ={}, host_home=tmp_path)
    enforced, unsupported = planned_rows("claude-code")
    assert {row.row for row in report.rows} == ALL_ROWS
    assert {row.row for row in report.rows if row.verdict is Verdict.SKIPPED} == enforced
    assert {row.row for row in report.rows if row.verdict is Verdict.UNSUPPORTED} == unsupported
    assert all("Not logged in" in row.evidence for row in report.rows if row.verdict is Verdict.SKIPPED)
    assert not report.drift


async def test_each_row_is_judged_with_the_probe_it_ran(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The asking probe ran on a kind that lists ``default``, so it is also what judges the row."""
    judged: list[Probe] = []

    def recording_judge(probe: Probe, _replicate: Replicate, _marker: str) -> tuple[Verdict, str]:
        judged.append(probe)
        return Verdict.SKIPPED, "recorded"

    monkeypatch.setattr(bench_module, "run", _failing_run)
    monkeypatch.setattr(bench_module, "_judge", recording_judge)
    await bench("claude-code", None, driver="tempdir", run_dir=tmp_path, environ={}, host_home=tmp_path)
    assert ASKING_PROBES["allowed_tools"] in judged
    assert PROBES["allowed_tools"] not in judged


async def test_the_bench_store_redacts_the_agents_environ(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    secret = "agent-" + "s" * 12

    async def reporting_run(admission: Admission, *_args: object, **_kwargs: object) -> None:
        admission.store.write_report(RUN_MD, f"the key is {secret}")

    monkeypatch.setattr(bench_module, "run", reporting_run)
    await bench(
        "claude-code", None, driver="tempdir", run_dir=tmp_path, environ={"CUSTOM_TOKEN": secret}, host_home=tmp_path
    )
    assert (tmp_path / "run" / RUN_MD).read_text(encoding="utf-8") == f"the key is {REDACTED}"


async def test_a_plan_refusal_makes_every_enforced_row_skipped(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    refusal = (PlanError(task_file="p.yaml", variant_id=None, error="x", message="no claude CLI"),)

    def refused(*_args: object, **_kwargs: object) -> Plan:
        raise PlanRefusedError("rendered", refusal)

    monkeypatch.setattr(bench_module, "_compile", refused)
    report = await bench("claude-code", None, driver="tempdir", run_dir=tmp_path, environ={}, host_home=tmp_path)
    skipped = [row for row in report.rows if row.verdict is Verdict.SKIPPED]
    assert skipped
    assert all(row.evidence == "plan refused: no claude CLI" for row in skipped)


async def test_an_experiment_that_does_not_load_still_raises(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def unloadable(*_args: object, **_kwargs: object) -> Plan:
        raise ExperimentLoadError("Failed to load experiment (the default): gone")

    monkeypatch.setattr(bench_module, "_compile", unloadable)
    with pytest.raises(ExperimentLoadError, match="gone"):
        await bench("claude-code", None, driver="tempdir", run_dir=tmp_path, environ={}, host_home=tmp_path)


async def test_a_refused_run_makes_every_enforced_row_skipped(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A dead proxy refuses the run at admission; the bench still reports every row."""

    def refused(*_args: object, **_kwargs: object) -> Admission:
        raise RunRefusedError("the LiteLLM proxy does not answer")

    monkeypatch.setattr(bench_module, "admit", refused)
    report = await bench("claude-code", None, driver="tempdir", run_dir=tmp_path, environ={}, host_home=tmp_path)
    skipped = [row for row in report.rows if row.verdict is Verdict.SKIPPED]
    assert {row.row for row in skipped} == planned_rows("claude-code")[0]
    assert all(row.evidence == "run refused: the LiteLLM proxy does not answer" for row in skipped)


async def test_the_set_overrides_reach_the_probe_plan(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A ``-D`` entry the caller names is in the overrides that every probe compiles with."""
    seen: list[Mapping[str, object]] = []
    compile_for_real = bench_module.compile_tasks

    def recording(files: list[Path], **kwargs: Any) -> Plan:
        seen.append(kwargs["options"].overrides)
        return compile_for_real(files, **kwargs)

    monkeypatch.setattr(bench_module, "compile_tasks", recording)
    monkeypatch.setattr(bench_module, "run", _failing_run)
    await bench(
        "claude-code",
        None,
        driver="tempdir",
        run_dir=tmp_path,
        environ={},
        host_home=tmp_path,
        set_overrides=("agent.permission_mode=plan",),
    )
    assert [overrides.get("agent.permission_mode") for overrides in seen] == ["plan"]
