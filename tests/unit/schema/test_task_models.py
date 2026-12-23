"""``TaskDefinition`` and the blocks it owns: prompts, the none-agent rule, tags, references."""

from __future__ import annotations

from typing import Any

import pytest
from pydantic import ValidationError

from coder_eval.schema.inputs.enums import ApiBackend
from coder_eval.schema.inputs.task import (
    NORMALIZED_CRITERION_ALIASES,
    REMOVED_CRITERION_TYPES,
    CheckerContext,
    PostRunCommand,
    PreRunCommand,
    ReferenceSource,
    ResolvedTask,
    TaskDefinition,
)


def task(**fields: Any) -> TaskDefinition:
    base: dict[str, Any] = {
        "task_id": "t",
        "description": "d",
        "initial_prompt": "do the thing",
        "success_criteria": [{"type": "file_exists", "description": "c", "path": "a.py"}],
    }
    return TaskDefinition.model_validate({**base, **fields})


def resolved(**fields: Any) -> ResolvedTask:
    """The task after all five layers, where the prompt rule and the none-agent rule run."""
    return ResolvedTask.model_validate(task(**fields).model_dump(exclude_unset=True))


def test_a_minimal_task_validates() -> None:
    assert task().task_id == "t"


def test_an_unknown_top_level_key_is_rejected_by_name() -> None:
    """An unknown key is named and refused, never dropped."""
    with pytest.raises(ValidationError, match="max_iterations"):
        task(max_iterations=3)


def test_the_initial_prompt_file_key_is_refused_with_its_fix() -> None:
    with pytest.raises(
        ValidationError,
        match="initial_prompt_file is not a field; paste the file's text into initial_prompt",
    ):
        task(initial_prompt=None, initial_prompt_file="prompts/p.md")


def test_the_prompt_rule_names_only_the_inline_key() -> None:
    with pytest.raises(ValidationError, match="'initial_prompt' must be provided") as raised:
        resolved(initial_prompt=None)
    assert "initial_prompt_file" not in str(raised.value)


def test_a_task_needs_a_prompt_unless_it_is_agentless() -> None:
    with pytest.raises(ValidationError):
        resolved(initial_prompt=None)


def test_a_task_file_without_a_prompt_validates() -> None:
    """An experiment layer may supply the prompt, so the rule runs on the resolved task only."""
    assert task(initial_prompt=None).initial_prompt is None


def test_a_simulated_task_needs_no_prompt_because_the_simulator_opens() -> None:
    built = task(initial_prompt=None, simulation={"enabled": True, "persona": "a tester", "goal": "ship it"})
    assert built.initial_prompt is None
    assert built.simulation is not None


@pytest.mark.parametrize(("simulation", "simulated"), [(None, False), (False, False), (True, True)])
def test_simulated_is_true_only_when_enabled(simulation: bool | None, simulated: bool) -> None:
    block = None if simulation is None else {"enabled": simulation, "persona": "a tester", "goal": "ship it"}
    assert task(simulation=block).simulated is simulated


SCRIPT = {"enabled": True, "turns": ["first", "second"]}


def test_a_scripted_task_needs_no_prompt_because_turns_open_it() -> None:
    built = resolved(initial_prompt=None, simulation=SCRIPT)
    assert built.initial_prompt is None
    assert built.needs_prompt is False


def test_a_prompt_beside_a_script_is_refused() -> None:
    with pytest.raises(ValidationError, match=r"turns\[0\] is the first prompt"):
        task(simulation=SCRIPT)


def test_a_disabled_simulation_leaves_the_prompt_required() -> None:
    with pytest.raises(ValidationError, match="initial_prompt"):
        resolved(initial_prompt=None, simulation={"enabled": False, "persona": "a tester", "goal": "ship it"})


def test_the_none_agent_needs_no_prompt() -> None:
    built = task(initial_prompt=None, agent={"type": "none"})
    assert built.is_none_agent is True


def test_the_none_agent_rejects_a_prompt() -> None:
    with pytest.raises(ValidationError):
        resolved(agent={"type": "none"})


def test_a_task_without_an_agent_block_is_not_the_none_agent() -> None:
    assert task().is_none_agent is False


def test_a_typed_agent_is_not_the_none_agent() -> None:
    assert task(agent={"type": "codex"}).is_none_agent is False


def test_the_agentless_branch_reads_the_config_class_not_the_kind_name() -> None:
    """`is_none_agent` is a type question, so a kind that lies about its name cannot flip it."""
    built = task(initial_prompt=None, agent={"type": "none"})
    assert built.agent is not None
    assert type(built.agent).agentless is True
    assert type(task(agent={"type": "codex"}).agent).agentless is False


def test_an_agent_block_without_a_kind_is_not_the_none_agent() -> None:
    """A layer-1 config that no later layer typed resolves to a bare BaseAgentConfig."""
    assert task(agent={"model": "m"}).is_none_agent is False


@pytest.mark.parametrize("removed", sorted(REMOVED_CRITERION_TYPES))
def test_a_removed_criterion_type_carries_its_migration_hint(removed: str) -> None:
    with pytest.raises(ValidationError) as caught:
        task(success_criteria=[{"type": removed, "description": "c"}])
    assert REMOVED_CRITERION_TYPES[removed] in str(caught.value)


def test_command_not_executed_normalises_to_a_zero_count_command_executed() -> None:
    built = task(success_criteria=[{"type": "command_not_executed", "description": "c", "command_pattern": "rm"}])
    criterion = built.success_criteria[0]
    assert criterion.type == "command_executed"
    assert (criterion.min_count, criterion.max_count) == (0, 0)


def test_the_alias_table_states_the_overlay_it_applies() -> None:
    assert NORMALIZED_CRITERION_ALIASES["command_not_executed"] == {
        "type": "command_executed",
        "min_count": 0,
        "max_count": 0,
    }


def test_the_alias_overlay_overrides_what_the_task_supplied() -> None:
    built = task(
        success_criteria=[{"type": "command_not_executed", "description": "c", "command_pattern": "rm", "min_count": 5}]
    )
    assert built.success_criteria[0].min_count == 0


def test_a_reference_consumer_without_a_reference_is_rejected() -> None:
    with pytest.raises(ValidationError, match="reference"):
        task(
            success_criteria=[
                {
                    "type": "reference_comparison",
                    "description": "c",
                    "agent_file": "out.txt",
                    "reference_file": "want.txt",
                }
            ]
        )


def test_a_reference_consumer_with_a_reference_is_accepted() -> None:
    built = task(
        reference={"directory": "_reference"},
        success_criteria=[
            {"type": "reference_comparison", "description": "c", "agent_file": "out.txt", "reference_file": "want.txt"}
        ],
    )
    assert built.reference is not None
    assert built.reference.directory == "_reference"


def test_a_reference_source_needs_a_directory() -> None:
    with pytest.raises(ValidationError):
        ReferenceSource()


def test_a_reference_source_rejects_an_unknown_key() -> None:
    with pytest.raises(ValidationError, match="directry"):
        ReferenceSource.model_validate({"directory": "_reference", "directry": "x"})


def test_suite_thresholds_need_a_dataset() -> None:
    criteria = [{"type": "file_exists", "description": "c", "path": "a.py", "suite_thresholds": {"accuracy": 0.8}}]
    with pytest.raises(ValidationError, match="dataset"):
        task(success_criteria=criteria)


def test_suite_thresholds_with_a_dataset_are_accepted() -> None:
    criteria = [{"type": "file_exists", "description": "c", "path": "a.py", "suite_thresholds": {"accuracy": 0.8}}]
    built = task(success_criteria=criteria, dataset={"rows": [{"id": "r1"}]})
    assert built.dataset is not None


@pytest.mark.parametrize("tag", ["", "  ", "a tag with spaces", "smoke\n"])
def test_a_malformed_tag_is_rejected(tag: str) -> None:
    with pytest.raises(ValidationError):
        task(tags=[tag])


def test_well_formed_tags_are_kept() -> None:
    assert task(tags=["smoke", "ci"]).tags == ["smoke", "ci"]


def test_pre_and_post_run_commands_append_across_layers() -> None:
    from coder_eval.schema.inputs.merge_strategy import append_order_of, merge_strategy_of

    assert merge_strategy_of(TaskDefinition.model_fields["pre_run"]) == "append"
    assert merge_strategy_of(TaskDefinition.model_fields["post_run"]) == "append"
    assert append_order_of(TaskDefinition.model_fields["post_run"]) == "reverse"


def test_a_pre_run_command_defaults_to_failing_the_task() -> None:
    assert PreRunCommand(command="true").fail_on_error is True


def test_a_post_run_command_carries_its_command() -> None:
    assert PostRunCommand(command="cleanup.sh").command == "cleanup.sh"


def test_a_checker_context_is_empty_by_default() -> None:
    assert CheckerContext().model_dump(exclude_defaults=True) == {}


def test_a_checker_context_rejects_an_unknown_key() -> None:
    with pytest.raises(ValidationError, match="api_rout"):
        CheckerContext.model_validate({"api_rout": {}})


def test_an_unknown_judge_route_is_refused_at_load() -> None:
    with pytest.raises(ValidationError, match=r"checker_context\.api_route\.route\n  Input should be") as exc:
        task(checker_context={"api_route": {"route": "nope"}})
    assert all(backend.value in str(exc.value) for backend in ApiBackend)


def test_a_task_round_trips_through_a_dump() -> None:
    built = task(
        agent={"type": "pi", "thinking_level": "high"},
        tags=["smoke"],
        run_limits={"max_tool_calls": 5},
    )
    assert TaskDefinition.model_validate(built.model_dump()) == built


class TestEveryRejectionBranchOfATaskDefinition:
    """One case per `raise` these validators own, each asserting a distinctive phrase."""

    def test_judge_params_outside_litellm_are_refused(self) -> None:
        """They reach only the litellm transport, so anywhere else they would be dropped in silence."""
        with pytest.raises(ValidationError, match="require route: litellm"):
            CheckerContext.model_validate({"api_route": {"route": "direct", "params": {"temperature": 0.0}}})

    def test_judge_env_params_outside_litellm_are_refused(self) -> None:
        with pytest.raises(ValidationError, match="require route: litellm"):
            CheckerContext.model_validate({"api_route": {"route": "direct", "env_params": {"k": "NAME"}}})

    @pytest.mark.parametrize("removed", ["code", "file"], ids=["code", "file"])
    def test_the_removed_string_forms_of_a_reference_name_their_replacement(self, removed: str) -> None:
        with pytest.raises(ValidationError, match="a reference is always a DIRECTORY"):
            ReferenceSource.model_validate({removed: "solution.py"})

    def test_a_reference_directory_may_not_be_blank(self) -> None:
        with pytest.raises(ValidationError, match="must be a non-empty path"):
            ReferenceSource.model_validate({"directory": "   "})

    def test_a_none_agent_task_may_not_carry_a_prompt(self) -> None:
        with pytest.raises(ValidationError, match="no agent runs to read it"):
            resolved(agent={"type": "none"}, initial_prompt="do the thing")

    def test_a_none_agent_task_may_not_enable_simulation(self) -> None:
        with pytest.raises(ValidationError, match="no agent for the simulator to talk to"):
            resolved(
                agent={"type": "none"},
                initial_prompt=None,
                simulation={"enabled": True, "persona": "a tester", "goal": "ship it"},
            )

    def test_a_none_agent_task_may_not_use_a_criterion_that_needs_a_trajectory(self) -> None:
        with pytest.raises(ValidationError, match="cannot use criteria that require an agent trajectory"):
            resolved(
                agent={"type": "none"},
                initial_prompt=None,
                success_criteria=[{"type": "command_executed", "description": "c", "command_pattern": "ls"}],
            )

    def test_a_reference_comparison_without_a_reference_block_is_refused(self) -> None:
        with pytest.raises(ValidationError, match="needs a reference to compare against"):
            task(
                success_criteria=[
                    {"type": "reference_comparison", "description": "c", "reference_file": "a.py", "agent_file": "a.py"}
                ]
            )

    def test_a_judge_whose_files_name_the_reference_dir_is_refused(self) -> None:
        with pytest.raises(ValidationError, match=r"files: uses \$REFERENCE_DIR"):
            task(
                success_criteria=[
                    {"type": "llm_judge", "description": "c", "prompt": "p", "files": ["$REFERENCE_DIR/a.py"]}
                ]
            )

    def test_a_json_check_whose_schema_names_the_reference_dir_is_refused(self) -> None:
        with pytest.raises(ValidationError, match=r"json_schema: uses \$REFERENCE_DIR"):
            task(
                success_criteria=[
                    {"type": "json_check", "description": "c", "path": "x.json", "json_schema": "$REFERENCE_DIR/s.json"}
                ]
            )

    def test_a_json_check_whose_schema_names_the_task_dir_needs_no_reference(self) -> None:
        resolved = task(
            success_criteria=[
                {"type": "json_check", "description": "c", "path": "x.json", "json_schema": "$TASK_DIR/s.json"}
            ]
        )
        assert resolved.reference is None

    def test_a_run_command_whose_command_names_the_reference_dir_is_refused(self) -> None:
        with pytest.raises(ValidationError, match=r"command: uses \$REFERENCE_DIR"):
            task(success_criteria=[{"type": "run_command", "description": "c", "command": "diff $REFERENCE_DIR/a.py"}])

    def test_the_brace_form_of_the_token_is_caught_too(self) -> None:
        """``command_uses_token``, not a substring test: ``${REFERENCE_DIR}`` once slipped past."""
        with pytest.raises(ValidationError, match=r"command: uses \$REFERENCE_DIR"):
            task(
                success_criteria=[{"type": "run_command", "description": "c", "command": "diff ${REFERENCE_DIR}/a.py"}]
            )

    def test_a_reference_block_makes_every_consumer_legal(self) -> None:
        resolved = task(
            reference={"directory": "solution"},
            success_criteria=[
                {"type": "reference_comparison", "description": "c", "reference_file": "a.py", "agent_file": "a.py"}
            ],
        )
        assert resolved.reference is not None


def _armed_skill(*, armed: bool) -> dict[str, Any]:
    block = {"stop_early": {"on_pass": "stop"}} if armed else {}
    return {"type": "skill_triggered", "description": "s activation", "skill_name": "s", "expected_skill": "s", **block}


def _armed_task(*criteria: dict[str, Any], stop_early: bool | None = None) -> TaskDefinition:
    return task(success_criteria=list(criteria), run_limits={"stop_early": stop_early, "max_tool_calls": 20})


class TestArmsEarlyStop:
    """`TaskDefinition.arms_early_stop`: the one predicate the resolver, the pipeline and R08 read."""

    def test_no_block_means_unarmed(self) -> None:
        assert _armed_task(_armed_skill(armed=False)).arms_early_stop is False

    def test_one_armed_criterion_arms_the_run(self) -> None:
        assert _armed_task(_armed_skill(armed=True)).arms_early_stop is True

    def test_the_kill_switch_disarms_it(self) -> None:
        assert _armed_task(_armed_skill(armed=True), stop_early=False).arms_early_stop is False

    def test_the_removed_master_arm_does_not_arm_anything(self) -> None:
        """The resolver refuses it, so it can never reach a monitor."""
        assert _armed_task(_armed_skill(armed=False), stop_early=True).arms_early_stop is False


_LLM_JUDGE = {"type": "llm_judge", "description": "j", "prompt": "is it good?"}
_AGENT_JUDGE = {"type": "agent_judge", "description": "j", "prompt": "grade", "agent": {"type": "claude-code"}}
_FILE = {"type": "file_exists", "description": "c", "path": "a.py"}


@pytest.mark.parametrize(
    ("criteria", "expected"),
    [
        ([_FILE], False),
        ([_FILE, {**_LLM_JUDGE, "enabled": False}], False),
        ([_FILE, _LLM_JUDGE], True),
        ([_AGENT_JUDGE], True),
        ([{**_AGENT_JUDGE, "enabled": False}, _LLM_JUDGE], True),
    ],
    ids=["no judge", "a disabled judge", "an llm judge", "an agent judge", "one of two enabled"],
)
def test_has_enabled_judge_counts_only_an_enabled_judge(criteria: list[dict[str, Any]], expected: bool) -> None:
    assert task(success_criteria=criteria).has_enabled_judge is expected
