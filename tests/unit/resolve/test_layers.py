"""One task x variant through five layers: precedence, lineage, and the unification invariant.

``TestUnificationInvariant`` and ``TestLineageParity`` are this phase's architectural sensor: a
field must resolve to the same value, and leave the same provenance, whether it arrives as a
config layer or as a ``-D``. If they fail, the two paths are not one engine.
"""

from __future__ import annotations

import copy
from typing import Any

import pytest
from pydantic import ValidationError

from coder_eval.resolve.layers import (
    _layers,
    _Stack,
    replicate_count,
    resolve_task_for_variant,
    resolve_variant_task,
)
from coder_eval.resolve.merge import MergeError, _root_model_types
from coder_eval.resolve.options import PlanOptions
from coder_eval.resolve.overrides import apply_overrides
from coder_eval.schema.inputs import agent_config
from coder_eval.schema.inputs.experiment import ExperimentDefaults, ExperimentDefinition, ExperimentVariant
from coder_eval.schema.inputs.limits import RunLimits
from coder_eval.schema.inputs.merge_strategy import merge_strategy_of
from coder_eval.schema.inputs.sandbox import DockerDriverConfig, ResourceLimits, SandboxConfig
from coder_eval.schema.inputs.simulation import SimulationConfig
from coder_eval.schema.inputs.task import ResolvedTask, TaskDefinition
from coder_eval.schema.inputs.templates import TemplateDirSource
from coder_eval.schema.records.plan import LineageEntry
from tests import factories
from tests.unit.resolve.conftest import bare_task, default_experiment, resolve_through_five_layers


HAIKU = "claude-haiku-4-5-20251001"


def _task(agent: dict[str, Any] | None = None, **kwargs: Any) -> TaskDefinition:
    return factories.task(**({} if agent is None else {"agent": agent}) | kwargs)


def _default_exp(agent: dict[str, Any] | None = None, **defaults_kwargs: Any) -> ExperimentDefinition:
    agent = agent if agent is not None else {"type": "claude-code", "permission_mode": "acceptEdits"}
    return ExperimentDefinition(
        experiment_id="default",
        defaults=ExperimentDefaults(agent=agent, **defaults_kwargs),
        variants=[ExperimentVariant(variant_id="default")],
    )


def _resolve(
    task: TaskDefinition,
    *,
    exp_defaults: ExperimentDefaults | None = None,
    variant: ExperimentVariant | None = None,
) -> tuple[TaskDefinition, dict[str, LineageEntry]]:
    experiment = ExperimentDefinition(
        experiment_id="test", defaults=exp_defaults, variants=[variant or ExperimentVariant(variant_id="v")]
    )
    resolved, lineage, _ = resolve_task_for_variant(
        _default_exp(), task, experiment, experiment.variants[0], PlanOptions()
    )
    return resolved, lineage


class TestResolveTaskForVariant:
    def test_default_fills_missing_agent(self) -> None:
        resolved, lineage = _resolve(_task(agent=None))
        assert resolved.agent is not None
        assert resolved.agent.type == "claude-code"
        assert resolved.agent.permission_mode == "acceptEdits"
        assert lineage["agent.type"].source == "default"

    def test_task_agent_overrides_default(self) -> None:
        resolved, lineage = _resolve(_task(agent={"type": "claude-code", "permission_mode": "bypassPermissions"}))
        assert resolved.agent is not None
        assert resolved.agent.permission_mode == "bypassPermissions"
        assert lineage["agent.permission_mode"].source == "task"

    def test_task_model_not_clobbered_when_experiment_is_the_default(self) -> None:
        default_exp = _default_exp()
        task = _task(agent={"type": "claude-code", "model": "custom-model"})
        resolved, _lineage, _ = resolve_task_for_variant(
            default_exp, task, default_exp, default_exp.variants[0], PlanOptions()
        )
        assert resolved.agent is not None
        assert resolved.agent.model == "custom-model"

    def test_a_missing_agent_type_is_refused_at_layer_5(self) -> None:
        default_exp = ExperimentDefinition(
            experiment_id="default",
            defaults=ExperimentDefaults(agent={"model": "m"}),
            variants=[ExperimentVariant(variant_id="default")],
        )
        with pytest.raises(ValueError, match="Agent 'type' is required"):
            resolve_through_five_layers(default_exp, _task(agent=None))


class TestLayers14Characterization:
    def test_agent_scalar_replace_variant_wins(self) -> None:
        resolved, lineage = _resolve(
            _task(agent={"type": "claude-code", "model": "task-model"}),
            variant=ExperimentVariant(variant_id="v", agent={"model": HAIKU}),
        )
        assert resolved.agent is not None
        assert resolved.agent.model == HAIKU
        assert lineage["agent.model"].source == "variant"

    def test_sdk_options_per_key_shallow_update(self) -> None:
        default_exp = _default_exp(agent={"type": "claude-code", "sdk_options": {"effort": "low"}})
        task = _task(agent={"type": "claude-code", "sdk_options": {"max_thinking_tokens": 1024}})
        experiment = ExperimentDefinition(
            experiment_id="test",
            variants=[ExperimentVariant(variant_id="v", agent={"sdk_options": {"effort": "high"}})],
        )
        resolved, _lineage, _ = resolve_task_for_variant(
            default_exp, task, experiment, experiment.variants[0], PlanOptions()
        )
        assert resolved.agent.sdk_options == {"effort": "high", "max_thinking_tokens": 1024}  # type: ignore[union-attr]

    def test_sdk_options_nested_dict_value_merges_recursively(self) -> None:
        default_exp = _default_exp(
            agent={"type": "claude-code", "sdk_options": {"output_format": {"type": "json", "schema": "S"}}}
        )
        experiment = ExperimentDefinition(
            experiment_id="test",
            variants=[ExperimentVariant(variant_id="v", agent={"sdk_options": {"output_format": {"type": "xml"}}})],
        )
        resolved, _lineage, _ = resolve_task_for_variant(
            default_exp, _task(agent={"type": "claude-code"}), experiment, experiment.variants[0], PlanOptions()
        )
        assert resolved.agent.sdk_options["output_format"] == {"type": "xml", "schema": "S"}  # type: ignore[union-attr]

    def test_nested_model_subobject_merges_deeply_preserving_siblings(self) -> None:
        task = _task(
            agent={"type": "claude-code"},
            sandbox=SandboxConfig(driver="docker", docker=DockerDriverConfig(network="none")),
        )
        resolved, _ = _resolve(
            task, exp_defaults=ExperimentDefaults(sandbox=SandboxConfig(docker=DockerDriverConfig(image="custom")))
        )
        assert resolved.sandbox.docker.network == "none"
        assert resolved.sandbox.docker.image == "custom"

    def test_run_limits_field_merge_keeps_unset_lower_keys(self) -> None:
        default_exp = _default_exp(run_limits=RunLimits(turn_timeout=60))
        task = _task(agent={"type": "claude-code"}, run_limits=RunLimits(task_timeout=300))
        experiment = ExperimentDefinition(
            experiment_id="test",
            variants=[ExperimentVariant(variant_id="v", run_limits=RunLimits(max_tool_calls=5))],
        )
        resolved, _lineage, _ = resolve_task_for_variant(
            default_exp, task, experiment, experiment.variants[0], PlanOptions()
        )
        assert resolved.run_limits is not None
        assert resolved.run_limits.turn_timeout == 60
        assert resolved.run_limits.task_timeout == 300
        assert resolved.run_limits.max_tool_calls == 5

    def test_env_passthrough_extra_appends(self) -> None:
        task = _task(
            agent={"type": "claude-code"},
            sandbox=SandboxConfig(driver="docker", docker=DockerDriverConfig(env_passthrough_extra=["TASK_VAR"])),
        )
        resolved, _ = _resolve(
            task,
            exp_defaults=ExperimentDefaults(
                sandbox=SandboxConfig(docker=DockerDriverConfig(env_passthrough_extra=["EXP_VAR"]))
            ),
        )
        assert resolved.sandbox.docker.env_passthrough_extra == ["EXP_VAR", "TASK_VAR"]

    def test_template_sources_task_first_order(self) -> None:
        task = _task(
            agent={"type": "claude-code"},
            sandbox={"driver": "tempdir", "template_sources": [{"type": "template_dir", "path": "/task"}]},
        )
        resolved, _ = _resolve(
            task,
            exp_defaults=ExperimentDefaults(template_sources=[TemplateDirSource(path="/exp")]),
            variant=ExperimentVariant(variant_id="v", template_sources=[TemplateDirSource(path="/variant")]),
        )
        assert resolved.sandbox.template_sources is not None
        assert [s.path for s in resolved.sandbox.template_sources] == ["/task", "/exp", "/variant"]  # type: ignore[union-attr]

    def test_nested_exp_sandbox_driver_contributes_without_top_level(self) -> None:
        resolved, _ = _resolve(
            _task(agent={"type": "claude-code"}, sandbox=SandboxConfig()),
            exp_defaults=ExperimentDefaults(sandbox=SandboxConfig(driver="docker")),
        )
        assert resolved.sandbox.driver == "docker"

    def test_driver_precedence_exp_defaults_lt_task_lt_variant(self) -> None:
        resolved, lineage = _resolve(
            _task(agent={"type": "claude-code"}, sandbox=SandboxConfig(driver="tempdir")),
            exp_defaults=ExperimentDefaults(sandbox=SandboxConfig(driver="docker")),
            variant=ExperimentVariant(variant_id="v", sandbox=SandboxConfig(driver="tempdir")),
        )
        assert resolved.sandbox.driver == "tempdir"
        assert lineage["sandbox.driver"].source == "variant"

    def test_rich_lineage_snapshot(self) -> None:
        default_exp = _default_exp(agent={"type": "claude-code", "permission_mode": "acceptEdits"})
        task = _task(
            agent={"type": "claude-code", "sdk_options": {"effort": "high"}},
            run_limits=RunLimits(task_timeout=300),
        )
        experiment = ExperimentDefinition(
            experiment_id="test",
            defaults=ExperimentDefaults(
                agent={"model": "base-model"},
                run_limits=RunLimits(turn_timeout=60),
                sandbox=SandboxConfig(driver="tempdir"),
            ),
            variants=[
                ExperimentVariant(variant_id="v", agent={"model": HAIKU}, sandbox=SandboxConfig(driver="docker"))
            ],
        )
        _resolved, lineage, _ = resolve_task_for_variant(
            default_exp, task, experiment, experiment.variants[0], PlanOptions()
        )
        sources = {k: v.source for k, v in lineage.items()}
        assert sources["agent.type"] == "task"
        assert sources["agent.permission_mode"] == "default"
        assert sources["agent.model"] == "variant"
        assert sources["agent.sdk_options.effort"] == "task"
        assert sources["run_limits.turn_timeout"] == "experiment-defaults"
        assert sources["run_limits.task_timeout"] == "task"
        assert sources["sandbox.driver"] == "variant"


class TestTheLayerList:
    def _stack(self, *, default_repeats: int | None, variant_repeats: int | None) -> _Stack:
        return _Stack(
            default=ExperimentDefaults(repeats=default_repeats),
            experiment=ExperimentDefaults(),
            task=_task(agent={"type": "claude-code"}),
            variant=ExperimentVariant(variant_id="v", repeats=variant_repeats),
        )

    def test_the_sources_come_lowest_first_and_an_unset_layer_is_skipped(self) -> None:
        stack = self._stack(default_repeats=2, variant_repeats=3)
        assert _layers("repeats", stack, ("default", "experiment-defaults", "variant")) == [
            ("default", 2),
            ("variant", 3),
        ]

    def test_a_model_value_is_its_exclude_unset_dump(self) -> None:
        stack = _Stack(
            default=None,
            experiment=ExperimentDefaults(run_limits=RunLimits(max_tool_calls=4)),
            task=_task(agent={"type": "claude-code"}),
            variant=ExperimentVariant(variant_id="v"),
        )
        assert _layers("run_limits", stack) == [("experiment-defaults", {"max_tool_calls": 4})]

    def test_a_restricted_source_list_ignores_the_other_layers(self) -> None:
        stack = self._stack(default_repeats=2, variant_repeats=3)
        assert _layers("repeats", stack, ("experiment-defaults", "variant")) == [("variant", 3)]


class TestPrePostRun:
    @staticmethod
    def _everywhere(experiment_id: str) -> ExperimentDefinition:
        """An experiment whose defaults set the four append fields, each named after ``experiment_id``."""
        return _default_exp(
            pre_run=[{"command": f"{experiment_id}-pre"}],
            post_run=[{"command": f"{experiment_id}-post"}],
            template_sources=[TemplateDirSource(path=f"/{experiment_id}")],
            prompt_mutations=[{"type": "prefix", "content": experiment_id, "separator": ": "}],
        ).model_copy(update={"experiment_id": experiment_id})

    @staticmethod
    def _resolve_all(
        default: ExperimentDefinition, experiment: ExperimentDefinition
    ) -> tuple[TaskDefinition, dict[str, LineageEntry]]:
        task = _task(
            agent={"type": "claude-code"},
            pre_run=[{"command": "task-pre"}],
            post_run=[{"command": "task-post"}],
            sandbox={"driver": "tempdir", "template_sources": [{"type": "template_dir", "path": "/task"}]},
        )
        resolved, lineage, _ = resolve_variant_task(
            default,
            task,
            experiment,
            experiment.variants[0],
            PlanOptions(),
        )
        return resolved, lineage

    def test_the_default_experiment_is_the_lowest_layer_of_each_append_field(self) -> None:
        resolved, lineage = self._resolve_all(self._everywhere("default"), self._everywhere("exp"))
        assert [c.command for c in resolved.pre_run] == ["default-pre", "exp-pre", "task-pre"]
        assert [c.command for c in resolved.post_run] == ["task-post", "exp-post", "default-post"]
        assert [s.path for s in resolved.sandbox.template_sources or []] == ["/task", "/default", "/exp"]  # type: ignore[union-attr]
        assert resolved.initial_prompt == "exp: default: go"
        assert lineage["initial_prompt"].source_detail == "2 ops (prefix, prefix) from default + experiment-defaults"

    def test_the_default_as_the_experiment_adds_each_field_once(self) -> None:
        default = self._everywhere("default")
        resolved, lineage = self._resolve_all(default, default)
        assert [c.command for c in resolved.pre_run] == ["default-pre", "task-pre"]
        assert [c.command for c in resolved.post_run] == ["task-post", "default-post"]
        assert [s.path for s in resolved.sandbox.template_sources or []] == ["/task", "/default"]  # type: ignore[union-attr]
        assert resolved.initial_prompt == "default: go"
        assert lineage["initial_prompt"].source_detail == "1 ops (prefix) from experiment-defaults"

    def test_no_layer_sets_them(self) -> None:
        resolved, _ = _resolve(_task(agent={"type": "claude-code"}))
        assert (resolved.pre_run, resolved.post_run) == ([], [])

    def test_pre_run_appends_experiment_first(self) -> None:
        task = _task(agent={"type": "claude-code"}, pre_run=[{"command": "task-cmd"}])
        resolved, _ = _resolve(task, exp_defaults=ExperimentDefaults(pre_run=[{"command": "exp-cmd"}]))  # type: ignore[list-item]
        assert [c.command for c in resolved.pre_run] == ["exp-cmd", "task-cmd"]

    def test_post_run_appends_in_reverse_so_experiment_cleanup_runs_last(self) -> None:
        task = _task(agent={"type": "claude-code"}, post_run=[{"command": "task-cmd"}])
        resolved, _ = _resolve(task, exp_defaults=ExperimentDefaults(post_run=[{"command": "exp-cleanup"}]))  # type: ignore[list-item]
        assert [c.command for c in resolved.post_run] == ["task-cmd", "exp-cleanup"]


class TestSimulationAndCheckerContext:
    def test_absent_everywhere_stays_none(self) -> None:
        resolved, lineage = _resolve(_task(agent={"type": "claude-code"}))
        assert resolved.simulation is None
        assert "simulation" not in lineage

    def test_variant_overrides_task_and_lineage_is_coarse(self) -> None:
        task = _task(
            agent={"type": "claude-code"},
            simulation=SimulationConfig(enabled=True, persona="a user", goal="get it done", max_turns=3),
        )
        resolved, lineage = _resolve(task, variant=ExperimentVariant(variant_id="v", simulation={"max_turns": 9}))
        assert resolved.simulation is not None
        assert resolved.simulation.max_turns == 9
        assert resolved.simulation.persona == "a user"
        assert lineage["simulation"].source == "variant"

    def test_experiment_defaults_fill_it_in_when_the_task_has_none(self) -> None:
        resolved, lineage = _resolve(
            _task(agent={"type": "claude-code"}),
            exp_defaults=ExperimentDefaults(simulation={"enabled": True, "persona": "a user", "goal": "get it done"}),
        )
        assert resolved.simulation is not None
        assert (resolved.simulation.enabled, resolved.simulation.persona) == (True, "a user")
        assert lineage["simulation"].source == "experiment-defaults"

    def test_a_variant_can_enable_simulation_on_a_plain_task(self) -> None:
        variant = ExperimentVariant(
            variant_id="v", simulation={"enabled": True, "persona": "a user", "goal": "get it done"}
        )
        resolved, lineage = _resolve(_task(agent={"type": "claude-code"}), variant=variant)
        assert resolved.simulation is not None
        assert resolved.simulation.enabled is True
        assert lineage["simulation"].source == "variant"

    @staticmethod
    def _scripted(variant: ExperimentVariant, defaults: ExperimentDefaults | None = None) -> TaskDefinition:
        """A three-turn scripted task through all five layers and the final validation."""
        task = _task(
            agent={"type": "claude-code"},
            initial_prompt=None,
            simulation=SimulationConfig(enabled=True, turns=["one", "two", "three"]),
        )
        experiment = ExperimentDefinition(experiment_id="test", defaults=defaults, variants=[variant])
        resolved, _lineage, _ = resolve_variant_task(_default_exp(), task, experiment, variant, PlanOptions())
        return resolved

    def test_a_variant_may_replace_the_script_with_one_of_another_length(self) -> None:
        resolved = self._scripted(ExperimentVariant(variant_id="v", simulation={"turns": ["only"]}))
        assert resolved.simulation is not None
        assert (resolved.simulation.turns, resolved.simulation.turn_limit) == (["only"], 1)

    def test_a_variant_prompt_on_a_scripted_task_is_refused(self) -> None:
        with pytest.raises(ValidationError, match=r"turns\[0\] is the first prompt"):
            self._scripted(ExperimentVariant(variant_id="v", initial_prompt="a replacement"))

    def test_an_experiment_mutation_on_a_scripted_task_is_refused(self) -> None:
        with pytest.raises(ValueError, match=r"a scripted task's from simulation\.turns"):
            self._scripted(
                ExperimentVariant(variant_id="v"),
                ExperimentDefaults(prompt_mutations=[{"type": "prefix", "content": "pre"}]),
            )

    def test_checker_context_merges_per_namespace(self) -> None:
        task = _task(agent={"type": "claude-code"}, checker_context={"api_route": {"model": "task-model"}})
        resolved, lineage = _resolve(
            task, variant=ExperimentVariant(variant_id="v", checker_context={"api_route": {"route": "direct"}})
        )
        assert resolved.checker_context is not None
        assert resolved.checker_context.api_route is not None
        assert resolved.checker_context.api_route.model == "task-model"
        assert resolved.checker_context.api_route.route == "direct"
        assert lineage["checker_context"].source == "variant"


class TestRepeats:
    def test_default_is_one_from_the_default_layer(self) -> None:
        _resolved, lineage = _resolve(_task(agent={"type": "claude-code"}))
        assert lineage["repeats"].value == 1
        assert lineage["repeats"].source == "default"

    def test_variant_beats_experiment_defaults(self) -> None:
        _resolved, lineage = _resolve(
            _task(agent={"type": "claude-code"}),
            exp_defaults=ExperimentDefaults(repeats=3),
            variant=ExperimentVariant(variant_id="v", repeats=5),
        )
        assert lineage["repeats"].value == 5
        assert lineage["repeats"].source == "variant"

    def test_cli_beats_every_layer_and_records_no_detail(self) -> None:
        experiment = ExperimentDefinition(
            experiment_id="t",
            defaults=ExperimentDefaults(repeats=3),
            variants=[ExperimentVariant(variant_id="v", repeats=5)],
        )
        _resolved, lineage, repeats = resolve_task_for_variant(
            _default_exp(),
            _task(agent={"type": "claude-code"}),
            experiment,
            experiment.variants[0],
            PlanOptions(repeats=2),
        )
        assert repeats == 2
        assert lineage["repeats"].source == "cli"
        assert lineage["repeats"].source_detail is None

    def test_over_the_padding_limit_raises(self) -> None:
        experiment = ExperimentDefinition(experiment_id="t", variants=[ExperimentVariant(variant_id="v", repeats=100)])
        with pytest.raises(ValueError, match="repeats must be <= 99"):
            resolve_task_for_variant(
                _default_exp(), _task(agent={"type": "claude-code"}), experiment, experiment.variants[0], PlanOptions()
            )


class TestReplicateCount:
    def test_repeats_decides_without_simulation(self) -> None:
        assert replicate_count(_task(agent={"type": "claude-code"}), 3) == 3

    def test_n_trials_beats_repeats_when_simulation_is_enabled(self) -> None:
        task = _task(
            agent={"type": "claude-code"},
            simulation=SimulationConfig(enabled=True, persona="p", goal="g", n_trials=5),
        )
        assert replicate_count(task, 2) == 5

    def test_a_single_trial_leaves_repeats_in_charge(self) -> None:
        task = _task(
            agent={"type": "claude-code"},
            simulation=SimulationConfig(enabled=True, persona="p", goal="g", n_trials=1),
        )
        assert replicate_count(task, 4) == 4

    def test_a_disabled_simulation_never_counts_trials(self) -> None:
        task = _task(
            agent={"type": "claude-code"},
            simulation=SimulationConfig(enabled=False, persona="p", goal="g", n_trials=5),
        )
        assert replicate_count(task, 2) == 2


class TestByType:
    """``by_type`` applies on the two experiment layers only, selected by the effective kind.

    These drive layers 1-5: ``--type`` selects an entry only once layer 5 has applied it.
    """

    def test_default_by_type_reaches_the_matching_kind_with_lineage(self) -> None:
        default = default_experiment(**{"claude-code": {"model": "claude-sonnet-4-6"}})
        resolved, lineage = resolve_through_five_layers(default, bare_task())
        assert resolved.agent is not None
        assert resolved.agent.model == "claude-sonnet-4-6"
        assert lineage["agent.model"].source == "default"
        assert lineage["agent.model"].source_detail == "by_type.claude-code"

    def test_cli_type_does_not_inherit_another_kinds_entry(self) -> None:
        default = default_experiment(**{"claude-code": {"model": "claude-sonnet-4-6", "permission_mode": "plan"}})
        resolved, _ = resolve_through_five_layers(default, bare_task(), agent_type="pi")
        assert resolved.agent is not None
        assert str(resolved.agent.type) == "pi"
        assert resolved.agent.model is None
        assert "permission_mode" not in resolved.agent.model_fields_set

    def test_cli_kind_selects_the_entry_over_the_task_type(self) -> None:
        default = default_experiment(pi={"model": "m-pi"}, codex={"model": "m-codex"})
        resolved, _ = resolve_through_five_layers(default, bare_task(type="pi"), agent_type="codex")
        assert resolved.agent is not None
        assert resolved.agent.model == "m-codex"

    def test_explicit_dash_d_type_beats_dash_dash_type(self) -> None:
        default = default_experiment(pi={"model": "m-pi"}, codex={"model": "m-codex"})
        resolved, _ = resolve_through_five_layers(
            default, bare_task(), agent_type="codex", overrides={"agent.type": "pi"}
        )
        assert resolved.agent is not None
        assert resolved.agent.model == "m-pi"

    def test_cli_kind_entry_may_carry_fields_only_that_kind_declares(self) -> None:
        """A kind-only field builds only if the CLI kind reached layers 1-4 as the seed."""
        default = default_experiment(pi={"thinking_level": "high"})
        resolved, lineage = resolve_through_five_layers(default, bare_task(), agent_type="pi")
        assert resolved.agent is not None
        assert resolved.agent.thinking_level == "high"  # type: ignore[attr-defined]
        assert lineage["agent.type"].source_detail == "--type"

    def test_cli_kind_drops_nothing_from_a_task_of_another_kind(self) -> None:
        default = default_experiment(**{"claude-code": {"sdk_options": {"effort": "high"}}})
        resolved, _ = resolve_through_five_layers(default, bare_task(type="pi"), agent_type="claude-code")
        assert resolved.agent is not None
        assert resolved.agent.sdk_options == {"effort": "high"}  # type: ignore[attr-defined]

    def test_task_value_beats_by_type(self) -> None:
        default = default_experiment(**{"claude-code": {"model": "claude-sonnet-4-6"}})
        resolved, lineage = resolve_through_five_layers(default, bare_task(type="claude-code", model="task-model"))
        assert resolved.agent is not None
        assert resolved.agent.model == "task-model"
        assert lineage["agent.model"].source == "task"

    def test_experiment_by_type_beats_default_by_type(self) -> None:
        default = default_experiment(**{"claude-code": {"model": "default-model"}})
        experiment = ExperimentDefinition(
            experiment_id="exp",
            defaults=ExperimentDefaults(agent={"by_type": {"claude-code": {"model": "exp-model"}}}),
            variants=[ExperimentVariant(variant_id="v")],
        )
        resolved, lineage = resolve_through_five_layers(default, bare_task(), experiment)
        assert resolved.agent is not None
        assert resolved.agent.model == "exp-model"
        assert lineage["agent.model"].source == "experiment-defaults"
        assert lineage["agent.model"].source_detail == "by_type.claude-code"

    def test_an_unregistered_kind_is_refused(self) -> None:
        default = default_experiment(**{"not-installed": {"model": "x"}, "claude-code": {"model": "m"}})
        with pytest.raises(ValueError, match=r"^default agent\.by_type\.not-installed: 'not-installed' is") as caught:
            resolve_through_five_layers(default, bare_task())
        assert "is the providing plugin installed?" in str(caught.value)

    def test_an_uninstalled_kind_names_its_extra(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(agent_config, "package_extras", lambda: ("all", "not-installed"))
        default = default_experiment(**{"not-installed": {"model": "x"}})
        with pytest.raises(ValueError, match=r"^default agent\.by_type\.not-installed: 'not-installed' is") as caught:
            resolve_through_five_layers(default, bare_task())
        assert str(caught.value).endswith("; pip install 'coder-eval[not-installed]' installs it")

    def test_a_key_the_kind_removed_gives_the_kinds_hint(self) -> None:
        default = default_experiment(codex={"sdk_options": {"effort": "high"}})
        with pytest.raises(MergeError, match=r"^sdk_options is not a field of the codex agent; set agent\.effort\.$"):
            resolve_through_five_layers(default, bare_task())

    def test_a_field_foreign_to_the_kind_is_refused(self) -> None:
        default = default_experiment(**{"claude-code": {"permision_mode": "plan"}})
        with pytest.raises(MergeError, match="did you mean 'permission_mode'") as caught:
            resolve_through_five_layers(default, bare_task())
        assert "under 'default agent.by_type.claude-code'" in str(caught.value)

    @pytest.mark.parametrize("layer", ["defaults", "variant"])
    def test_an_experiment_system_prompt_file_is_refused_and_names_system_prompt(self, layer: str) -> None:
        agent = {"system_prompt_file": "p.md"}
        with pytest.raises(
            MergeError, match="system_prompt_file is not a field; paste the file's text into system_prompt"
        ):
            _resolve(
                _task(agent={"type": "claude-code"}),
                exp_defaults=ExperimentDefaults(agent=agent) if layer == "defaults" else None,
                variant=ExperimentVariant(variant_id="v", agent=agent) if layer == "variant" else None,
            )

    def test_an_unselected_installed_kind_is_field_checked(self) -> None:
        experiment = ExperimentDefinition(
            experiment_id="exp",
            defaults=ExperimentDefaults(agent={"by_type": {"pi": {"modle": "m"}}}),
            variants=[ExperimentVariant(variant_id="v")],
        )
        with pytest.raises(MergeError, match=r"under 'experiment-defaults agent\.by_type\.pi'; did you mean 'model'"):
            resolve_through_five_layers(default_experiment(), bare_task(type="claude-code"), experiment)

    def test_a_field_only_another_kind_declares_is_refused(self) -> None:
        default = default_experiment(**{"claude-code": {"thinking_level": "high"}})
        with pytest.raises(MergeError, match="unknown field 'thinking_level'"):
            resolve_through_five_layers(default, bare_task())

    def test_a_validation_alias_is_refused_as_the_merge_walk_refuses_it(self) -> None:
        """The selected entry reaches the merge walk, which knows field names only; so does the check."""
        default = default_experiment(pi={"additional_ignore_patterns": ["*.log"]})
        with pytest.raises(MergeError, match="did you mean 'ignore_patterns'"):
            resolve_through_five_layers(default, bare_task())

    @pytest.mark.parametrize("by_type", ["pi", {"pi": "not-a-mapping"}])
    def test_non_mapping_is_rejected(self, by_type: Any) -> None:
        default = default_experiment()
        assert default.defaults is not None
        assert default.defaults.agent is not None
        default.defaults.agent["by_type"] = by_type
        with pytest.raises(ValueError, match=r"default agent\.by_type must map"):
            resolve_through_five_layers(default, bare_task())

    def test_entry_setting_type_is_rejected(self) -> None:
        default = default_experiment(pi={"type": "codex"})
        with pytest.raises(ValueError, match=r"by_type\.pi must not set 'type'"):
            resolve_through_five_layers(default, bare_task())

    def test_a_variant_that_sets_by_type_is_a_merge_error(self) -> None:
        experiment = ExperimentDefinition(
            experiment_id="exp",
            variants=[ExperimentVariant(variant_id="v", agent={"by_type": {"claude-code": {"model": "m"}}})],
        )
        with pytest.raises(MergeError, match="unknown field 'by_type'"):
            resolve_through_five_layers(default_experiment(), bare_task(type="claude-code"), experiment)

    def test_a_task_that_sets_by_type_is_rejected_at_load(self) -> None:
        """A task YAML has no ``by_type``: ``TaskDefinition`` forbids the unknown agent field."""
        with pytest.raises(ValidationError, match="by_type"):
            bare_task(type="claude-code", by_type={"claude-code": {"model": "m"}})


class TestPrecedenceChain:
    """The remaining precedence cases, per layer."""

    def test_task_overrides_experiment_defaults(self) -> None:
        resolved, lineage = _resolve(
            _task(agent={"type": "claude-code", "model": "task-model"}),
            exp_defaults=ExperimentDefaults(agent={"model": "exp-model"}),
        )
        assert resolved.agent is not None
        assert resolved.agent.model == "task-model"
        assert lineage["agent.model"].source == "task"

    def test_variant_overrides_experiment_defaults(self) -> None:
        resolved, lineage = _resolve(
            _task(agent={"type": "claude-code"}),
            exp_defaults=ExperimentDefaults(agent={"model": "exp-model"}),
            variant=ExperimentVariant(variant_id="v", agent={"model": "variant-model"}),
        )
        assert resolved.agent is not None
        assert resolved.agent.model == "variant-model"
        assert lineage["agent.model"].source == "variant"

    def test_full_precedence_chain(self) -> None:
        """Every layer sets the same field; the highest one wins and owns the lineage."""
        resolved, lineage = _resolve(
            _task(agent={"type": "claude-code", "model": "task-model"}),
            exp_defaults=ExperimentDefaults(agent={"model": "exp-model"}),
            variant=ExperimentVariant(variant_id="v", agent={"model": "variant-model"}),
        )
        assert resolved.agent is not None
        assert resolved.agent.model == "variant-model"
        assert lineage["agent.model"].source == "variant"

    def test_list_fields_replace_atomically(self) -> None:
        resolved, _lineage = _resolve(
            _task(agent={"type": "claude-code", "allowed_tools": ["Read", "Write", "Bash"]}),
            variant=ExperimentVariant(variant_id="limited", agent={"allowed_tools": ["Read", "Bash"]}),
        )
        assert resolved.agent is not None
        assert resolved.agent.allowed_tools == ["Read", "Bash"]

    def test_disallowed_tools_from_experiment_defaults(self) -> None:
        resolved, lineage = _resolve(
            _task(agent={"type": "claude-code"}),
            exp_defaults=ExperimentDefaults(agent={"disallowed_tools": ["TodoWrite"]}),
        )
        assert resolved.agent is not None
        assert resolved.agent.disallowed_tools == ["TodoWrite"]
        assert lineage["agent.disallowed_tools"].source == "experiment-defaults"

    def test_disallowed_tools_from_variant_overrides_defaults(self) -> None:
        resolved, _lineage = _resolve(
            _task(agent={"type": "claude-code"}),
            exp_defaults=ExperimentDefaults(agent={"disallowed_tools": ["TodoWrite"]}),
            variant=ExperimentVariant(variant_id="v", agent={"disallowed_tools": ["Bash"]}),
        )
        assert resolved.agent is not None
        assert resolved.agent.disallowed_tools == ["Bash"]

    def test_disallowed_tools_from_task_overrides_experiment(self) -> None:
        resolved, _lineage = _resolve(
            _task(agent={"type": "claude-code", "disallowed_tools": ["Bash"]}),
            exp_defaults=ExperimentDefaults(agent={"disallowed_tools": ["TodoWrite"]}),
        )
        assert resolved.agent is not None
        assert resolved.agent.disallowed_tools == ["Bash"]

    def test_resolved_task_preserves_non_agent_fields(self) -> None:
        resolved, _lineage = _resolve(_task(agent={"type": "claude-code"}, task_id="my-task", description="My test"))
        assert resolved.task_id == "my-task"
        assert resolved.description == "My test"
        assert len(resolved.success_criteria) == 1

    def test_a_pydantic_default_is_never_tracked_in_lineage(self) -> None:
        """Only a value a layer actually wrote appears — the `exclude_unset` seeding contract."""
        _resolved, lineage = _resolve(_task(agent={"type": "claude-code"}))
        assert "agent.ignore_patterns" not in lineage
        assert "agent.allowed_tools" not in lineage


class TestDefaultExperimentScalars:
    def test_default_experiment_run_limits_apply(self) -> None:
        default_exp = _default_exp(run_limits=RunLimits(task_timeout=600, turn_timeout=120))
        experiment = ExperimentDefinition(experiment_id="t", variants=[ExperimentVariant(variant_id="v")])
        resolved, lineage, _ = resolve_task_for_variant(
            default_exp, _task(agent={"type": "claude-code"}), experiment, experiment.variants[0], PlanOptions()
        )
        assert resolved.run_limits is not None
        assert resolved.run_limits.task_timeout == 600
        assert resolved.run_limits.turn_timeout == 120
        assert lineage["run_limits.task_timeout"].source == "default"

    def test_experiment_defaults_override_default_experiment_scalars(self) -> None:
        default_exp = _default_exp(run_limits=RunLimits(task_timeout=600))
        resolved, lineage = _resolve(
            _task(agent={"type": "claude-code"}),
            exp_defaults=ExperimentDefaults(run_limits=RunLimits(task_timeout=700)),
        )
        assert resolved.run_limits is not None
        assert resolved.run_limits.task_timeout == 700
        assert lineage["run_limits.task_timeout"].source == "experiment-defaults"
        assert default_exp is not None

    def test_an_explicit_task_timeout_is_not_overwritten_by_the_default_experiment(self) -> None:
        default_exp = _default_exp(run_limits=RunLimits(task_timeout=600))
        experiment = ExperimentDefinition(experiment_id="t", variants=[ExperimentVariant(variant_id="v")])
        resolved, _lineage, _ = resolve_task_for_variant(
            default_exp,
            _task(agent=None, run_limits=RunLimits(task_timeout=900)),
            experiment,
            experiment.variants[0],
            PlanOptions(),
        )
        assert resolved.run_limits is not None
        assert resolved.run_limits.task_timeout == 900

    def test_a_variant_overrides_default_experiment_scalars(self) -> None:
        default_exp = _default_exp(run_limits=RunLimits(task_timeout=600))
        experiment = ExperimentDefinition(
            experiment_id="t", variants=[ExperimentVariant(variant_id="v", run_limits=RunLimits(task_timeout=800))]
        )
        resolved, lineage, _ = resolve_task_for_variant(
            default_exp, _task(agent={"type": "claude-code"}), experiment, experiment.variants[0], PlanOptions()
        )
        assert resolved.run_limits is not None
        assert resolved.run_limits.task_timeout == 800
        assert lineage["run_limits.task_timeout"].source == "variant"

    def test_a_legacy_turn_timeout_under_agent_fails_loudly(self) -> None:
        """The hoist shim is gone: `agent.turn_timeout` is an unknown field, not a silent move."""
        default_exp = ExperimentDefinition(
            experiment_id="default",
            defaults=ExperimentDefaults(agent={"type": "claude-code", "turn_timeout": 300}),
            variants=[ExperimentVariant(variant_id="default")],
        )
        experiment = ExperimentDefinition(experiment_id="t", variants=[ExperimentVariant(variant_id="v")])
        with pytest.raises(ValueError, match="turn_timeout"):
            resolve_task_for_variant(default_exp, _task(agent=None), experiment, experiment.variants[0], PlanOptions())


class TestSdkOptionsMerge:
    def _resolve_opts(
        self,
        default_opts: dict[str, Any] | None = None,
        exp_opts: dict[str, Any] | None = None,
        task_opts: dict[str, Any] | None = None,
        variant_opts: dict[str, Any] | None = None,
    ) -> tuple[TaskDefinition, dict[str, LineageEntry]]:
        default_agent: dict[str, Any] = {"type": "claude-code", "permission_mode": "acceptEdits"}
        if default_opts is not None:
            default_agent["sdk_options"] = default_opts
        default_exp = ExperimentDefinition(
            experiment_id="default",
            defaults=ExperimentDefaults(agent=default_agent),
            variants=[ExperimentVariant(variant_id="default")],
        )
        task_agent: dict[str, Any] = {"type": "claude-code"}
        if task_opts is not None:
            task_agent["sdk_options"] = task_opts
        experiment = ExperimentDefinition(
            experiment_id="t",
            defaults=ExperimentDefaults(agent={"sdk_options": exp_opts}) if exp_opts is not None else None,
            variants=[
                ExperimentVariant(
                    variant_id="v", agent={"sdk_options": variant_opts} if variant_opts is not None else None
                )
            ],
        )
        resolved, lineage, _ = resolve_task_for_variant(
            default_exp, _task(agent=task_agent), experiment, experiment.variants[0], PlanOptions()
        )
        return resolved, lineage

    def test_no_layer_sets_anything(self) -> None:
        resolved, lineage = self._resolve_opts()
        assert resolved.agent is not None
        assert resolved.agent.sdk_options == {}  # type: ignore[union-attr]
        assert [k for k in lineage if k.startswith("agent.sdk_options.")] == []

    def test_explicit_empty_dict_is_noop_not_clear(self) -> None:
        """The merge is additive: an explicit `{}` neither wipes a lower layer nor raises."""
        resolved, lineage = self._resolve_opts(default_opts={"effort": "low"}, variant_opts={})
        assert resolved.agent is not None
        assert resolved.agent.sdk_options == {"effort": "low"}  # type: ignore[union-attr]
        assert lineage["agent.sdk_options.effort"].source == "default"

        resolved, lineage = self._resolve_opts(exp_opts={"max_thinking_tokens": 1024}, task_opts={})
        assert resolved.agent is not None
        assert resolved.agent.sdk_options == {"max_thinking_tokens": 1024}  # type: ignore[union-attr]
        assert lineage["agent.sdk_options.max_thinking_tokens"].source == "experiment-defaults"


class TestSandboxAndTemplateEdges:
    def test_no_template_sources_anywhere_leaves_it_unset(self) -> None:
        resolved, _lineage = _resolve(_task(agent={"type": "claude-code"}))
        assert resolved.sandbox.template_sources is None

    def test_a_repo_source_in_a_variant_after_task_sources_is_rejected(self) -> None:
        from coder_eval.schema.inputs.templates import RepoSource

        task = _task(
            agent={"type": "claude-code"},
            sandbox={"driver": "tempdir", "template_sources": [{"type": "template_dir", "path": "/base"}]},
        )
        with pytest.raises(ValueError, match="RepoSource must be the first element"):
            _resolve(
                task,
                variant=ExperimentVariant(
                    variant_id="bad", template_sources=[RepoSource(url="https://example.invalid/repo.git")]
                ),
            )

    def test_the_tasks_own_sandbox_is_used_when_no_layer_sets_one(self) -> None:
        """No sandbox layer contributes, so `resolve_root` returns None and the task's own
        (default) sandbox stands in — `resolved.sandbox` is never None."""
        bare_default = ExperimentDefinition(
            experiment_id="default",
            defaults=ExperimentDefaults(agent={"type": "claude-code"}),
            variants=[ExperimentVariant(variant_id="default")],
        )
        experiment = ExperimentDefinition(experiment_id="t", variants=[ExperimentVariant(variant_id="v")])
        task = TaskDefinition(
            task_id="t",
            description="d",
            initial_prompt="do it",
            agent={"type": "claude-code"},  # type: ignore[arg-type]
            success_criteria=[{"type": "file_exists", "description": "c", "path": "out.txt"}],  # type: ignore[list-item]
        )
        assert task.sandbox.model_dump(exclude_unset=True) == {}
        resolved, _lineage, _ = resolve_task_for_variant(
            bare_default, task, experiment, experiment.variants[0], PlanOptions()
        )
        assert resolved.sandbox is task.sandbox

    def test_top_level_experiment_template_sources_still_resolve(self) -> None:
        resolved, _lineage = _resolve(
            _task(agent={"type": "claude-code"}),
            exp_defaults=ExperimentDefaults(
                sandbox=SandboxConfig(mock_path_dirs=["exp"]), template_sources=[TemplateDirSource(path="/exp")]
            ),
        )
        assert resolved.sandbox.mock_path_dirs == ["exp"]
        assert [s.path for s in resolved.sandbox.template_sources or []] == ["/exp"]  # type: ignore[union-attr]

    def test_task_sandbox_overrides_experiment_other_fields(self) -> None:
        resolved, _lineage = _resolve(
            _task(agent={"type": "claude-code"}, sandbox=SandboxConfig(driver="docker", mock_path_dirs=["task"])),
            exp_defaults=ExperimentDefaults(sandbox=SandboxConfig(mock_path_dirs=["exp"])),
        )
        assert resolved.sandbox.mock_path_dirs == ["task"]


class TestPrePostRunEdges:
    def test_experiment_defaults_only_pre_run(self) -> None:
        resolved, _ = _resolve(
            _task(agent={"type": "claude-code"}),
            exp_defaults=ExperimentDefaults(pre_run=[{"command": "exp"}]),  # type: ignore[list-item]
        )
        assert [c.command for c in resolved.pre_run] == ["exp"]

    def test_experiment_defaults_only_post_run(self) -> None:
        resolved, _ = _resolve(
            _task(agent={"type": "claude-code"}),
            exp_defaults=ExperimentDefaults(post_run=[{"command": "exp"}]),  # type: ignore[list-item]
        )
        assert [c.command for c in resolved.post_run] == ["exp"]

    def test_task_pre_run_only(self) -> None:
        resolved, _ = _resolve(_task(agent={"type": "claude-code"}, pre_run=[{"command": "task"}]))
        assert [c.command for c in resolved.pre_run] == ["task"]

    def test_no_pre_run_anywhere(self) -> None:
        resolved, _ = _resolve(_task(agent={"type": "claude-code"}))
        assert resolved.pre_run == []

    def test_no_post_run_anywhere(self) -> None:
        resolved, _ = _resolve(_task(agent={"type": "claude-code"}))
        assert resolved.post_run == []


class TestUnificationInvariant:
    """``resolve(P as a config layer) == resolve(P as -D)``, for every root."""

    def test_agent_sdk_options(self) -> None:
        a, _ = _resolve(
            _task(agent={"type": "claude-code"}),
            variant=ExperimentVariant(variant_id="v", agent={"sdk_options": {"effort": "high"}}),
        )
        b, _ = _resolve(_task(agent={"type": "claude-code"}))
        apply_overrides(b, {"agent.sdk_options.effort": "high"})
        assert a.agent is not None
        assert b.agent is not None
        assert a.agent.model_dump() == b.agent.model_dump()
        assert a.agent.sdk_options == {"effort": "high"}  # type: ignore[union-attr]

    def test_run_limits_max_tool_calls(self) -> None:
        a, _ = _resolve(
            _task(agent={"type": "claude-code"}),
            variant=ExperimentVariant(variant_id="v", run_limits=RunLimits(max_tool_calls=5)),
        )
        b, _ = _resolve(_task(agent={"type": "claude-code"}))
        apply_overrides(b, {"run_limits.max_tool_calls": 5})
        assert a.run_limits is not None
        assert b.run_limits is not None
        assert a.run_limits.model_dump() == b.run_limits.model_dump()

    def test_sandbox_driver(self) -> None:
        a, _ = _resolve(
            _task(agent={"type": "claude-code"}),
            variant=ExperimentVariant(variant_id="v", sandbox=SandboxConfig(driver="docker")),
        )
        b, _ = _resolve(_task(agent={"type": "claude-code"}))
        apply_overrides(b, {"sandbox.driver": "docker"})
        assert a.sandbox.model_dump() == b.sandbox.model_dump()

    def test_sandbox_template_sources_append(self) -> None:
        a, _ = _resolve(
            _task(agent={"type": "claude-code"}),
            variant=ExperimentVariant(variant_id="v", template_sources=[TemplateDirSource(path="/x")]),
        )
        b, _ = _resolve(_task(agent={"type": "claude-code"}))
        apply_overrides(b, {"sandbox.template_sources": [{"type": "template_dir", "path": "/x"}]})
        assert a.sandbox.model_dump() == b.sandbox.model_dump()

    def test_sandbox_docker_env_passthrough_extra_append(self) -> None:
        task = _task(agent={"type": "claude-code"}, sandbox=SandboxConfig(driver="docker"))
        a, _ = _resolve(
            task,
            exp_defaults=ExperimentDefaults(
                sandbox=SandboxConfig(docker=DockerDriverConfig(env_passthrough_extra=["Y"]))
            ),
        )
        b, _ = _resolve(_task(agent={"type": "claude-code"}, sandbox=SandboxConfig(driver="docker")))
        apply_overrides(b, {"sandbox.docker.env_passthrough_extra": ["Y"]})
        assert a.sandbox.model_dump() == b.sandbox.model_dump()
        assert a.sandbox.docker.env_passthrough_extra == ["Y"]

    def test_sandbox_template_sources_append_with_lower_contribution(self) -> None:
        """The strongest append case: the task already contributed, and P adds more."""

        def base_task() -> TaskDefinition:
            return _task(
                agent={"type": "claude-code"},
                sandbox=SandboxConfig(driver="tempdir", template_sources=[TemplateDirSource(path="/base")]),
            )

        a, _ = _resolve(
            base_task(), variant=ExperimentVariant(variant_id="v", template_sources=[TemplateDirSource(path="/x")])
        )
        b, _ = _resolve(base_task())
        apply_overrides(b, {"sandbox.template_sources": [{"type": "template_dir", "path": "/x"}]})
        assert a.sandbox.model_dump() == b.sandbox.model_dump()
        assert a.sandbox.template_sources is not None
        assert [s.path for s in a.sandbox.template_sources] == ["/base", "/x"]  # type: ignore[union-attr]

    def test_sandbox_partial_nested_limits_preserves_sibling(self) -> None:
        task = _task(
            agent={"type": "claude-code"},
            sandbox=SandboxConfig(driver="docker", limits=ResourceLimits(max_memory_mb=512)),
        )
        a, _ = _resolve(task, exp_defaults=ExperimentDefaults(sandbox=SandboxConfig(limits=ResourceLimits(timeout=60))))
        b, _ = _resolve(
            _task(
                agent={"type": "claude-code"},
                sandbox=SandboxConfig(driver="docker", limits=ResourceLimits(max_memory_mb=512)),
            )
        )
        apply_overrides(b, {"sandbox.limits.timeout": 60})
        assert a.sandbox.model_dump() == b.sandbox.model_dump()
        assert a.sandbox.limits.timeout == 60
        assert a.sandbox.limits.max_memory_mb == 512


class TestSeedSafety:
    def test_exclude_unset_seeded_roots_have_no_append_fields(self) -> None:
        """``agent`` and ``run_limits`` seed layer 5 with ``exclude_unset``, which is only safe
        while neither declares an ``append`` field — an append needs the full resolved list as
        its base. ``sandbox`` uses a full dump precisely because it has append fields."""
        for root in ("agent", "run_limits"):
            for model in _root_model_types(root):
                for name, field_info in model.model_fields.items():
                    assert merge_strategy_of(field_info) != "append", (
                        f"{root}.{name} declares strategy='append', but {root} seeds layer 5 with "
                        "exclude_unset. Switch that seed to a full model_dump() or the unification "
                        "invariant breaks silently for this field."
                    )


class TestLineageParity:
    def test_layer5_preserves_untouched_layers_1_4_lineage(self) -> None:
        task = _task(
            agent={"type": "claude-code", "sdk_options": {"effort": "high"}},
            run_limits=RunLimits(task_timeout=300),
        )
        experiment = ExperimentDefinition(
            experiment_id="test",
            defaults=ExperimentDefaults(
                agent={"model": "base-model"},
                run_limits=RunLimits(turn_timeout=60),
                sandbox=SandboxConfig(driver="docker"),
            ),
            variants=[ExperimentVariant(variant_id="v", agent={"model": HAIKU})],
        )
        resolved, lineage, _ = resolve_task_for_variant(
            _default_exp(), task, experiment, experiment.variants[0], PlanOptions()
        )
        before = copy.deepcopy(lineage)
        apply_overrides(resolved, {"run_limits.turn_timeout": 45}, lineage=lineage)

        assert lineage["run_limits.turn_timeout"].source == "cli"
        assert lineage["run_limits.turn_timeout"].source_detail == "-D run_limits.turn_timeout"
        for key, entry in before.items():
            if key == "run_limits.turn_timeout":
                continue
            assert lineage[key] == entry, f"lineage for {key!r} changed: {before[key]} -> {lineage[key]}"


class TestResolveVariantTaskRevalidation:
    """Exactly one validation, through an ``exclude_unset`` dump."""

    def _resolve(self, task: TaskDefinition, options: PlanOptions | None = None, **kw: Any) -> TaskDefinition:
        options = options or PlanOptions()
        experiment = ExperimentDefinition(experiment_id="t", variants=[ExperimentVariant(variant_id="v")])
        resolved, _lineage, _repeats = resolve_variant_task(
            _default_exp(),
            task,
            experiment,
            experiment.variants[0],
            options,
            **kw,
        )
        return resolved

    def test_validation_runs_exactly_once(self, monkeypatch: pytest.MonkeyPatch) -> None:
        calls = 0
        original = ResolvedTask.model_validate

        def counting(*args: Any, **kwargs: Any) -> TaskDefinition:
            nonlocal calls
            calls += 1
            return original(*args, **kwargs)

        monkeypatch.setattr(ResolvedTask, "model_validate", counting)
        self._resolve(_task(agent={"type": "claude-code"}), PlanOptions())
        assert calls == 1

    def test_revalidation_keeps_fields_set(self) -> None:
        """A codex task that never set permission_mode still reads as not set afterwards — a
        full-dump re-validation would mark every field set and break the contract check.

        The default experiment is deliberately not used here: it sets
        ``permission_mode`` itself, which would make the field legitimately set.
        """
        bare_default = ExperimentDefinition(
            experiment_id="default",
            defaults=ExperimentDefaults(agent={"type": "claude-code"}),
            variants=[ExperimentVariant(variant_id="default")],
        )
        experiment = ExperimentDefinition(experiment_id="t", variants=[ExperimentVariant(variant_id="v")])
        resolved, _lineage, _repeats = resolve_variant_task(
            bare_default,
            _task(agent={"type": "codex", "model": "gpt-5-codex"}),
            experiment,
            experiment.variants[0],
            PlanOptions(),
        )
        assert resolved.agent is not None
        assert "permission_mode" not in resolved.agent.model_fields_set
        assert resolved.agent.model_fields_set == {"type", "model"}

    def test_the_revalidation_changes_nothing_about_the_task(self) -> None:
        """The re-validation exists to run validators, not to alter values.

        Driven through ``resolve_variant_task`` so it senses line 478 itself: the same task
        resolved through layers 1-4 only must dump identically.
        """
        task = _task(agent={"type": "claude-code", "model": "m"})
        experiment = ExperimentDefinition(experiment_id="t", variants=[ExperimentVariant(variant_id="v")])
        before, _lineage, _ = resolve_task_for_variant(
            _default_exp(), task, experiment, experiment.variants[0], PlanOptions()
        )
        after = self._resolve(_task(agent={"type": "claude-code", "model": "m"}), PlanOptions())
        assert after.model_dump(mode="json") == before.model_dump(mode="json")
        assert after.agent is not None
        assert after.agent.model_fields_set == before.agent.model_fields_set  # type: ignore[union-attr]

    def test_a_retyped_none_task_without_a_prompt_raises_validation_error(self) -> None:
        """The fixture's ValidationError class: a `none` task retyped to a real kind has no
        prompt, and the re-validation is where that surfaces."""
        from pydantic import ValidationError

        none_task = _task(agent={"type": "none"}, initial_prompt=None)
        with pytest.raises(ValidationError):
            self._resolve(none_task, PlanOptions(agent_type="pi"))


class TestApplyCliOverridesGuards:
    def test_a_task_without_an_agent_raises(self) -> None:
        from coder_eval.resolve.layers import apply_cli_overrides

        task = _task(agent=None)
        with pytest.raises(ValueError, match="has no agent config"):
            apply_cli_overrides(task, PlanOptions())


class TestTheVariantOverlay:
    """A variant's ``sandbox``, ``pre_run`` and ``post_run`` sit above the task's."""

    @staticmethod
    def _all_four(variant: ExperimentVariant) -> tuple[TaskDefinition, dict[str, LineageEntry]]:
        default = _default_exp(pre_run=[{"command": "default-pre"}], post_run=[{"command": "default-post"}])
        experiment = ExperimentDefinition(
            experiment_id="exp",
            defaults=ExperimentDefaults(pre_run=[{"command": "exp-pre"}], post_run=[{"command": "exp-post"}]),  # type: ignore[list-item]
            variants=[variant],
        )
        task = _task(
            agent={"type": "claude-code"}, pre_run=[{"command": "task-pre"}], post_run=[{"command": "task-post"}]
        )
        resolved, lineage, _ = resolve_task_for_variant(default, task, experiment, variant, PlanOptions())
        return resolved, lineage

    def test_a_variant_pre_run_runs_last_and_its_post_run_first(self) -> None:
        resolved, _ = self._all_four(
            ExperimentVariant(
                variant_id="v",
                pre_run=[{"command": "variant-pre"}],  # type: ignore[list-item]
                post_run=[{"command": "variant-post"}],  # type: ignore[list-item]
            )
        )
        assert [c.command for c in resolved.pre_run] == ["default-pre", "exp-pre", "task-pre", "variant-pre"]
        assert [c.command for c in resolved.post_run] == ["variant-post", "task-post", "exp-post", "default-post"]

    def test_a_variant_sandbox_merges_above_the_task_and_names_the_variant(self) -> None:
        resolved, lineage = _resolve(
            _task(agent={"type": "claude-code"}, sandbox=SandboxConfig(driver="tempdir", mock_path_dirs=["task"])),
            exp_defaults=ExperimentDefaults(sandbox=SandboxConfig(driver="tempdir")),
            variant=ExperimentVariant(variant_id="dock", sandbox=SandboxConfig(driver="docker")),
        )
        assert resolved.sandbox.driver == "docker"
        assert resolved.sandbox.mock_path_dirs == ["task"]
        assert lineage["sandbox.driver"] == LineageEntry(value="docker", source="variant", source_detail="dock")
        assert lineage["sandbox.mock_path_dirs"].source == "task"

    def test_a_variant_docker_block_field_merges_with_the_task_docker_block(self) -> None:
        resolved, lineage = _resolve(
            _task(
                agent={"type": "claude-code"},
                sandbox=SandboxConfig(driver="docker", docker=DockerDriverConfig(network="none")),
            ),
            variant=ExperimentVariant(variant_id="v", sandbox=SandboxConfig(docker=DockerDriverConfig(image="img:1"))),
        )
        assert (resolved.sandbox.docker.image, resolved.sandbox.docker.network) == ("img:1", "none")
        assert lineage["sandbox.docker"].source == "variant"

    def test_a_variant_docker_image_on_a_tempdir_task_stays_tempdir_and_unused(self) -> None:
        """No driver change: the docker block is kept, and ``driver: tempdir`` ignores it, as for a task."""
        resolved, lineage = _resolve(
            _task(agent={"type": "claude-code"}, sandbox=SandboxConfig(driver="tempdir")),
            variant=ExperimentVariant(variant_id="v", sandbox=SandboxConfig(docker=DockerDriverConfig(image="img:1"))),
        )
        assert resolved.sandbox.driver == "tempdir"
        assert resolved.sandbox.docker.image == "img:1"
        assert lineage["sandbox.driver"].source == "task"

    def test_the_cli_driver_beats_a_variant_driver(self) -> None:
        experiment = ExperimentDefinition(
            experiment_id="exp",
            variants=[ExperimentVariant(variant_id="v", sandbox=SandboxConfig(driver="docker"))],
        )
        resolved, lineage = resolve_through_five_layers(
            default_experiment(),
            _task(agent={"type": "claude-code"}),
            experiment,
            overrides={"sandbox.driver": "tempdir"},
        )
        assert resolved.sandbox.driver == "tempdir"
        assert lineage["sandbox.driver"].source == "cli"

    def test_a_variant_template_source_still_appends_after_the_task_and_the_defaults(self) -> None:
        resolved, _ = _resolve(
            _task(
                agent={"type": "claude-code"}, sandbox={"template_sources": [{"type": "template_dir", "path": "/task"}]}
            ),
            exp_defaults=ExperimentDefaults(template_sources=[TemplateDirSource(path="/exp")]),
            variant=ExperimentVariant(
                variant_id="v", sandbox=SandboxConfig(driver="docker"), template_sources=[TemplateDirSource(path="/v")]
            ),
        )
        assert resolved.sandbox.driver == "docker"
        assert [s.path for s in resolved.sandbox.template_sources or []] == ["/task", "/exp", "/v"]  # type: ignore[union-attr]
