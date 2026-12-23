"""The two live verdicts as fact scripts, and the armed set a task builds.

Each case builds its trajectory with `trajectory_of` and asserts one `decide`. A non-live
criterion registers no verdict.
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from coder_eval.grading.checkers import Evidence
from coder_eval.grading.live import CommandExecutedVerdict, SkillTriggeredVerdict
from coder_eval.grading.live_cases import ToolCallSpec, trajectory_of
from coder_eval.grading.registry import armed_verdicts, criteria, live_verdicts
from coder_eval.grading.trajectory import engaged_skill_names
from coder_eval.harness.registry import load_harnesses
from coder_eval.resolve.load import load_task
from coder_eval.schema.inputs.criteria import CommandExecutedCriterion, FileExistsCriterion, SkillTriggeredCriterion
from coder_eval.schema.inputs.criteria.base import LiveSuccessCriterion, StopEarlyPolicy
from coder_eval.schema.inputs.task import TaskDefinition
from coder_eval.schema.records.extension import ObservationStatus
from coder_eval.schema.records.views import tool_calls
from tests.corpus import own_task_files


REPO = Path(__file__).resolve().parents[3]


def call(tool: str, parameters: dict[str, Any], status: ObservationStatus | None = "success") -> ToolCallSpec:
    return ToolCallSpec(tool=tool, parameters=parameters, status=status)


def bash(command: str, status: ObservationStatus | None = "success") -> ToolCallSpec:
    return call("Bash", {"command": command}, status)


def skill_criterion(skill_name: str, expected_skill: str, **overrides: Any) -> SkillTriggeredCriterion:
    return SkillTriggeredCriterion(
        description=f"{skill_name} activation", skill_name=skill_name, expected_skill=expected_skill, **overrides
    )


def command_criterion(
    *, min_count: int = 1, max_count: int | None = None, pattern: str | None = "curl", **overrides: Any
) -> CommandExecutedCriterion:
    return CommandExecutedCriterion(
        description="ran it",
        tool_name="Bash",
        command_pattern=pattern,
        min_count=min_count,
        max_count=max_count,
        **overrides,
    )


def engaged(tool: str, parameters: dict[str, Any]) -> set[str]:
    (view,) = tool_calls(trajectory_of([call(tool, parameters)]))
    return engaged_skill_names(view)


class TestEngagedSkillNames:
    def test_claude_skill_tool_namespaced(self) -> None:
        assert engaged("Skill", {"skill": "plugin:date-teller"}) == {"date-teller"}

    def test_bare_skill_param(self) -> None:
        assert engaged("Skill", {"skill": "date-teller"}) == {"date-teller"}

    def test_file_read_path_segment(self) -> None:
        assert engaged("Read", {"file_path": "/repo/skills/date-teller/SKILL.md"}) == {"date-teller"}

    def test_windows_file_read_path_segment(self) -> None:
        assert engaged("Read", {"file_path": r"C:\repo\skills\date-teller\SKILL.md"}) == {"date-teller"}

    def test_json_escaped_windows_path_segment(self) -> None:
        assert engaged("Bash", {"command": r"type C:\\repo\\skills\\date-teller\\SKILL.md"}) == {"date-teller"}

    def test_bash_command_path_segment(self) -> None:
        assert engaged("Bash", {"command": "cat skills/foo/refs.md"}) == {"foo"}

    def test_no_engagement(self) -> None:
        assert engaged("Bash", {"command": "echo hi"}) == set()


class TestSkillTriggeredLiveVerdict:
    def test_undecided_before_any_engagement(self) -> None:
        verdict = SkillTriggeredVerdict(skill_criterion("date-teller", "date-teller"))
        assert verdict.decide(trajectory_of([bash("ls")])) == "undecided"

    def test_pass_when_expected_skill_engaged(self) -> None:
        verdict = SkillTriggeredVerdict(skill_criterion("date-teller", "date-teller"))
        assert verdict.decide(trajectory_of([call("Skill", {"skill": "plugin:date-teller"})])) == "pass"

    def test_positive_undecided_when_only_wrong_skill_engaged(self) -> None:
        """Any-engagement: the expected skill may still load later, so the run keeps going."""
        verdict = SkillTriggeredVerdict(skill_criterion("date-teller", "date-teller"))
        assert verdict.decide(trajectory_of([call("Skill", {"skill": "other-skill"})])) == "undecided"

    def test_distractor_fails_when_its_skill_engaged(self) -> None:
        verdict = SkillTriggeredVerdict(skill_criterion("weather-teller", "date-teller"))
        assert verdict.decide(trajectory_of([call("Skill", {"skill": "weather-teller"})])) == "fail"

    def test_negative_row_target_engaged_is_fail(self) -> None:
        verdict = SkillTriggeredVerdict(skill_criterion("date-teller", ""))
        assert verdict.decide(trajectory_of([call("Skill", {"skill": "date-teller"})])) == "fail"

    def test_negative_undecided_when_other_engaged(self) -> None:
        verdict = SkillTriggeredVerdict(skill_criterion("date-teller", ""))
        assert verdict.decide(trajectory_of([call("Skill", {"skill": "unrelated"})])) == "undecided"

    def test_expected_skill_engaged_after_wrong_is_pass(self) -> None:
        verdict = SkillTriggeredVerdict(skill_criterion("date-teller", "date-teller"))
        calls = [call("Skill", {"skill": "wrong"}), call("Skill", {"skill": "date-teller"})]
        assert verdict.decide(trajectory_of(calls)) == "pass"

    def test_is_live_success_criterion(self) -> None:
        assert isinstance(skill_criterion("date-teller", "date-teller"), LiveSuccessCriterion)

    def test_decidable_narrows_per_instance(self) -> None:
        assert skill_criterion("date-teller", "date-teller").live_decidable_polarities() == frozenset({"pass"})
        assert skill_criterion("weather-teller", "date-teller").live_decidable_polarities() == frozenset({"fail"})
        assert skill_criterion("date-teller", "").live_decidable_polarities() == frozenset({"fail"})

    def test_a_refused_skill_call_is_undecided(self) -> None:
        verdict = SkillTriggeredVerdict(skill_criterion("date-teller", "date-teller"))
        calls = [call("Skill", {"skill": "date-teller"}, "permission_denied")]
        assert verdict.decide(trajectory_of(calls)) == "undecided"

    def test_a_failed_skill_call_passes(self) -> None:
        verdict = SkillTriggeredVerdict(skill_criterion("date-teller", "date-teller"))
        assert verdict.decide(trajectory_of([call("Skill", {"skill": "date-teller"}, "error")])) == "pass"

    def test_an_unknown_skill_call_passes(self) -> None:
        verdict = SkillTriggeredVerdict(skill_criterion("date-teller", "date-teller"))
        assert verdict.decide(trajectory_of([call("Skill", {"skill": "date-teller"}, "unknown")])) == "pass"

    def test_a_skill_call_with_no_observation_passes(self) -> None:
        verdict = SkillTriggeredVerdict(skill_criterion("date-teller", "date-teller"))
        assert verdict.decide(trajectory_of([call("Skill", {"skill": "date-teller"}, None)])) == "pass"

    def test_a_sub_agents_engagement_counts(self) -> None:
        """Engagement is any-thread: a skill a sub-agent read is still engaged (the checker agrees)."""
        verdict = SkillTriggeredVerdict(skill_criterion("date-teller", "date-teller"))
        calls = [ToolCallSpec(tool="Skill", parameters={"skill": "date-teller"}, thread_id="sub-1")]
        assert verdict.decide(trajectory_of(calls)) == "pass"


class TestCommandExecutedLiveVerdict:
    def test_undecided_below_min(self) -> None:
        assert (
            CommandExecutedVerdict(command_criterion(min_count=2)).decide(trajectory_of([bash("curl x")]))
            == "undecided"
        )

    def test_pass_at_min_when_no_upper_bound(self) -> None:
        assert CommandExecutedVerdict(command_criterion(min_count=1)).decide(trajectory_of([bash("curl x")])) == "pass"

    def test_must_not_run_first_match_is_fail(self) -> None:
        verdict = CommandExecutedVerdict(command_criterion(min_count=0, max_count=0, pattern="rm "))
        assert verdict.decide(trajectory_of([bash("rm -rf /")])) == "fail"

    def test_must_not_run_no_match_is_undecided(self) -> None:
        verdict = CommandExecutedVerdict(command_criterion(min_count=0, max_count=0, pattern="rm "))
        assert verdict.decide(trajectory_of([bash("ls")])) == "undecided"

    def test_range_never_live_passes(self) -> None:
        verdict = CommandExecutedVerdict(command_criterion(min_count=2, max_count=3, pattern="x"))
        assert verdict.decide(trajectory_of([bash("x"), bash("x")])) == "undecided"

    def test_range_over_max_is_fail(self) -> None:
        verdict = CommandExecutedVerdict(command_criterion(min_count=1, max_count=2, pattern="x"))
        assert verdict.decide(trajectory_of([bash("x"), bash("x"), bash("x")])) == "fail"

    def test_zero_min_no_max_is_undecided(self) -> None:
        verdict = CommandExecutedVerdict(command_criterion(min_count=0, max_count=None))
        assert verdict.decide(trajectory_of([bash("ls")])) == "undecided"

    async def test_matching_shared_with_the_checker(self, evidence: Evidence) -> None:
        """The live count and the final score read one matcher: the same trajectory passes both."""
        criterion = command_criterion(min_count=1)
        trajectory = trajectory_of([bash("curl a"), bash("wget b"), bash("curl c")])
        assert CommandExecutedVerdict(criterion).decide(trajectory) == "pass"
        final = await criteria()["command_executed"].checker.check(criterion, replace(evidence, trajectory=trajectory))
        assert final.score is not None
        assert getattr(final.score, "value", None) == 1.0

    def test_a_sub_agents_call_counts(self) -> None:
        """The live verdict reads every thread, as the checker does."""
        verdict = CommandExecutedVerdict(command_criterion(min_count=1))
        calls = [ToolCallSpec(tool="Bash", parameters={"command": "curl x"}, thread_id="sub-1")]
        assert verdict.decide(trajectory_of(calls)) == "pass"

    def test_a_still_open_call_is_issued_but_not_successful(self) -> None:
        unbounded = CommandExecutedVerdict(command_criterion(min_count=1))
        strict = CommandExecutedVerdict(command_criterion(min_count=1, require_success=True))
        trajectory = trajectory_of([bash("curl x", status=None)])
        assert unbounded.decide(trajectory) == "pass"
        assert strict.decide(trajectory) == "undecided"

    def test_is_live_success_criterion(self) -> None:
        assert isinstance(command_criterion(min_count=1), LiveSuccessCriterion)

    def test_decidable_pass_only_when_no_upper_bound(self) -> None:
        assert command_criterion(min_count=1, max_count=None).live_decidable_polarities() == frozenset({"pass"})

    def test_decidable_fail_only_when_upper_bound_set(self) -> None:
        assert command_criterion(min_count=1, max_count=3).live_decidable_polarities() == frozenset({"fail"})

    def test_decidable_fail_for_must_not_run(self) -> None:
        assert command_criterion(min_count=0, max_count=0).live_decidable_polarities() == frozenset({"fail"})

    def test_decidable_empty_for_zero_min_no_max(self) -> None:
        assert command_criterion(min_count=0, max_count=None).live_decidable_polarities() == frozenset()

    @pytest.mark.parametrize(("min_count", "max_count"), [(1, None), (1, 3), (0, 0), (0, None)])
    def test_decidable_is_subset_of_type_universe(self, min_count: int, max_count: int | None) -> None:
        polarities = command_criterion(min_count=min_count, max_count=max_count).live_decidable_polarities()
        assert polarities <= frozenset({"pass", "fail"})


class TestNonLiveCriteria:
    def test_an_unobservable_criterion_is_not_a_live_success_criterion(self) -> None:
        assert not isinstance(FileExistsCriterion(path="x.txt", description="x"), LiveSuccessCriterion)

    def test_an_unobservable_type_registers_no_verdict(self) -> None:
        assert "file_exists" not in live_verdicts()
        assert set(live_verdicts()) == {"command_executed", "skill_triggered"}

    def test_skill_triggered_decidable_is_subset_of_type_universe(self) -> None:
        for criterion in (skill_criterion("s", "s"), skill_criterion("s", "other"), skill_criterion("s", "")):
            assert criterion.live_decidable_polarities() <= frozenset({"pass", "fail"})


STOP_ON_PASS = StopEarlyPolicy.model_validate({"on_pass": "stop"})


def task_with(*criteria_: Any, stop_early: bool | None = None) -> TaskDefinition:
    return TaskDefinition.model_validate(
        {
            "task_id": "armed",
            "description": "d",
            "initial_prompt": "go",
            "success_criteria": [c.model_dump() if hasattr(c, "model_dump") else c for c in criteria_],
            "run_limits": {"stop_early": stop_early, "max_tool_calls": 20},
        }
    )


class TestArmedVerdicts:
    def test_an_unarmed_task_has_an_empty_set(self) -> None:
        assert armed_verdicts(task_with(skill_criterion("s", "s"))) == []

    def test_one_verdict_per_armed_criterion_in_declaration_order(self) -> None:
        armed = armed_verdicts(
            task_with(
                command_criterion(min_count=1, require_success=True, stop_early=StopEarlyPolicy()),
                skill_criterion("s", "s"),
                skill_criterion("t", "t", stop_early=STOP_ON_PASS),
            )
        )
        assert [type(verdict) for verdict in armed] == [CommandExecutedVerdict, SkillTriggeredVerdict]
        assert armed[1].criterion.description == "t activation"

    def test_the_kill_switch_empties_the_set(self) -> None:
        task = task_with(
            command_criterion(min_count=1, require_success=True, stop_early=StopEarlyPolicy()), stop_early=False
        )
        assert armed_verdicts(task) == []

    def test_an_inert_distractor_still_gets_its_verdict(self) -> None:
        """A `stop_early: {on_pass: stop}` on a fail-only instance is inert; the monitor says so, not this."""
        task = task_with(skill_criterion("wrong", "right", stop_early=STOP_ON_PASS))
        assert len(armed_verdicts(task)) == 1


def corpus_tasks() -> list[Path]:
    return [path for path in own_task_files() if "samples" not in path.parts]


@pytest.mark.parametrize("path", corpus_tasks(), ids=lambda path: path.stem)
def test_the_armed_set_is_non_empty_exactly_when_the_task_arms_early_stop(path: Path) -> None:
    load_harnesses()
    loaded = load_task(path, environ={})
    if loaded.task is None:
        pytest.skip(f"{path.name} is a dataset without a task")
    assert bool(armed_verdicts(loaded.task)) == loaded.task.arms_early_stop
