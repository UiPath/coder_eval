"""What ``plan`` prints: one block per replicate, and one line per refusal."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from coder_eval.env.host import HostCli
from coder_eval.harness.registry import registry
from coder_eval.resolve.checks import JSON_SCHEMA_IN_WORKSPACE_WARNING
from coder_eval.resolve.plan import PlanError, PlanErrors
from coder_eval.resolve.render import ignored_warnings, render_plan, restriction_warnings, task_labelled
from coder_eval.schema.inputs.agent_config import parse_agent_config
from coder_eval.schema.inputs.enums import PreservationMode
from coder_eval.schema.inputs.harness_contract import HarnessContract
from coder_eval.schema.inputs.judge_defaults import DEFAULT_JUDGE_MODEL
from coder_eval.schema.inputs.limits import RunLimits
from coder_eval.schema.inputs.routing import DirectRoute
from coder_eval.schema.inputs.sandbox import SandboxConfig
from coder_eval.schema.inputs.simulation import DEFAULT_SIMULATOR_MODEL, SimulationConfig
from coder_eval.schema.inputs.task import ReferenceSource, TaskDefinition
from coder_eval.schema.records.common import ReplicateKey
from coder_eval.schema.records.extension import HarnessRef
from coder_eval.schema.records.plan import (
    IgnoredInput,
    ImageRef,
    LineageEntry,
    LineageSource,
    Plan,
    Routes,
    SkippedTask,
    StagedPlugins,
    TaskPlan,
)
from tests import factories


def _fake_probe(executable: str) -> HostCli | None:
    return HostCli(path=f"/usr/bin/{executable}", version="0.0.0")


def _no_probe(executable: str) -> HostCli | None:
    return None


def _task(**kwargs: object) -> TaskDefinition:
    agent = parse_agent_config(type="claude-code", model="claude-sonnet-4-6", permission_mode="acceptEdits")
    return factories.task(**{"agent": agent} | kwargs)


def _entry(**overrides: object) -> TaskPlan:
    defaults: dict[str, object] = {
        "key": ReplicateKey(variant_id="default", task_id="smoke", replicate=0),
        "task": _task(),
        "lineage": {
            "agent.model": LineageEntry(
                value="claude-sonnet-4-6", source="default", source_detail="by_type.claude-code"
            ),
            "agent.permission_mode": LineageEntry(value="acceptEdits", source="task"),
            "agent.type": LineageEntry(value="claude-code", source="task"),
        },
        "harness": HarnessRef(kind="claude-code", version=None, contract=registry()["claude-code"].contract),
        "routes": Routes(agent=DirectRoute()),
        "preservation": PreservationMode.MOVE_ON_WRITE,
    }
    defaults.update(overrides)
    return TaskPlan(**defaults)  # type: ignore[arg-type]


def _plan(*entries: TaskPlan, skipped: list[SkippedTask] | None = None) -> Plan:
    return Plan(
        run_id="snapshot",
        created_at=datetime(2026, 3, 2, 12, 0, tzinfo=UTC),
        experiment_id="default",
        tasks=list(entries),
        skipped=skipped or [],
    )


class TestRenderPlan:
    def test_the_block_reads_as_the_plan_specifies(self) -> None:
        rendered = render_plan(_plan(_entry()), probe=_fake_probe)
        assert rendered.splitlines() == [
            "default/smoke/00",
            "  agent.model = claude-sonnet-4-6 [default: by_type.claude-code]",
            "  agent.permission_mode = acceptEdits [task]",
            "  agent.type = claude-code [task]",
            "  contract: system_prompt not set; plugins not set; permission_mode enforced; "
            "allowed_tools not set; disallowed_tools not set",
            "  harness: claude-code /usr/bin/claude 0.0.0",
            "  routes: agent direct; judge none; simulator none",
            "  pricing: model claude-sonnet-4-6 priced; max_usd: not set",
            "  plugins: none",
            "  image: none (tempdir)",
            "  template digest: none",
            "1 replicate(s) planned, 0 skipped, 0 error(s)",
        ]

    def test_a_missing_host_cli_is_a_warning_not_a_refusal(self) -> None:
        rendered = render_plan(_plan(_entry()), probe=_no_probe)
        assert "harness: claude-code no host CLI (warning)" in rendered
        assert "0 error(s)" in rendered

    def test_under_docker_the_version_is_probed_at_execute(self) -> None:
        entry = _entry(
            task=_task(sandbox=SandboxConfig(driver="docker")),
            image=ImageRef(name="img:1"),
            preservation=PreservationMode.DIRECT_WRITE,
        )
        rendered = render_plan(_plan(entry), probe=_fake_probe)
        assert "harness: claude-code probed at execute" in rendered
        assert "image: img:1 digest unknown" in rendered

    def test_a_run_limit_warning_is_printed(self) -> None:
        entry = _entry(task=_task(run_limits=RunLimits(task_timeout=600, turn_timeout=300)))
        rendered = render_plan(_plan(entry), probe=_fake_probe)
        assert "warning: run_limits.task_timeout (600s) exceeds" in rendered

    def test_an_agent_judge_under_docker_is_not_warned_about(self) -> None:
        task = _task(
            sandbox=SandboxConfig.model_validate({"driver": "docker"}),
            success_criteria=[{"type": "agent_judge", "description": "j", "prompt": "p"}],
        )
        entry = _entry(task=task, image=ImageRef(name="img:1"))
        rendered = render_plan(_plan(entry), probe=_fake_probe)
        assert "warning:" not in rendered

    def test_a_workspace_json_schema_is_warned_about(self) -> None:
        task = _task(
            success_criteria=[{"type": "json_check", "description": "j", "path": "x.json", "json_schema": "s.json"}]
        )
        rendered = render_plan(_plan(_entry(task=task)), probe=_fake_probe)
        assert f"warning: {JSON_SCHEMA_IN_WORKSPACE_WARNING.format(index=0, path='s.json')}" in rendered

    def test_staged_skills_are_listed_with_their_digests(self) -> None:
        staged = StagedPlugins(sources=["/p"], skills_offered=["beta", "alpha"], digests={"alpha": "d1", "beta": "d2"})
        rendered = render_plan(_plan(_entry(staged_plugins=staged)), probe=_fake_probe)
        assert "plugins: 2 skill(s) from /p" in rendered
        assert rendered.index("skill alpha d1") < rendered.index("skill beta d2")

    def test_a_skipped_task_is_listed_and_counted(self) -> None:
        skipped = [SkippedTask(path="tasks/x.yaml", reason="skip: true (task_id='x')")]
        rendered = render_plan(_plan(_entry(), skipped=skipped), probe=_fake_probe)
        assert "skipped: tasks/x.yaml — skip: true (task_id='x')" in rendered
        assert rendered.endswith("1 replicate(s) planned, 1 skipped, 0 error(s)")

    def test_an_empty_plan_still_ends_in_a_summary(self) -> None:
        assert render_plan(_plan(), probe=_fake_probe) == "0 replicate(s) planned, 0 skipped, 0 error(s)"

    def test_a_harness_with_no_executable_says_so(self) -> None:
        entry = _entry(
            task=_task(agent=parse_agent_config(type="none"), initial_prompt=None),
            harness=HarnessRef(kind="none", contract=registry()["none"].contract),
        )
        assert "harness: none no host CLI needed" in render_plan(_plan(entry), probe=_fake_probe)

    def test_an_unpriced_model_says_so(self) -> None:
        entry = _entry(task=_task(agent=parse_agent_config(type="claude-code", model="nope/nope")))
        assert "model nope/nope not priced" in render_plan(_plan(entry), probe=_fake_probe)

    def test_it_never_calls_the_probe_under_docker(self) -> None:
        calls: list[str] = []

        def recording(executable: str) -> HostCli | None:
            calls.append(executable)
            return None

        entry = _entry(
            task=_task(sandbox=SandboxConfig(driver="docker")),
            image=ImageRef(name="img:1"),
            preservation=PreservationMode.DIRECT_WRITE,
        )
        render_plan(_plan(entry), probe=recording)
        assert calls == []


def _pricing(entry: TaskPlan) -> str:
    rendered = render_plan(_plan(entry), probe=_fake_probe)
    return next(line for line in rendered.splitlines() if line.startswith("  pricing:"))


def _llm_judge(model: str | None = None, *, enabled: bool = True) -> dict[str, object]:
    return {"type": "llm_judge", "description": "j", "prompt": "Is it good?", "model": model, "enabled": enabled}


class TestThePricingLine:
    """Every model the task calls is checked against the rate card: the agent's, each judge's, the simulator's."""

    _JUDGED = Routes(agent=DirectRoute(), judge=DirectRoute())

    def test_an_unpriced_judge_model_says_so(self) -> None:
        entry = _entry(task=_task(success_criteria=[_llm_judge("nope/nope")]), routes=self._JUDGED)
        assert (
            _pricing(entry) == "  pricing: model claude-sonnet-4-6 priced; judge nope/nope not priced; max_usd: not set"
        )

    def test_a_simulated_task_names_its_simulator_model(self) -> None:
        simulation = SimulationConfig(enabled=True, persona="u", goal="g")
        entry = _entry(task=_task(simulation=simulation), routes=Routes(agent=DirectRoute(), simulator=DirectRoute()))
        assert _pricing(entry) == (
            f"  pricing: model claude-sonnet-4-6 priced; simulator {DEFAULT_SIMULATOR_MODEL} priced; max_usd: not set"
        )

    def test_a_scripted_user_has_no_simulator_part(self) -> None:
        simulation = SimulationConfig(enabled=True, turns=["first", "second"])
        entry = _entry(task=_task(simulation=simulation, initial_prompt=None))
        assert _pricing(entry) == "  pricing: model claude-sonnet-4-6 priced; max_usd: not set"

    def test_a_disabled_simulation_has_no_simulator_part(self) -> None:
        entry = _entry(task=_task(simulation=SimulationConfig(enabled=False, persona="u", goal="g")))
        assert "simulator" not in _pricing(entry)

    def test_two_judges_on_one_model_give_one_judge_part(self) -> None:
        task = _task(
            success_criteria=[_llm_judge("nope/nope"), _llm_judge("nope/nope"), _llm_judge("claude-haiku-4-5")]
        )
        assert _pricing(_entry(task=task, routes=self._JUDGED)) == (
            "  pricing: model claude-sonnet-4-6 priced; judge nope/nope not priced; "
            + "judge claude-haiku-4-5 priced; max_usd: not set"
        )

    def test_a_judge_with_no_model_reads_the_route_then_the_default(self) -> None:
        task = _task(success_criteria=[_llm_judge()])
        on_route = _entry(task=task, routes=Routes(agent=DirectRoute(), judge=DirectRoute(model="route/model")))
        assert "; judge route/model not priced;" in _pricing(on_route)
        assert f"; judge {DEFAULT_JUDGE_MODEL} priced;" in _pricing(_entry(task=task, routes=self._JUDGED))

    def test_a_disabled_or_agent_judge_has_no_judge_part(self) -> None:
        agent_judge = {"type": "agent_judge", "description": "j", "prompt": "p"}
        task = _task(success_criteria=[_llm_judge("nope/nope", enabled=False), agent_judge])
        assert "judge" not in _pricing(_entry(task=task, routes=self._JUDGED))

    def test_the_budget_stays_last(self) -> None:
        simulation = SimulationConfig(enabled=True, persona="u", goal="g")
        task = _task(success_criteria=[_llm_judge()], simulation=simulation, run_limits=RunLimits(max_usd=1.0))
        assert _pricing(_entry(task=task, routes=self._JUDGED)).endswith("; max_usd 1.0")


class TestTheDialogLine:
    """A simulated task shows its turn cap and its token budget; another task shows no line."""

    @pytest.mark.parametrize(
        ("simulation", "expected"),
        [
            ({"persona": "u", "goal": "g"}, ["  dialog: at most 8 turn(s); 2000000 uncached tokens"]),
            (
                {"persona": "u", "goal": "g", "max_turns": 40, "max_total_tokens": None},
                ["  dialog: at most 40 turn(s); no token budget"],
            ),
            ({"turns": ["a", "b", "c"]}, ["  dialog: at most 3 turn(s); 2000000 uncached tokens"]),
            ({"persona": "u", "goal": "g", "enabled": False}, []),
            (None, []),
        ],
        ids=["default", "no-budget", "scripted", "disabled", "not-simulated"],
    )
    def test_the_line_of_a_task(self, simulation: dict[str, object] | None, expected: list[str]) -> None:
        config = SimulationConfig.model_validate({"enabled": True, **simulation}) if simulation else None
        prompt = None if config is not None and config.scripted else "go"
        task = _task(simulation=config, initial_prompt=prompt)
        rendered = render_plan(_plan(_entry(task=task)), probe=_fake_probe)
        assert [line for line in rendered.splitlines() if line.startswith("  dialog:")] == expected


class TestTheIgnoredInputWarning:
    _WITH_LAYER = IgnoredInput(path="max_iterations", value=2, layer="task", reason="It has no effect.")
    _WITHOUT_LAYER = IgnoredInput(path="agent.plugins", value=["/p"], reason="Not supported.")

    def test_a_line_names_the_path_the_layer_and_the_reason(self) -> None:
        assert ignored_warnings(_entry(ignored=[self._WITH_LAYER])) == (
            "max_iterations ignored (set by task): It has no effect. Pass --strict to refuse it.",
        )

    def test_an_input_with_no_layer_omits_it(self) -> None:
        assert ignored_warnings(_entry(ignored=[self._WITHOUT_LAYER])) == (
            "agent.plugins ignored: Not supported. Pass --strict to refuse it.",
        )

    def test_the_block_prints_one_warning_line_per_ignored_input(self) -> None:
        rendered = render_plan(_plan(_entry(ignored=[self._WITH_LAYER, self._WITHOUT_LAYER])), probe=_fake_probe)
        assert "  warning: max_iterations ignored (set by task): It has no effect. Pass --strict to refuse it." in (
            rendered.splitlines()
        )
        assert "  warning: agent.plugins ignored: Not supported. Pass --strict to refuse it." in rendered.splitlines()

    def test_nothing_ignored_prints_nothing(self) -> None:
        assert ignored_warnings(_entry()) == ()


def _restricted(tools: list[str], source: LineageSource = "experiment-defaults", **overrides: object) -> TaskPlan:
    agent = parse_agent_config(type="claude-code", model="claude-sonnet-4-6", allowed_tools=tools)
    lineage = {
        "agent.allowed_tools": LineageEntry(value=tools, source=source),
        "agent.type": LineageEntry(value="claude-code", source="task"),
    }
    return _entry(task=_task(agent=agent), lineage=lineage, **overrides)


class TestTheRestrictionWarning:
    """An inherited ``allowed_tools`` narrows what the harness offers; plan says so."""

    def test_an_inherited_list_names_its_layer_the_kind_and_the_built_in_tools(self) -> None:
        entry = _restricted(["Skill", "Bash", "Bash(git:*)", "mcp__x__y"])
        assert restriction_warnings(entry) == (
            f"agent.allowed_tools (set by experiment-defaults) restricts the {entry.harness.kind} agent to "
            + "2 built-in tool(s): Bash, Skill; with no list the harness offers its own set. "
            + "Remove the list, or set it on the task to keep the restriction.",
        )

    def test_the_built_in_default_layer_warns(self) -> None:
        assert len(restriction_warnings(_restricted(["Bash"], "default"))) == 1

    @pytest.mark.parametrize("source", ["task", "variant", "cli"])
    def test_a_list_the_author_or_the_caller_chose_does_not_warn(self, source: LineageSource) -> None:
        assert restriction_warnings(_restricted(["Bash"], source)) == ()

    @pytest.mark.parametrize("tools", [[], ["mcp__x__y"]], ids=["empty", "mcp-only"])
    def test_a_list_that_restricts_no_built_in_tool_does_not_warn(self, tools: list[str]) -> None:
        assert restriction_warnings(_restricted(tools)) == ()

    def test_a_harness_that_does_not_enforce_the_list_does_not_warn(self) -> None:
        harness = HarnessRef(kind="codex", version=None, contract=registry()["codex"].contract)
        assert restriction_warnings(_restricted(["Bash"], harness=harness)) == ()

    def test_an_unknown_contract_does_not_warn(self) -> None:
        harness = HarnessRef(kind="claude-code", version=None)
        assert restriction_warnings(_restricted(["Bash"], harness=harness)) == ()

    def test_no_list_in_the_lineage_does_not_warn(self) -> None:
        assert restriction_warnings(_entry()) == ()

    def test_a_list_resolved_to_none_does_not_warn(self) -> None:
        lineage = {"agent.allowed_tools": LineageEntry(value=None, source="experiment-defaults")}
        assert restriction_warnings(_entry(lineage=lineage)) == ()

    def test_an_entry_with_no_task_does_not_warn(self) -> None:
        entry = _restricted(["Bash"]).model_copy(update={"task": None, "load_error": "no task was loaded"})
        assert restriction_warnings(entry) == ()

    def test_the_block_prints_the_warning_line(self) -> None:
        entry = _restricted(["Bash"])
        (line,) = restriction_warnings(entry)
        assert f"  warning: {line}" in render_plan(_plan(entry), probe=_fake_probe).splitlines()


class TestRenderPlanErrors:
    def test_one_line_per_refusal_then_the_summary(self) -> None:
        errors = PlanErrors(
            errors=(
                PlanError(
                    task_file="tasks/x.yaml",
                    variant_id="default",
                    error="HarnessContractError",
                    message="agent.permission_mode is set but ...",
                    path="agent.permission_mode",
                    layer="task",
                ),
            )
        )
        rendered = render_plan(errors, probe=_fake_probe)
        assert rendered.splitlines() == [
            "tasks/x.yaml [default] HarnessContractError: agent.permission_mode is set but ... (set by task)",
            "plan refused: 1 error(s) in 1 task file(s); nothing was planned",
        ]

    def test_an_error_with_no_layer_omits_the_suffix(self) -> None:
        errors = PlanErrors(
            errors=(PlanError(task_file="tasks/x.yaml", variant_id="v", error="ValueError", message="boom"),)
        )
        assert "tasks/x.yaml [v] ValueError: boom" in render_plan(errors, probe=_fake_probe)

    def test_a_refusal_before_the_variants_names_the_file_and_no_variant(self) -> None:
        """A load-time refusal has no variant, so the brackets stay off the line."""
        errors = PlanErrors(
            errors=(
                PlanError(
                    task_file="tasks/x.yaml",
                    variant_id=None,
                    error="TaskDefinitionError",
                    message="Invalid task definition: ...",
                ),
            )
        )
        assert render_plan(errors, probe=_fake_probe).startswith(
            "tasks/x.yaml TaskDefinitionError: Invalid task definition: ..."
        )

    def test_a_plan_wide_error_has_no_file_prefix(self) -> None:
        errors = PlanErrors(
            errors=(PlanError(task_file="", variant_id=None, error="ValueError", message="Duplicate task IDs found"),)
        )
        assert render_plan(errors, probe=_fake_probe).startswith("ValueError: Duplicate task IDs found")

    def test_the_error_count_is_the_number_of_errors(self) -> None:
        errors = PlanErrors(
            errors=tuple(
                PlanError(task_file=f"t{i}.yaml", variant_id="v", error="ValueError", message="x") for i in range(3)
            )
        )
        assert render_plan(errors, probe=_fake_probe).endswith(
            "plan refused: 3 error(s) in 3 task file(s); nothing was planned"
        )

    def test_a_plan_wide_error_alone_names_no_file_count(self) -> None:
        errors = PlanErrors(
            errors=(PlanError(task_file="", variant_id=None, error="ValueError", message="Duplicate task IDs found"),)
        )
        assert render_plan(errors, probe=_fake_probe).endswith("plan refused: 1 error(s); nothing was planned")

    def test_the_summary_counts_each_file_once_and_no_plan_wide_error(self) -> None:
        errors = PlanErrors(
            errors=(
                PlanError(task_file="t.yaml", variant_id="a", error="ValueError", message="x"),
                PlanError(task_file="t.yaml", variant_id="b", error="ValueError", message="y"),
                PlanError(task_file="", variant_id=None, error="ValueError", message="Duplicate task IDs found"),
            )
        )
        assert render_plan(errors, probe=_fake_probe).endswith(
            "plan refused: 3 error(s) in 1 task file(s); nothing was planned"
        )


def test_no_setting_value_reaches_the_output() -> None:
    """A rendering is shown and pasted; a credential must never ride along."""
    entry = _entry(routes=Routes(agent=DirectRoute()))
    rendered = render_plan(_plan(entry), probe=_fake_probe)
    assert "test-key" not in rendered


def test_the_contract_line_reads_every_gated_row() -> None:
    contract = registry()["claude-code"].contract
    assert isinstance(contract, HarnessContract)
    rendered = render_plan(_plan(_entry()), probe=_fake_probe)
    line = next(line for line in rendered.splitlines() if line.strip().startswith("contract:"))
    for field in ("system_prompt", "plugins", "permission_mode", "allowed_tools", "disallowed_tools"):
        assert field in line


class TestTheJudgeCredentialWarning:
    """The warned list: a judge that resolved without the key it needs."""

    _JUDGE_WARNING = (
        "warning: the judge resolves to a direct route and this host has no ANTHROPIC_API_KEY: "
        + "the judge escalates and the row stays ungraded unless the host that grades has the key"
    )
    _SIMULATOR_WARNING = (
        "warning: the simulator resolves to a direct route and this host has no ANTHROPIC_API_KEY: "
        + "the dialog cannot start without the key"
    )

    def _judging(self, judge_type: str = "llm_judge") -> Plan:
        judge = {"type": judge_type, "description": "j", "prompt": "Is it good?"}
        task = _task(success_criteria=[judge])
        return _plan(_entry(task=task, routes=Routes(agent=DirectRoute(), judge=DirectRoute())))

    def _simulating(self) -> Plan:
        return _plan(_entry(routes=Routes(agent=DirectRoute(), simulator=DirectRoute())))

    def test_a_direct_judge_on_a_keyless_host_is_warned_about(self) -> None:
        rendered = render_plan(self._judging(), anthropic_key=False, probe=_fake_probe)
        assert f"  {self._JUDGE_WARNING}" in rendered.splitlines()
        assert self._SIMULATOR_WARNING not in rendered

    def test_a_direct_simulator_on_a_keyless_host_is_warned_about(self) -> None:
        rendered = render_plan(self._simulating(), anthropic_key=False, probe=_fake_probe)
        assert f"  {self._SIMULATOR_WARNING}" in rendered.splitlines()
        assert self._JUDGE_WARNING not in rendered

    def test_an_agent_judge_alone_is_not_warned_about(self) -> None:
        """An agent judge runs its harness on the CLI's own login, not on ANTHROPIC_API_KEY."""
        rendered = render_plan(self._judging("agent_judge"), anthropic_key=False, probe=_fake_probe)
        assert "ANTHROPIC_API_KEY" not in rendered

    def test_the_default_is_the_keyless_host(self) -> None:
        assert self._JUDGE_WARNING in render_plan(self._judging(), probe=_fake_probe)

    def test_it_is_a_warning_not_a_refusal(self) -> None:
        assert "0 error(s)" in render_plan(self._judging(), anthropic_key=False, probe=_fake_probe)

    def test_a_keyed_host_is_not_warned_about(self) -> None:
        for plan in (self._judging(), self._simulating()):
            assert "ANTHROPIC_API_KEY" not in render_plan(plan, anthropic_key=True, probe=_fake_probe)

    def test_the_routes_line_names_the_kind_alone(self) -> None:
        rendered = render_plan(self._judging(), anthropic_key=False, probe=_fake_probe)
        assert "  routes: agent direct; judge direct; simulator none" in rendered.splitlines()

    def test_a_bedrock_judge_is_never_warned_about(self) -> None:
        from coder_eval.schema.inputs.routing import BedrockRoute

        plan = _plan(_entry(routes=Routes(agent=DirectRoute(), judge=BedrockRoute(region="eu-north-1"))))
        assert "ANTHROPIC_API_KEY" not in render_plan(plan, anthropic_key=False, probe=_fake_probe)


class TestTheRenderingReadsRecordedFactsOnly:
    """Nothing printed may depend on `model_fields_set`, which JSON does not carry."""

    def test_a_field_with_no_lineage_is_not_printed(self) -> None:
        entry = _entry(lineage={"agent.type": LineageEntry(value="claude-code", source="task")})
        rendered = render_plan(_plan(entry), probe=_fake_probe)
        assert "  agent.type = claude-code [task]" in rendered
        assert "agent.model" not in rendered

    def test_the_contract_line_reads_the_lineage_for_what_was_set(self) -> None:
        entry = _entry(lineage={"agent.type": LineageEntry(value="claude-code", source="task")})
        rendered = render_plan(_plan(entry), probe=_fake_probe)
        assert "permission_mode not set" in rendered

    def test_an_empty_tool_list_restricts_nothing_so_it_reads_as_not_set(self) -> None:
        entry = _entry(
            task=_task(agent=parse_agent_config(type="claude-code", allowed_tools=[])),
            lineage={"agent.allowed_tools": LineageEntry(value=[], source="task")},
        )
        assert "allowed_tools not set" in render_plan(_plan(entry), probe=_fake_probe)


class TestOneLinePerField:
    """A block is read line by line, so no value may break out of its own line."""

    def test_a_multi_line_value_is_collapsed(self) -> None:
        agent = parse_agent_config(type="claude-code", system_prompt="first line\nsecond line")
        entry = _entry(
            task=_task(agent=agent),
            lineage={"agent.system_prompt": LineageEntry(value="first line\nsecond line", source="task")},
        )
        rendered = render_plan(_plan(entry), probe=_fake_probe)
        assert "  agent.system_prompt = first line\\nsecond line [task]" in rendered
        assert all(
            line.startswith(("  ", "default/")) or "replicate(s) planned" in line for line in rendered.splitlines()
        )

    def test_a_very_long_value_is_truncated(self) -> None:
        agent = parse_agent_config(type="claude-code", system_prompt="x" * 500)
        entry = _entry(
            task=_task(agent=agent),
            lineage={"agent.system_prompt": LineageEntry(value="x" * 500, source="task")},
        )
        line = next(
            line for line in render_plan(_plan(entry), probe=_fake_probe).splitlines() if "system_prompt" in line
        )
        assert line.endswith("… [task]")
        assert len(line) < 140

    def test_a_short_value_is_untouched(self) -> None:
        rendered = render_plan(_plan(_entry()), probe=_fake_probe)
        assert "  agent.model = claude-sonnet-4-6 [default: by_type.claude-code]" in rendered


class TestOneEntryPerRefusal:
    def test_a_multi_line_message_keeps_its_continuations_indented(self) -> None:
        """Pydantic puts the offending field on its own unindented line, which would read as
        the next entry in the listing."""
        errors = PlanErrors(
            errors=(
                PlanError(
                    task_file="tasks/x.yaml",
                    variant_id="v",
                    error="ValidationError",
                    message="1 validation error for PiAgentConfig\nsetting_sources\n  Extra inputs are not permitted",
                ),
            )
        )
        lines = render_plan(errors, probe=_fake_probe).splitlines()
        assert lines[0].startswith("tasks/x.yaml [v] ValidationError:")
        assert lines[1] == "    setting_sources"
        assert lines[2] == "    Extra inputs are not permitted"
        assert lines[3] == "plan refused: 1 error(s) in 1 task file(s); nothing was planned"

    def test_only_the_summary_and_the_entries_start_unindented(self) -> None:
        errors = PlanErrors(
            errors=(
                PlanError(task_file="a.yaml", variant_id="v", error="ValueError", message="one\ntwo"),
                PlanError(task_file="b.yaml", variant_id="v", error="ValueError", message="three"),
            )
        )
        lines = render_plan(errors, probe=_fake_probe).splitlines()
        unindented = [line for line in lines if not line.startswith(" ")]
        assert len(unindented) == 3


def _reaching_entry(tmp_path: Path, replicate: int = 0) -> TaskPlan:
    """An entry whose `run_command` runs a reference script that puts the reference's parent on sys.path."""
    script = tmp_path / "ref" / "check.py"
    script.parent.mkdir(parents=True, exist_ok=True)
    script.write_text(
        "ROOT = Path(__file__).resolve().parent.parent\nsys.path.insert(0, str(ROOT))\n", encoding="utf-8"
    )
    task = _task(
        success_criteria=[{"type": "run_command", "description": "c", "command": "python3 $REFERENCE_DIR/check.py"}],
        reference=ReferenceSource(directory="ref"),
    )
    return _entry(task=task, source_file=str(tmp_path / "task.yaml"))


def test_plan_prints_a_script_that_reaches_above_the_reference(tmp_path: Path) -> None:
    rendered = render_plan(_plan(_reaching_entry(tmp_path)), probe=_fake_probe)
    assert (
        "  warning: "
        + "success_criteria[0] runs check.py, which reaches 1 directory level(s) above reference.directory (ref); "
        + "only that directory is staged as $REFERENCE_DIR, so a module it imports from there is missing at grade time"
    ) in rendered.splitlines()


def test_plan_prints_a_template_that_holds_the_task_directory(tmp_path: Path) -> None:
    template = {"type": "template_dir", "path": str(tmp_path)}
    task = _task(sandbox=SandboxConfig.model_validate({"driver": "tempdir", "template_sources": [template]}))
    entry = _entry(task=task, source_file=str(tmp_path / "tasks" / "t" / "task.yaml"))
    rendered = render_plan(_plan(entry), probe=_fake_probe)
    assert (
        f"  warning: sandbox.template_sources[0] {str(tmp_path)!r} holds the task directory, so the task file and "
        + "its criteria reach the agent's workspace"
    ) in rendered.splitlines()


def _keyed(task_id: str, replicate: int = 0) -> TaskPlan:
    return factories.task_plan(key=ReplicateKey(variant_id="default", task_id=task_id, replicate=replicate))


def test_task_labelled_gives_one_line_for_two_replicates_of_one_task() -> None:
    assert task_labelled([_keyed("a", 0), _keyed("a", 1)], lambda _entry: ("w",)) == ("a: w",)


def test_task_labelled_keeps_the_plan_order_of_two_tasks() -> None:
    entries = [_keyed("b"), _keyed("a")]
    assert task_labelled(entries, lambda entry: (f"w{entry.key.task_id}",)) == ("b: wb", "a: wa")
