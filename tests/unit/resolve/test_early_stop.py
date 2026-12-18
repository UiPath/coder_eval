"""The early-stop guardrails, and the order in which an invalid task reports them.

``parse_agent_config`` refuses any kind outside the built-in map, so the ``none`` kind drives the
"harness does not stop cooperatively" guard: its contract declares ``cooperative_stop=False``.
"""

from __future__ import annotations

from typing import Any

import pytest

from coder_eval.resolve.checks import EarlyStopConfigError, validate_early_stop
from coder_eval.resolve.plan import harness_class_of
from coder_eval.schema.inputs.agent_config import parse_agent_config
from coder_eval.schema.inputs.criteria import (
    CommandExecutedCriterion,
    FileExistsCriterion,
    SkillTriggeredCriterion,
)
from coder_eval.schema.inputs.limits import RunLimits
from coder_eval.schema.inputs.sandbox import SandboxConfig
from coder_eval.schema.inputs.simulation import SimulationConfig
from coder_eval.schema.inputs.task import TaskDefinition


def _early_stop(task: TaskDefinition) -> None:
    validate_early_stop(task, harness_cls=harness_class_of(task))


def _block(
    *, stop_on_pass: bool = False, stop_on_fail: bool = False, max_steps_to_decide: int | None = None
) -> dict[str, Any] | None:
    """The authored ``stop_early:`` block, or ``None`` for an unarmed criterion.

    The block's presence is the arming and carries the fail trigger implicitly, so
    ``stop_on_fail`` needs no key of its own — an empty block is a fail-stop.
    """
    if not (stop_on_pass or stop_on_fail or max_steps_to_decide is not None):
        return None
    block: dict[str, Any] = {}
    if stop_on_pass:
        block["on_pass"] = "stop"  # noqa: S105 — a policy value, not a credential
    if max_steps_to_decide is not None:
        block["decide_within"] = max_steps_to_decide
    return block


def _skill_crit(
    skill_name: str,
    expected_skill: str,
    *,
    stop_on_pass: bool = False,
    stop_on_fail: bool = False,
    weight: float = 1.0,
    max_steps_to_decide: int | None = None,
    pass_threshold: float = 0.9,
) -> SkillTriggeredCriterion:
    return SkillTriggeredCriterion(
        type="skill_triggered",
        description=f"{skill_name} activation",
        skill_name=skill_name,
        expected_skill=expected_skill,
        stop_early=_block(
            stop_on_pass=stop_on_pass, stop_on_fail=stop_on_fail, max_steps_to_decide=max_steps_to_decide
        ),  # type: ignore[arg-type]
        weight=weight,
        pass_threshold=pass_threshold,
    )


def _cmd_crit(
    *,
    min_count: int = 1,
    max_count: int | None = None,
    pattern: str | None = "curl",
    stop_on_pass: bool = False,
    stop_on_fail: bool = False,
    weight: float = 1.0,
    max_steps_to_decide: int | None = None,
    require_success: bool = False,
) -> CommandExecutedCriterion:
    return CommandExecutedCriterion(
        type="command_executed",
        description="command check",
        tool_name="Bash",
        command_pattern=pattern,
        min_count=min_count,
        max_count=max_count,
        require_success=require_success,
        stop_early=_block(
            stop_on_pass=stop_on_pass, stop_on_fail=stop_on_fail, max_steps_to_decide=max_steps_to_decide
        ),  # type: ignore[arg-type]
        weight=weight,
    )


def _retyped_to_none(task: TaskDefinition) -> TaskDefinition:
    """The same task on the ``none`` harness, reached the way resolution reaches it.

    ``none`` is the one built-in that declares no cooperative stop, but a valid ``none`` task
    can never carry an armed criterion: every live-observable criterion requires an agent
    trajectory, and ``check_none_agent`` refuses those. So the guard is only reachable through
    a ``model_copy`` retype — which is exactly what the merge does, since ``model_copy`` skips
    validators. That is the shape this guard exists to catch.
    """
    assert task.agent is not None
    return task.model_copy(update={"agent": task.agent.model_copy(update={"type": "none"})})


def _task(
    *,
    criteria: list[Any],
    stop_early: bool | None = None,
    agent_type: str = "claude-code",
    simulation: SimulationConfig | None = None,
    gate_threshold: float = 1.0,
) -> TaskDefinition:
    """A resolved-style task for the guardrails.

    ``stop_early`` is the run-level kill switch: ``None`` lets the criteria decide, ``False``
    force-disarms, ``True`` is the removed master arm. Arming itself comes from the criteria.
    """
    return TaskDefinition(
        task_id="early-stop-test",
        description="early-stop test task",
        initial_prompt=None if agent_type == "none" else "do the thing",
        agent=parse_agent_config(type=agent_type),
        sandbox=SandboxConfig(driver="tempdir"),
        success_criteria=criteria,
        run_limits=RunLimits(stop_early=stop_early, max_tool_calls=20, stop_early_gate_threshold=gate_threshold),
        simulation=simulation,
    )


class TestValidateEarlyStop:
    def test_unarmed_is_noop_even_with_bad_shape(self) -> None:
        _early_stop(_task(criteria=[_skill_crit("s", "s")], agent_type="codex"))

    def test_master_arm_true_rejected(self) -> None:
        task = _task(criteria=[_skill_crit("s", "s", stop_on_pass=True)], stop_early=True)
        with pytest.raises(EarlyStopConfigError, match="is not supported: arming is per-criterion"):
            _early_stop(task)

    def test_master_arm_true_rejected_even_unarmed(self) -> None:
        task = _task(criteria=[_skill_crit("s", "s")], stop_early=True)
        with pytest.raises(EarlyStopConfigError, match="is not supported: arming is per-criterion"):
            _early_stop(task)

    def test_the_master_arm_error_names_its_path(self) -> None:
        task = _task(criteria=[_skill_crit("s", "s")], stop_early=True)
        with pytest.raises(EarlyStopConfigError) as exc:
            _early_stop(task)
        assert exc.value.path == "run_limits.stop_early"

    def test_kill_switch_disarms_armed_criteria(self) -> None:
        task = _task(criteria=[_skill_crit("s", "s", stop_on_pass=True, stop_on_fail=True)], stop_early=False)
        _early_stop(task)
        assert task.arms_early_stop is False

    def test_kill_switch_skips_all_guards(self) -> None:
        """A disarmed run needs no guard — this is the experiment-variant escape hatch."""
        sim = SimulationConfig(enabled=True, persona="user", goal="g")
        task = _task(criteria=[_skill_crit("s", "s", stop_on_pass=True)], stop_early=False, simulation=sim)
        _early_stop(task)

    def test_armed_happy_path_accepts(self) -> None:
        task = _task(criteria=[_skill_crit("s", "s", stop_on_pass=True)])
        _early_stop(task)
        assert task.arms_early_stop is True

    def test_gate_threshold_zero_rejected(self) -> None:
        task = _task(criteria=[_skill_crit("s", "s", stop_on_pass=True)], gate_threshold=0.0)
        with pytest.raises(EarlyStopConfigError, match=r"must be > 0\.0"):
            _early_stop(task)

    def test_gate_threshold_zero_unarmed_accepted(self) -> None:
        _early_stop(_task(criteria=[_skill_crit("s", "s")], gate_threshold=0.0))

    def test_gate_threshold_positive_accepted(self) -> None:
        _early_stop(_task(criteria=[_skill_crit("s", "s", stop_on_pass=True)], gate_threshold=0.7))

    def test_max_steps_to_decide_inert_on_fail_only_criterion(self) -> None:
        """A distractor carries the timeout for its fanned siblings; it is inert here."""
        task = _task(criteria=[_skill_crit("weather-teller", "date-teller", stop_on_fail=True, max_steps_to_decide=3)])
        _early_stop(task)

    def test_max_steps_to_decide_inert_on_fail_only_command_executed(self) -> None:
        task = _task(criteria=[_cmd_crit(min_count=0, max_count=0, stop_on_fail=True, max_steps_to_decide=3)])
        _early_stop(task)

    def test_max_steps_to_decide_accepted_for_pass_decidable_criterion(self) -> None:
        task = _task(criteria=[_skill_crit("s", "s", stop_on_pass=True, max_steps_to_decide=5)])
        _early_stop(task)

    def test_max_steps_to_decide_alone_arms_the_task(self) -> None:
        task = _task(criteria=[_skill_crit("s", "s", max_steps_to_decide=5)])
        _early_stop(task)
        assert task.arms_early_stop is True

    def test_armed_distractor_fail_accepts(self) -> None:
        _early_stop(_task(criteria=[_skill_crit("weather", "date", stop_on_fail=True)]))

    def test_skill_triggered_both_triggers_accepted(self) -> None:
        _early_stop(_task(criteria=[_skill_crit("s", "s", stop_on_pass=True, stop_on_fail=True)]))

    def test_armed_command_executed_accepts(self) -> None:
        """The decidable-fail shape: must-not-run, so a live fail is definite."""
        _early_stop(_task(criteria=[_cmd_crit(min_count=0, max_count=0, stop_on_fail=True)]))

    def test_armed_command_executed_pass_accepts(self) -> None:
        _early_stop(_task(criteria=[_cmd_crit(stop_on_pass=True, require_success=True)]))

    def test_skill_triggered_positive_fail_trigger_inert_but_accepted(self) -> None:
        """A positive row can never live-fail, so its fail trigger is inert — and allowed."""
        _early_stop(_task(criteria=[_skill_crit("alpha", "alpha", stop_on_fail=True)]))

    def test_inert_pass_trigger_with_max_count_accepted(self) -> None:
        _early_stop(_task(criteria=[_cmd_crit(min_count=0, max_count=0, stop_on_pass=True)]))

    def test_inert_fail_trigger_without_max_count_accepted(self) -> None:
        _early_stop(_task(criteria=[_cmd_crit(min_count=1, max_count=None, stop_on_fail=True, require_success=True)]))

    def test_all_triggers_inert_still_accepted(self) -> None:
        """An inert trigger is by design; nothing refuses a task for it."""
        _early_stop(_task(criteria=[_cmd_crit(min_count=1, max_count=None, stop_on_pass=True, require_success=True)]))

    def test_fanned_positive_row_accepts_both_triggers(self) -> None:
        """One dataset-fanned YAML line carries the same block on every row."""
        _early_stop(_task(criteria=[_skill_crit("alpha", "alpha", stop_on_pass=True, stop_on_fail=True)]))

    def test_fanned_distractor_row_accepts_both_triggers(self) -> None:
        _early_stop(_task(criteria=[_skill_crit("weather", "date", stop_on_pass=True, stop_on_fail=True)]))

    def test_fanned_negative_row_accepts_both_triggers(self) -> None:
        _early_stop(_task(criteria=[_skill_crit("alpha", "", stop_on_pass=True, stop_on_fail=True)]))

    def test_fanned_stacked_activation_accepts(self) -> None:
        criteria = [
            _skill_crit("alpha", "alpha", stop_on_pass=True, stop_on_fail=True),
            _skill_crit("beta", "alpha", stop_on_pass=True, stop_on_fail=True),
        ]
        _early_stop(_task(criteria=criteria))

    def test_guardrail_simulation_rejected(self) -> None:
        sim = SimulationConfig(enabled=True, persona="user", goal="get it done")
        task = _task(criteria=[_skill_crit("s", "s", stop_on_pass=True, stop_on_fail=True)], simulation=sim)
        with pytest.raises(EarlyStopConfigError, match="simulation"):
            _early_stop(task)

    def test_guardrail_non_supporting_agent_rejected(self) -> None:
        """``none`` is the one built-in whose contract declares no cooperative stop."""
        task = _retyped_to_none(_task(criteria=[_skill_crit("s", "s", stop_on_pass=True)]))
        with pytest.raises(EarlyStopConfigError, match="cooperative stopping") as exc:
            _early_stop(task)
        supporting = str(exc.value).split("(", 1)[1].split(")", 1)[0]
        assert "claude-code" in supporting
        assert "none" not in supporting.split(", ")

    def test_an_agentless_or_unregistered_kind_is_left_to_the_registration(self) -> None:
        """The plan's registration check is the one place an unknown kind is refused."""
        task = _task(criteria=[_skill_crit("s", "s", stop_on_pass=True)])
        vanished = task.model_copy(update={"agent": task.agent.model_copy(update={"type": "vanishing-agent"})})  # type: ignore[union-attr]
        _early_stop(task.model_copy(update={"agent": None}))
        _early_stop(vanished)

    @pytest.mark.parametrize("kind", ["codex", "antigravity", "opencode", "pi"])
    def test_every_cooperative_builtin_accepts_an_armed_task(self, kind: str) -> None:
        _early_stop(_task(criteria=[_skill_crit("s", "s", stop_on_pass=True)], agent_type=kind))

    def test_unarmed_task_is_plain_noop(self) -> None:
        task = _task(criteria=[_skill_crit("s", "s")])
        _early_stop(task)
        assert task.arms_early_stop is False

    def test_an_unobservable_criterion_cannot_be_armed_at_all(self) -> None:
        """The block exists only on a live criterion, so arming an unobservable one is
        unrepresentable — a schema property, not a runtime guard."""
        with pytest.raises(ValueError, match="stop_early"):
            FileExistsCriterion(
                type="file_exists",
                path="x.txt",
                description="x",
                stop_early={},  # type: ignore[call-arg]
            )

    def test_raise_order_simulation_before_agent(self) -> None:
        """Both are invalid; simulation reports first."""
        sim = SimulationConfig(enabled=True, persona="user", goal="g")
        task = _retyped_to_none(
            _task(criteria=[_skill_crit("s", "s", stop_on_pass=True, stop_on_fail=True)], simulation=sim)
        )
        with pytest.raises(EarlyStopConfigError, match="simulation"):
            _early_stop(task)

    def test_raise_order_master_arm_before_simulation(self) -> None:
        sim = SimulationConfig(enabled=True, persona="user", goal="g")
        task = _retyped_to_none(
            _task(criteria=[_skill_crit("s", "s", stop_on_pass=True)], stop_early=True, simulation=sim)
        )
        with pytest.raises(EarlyStopConfigError, match="is not supported: arming is per-criterion"):
            _early_stop(task)

    def test_raise_order_agent_before_threshold(self) -> None:
        task = _retyped_to_none(_task(criteria=[_skill_crit("s", "s", stop_on_pass=True)], gate_threshold=0.0))
        with pytest.raises(EarlyStopConfigError, match="cooperative stopping"):
            _early_stop(task)

    def test_stacked_activation_criteria_accept(self) -> None:
        criteria = [
            _skill_crit("alpha", "alpha", stop_on_pass=True),
            _skill_crit("beta", "beta", stop_on_fail=True),
            _cmd_crit(stop_on_pass=True, require_success=True),
        ]
        _early_stop(_task(criteria=criteria))


class TestConfigSurface:
    def test_the_kill_switch_is_settable(self) -> None:
        assert RunLimits(stop_early=False).stop_early is False

    def test_the_gate_threshold_defaults_above_zero(self) -> None:
        assert RunLimits().stop_early_gate_threshold > 0.0

    @pytest.mark.parametrize("threshold", [0.0, 0.5, 1.0])
    def test_a_threshold_in_range_is_accepted_by_the_model(self, threshold: float) -> None:
        """The model accepts 0.0; only an armed task refuses it, which is why the guard is here."""
        assert RunLimits(stop_early_gate_threshold=threshold).stop_early_gate_threshold == threshold
