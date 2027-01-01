"""``task_json_view`` fields that the bridge gate's captured replicates cannot pin
(ADR 0030)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from coder_eval.grading.grade import build_grade, not_evaluated
from coder_eval.kernel.errors import execution_error
from coder_eval.pipeline.legacy import execution as legacy_execution
from coder_eval.pipeline.legacy.compat import LOG_TAIL_STATUSES, legacy_versions, task_json_view
from coder_eval.pipeline.legacy.compat_values import PACKAGE_KEYS, VERSION_KEYS, usage_view
from coder_eval.schema.inputs.harness_contract import Enforcement, HarnessContract, TimingBasis, UsageGranularity
from coder_eval.schema.inputs.task import TaskDefinition
from coder_eval.schema.records.common import ErrorCategory, Measured, Outcome, Reconciliation, Unmeasured, Usage
from coder_eval.schema.records.execution import DialogInfo, DialogStopReason, EnvironmentInfo, ExecutionError, Versions
from coder_eval.schema.records.extension import Applied, HarnessInfo, Requested, SimulatorInfo, UserStepExtension
from coder_eval.schema.records.grade import CriterionResult, Grader, GraderTrigger
from coder_eval.schema.records.plan import StagedPlugins
from coder_eval.schema.records.replicate import Replicate
from coder_eval.schema.records.steps import opening_user_step
from coder_eval.schema.status import FinalStatus
from coder_eval_claude.launch import system_prompt
from tests.factories import T0, agent_step, execution, grade, task, task_plan, trajectory, turn_entry, user_step


LOG = "07:00:00 [INFO] executing default/smoke/00\n"

OLD_RUN_JSON = Path(__file__).resolve().parents[3] / "fixtures" / "legacy" / "runs" / "2026-02-27_20-16-41" / "run.json"


def test_a_success_carries_no_error_log_tail() -> None:
    """0.12.7 writes the tail only for a status that diagnoses a problem."""
    view = task_json_view(Replicate(task_plan(), execution(log_tail=LOG), None, (grade(),)))
    assert view["final_status"] == "SUCCESS"
    assert view["error_log_tail"] is None


def test_a_failure_carries_the_error_log_tail() -> None:
    failed = grade(verdict="FAIL")
    view = task_json_view(Replicate(task_plan(), execution(log_tail=LOG), None, (failed,)))
    assert view["final_status"] == "FAILURE"
    assert view["error_log_tail"] == LOG


def test_a_crash_carries_the_error_log_tail() -> None:
    crashed = execution(
        log_tail=LOG, outcome=Outcome.CRASHED, error=ExecutionError(category=ErrorCategory.AGENT_CRASH, message="x")
    )
    assert task_json_view(Replicate(task_plan(), crashed, None, ()))["error_log_tail"] == LOG


@pytest.mark.parametrize("status", [FinalStatus.SUCCESS, FinalStatus.NOT_GRADED, FinalStatus.TOOL_CALLS_EXHAUSTED])
def test_the_allowlist_leaves_out_every_non_diagnosis(status: FinalStatus) -> None:
    assert status not in LOG_TAIL_STATUSES


def _judge_error() -> CriterionResult:
    return CriterionResult(
        type="llm_judge",
        description="judged",
        weight=1.0,
        pass_threshold=0.5,
        gating=True,
        score=Unmeasured(),
        status="error",
        error="no judge transport",
    )


def test_a_judge_that_errored_is_still_a_judge() -> None:
    """A 0.12.7 judge result keeps its class when it cannot grade."""
    view = task_json_view(Replicate(task_plan(), execution(), None, (grade(criteria=[_judge_error()]),)))
    [criterion] = view["success_criteria_results"]
    assert criterion["result_kind"] == "judge"
    assert (criterion["findings"], criterion["token_usage"], criterion["transcript_path"]) == ([], None, None)


def test_an_unrunnable_criterion_reads_as_the_baseline_s_zero_with_its_error() -> None:
    """A 0.12.7 ``cli_called`` without its log: ``score: 0.0`` and the error; the grade itself keeps no score."""
    unrunnable = _judge_error().model_copy(update={"type": "cli_called", "error": "no log"})
    view = task_json_view(Replicate(task_plan(), execution(), None, (grade(criteria=[unrunnable]),)))
    [criterion] = view["success_criteria_results"]
    assert (criterion["score"], criterion["error"]) == (0.0, "no log")
    assert isinstance(unrunnable.score, Unmeasured)


def graded_after(outcome: Outcome, *, trigger: GraderTrigger = "run") -> Replicate:
    """A replicate whose agent phase ended in ``outcome``, graded by the real grade path with its one
    criterion not evaluated."""
    entry = task_plan(task=task(), load_error=None)
    assert entry.task is not None
    criteria = entry.task.success_criteria
    executed = execution(outcome=outcome)
    results = [not_evaluated(criterion, "the agent phase ended") for criterion in criteria]
    graded = build_grade(
        criteria=criteria,
        results=results,
        execution=executed,
        grader=Grader(where="host", trigger=trigger, workspace="path"),
        graded_at=T0,
    )
    return Replicate(entry, executed, None, (graded,))


@pytest.mark.parametrize("outcome", [Outcome.TIMEOUT, Outcome.CRASHED, Outcome.TOKEN_BUDGET])
def test_a_graded_row_with_no_measured_score_reads_as_the_baseline_s_zero(outcome: Outcome) -> None:
    """0.12.7 wrote 0.0 for a crash, a timeout or a budget stop; the record keeps Unmeasured."""
    replicate = graded_after(outcome)
    assert replicate.last_grade is not None
    assert isinstance(replicate.last_grade.weighted_score, Unmeasured)
    assert task_json_view(replicate)["weighted_score"] == 0.0


def test_a_timed_out_row_with_a_measured_score_keeps_it() -> None:
    timed_out = graded_after(Outcome.TIMEOUT).last_grade
    assert timed_out is not None
    measured = timed_out.model_copy(update={"weighted_score": Measured(value=0.4)})
    view = task_json_view(Replicate(task_plan(), execution(outcome=Outcome.TIMEOUT), None, (measured,)))
    assert view["weighted_score"] == 0.4


@pytest.mark.parametrize(
    "replicate",
    [
        graded_after(Outcome.TIMEOUT, trigger="migrate"),
        Replicate(task_plan(), execution(outcome=Outcome.CRASHED, error=ExecutionError(message="x")), None, ()),
        Replicate(task_plan(), execution(outcome=Outcome.TIMEOUT), None, ()),
        graded_after(Outcome.ENDED_BEFORE_FIRST_TURN),
    ],
    ids=[
        "a migrated grade keeps its old null",
        "a migrated crash with no grade",
        "a migrated timeout with no error and no grade",
        "an ungraded row",
    ],
)
def test_a_row_the_baseline_did_not_score_keeps_no_weighted_score(replicate: Replicate) -> None:
    assert task_json_view(replicate)["weighted_score"] is None


def test_a_crash_with_no_grade_reads_as_the_baseline_s_zero() -> None:
    crashed = execution(outcome=Outcome.CRASHED, error=execution_error(outcome=Outcome.CRASHED, message="x"))
    assert task_json_view(Replicate(task_plan(), crashed, None, ()))["weighted_score"] == 0.0


def test_a_not_evaluated_criterion_keeps_no_score() -> None:
    skipped = _judge_error().model_copy(update={"status": "not_evaluated", "error": None})
    view = task_json_view(Replicate(task_plan(), execution(), None, (grade(criteria=[skipped]),)))
    assert view["success_criteria_results"][0]["score"] is None


def test_the_harness_version_is_the_cli_found_in_the_environment() -> None:
    versions = Versions(harness_cli="2.1.280 (Claude Code)")
    record = execution(environment=EnvironmentInfo(kind="local", isolation="none", versions=versions))
    assert (
        task_json_view(Replicate(task_plan(), record, None, ()))["environment_info"]["harness_version"]
        == "2.1.280 (Claude Code)"
    )


@pytest.mark.parametrize("declared", [{"flow-sdk": "6.87.1"}, None], ids=["declared", "none"])
def test_the_image_versions_reach_the_environment_info_when_the_image_declares_them(
    declared: dict[str, str] | None,
) -> None:
    def info(image_versions: dict[str, str] | None) -> dict[str, Any]:
        versions = Versions(harness_cli="2.1.0", image_versions=image_versions)
        record = execution(environment=EnvironmentInfo(kind="docker", isolation="container", versions=versions))
        return task_json_view(Replicate(task_plan(), record, None, ()))["environment_info"]

    expected = info(None) | ({"image_versions": declared, "tool_plugins": declared} if declared is not None else {})
    assert info(declared) == expected
    assert ("image_versions" in info(None)) is False


def _append_contract() -> HarnessContract:
    return HarnessContract(
        system_prompt=Enforcement.ENFORCED,
        system_prompt_semantics="append",
        plugin_skills=Enforcement.UNSUPPORTED,
        permission_mode=Enforcement.UNSUPPORTED,
        allowed_tools=Enforcement.UNSUPPORTED,
        disallowed_tools=Enforcement.UNSUPPORTED,
        cooperative_stop=True,
        usage_granularity=UsageGranularity.STEP,
        timing_basis=TimingBasis.TURN_CLOCK,
    )


def test_the_system_prompt_semantics_fall_back_to_the_contract_then_unknown() -> None:
    contract = _append_contract()
    promised = execution(harness=HarnessInfo(kind="x", contract=contract))
    assert (
        task_json_view(Replicate(task_plan(), promised, None, ()))["environment_info"]["system_prompt_semantics"]
        == "append"
    )
    replaced = execution(
        harness=HarnessInfo(kind="x", contract=contract, applied=Applied(system_prompt_semantics="replace"))
    )
    assert (
        task_json_view(Replicate(task_plan(), replaced, None, ()))["environment_info"]["system_prompt_semantics"]
        == "replace"
    )
    assert (
        task_json_view(Replicate(task_plan(), execution(), None, ()))["environment_info"]["system_prompt_semantics"]
        == "unknown"
    )


def _claude_plan(**agent: object) -> Any:
    task = TaskDefinition.model_validate(
        {
            "task_id": "t",
            "description": "d",
            "initial_prompt": "go",
            "agent": {"type": "claude-code", **agent},
            "success_criteria": [{"type": "file_exists", "description": "c", "path": "a.py"}],
        }
    )
    return task_plan(task=task, load_error=None)


def test_a_plan_that_replaces_the_system_prompt_projects_replace() -> None:
    """The run asked for ``replace`` in ``plan.json``; no CLI line reads it back."""
    promised = execution(harness=HarnessInfo(kind="claude-code", contract=_append_contract()))
    replaced = _claude_plan(system_prompt="Grade.", system_prompt_mode="replace")
    appended = _claude_plan(system_prompt="Be brief.")
    semantics = [
        task_json_view(Replicate(plan, promised, None, ()))["environment_info"]["system_prompt_semantics"]
        for plan in (replaced, appended, task_plan())
    ]
    assert semantics == ["replace", "append", "append"]


@pytest.mark.parametrize(
    "agent",
    [
        {},
        {"system_prompt": "Be brief."},
        {"system_prompt": "Grade.", "system_prompt_mode": "replace"},
        {"system_prompt": "Be brief.", "system_prompt_mode": "append"},
    ],
)
def test_the_view_s_replace_rule_is_the_launch_s(agent: dict[str, object]) -> None:
    """The view cannot import the plugin, so it repeats the launch's rule; this ties the two."""
    plan = _claude_plan(**agent)
    promised = execution(harness=HarnessInfo(kind="claude-code", contract=_append_contract()))
    projected = task_json_view(Replicate(plan, promised, None, ()))["environment_info"]["system_prompt_semantics"]
    assert plan.task is not None
    on_the_wire = system_prompt(plan.task.agent)
    assert projected == ("replace" if isinstance(on_the_wire, str) else "append")


def _turn(**fields: object) -> dict[str, object]:
    [iteration] = task_json_view(Replicate(task_plan(), execution(), trajectory(turns=[turn_entry(**fields)]), ()))[
        "iterations"
    ]
    return iteration


def test_a_timed_out_turn_was_a_crash_to_the_baseline() -> None:
    iteration = _turn(outcome=Outcome.TIMEOUT, error="Agent turn timed out after 45s")
    assert (iteration["crashed"], iteration["crash_reason"]) == (True, "Agent turn timed out after 45s")


def test_a_stop_the_run_asked_for_is_no_crash() -> None:
    iteration = _turn(
        outcome=Outcome.TOOL_CALL_CAP, hit_tool_call_cap=True, error="the harness reported an error result"
    )
    assert (iteration["crashed"], iteration["crash_reason"]) == (False, None)


@pytest.mark.parametrize(
    ("fields", "tool_calls", "max_turns"),
    [
        ({"outcome": Outcome.TOOL_CALL_CAP, "hit_tool_call_cap": True}, True, False),
        ({"outcome": Outcome.MODEL_TURN_CAP}, False, True),
        ({"outcome": Outcome.COMPLETED, "hit_tool_call_cap": True}, True, False),
    ],
    ids=["tool-call-cap", "model-turn-cap", "a-cap-latched-on-the-last-line"],
)
def test_each_cap_sets_its_own_turn_flag(fields: dict[str, object], tool_calls: bool, max_turns: bool) -> None:
    """A cap the monitor latched on the line that ended the attempt leaves it COMPLETED; the flag still says so."""
    iteration = _turn(**fields)
    assert (iteration["tool_calls_exhausted"], iteration["max_turns_exhausted"]) == (tool_calls, max_turns)


def test_a_harness_s_own_stop_text_sets_no_cap_flag() -> None:
    iteration = _turn(outcome=Outcome.COMPLETED, stop_reason="end_turn")
    assert (iteration["tool_calls_exhausted"], iteration["max_turns_exhausted"]) == (False, False)


def test_the_skills_the_plan_staged_are_in_the_environment_info() -> None:
    staged = task_plan(staged_plugins=StagedPlugins(sources=["/p"], skills_offered=["probe-skill"]))
    assert task_json_view(Replicate(staged, execution(), None, ()))["environment_info"]["skills_offered"] == [
        "probe-skill"
    ]
    assert "skills_offered" not in task_json_view(Replicate(task_plan(), execution(), None, ()))["environment_info"]


def test_the_model_used_falls_back_to_the_requested_model() -> None:
    """Only some harnesses report the model they applied; 0.12.7 writes the config's model."""
    requested = execution(harness=HarnessInfo(kind="x", requested=Requested(model="azure/gpt-5.6-luna")))
    assert task_json_view(Replicate(task_plan(), requested, None, ()))["model_used"] == "azure/gpt-5.6-luna"
    applied = execution(
        harness=HarnessInfo(kind="x", requested=Requested(model="haiku"), applied=Applied(model="haiku-4-5"))
    )
    assert task_json_view(Replicate(task_plan(), applied, None, ()))["model_used"] == "haiku-4-5"


@pytest.mark.parametrize(
    ("outcome", "flag", "other"),
    [
        (Outcome.MODEL_TURN_CAP, "max_turns_exhausted", "tool_calls_exhausted"),
        (Outcome.TOOL_CALL_CAP, "tool_calls_exhausted", "max_turns_exhausted"),
    ],
)
def test_a_run_ended_by_a_cap_flags_its_last_turn(outcome: Outcome, flag: str, other: str) -> None:
    """The runner keeps the cap on the execution; the view flags the turn it stopped, under its key."""
    turns = trajectory(
        turns=[turn_entry(turn=1, outcome=Outcome.COMPLETED), turn_entry(turn=2, outcome=Outcome.COMPLETED)]
    )
    iterations = task_json_view(Replicate(task_plan(), execution(outcome=outcome), turns, ()))["iterations"]
    assert [iteration[flag] for iteration in iterations] == [False, True]
    assert [iteration[other] for iteration in iterations] == [False, False]


@pytest.mark.parametrize(("stop_reason", "expected"), [("agent_crashed", "error"), ("stop_token", "stop_token")])
def test_the_simulation_block_keeps_the_baseline_s_stop_reasons(stop_reason: DialogStopReason, expected: str) -> None:
    """0.12.7 records a crashed dialog turn as ``error`` (arch#dialog)."""
    dialog = DialogInfo(n_trials=1, trial_index=0, total_turns=1, stop_reason=stop_reason)
    view = task_json_view(Replicate(task_plan(), execution(dialog=dialog), None, ()))
    assert view["simulation"]["stop_reason"] == expected


def test_legacy_versions_gives_the_version_keys_the_packages_and_the_tool_plugins() -> None:
    versions = Versions(
        coder_eval="1.0.0",
        git_commit="abc",
        skills_git_commit=None,
        packages={"uv": "0.8"},
        tool_plugins={"maestro-tool": "1.0"},
    )
    assert legacy_versions(versions) == {
        "coder_eval": "1.0.0",
        "git_commit": "abc",
        "uv": "0.8",
        "tool_plugins": {"maestro-tool": "1.0"},
    }


def test_legacy_versions_of_nothing_measured_is_empty() -> None:
    assert legacy_versions(Versions()) == {}


def test_legacy_versions_gives_back_an_old_environment_info() -> None:
    """The round trip through the migration: every version, package and tool plugin comes back."""
    old = json.loads(OLD_RUN_JSON.read_text(encoding="utf-8"))["environment_info"]
    back = legacy_versions(legacy_execution._environment({}, environment=old).versions)
    expected = {key: old[key] for key in (*VERSION_KEYS, *PACKAGE_KEYS, "tool_plugins") if key in old}
    assert expected, "the fixture carries the keys this test is about"
    assert {key: back[key] for key in expected} == expected


def test_legacy_versions_splits_the_cli_out_of_the_tool_plugins() -> None:
    versions = Versions(tool_plugins={"cli": "1.2.0", "maestro-tool": "1.0"})
    projected = legacy_versions(versions)
    assert projected["cli_version"] == "1.2.0"
    assert projected["tool_plugins"] == {"maestro-tool": "1.0"}


def test_a_migrated_cli_version_wins_over_the_tool_plugins_entry() -> None:
    versions = Versions(packages={"cli_version": "2.0"}, tool_plugins={"cli": "1.2.0", "maestro-tool": "1.0"})
    assert legacy_versions(versions)["cli_version"] == "2.0"


def test_no_measured_cli_writes_no_cli_version() -> None:
    assert "cli_version" not in legacy_versions(Versions(tool_plugins={"maestro-tool": "1.0"}))


def test_an_unmeasured_success_rate_projects_the_baselines_zero() -> None:
    """``task.json`` keeps the 0.12.7 ``0.0`` where the view holds ``None`` (arch#records)."""
    view = task_json_view(Replicate(task_plan(), execution(), trajectory(), (grade(),)))
    assert view["command_stats"]["success_rate"] == 0.0


def test_the_old_usage_keys_round_trip() -> None:
    """What ``usage_view`` writes under the old keys, ``usage_of`` reads back, bucket by bucket."""
    usage = Usage(uncached_input=11, output=13, cache_creation=17, cache_read=19)
    assert legacy_execution.usage_of(usage_view(usage, None)).billed() == usage.billed()


def test_a_native_dialog_turn_records_the_simulator_utterance_as_its_user_input() -> None:
    """Bug 6: the turn-2 prompt is the simulator's utterance, the step the dialog driver filed."""
    steps = [
        opening_user_step(1, 1, message="opener"),
        agent_step(2, 1),
        opening_user_step(2, 1, message="simulated reply", user=UserStepExtension(turn=2, simulator=SimulatorInfo())),
        agent_step(4, 2),
    ]
    steps = [step.model_copy(update={"step_id": index}) for index, step in enumerate(steps, 1)]
    turns = [turn_entry(1, final_reply="r1"), turn_entry(2, final_reply="r2")]
    view = task_json_view(Replicate(task_plan(), execution(), trajectory(steps, turns=turns), ()))
    assert [iteration["user_input"] for iteration in view["iterations"]] == ["opener", "simulated reply"]


def test_a_simulated_user_message_projects_simulator_failed_false() -> None:
    """A failed simulator call writes no user step, so every projected one says false, as 0.12.7 writes."""
    steps = [
        opening_user_step(1, 1, message="opener"),
        agent_step(2, 1),
        opening_user_step(2, 1, message="simulated reply", user=UserStepExtension(turn=2, simulator=SimulatorInfo())),
        agent_step(4, 2),
    ]
    steps = [step.model_copy(update={"step_id": index}) for index, step in enumerate(steps, 1)]
    turns = [turn_entry(1, final_reply="r1"), turn_entry(2, final_reply="r2")]
    view = task_json_view(Replicate(task_plan(), execution(), trajectory(steps, turns=turns), ()))
    users = [m for iteration in view["iterations"] for m in iteration["messages"] if m["role"] == "user"]
    assert users
    assert {m["simulator_failed"] for m in users} == {False}


@pytest.mark.parametrize("latency", [1800.5, 0.0, None])
def test_an_agent_message_projects_its_first_output_latency(latency: float | None) -> None:
    """The key is always there, so a reader can tell an unmeasured value from an older file."""
    steps = [agent_step(1, 1, started_at=T0, first_output_latency_ms=latency)]
    view = task_json_view(Replicate(task_plan(), execution(), trajectory(steps), (grade(),)))
    assert view["iterations"][0]["messages"][0]["first_output_latency_ms"] == latency


def test_only_an_agent_message_has_the_first_output_latency_key() -> None:
    steps = [user_step(1, 1, simulator=SimulatorInfo(model="sim")), agent_step(2, 1, started_at=T0)]
    turns = [
        turn_entry(
            reconciliation=Reconciliation(uncached_input=1, output=1, cache_creation=0, cache_read=0, note="billed")
        )
    ]
    view = task_json_view(Replicate(task_plan(), execution(), trajectory(steps, turns=turns), (grade(),)))
    messages = view["iterations"][0]["messages"]
    assert [(m["role"], "first_output_latency_ms" in m) for m in messages] == [
        ("user", False),
        ("assistant", True),
        ("reconciliation", False),
    ]
