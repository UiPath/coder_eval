"""The harness contract check: a field the harness cannot honour is refused at ``plan``."""

from __future__ import annotations

import ast
import re
from pathlib import Path
from typing import Any

import pytest

from coder_eval.harness.registry import registry
from coder_eval.resolve import contract as contract_module
from coder_eval.resolve.contract import (
    MODEL_TURN_LIMITS,
    HarnessContractError,
    TaskResolutionError,
    drop_unhonoured_fields,
    listed_tool,
    registration_for,
    validate_budget_priced,
    validate_harness_contract,
)
from coder_eval.resolve.layers import resolve_task_for_variant
from coder_eval.resolve.load import load_task
from coder_eval.resolve.options import PlanOptions
from coder_eval.resolve.plan import harness_class_of
from coder_eval.schema.inputs.agent_config import parse_agent_config
from coder_eval.schema.inputs.enums import PermissionMode
from coder_eval.schema.inputs.experiment import ExperimentDefaults, ExperimentDefinition, ExperimentVariant
from coder_eval.schema.inputs.harness_contract import Enforcement, UsageGranularity
from coder_eval.schema.inputs.limits import RunLimits
from coder_eval.schema.inputs.simulation import SimulationConfig
from coder_eval.schema.inputs.task import TaskDefinition
from coder_eval.schema.records.plan import IgnoredInput
from coder_eval.schema.settings import HarnessSettings
from coder_eval_codex.settings import CodexSettings
from tests import factories
from tests.unit.resolve.conftest import REPO
from tools.workspace import released_kinds


def _contract(task: TaskDefinition) -> None:
    validate_harness_contract(task, harness_cls=harness_class_of(task), contract=factories.class_contract(task))


def _dropped(task: TaskDefinition) -> tuple[TaskDefinition, list[IgnoredInput]]:
    return drop_unhonoured_fields(task, harness_cls=harness_class_of(task), contract=factories.class_contract(task))


_NON_CLAUDE_ENFORCING = ["antigravity", "opencode", "pi"]

_SKILLS_SUITE_TOOLS = ["AskUserQuestion", "TaskCreate", "TaskGet", "TaskList", "TaskUpdate"]

_GATED_VALUES: dict[str, Any] = {
    "system_prompt": "be terse",
    "plugins": [{"type": "local", "path": "/plugins/p"}],
    "permission_mode": "plan",
    "allowed_tools": ["Bash"],
    "disallowed_tools": ["Bash"],
}


def _task(kind: str, *, run_limits: RunLimits | None = None, **agent_fields: Any) -> TaskDefinition:
    prompt = None if kind == "none" else "do it"
    return factories.task(
        initial_prompt=prompt, agent=parse_agent_config(type=kind, **agent_fields), run_limits=run_limits
    )


class TestRegistrationFor:
    def test_a_known_kind_resolves(self) -> None:
        assert registration_for("pi", requirement="x").kind == "pi"

    def test_no_kind_is_refused(self) -> None:
        with pytest.raises(HarnessContractError, match="resolves without one"):
            registration_for(None, requirement="The check")

    def test_an_unknown_kind_is_refused(self) -> None:
        with pytest.raises(HarnessContractError, match="'nope' is not registered"):
            registration_for("nope", requirement="The check")

    def test_the_requirement_opens_the_message(self) -> None:
        with pytest.raises(HarnessContractError, match=r"^criterion-level stop_early arming requires"):
            registration_for(None, requirement="criterion-level stop_early arming")


class TestValidateHarnessContract:
    @pytest.mark.parametrize("field", list(_GATED_VALUES))
    def test_unsupported_field_is_rejected(self, field: str) -> None:
        with pytest.raises(HarnessContractError) as exc:
            _contract(_task("none", **{field: _GATED_VALUES[field]}))
        message = str(exc.value)
        assert f"agent.{field}" in message
        assert "'none'" in message
        assert "docs/agents/HARNESS_PARITY.md" in message
        assert "claude-code" in message.split("honors it", 1)[1]

    @pytest.mark.parametrize("field", list(_GATED_VALUES))
    def test_the_error_names_the_offending_path(self, field: str) -> None:
        with pytest.raises(HarnessContractError) as exc:
            _contract(_task("none", **{field: _GATED_VALUES[field]}))
        assert exc.value.path == f"agent.{field}"

    @pytest.mark.parametrize("field", list(_GATED_VALUES))
    def test_enforced_field_is_accepted(self, field: str) -> None:
        _contract(_task("claude-code", **{field: _GATED_VALUES[field]}))

    def test_the_error_is_a_task_resolution_error(self) -> None:
        with pytest.raises(TaskResolutionError):
            _contract(_task("codex", permission_mode="acceptEdits"))

    def test_ungated_field_passes_on_a_harness_that_supports_nothing(self) -> None:
        _contract(_task("none", model="m", ignore_patterns=["*.log"]))

    def test_unset_default_permission_mode_passes(self) -> None:
        task = _task("codex")
        assert task.agent is not None
        assert "permission_mode" not in task.agent.model_fields_set
        _contract(task)

    @pytest.mark.parametrize("field", ["allowed_tools", "disallowed_tools"])
    def test_an_empty_tool_list_restricts_nothing_so_it_is_not_set(self, field: str) -> None:
        _contract(_task("codex", **{field: []}))

    def test_null_plugins_from_default_is_not_set(self) -> None:
        default = ExperimentDefinition(
            experiment_id="default",
            defaults=ExperimentDefaults(agent={"type": "claude-code", "plugins": None}),
            variants=[ExperimentVariant(variant_id="default")],
        )
        resolved, _lineage, _ = resolve_task_for_variant(
            default, _task("codex"), default, default.variants[0], PlanOptions()
        )
        assert resolved.agent is not None
        assert "plugins" in resolved.agent.model_fields_set
        _contract(resolved)

    def test_task_without_agent_type_is_left_to_the_type_guard(self) -> None:
        _contract(_task("codex").model_copy(update={"agent": None}))

    def test_an_ungranted_allowlist_entry_is_refused(self) -> None:
        with pytest.raises(HarnessContractError, match="cannot grant") as exc:
            _contract(_task("antigravity", allowed_tools=["Agent", "Read"]))
        assert exc.value.path == "agent.allowed_tools"
        assert "['Agent']" in str(exc.value)

    def test_every_builtin_declares_a_contract_the_check_can_read(self) -> None:
        for kind in registry():
            _contract(_task(kind))


def _simulated(kind: str) -> TaskDefinition:
    return _task(kind).model_copy(
        update={"simulation": SimulationConfig(enabled=True, persona="a user", goal="ship it")}
    )


class TestSimulationNeedsAHarnessThatResumes:
    """A dialog is one process per turn, so a kind that cannot resume forgets every answer.

    No built-in kind can reach this refusal from a task file: the only contract with
    ``session_resume: False`` is ``none``, and `ResolvedTask.check_none_agent` already refuses
    a ``type: none`` task that enables simulation. The gate is for a third-party kind, so the
    subject here is a registered contract with the row dropped (arch#dialog).
    """

    def test_a_kind_that_cannot_resume_is_refused(self, monkeypatch: pytest.MonkeyPatch) -> None:
        harness_cls = registry()["pi"]
        monkeypatch.setattr(harness_cls, "contract", harness_cls.contract.model_copy(update={"session_resume": False}))
        with pytest.raises(HarnessContractError) as exc:
            _contract(_simulated("pi"))
        assert exc.value.path == "simulation.enabled"
        assert "session_resume" in str(exc.value)
        assert "docs/agents/HARNESS_PARITY.md" in str(exc.value)
        assert "claude-code" in str(exc.value)

    def test_a_kind_that_resumes_is_accepted(self) -> None:
        _contract(_simulated("pi"))

    def test_a_disabled_simulation_block_is_not_a_dialog(self, monkeypatch: pytest.MonkeyPatch) -> None:
        harness_cls = registry()["pi"]
        monkeypatch.setattr(harness_cls, "contract", harness_cls.contract.model_copy(update={"session_resume": False}))
        task = _task("pi").model_copy(
            update={"simulation": SimulationConfig(enabled=False, persona="a user", goal="ship it")}
        )
        _contract(task)

    def test_every_built_in_that_a_dialog_can_run_on_declares_the_row(self) -> None:
        """Eight kinds were measured to resume; ``none`` runs no agent at all."""
        resuming = {kind for kind, cls in released_kinds(registry()).items() if cls.contract.session_resume}
        assert resuming == {
            "antigravity",
            "claude-code",
            "codex",
            "delegate",
            "freehand",
            "grok-build",
            "opencode",
            "pi",
        }


class TestModelTurnLimits:
    @pytest.mark.parametrize("kind", ["claude-code", "opencode", "pi", "codex", "antigravity"])
    @pytest.mark.parametrize("field", MODEL_TURN_LIMITS)
    def test_a_counting_harness_accepts_it(self, kind: str, field: str) -> None:
        _contract(_task(kind, run_limits=RunLimits.model_validate({field: 3})))

    @pytest.mark.parametrize("field", MODEL_TURN_LIMITS)
    def test_a_harness_with_no_turn_boundary_rejects_it(self, field: str) -> None:
        task = _task("none", run_limits=RunLimits.model_validate({field: 3}))
        with pytest.raises(HarnessContractError) as exc:
            _contract(task)
        message = str(exc.value)
        assert f"run_limits.{field}" in message
        assert "'none'" in message
        assert "docs/agents/HARNESS_PARITY.md" in message
        assert "claude-code" in message.split("counts model turns", 1)[1]
        assert exc.value.path == f"run_limits.{field}"

    def test_counts_model_turns_follows_granularity_and_cooperative_stop(self) -> None:
        for registration in registry().values():
            contract = registration.contract
            expected = contract.cooperative_stop and contract.usage_granularity is not UsageGranularity.TURN
            assert contract.counts_model_turns is expected

    def test_unset_model_turn_limits_pass_everywhere(self) -> None:
        _contract(_task("codex", run_limits=RunLimits()))


def _budget(task: TaskDefinition, *, settings: HarnessSettings | None = None) -> None:
    assert task.agent is not None
    harness_cls = registry()[str(task.agent.type)]
    validate_budget_priced(
        task, harness_cls=harness_cls, contract=harness_cls.contract, route=None, harness_settings=settings
    )


_UNPRICED = [(kind, model) for kind in ["codex", "pi", "opencode"] for model in [None, "provider/not-on-the-card"]]


class TestMaxUsdPriceable:
    @pytest.mark.parametrize(("kind", "model"), [*_UNPRICED, ("antigravity", "provider/not-on-the-card")])
    def test_an_unpriced_model_is_rejected_where_the_harness_reports_no_cost(
        self, kind: str, model: str | None
    ) -> None:
        task = _task(kind, run_limits=RunLimits(max_usd=1.0), model=model)
        with pytest.raises(HarnessContractError, match=r"run_limits\.max_usd is set") as exc:
            _budget(task)
        assert "claude-code" in str(exc.value)
        assert exc.value.path == "run_limits.max_usd"

    def test_the_message_says_which_subject_is_missing(self) -> None:
        with pytest.raises(HarnessContractError, match=r"agent\.model is not set and the harness names no default"):
            _budget(_task("codex", run_limits=RunLimits(max_usd=1.0)))
        with pytest.raises(HarnessContractError, match=r"model 'nope/nope' has no rate in coder_eval\.pricing"):
            _budget(_task("codex", run_limits=RunLimits(max_usd=1.0), model="nope/nope"))

    def test_a_priced_model_is_accepted_where_the_harness_reports_no_cost(self) -> None:
        _budget(_task("codex", run_limits=RunLimits(max_usd=1.0), model="gpt-5-codex"))

    @pytest.mark.parametrize("model", [None, "provider/not-on-the-card"])
    def test_a_harness_that_reports_cost_needs_no_rate(self, model: str | None) -> None:
        _budget(_task("claude-code", run_limits=RunLimits(max_usd=1.0), model=model))

    def test_no_max_usd_needs_no_rate(self) -> None:
        _budget(_task("codex", run_limits=RunLimits(max_output_tokens=10)))

    @pytest.mark.parametrize("kind", ["opencode", "pi"])
    def test_a_prefixed_model_with_a_bare_rate_is_accepted(self, kind: str) -> None:
        _budget(_task(kind, run_limits=RunLimits(max_usd=1.0), model="azure/gpt-5.6-luna"))

    def test_a_kind_default_model_that_is_priced_is_accepted(self) -> None:
        _budget(_task("antigravity", run_limits=RunLimits(max_usd=1.0)))

    def test_a_setting_that_names_a_priced_model_is_accepted(self) -> None:
        _budget(_task("codex", run_limits=RunLimits(max_usd=1.0)), settings=CodexSettings(codex_model="gpt-5-codex"))


class TestValueChecks:
    @pytest.mark.parametrize("kind", _NON_CLAUDE_ENFORCING)
    @pytest.mark.parametrize("mode", ["acceptEdits", "default"])
    def test_claude_only_modes_are_rejected(self, kind: str, mode: str) -> None:
        with pytest.raises(HarnessContractError) as exc:
            _contract(_task(kind, permission_mode=mode))
        message = str(exc.value)
        assert f"agent.permission_mode={mode!r}" in message
        assert "['bypassPermissions', 'plan']" in message
        assert "claude-code" in message.split("honors it", 1)[1]
        assert exc.value.path == "agent.permission_mode"

    @pytest.mark.parametrize("kind", _NON_CLAUDE_ENFORCING)
    @pytest.mark.parametrize("mode", ["plan", "bypassPermissions"])
    def test_declared_modes_are_accepted(self, kind: str, mode: str) -> None:
        _contract(_task(kind, permission_mode=mode))

    @pytest.mark.parametrize("mode", list(PermissionMode))
    def test_claude_code_accepts_every_mode(self, mode: PermissionMode) -> None:
        _contract(_task("claude-code", permission_mode=mode))

    @pytest.mark.parametrize("field", ["allowed_tools", "disallowed_tools"])
    def test_unknown_tool_name_is_rejected_with_a_suggestion(self, field: str) -> None:
        with pytest.raises(HarnessContractError) as exc:
            _contract(_task("pi", **{field: ["Read", "Bassh"]}))
        message = str(exc.value)
        assert f"agent.{field} names unknown tool(s) ['Bassh']" in message
        assert "did you mean 'Bash'?" in message

    @pytest.mark.parametrize(
        "name",
        [
            "mcp__github__create_issue",
            "mcp__my_server__do_it",
            "mcp__n8n-mcp",
            "mcp__srv",
            "mcp__a_b__c_d",
            "mcp__srv_",
        ],
    )
    def test_mcp_name_is_accepted_only_where_the_harness_addresses_it(self, name: str) -> None:
        _contract(_task("claude-code", allowed_tools=[name]))
        with pytest.raises(HarnessContractError, match=re.escape(name)):
            _contract(_task("pi", allowed_tools=[name]))

    @pytest.mark.parametrize("name", ["mcp____x", "mcp__srv__", "mcp__srv___tool", "mcp___srv"])
    def test_malformed_mcp_name_is_rejected(self, name: str) -> None:
        with pytest.raises(HarnessContractError, match=re.escape(repr(name))):
            _contract(_task("claude-code", allowed_tools=[name]))

    @pytest.mark.parametrize("rule", ["Bash(git status:*)", "Read(./src/**)"])
    def test_permission_rule_syntax_is_accepted_only_on_claude_code(self, rule: str) -> None:
        _contract(_task("claude-code", allowed_tools=[rule]))
        with pytest.raises(HarnessContractError, match="unknown tool"):
            _contract(_task("pi", allowed_tools=[rule]))

    @pytest.mark.parametrize("kind", ["opencode", "antigravity", "claude-code"])
    def test_unknown_name_is_rejected_on_every_enforcing_harness(self, kind: str) -> None:
        with pytest.raises(HarnessContractError, match=r"unknown tool\(s\) \['LS'\]"):
            _contract(_task(kind, disallowed_tools=["LS"]))

    def test_a_name_the_harness_lacks_is_accepted(self) -> None:
        """An unmapped canonical name means no such tool to restrict, not an unknown name."""
        pi = registry()["pi"].tool_names
        assert pi is not None
        assert pi.names["Skill"] == ()
        _contract(_task("pi", allowed_tools=["Skill"]))

    @pytest.mark.parametrize("field", ["allowed_tools", "disallowed_tools"])
    @pytest.mark.parametrize("name", _SKILLS_SUITE_TOOLS)
    def test_the_claude_code_tools_the_skills_suite_names_are_accepted(self, name: str, field: str) -> None:
        _contract(_task("claude-code", **{field: [name]}))

    @pytest.mark.parametrize(
        ("kind", "names"),
        [("opencode", _SKILLS_SUITE_TOOLS), ("pi", _SKILLS_SUITE_TOOLS), ("antigravity", _SKILLS_SUITE_TOOLS[1:])],
    )
    def test_the_new_names_restrict_nothing_where_the_harness_lacks_them(self, kind: str, names: list[str]) -> None:
        tool_names = registry()[kind].tool_names
        assert tool_names is not None
        for name in names:
            _contract(_task(kind, allowed_tools=[name]))
            assert tool_names.names[name] == ()

    def test_an_unset_default_mode_is_not_checked(self) -> None:
        _contract(_task("pi"))

    def test_a_task_level_claude_mode_is_rejected_under_a_cli_kind(self) -> None:
        from tests.unit.resolve.conftest import bare_task, default_experiment, resolve_through_five_layers

        resolved, _lineage = resolve_through_five_layers(
            default_experiment(), bare_task(permission_mode="acceptEdits"), agent_type="pi"
        )
        with pytest.raises(HarnessContractError, match="permission_mode='acceptEdits'"):
            _contract(resolved)


def _multi_harness_fixtures() -> list[Path]:
    return sorted((REPO / "tasks" / "run_limits").glob("*.yaml")) + sorted((REPO / "tasks" / "skills").glob("*.yaml"))


_COOPERATIVE = sorted(k for k, reg in registry().items() if reg.contract.cooperative_stop)


_CODEX_THREE: dict[str, Any] = {
    "permission_mode": "acceptEdits",
    "allowed_tools": ["Bash"],
    "disallowed_tools": ["Write"],
}
"""Three fields codex does not honour, in check order."""


def _raised(task: TaskDefinition) -> HarnessContractError:
    with pytest.raises(HarnessContractError) as exc:
        _contract(task)
    return exc.value


class TestEveryRefusalIsOneError:
    def test_one_error_is_returned_as_it_is(self) -> None:
        error = TaskResolutionError("only", path="a")
        assert TaskResolutionError.every([error]) is error

    def test_three_errors_are_joined_in_order(self) -> None:
        errors = [TaskResolutionError("first", path="a"), OSError("second"), HarnessContractError("third", path="c")]
        joined = TaskResolutionError.every(errors)
        assert type(joined) is TaskResolutionError
        assert str(joined) == "first; second; third"
        assert joined.path == "a"
        assert joined.errors == tuple(errors)


class TestEveryViolationIsReported:
    def test_three_unsupported_fields_are_three_violations(self) -> None:
        error = _raised(_task("codex", **_CODEX_THREE))
        assert type(error) is HarnessContractError
        assert [v.path for v in error.errors] == [
            "agent.permission_mode",
            "agent.allowed_tools",
            "agent.disallowed_tools",
        ]

    def test_each_message_is_the_single_violation_message(self) -> None:
        error = _raised(_task("codex", **_CODEX_THREE))
        singles = [str(_raised(_task("codex", **{field: value}))) for field, value in _CODEX_THREE.items()]
        assert [str(v) for v in error.errors] == singles
        assert str(error) == "; ".join(singles)

    def test_one_violation_is_raised_as_it_is(self) -> None:
        error = _raised(_task("codex", permission_mode="acceptEdits"))
        assert error.errors == ()
        assert error.path == "agent.permission_mode"

    def test_every_joins_several_and_returns_one(self) -> None:
        a = HarnessContractError("first", path="agent.a")
        b = HarnessContractError("second", path="agent.b")
        assert HarnessContractError.every([a]) is a
        joined = HarnessContractError.every([a, b])
        assert str(joined) == f"{a}; {b}"
        assert joined.path == a.path
        assert joined.errors == (a, b)

    def test_an_unsupported_permission_mode_is_not_also_a_value_violation(self) -> None:
        error = _raised(_task("codex", permission_mode="acceptEdits"))
        assert error.errors == ()
        assert error.path == "agent.permission_mode"
        assert "does not support it" in str(error)

    def test_checks_of_different_kinds_are_collected(self) -> None:
        task = _task(
            "pi",
            permission_mode="acceptEdits",
            allowed_tools=["Bassh"],
            run_limits=RunLimits(max_usd=1.0),
            model="nope/nope",
        )
        assert [v.path for v in _raised(task).errors] == [
            "agent.permission_mode",
            "agent.allowed_tools",
        ]


class TestCorpusFixturesRunOnEveryCooperativeHarness:
    """The multi-harness corpus tasks, retyped onto every kind that could run them.

    Retyping is the point: a fixture is meant to be runnable under ``--type <kind>``, so the
    check must hold for each. Reading each task only on its own kind would assert nothing about
    the files that name no kind at all.
    """

    def test_the_corpus_directories_are_not_empty(self) -> None:
        assert len(_multi_harness_fixtures()) >= 4

    @pytest.mark.parametrize("kind", _COOPERATIVE)
    @pytest.mark.parametrize("task_file", _multi_harness_fixtures(), ids=lambda p: p.stem)
    def test_a_fixture_is_accepted_or_refused_for_a_documented_reason(
        self, task_file: Path, kind: str, tmp_path: Path
    ) -> None:
        loaded = load_task(task_file, environ={"PLUGIN_PATH": str(tmp_path)})
        agent = loaded.task.agent or parse_agent_config(type=kind)
        retyped = loaded.task.model_copy(
            update={"agent": parse_agent_config(**(agent.model_dump(exclude_unset=True) | {"type": kind}))}
        )
        contract = registry()[kind].contract
        limits = retyped.run_limits
        expects_turn_refusal = (
            not contract.counts_model_turns
            and limits is not None
            and any(getattr(limits, f) is not None for f in MODEL_TURN_LIMITS)
        )
        if expects_turn_refusal:
            with pytest.raises(HarnessContractError, match="per-response turn boundary"):
                _contract(retyped)
        else:
            _contract(retyped)


class TestDropUnhonouredFields:
    def test_every_unsupported_field_is_dropped_and_the_rest_is_kept(self) -> None:
        task = _task(
            "codex",
            model="gpt-5.6-luna",
            permission_mode="acceptEdits",
            allowed_tools=["Bash"],
            disallowed_tools=["Write"],
        )
        dropped_task, violations = _dropped(task)
        assert [v.path for v in violations] == [
            "agent.permission_mode",
            "agent.allowed_tools",
            "agent.disallowed_tools",
        ]
        agent = dropped_task.agent
        assert agent is not None
        assert agent.model_fields_set == task.agent.model_fields_set - {  # type: ignore[union-attr]
            "permission_mode",
            "allowed_tools",
            "disallowed_tools",
        }
        assert (agent.type, agent.model) == ("codex", "gpt-5.6-luna")
        _contract(dropped_task)

    def test_an_undeclared_permission_value_is_dropped(self) -> None:
        dropped_task, violations = _dropped(_task("pi", permission_mode="acceptEdits"))
        assert [v.path for v in violations] == ["agent.permission_mode"]
        assert "permission_mode" not in dropped_task.agent.model_fields_set  # type: ignore[union-attr]

    def test_a_declared_permission_value_is_kept(self) -> None:
        task = _task("pi", permission_mode="plan")
        assert _dropped(task) == (task, [])

    def test_an_unregistered_kind_is_left_for_the_registration_check(self) -> None:
        task = _task("pi", permission_mode="acceptEdits")
        assert drop_unhonoured_fields(task, harness_cls=None, contract=None) == (task, [])

    def test_a_model_turn_limit_on_a_harness_that_counts_no_turns_is_dropped(self) -> None:
        limits = RunLimits(max_turns=200, expected_turns=50, task_timeout=600)
        dropped_task, ignored = _dropped(_task("none", run_limits=limits))
        assert [(i.path, i.value, i.layer) for i in ignored] == [
            ("run_limits.max_turns", 200, None),
            ("run_limits.expected_turns", 50, None),
        ]
        kept = dropped_task.run_limits
        assert kept is not None
        assert (kept.max_turns, kept.expected_turns, kept.task_timeout) == (None, None, 600)
        _contract(dropped_task)

    def test_an_agent_field_drops_before_a_model_turn_limit(self) -> None:
        task = _task("none", run_limits=RunLimits(expected_turns=4), system_prompt="be terse")
        dropped_task, ignored = _dropped(task)
        assert [i.path for i in ignored] == ["agent.system_prompt", "run_limits.expected_turns"]
        _contract(dropped_task)

    def test_a_model_turn_limit_on_a_harness_that_counts_turns_is_kept(self) -> None:
        task = _task("pi", run_limits=RunLimits(max_turns=5))
        assert _dropped(task) == (task, [])

    def test_a_dropped_field_carries_its_value(self) -> None:
        _, (ignored,) = _dropped(_task("pi", permission_mode="acceptEdits"))
        assert (ignored.value, ignored.layer) == ("acceptEdits", None)

    def test_an_ungranted_allowlist_entry_is_dropped(self) -> None:
        dropped_task, ignored = _dropped(_task("antigravity", allowed_tools=["Agent", "Read"]))
        assert [(i.path, i.value, i.layer) for i in ignored] == [("agent.allowed_tools.Agent", "Agent", None)]
        agent = dropped_task.agent
        assert agent is not None
        assert agent.allowed_tools == ["Read"]
        assert "allowed_tools" in agent.model_fields_set
        _contract(dropped_task)

    def test_the_task_alias_is_ungranted_too(self) -> None:
        _, ignored = _dropped(_task("antigravity", allowed_tools=["Task", "Read"]))
        assert [i.path for i in ignored] == ["agent.allowed_tools.Task"]

    def test_a_repeated_ungranted_entry_is_one_drop(self) -> None:
        dropped_task, ignored = _dropped(_task("antigravity", allowed_tools=["Agent", "Read", "Agent"]))
        assert [i.path for i in ignored] == ["agent.allowed_tools.Agent"]
        assert "['Agent']" in ignored[0].reason
        assert dropped_task.agent is not None
        assert dropped_task.agent.allowed_tools == ["Read"]

    def test_both_ungranted_names_drop_with_one_reason(self) -> None:
        _, ignored = _dropped(_task("antigravity", allowed_tools=["Task", "Read", "Agent"]))
        assert [i.path for i in ignored] == ["agent.allowed_tools.Task", "agent.allowed_tools.Agent"]
        assert ignored[0].reason == ignored[1].reason

    def test_an_unhonoured_field_and_an_ungranted_entry_drop_together(self) -> None:
        task = _task("antigravity", permission_mode="acceptEdits", allowed_tools=["Agent", "Read"])
        dropped_task, ignored = _dropped(task)
        assert [i.path for i in ignored] == ["agent.permission_mode", "agent.allowed_tools.Agent"]
        agent = dropped_task.agent
        assert agent is not None
        assert "permission_mode" not in agent.model_fields_set
        assert agent.allowed_tools == ["Read"]
        _contract(dropped_task)

    def test_an_allowlist_of_ungranted_entries_only_is_not_dropped(self) -> None:
        task = _task("antigravity", allowed_tools=["Agent", "Task"])
        assert _dropped(task) == (task, [])
        with pytest.raises(HarnessContractError, match="'Agent'") as refused:
            _contract(task)
        assert refused.value.path == "agent.allowed_tools"

    def test_a_permission_rule_on_agent_is_not_dropped(self) -> None:
        task = _task("antigravity", allowed_tools=["Agent(x)", "Read"])
        assert _dropped(task) == (task, [])
        with pytest.raises(HarnessContractError, match="unknown tool"):
            _contract(task)

    def test_a_harness_with_no_ungranted_tool_keeps_agent(self) -> None:
        task = _task("claude-code", allowed_tools=["Agent", "Read"])
        assert _dropped(task) == (task, [])
        _contract(task)

    def test_a_denied_agent_is_not_an_ungranted_entry(self) -> None:
        task = _task("antigravity", disallowed_tools=["Agent"])
        assert _dropped(task) == (task, [])
        _contract(task)

    def test_an_unknown_tool_name_on_an_enforcing_harness_is_not_dropped(self) -> None:
        task = _task("pi", allowed_tools=["Bassh"])
        assert _dropped(task) == (task, [])
        with pytest.raises(HarnessContractError, match="unknown tool"):
            _contract(task)

    def test_a_harness_that_honours_every_gated_field_drops_nothing(self) -> None:
        task = _task("claude-code", **_GATED_VALUES)
        assert _dropped(task) == (task, [])

    def test_a_task_with_no_agent_is_returned_unchanged(self) -> None:
        task = _task("claude-code").model_copy(update={"agent": None})
        assert _dropped(task) == (task, [])

    @pytest.mark.parametrize(
        ("kind", "field", "value"),
        [
            ("codex", "permission_mode", "acceptEdits"),
            ("codex", "allowed_tools", ["Bash"]),
            ("codex", "disallowed_tools", ["Write"]),
            ("pi", "permission_mode", "acceptEdits"),
        ],
    )
    def test_each_reason_is_the_refusal_it_replaces(self, kind: str, field: str, value: Any) -> None:
        task = _task(kind, **{field: value})
        with pytest.raises(HarnessContractError) as refused:
            _contract(task)
        _, (ignored,) = _dropped(task)
        assert ignored.reason == str(refused.value)


def test_the_contract_checks_return_their_violations_and_raise_once() -> None:
    """A check that raised would hide every violation after it."""
    tree = ast.parse(Path(contract_module.__file__).read_text(encoding="utf-8"))
    functions = {node.name: node for node in ast.walk(tree) if isinstance(node, ast.FunctionDef)}
    checks = [name for name in functions if name.endswith("_violations")]
    assert len(checks) == 7
    for name in checks:
        assert not any(isinstance(node, ast.Raise) for node in ast.walk(functions[name])), name
    raises = [node for node in ast.walk(functions["validate_harness_contract"]) if isinstance(node, ast.Raise)]
    assert [ast.unparse(node) for node in raises] == ["raise HarnessContractError.every(violations)"]


def test_enforcement_is_the_only_gate_vocabulary() -> None:
    """Every gated row reads one of the two enforcement values; there is no third state."""
    for registration in registry().values():
        for row in ("system_prompt", "plugin_skills", "permission_mode", "allowed_tools", "disallowed_tools"):
            assert getattr(registration.contract, row) in tuple(Enforcement)


@pytest.mark.parametrize("kind", sorted(registry()))
def test_the_shipped_default_experiment_resolves_every_builtin_kind(kind: str, tmp_path: Path) -> None:
    """`experiments/default.yaml` ships `by_type` entries; each kind must still pass the check.

    A `by_type` entry carrying a field the selected harness cannot honour would refuse every
    task of that kind the moment someone passed `--type <kind>`.
    """
    from coder_eval.resolve.load import load_experiment
    from tests.unit.resolve.conftest import bare_task, resolve_through_five_layers

    default_exp = load_experiment(REPO / "experiments" / "default.yaml", environ={})
    resolved, _lineage = resolve_through_five_layers(default_exp, bare_task(), agent_type=kind)
    assert resolved.agent is not None
    assert str(resolved.agent.type) == kind
    _contract(resolved)
    assert PlanOptions(agent_type=kind).agent_type == kind
    assert tmp_path.exists()


@pytest.mark.parametrize(
    ("name", "tool"),
    [("Bash", "Bash"), ("Bash(git:*)", "Bash"), ("mcp__srv__tool", None), ("mcp__srv", None)],
)
def test_listed_tool_reduces_a_permission_rule_and_drops_an_mcp_name(name: str, tool: str | None) -> None:
    assert listed_tool(name) == tool
