"""Layer 5: scalar parsing, the alias/`-D` override map, and applying it to a resolved task."""

from __future__ import annotations

import re
from typing import Any

import pytest

from coder_eval.resolve.overrides import (
    OverrideError,
    apply_overrides,
    build_overrides,
    cli_agent_type,
    parse_override,
    parse_scalar,
)
from coder_eval.schema.inputs.agent_config import BaseAgentConfig, parse_agent_config
from coder_eval.schema.inputs.limits import RunLimits
from coder_eval.schema.inputs.sandbox import DockerDriverConfig, SandboxConfig
from coder_eval.schema.inputs.task import TaskDefinition
from coder_eval.schema.records.plan import LineageEntry
from coder_eval_claude.config import ClaudeCodeAgentConfig
from coder_eval_codex.config import CodexAgentConfig


def _make_task(
    agent: BaseAgentConfig | None = None,
    run_limits: RunLimits | None = None,
    sandbox: SandboxConfig | None = None,
) -> TaskDefinition:
    return TaskDefinition(
        task_id="t",
        description="x",
        initial_prompt="hi",
        agent=agent if agent is not None else parse_agent_config(type="claude-code"),
        sandbox=sandbox if sandbox is not None else SandboxConfig(driver="tempdir"),
        success_criteria=[{"type": "file_exists", "path": "f.txt", "description": "x"}],  # type: ignore[list-item]
        run_limits=run_limits,
    )


def _overrides(**kwargs: Any) -> dict[str, Any]:
    base: dict[str, Any] = {"model": None, "driver": None, "agent_type": None, "set_overrides": []}
    base.update(kwargs)
    return build_overrides(**base)


class TestParseScalar:
    def test_int(self) -> None:
        assert parse_scalar("30") == 30

    def test_true_canonical_bool(self) -> None:
        assert parse_scalar("true") is True

    def test_truthy_alias_stays_string(self) -> None:
        assert parse_scalar("on") == "on"

    def test_null_is_none(self) -> None:
        assert parse_scalar("null") is None

    def test_flow_list(self) -> None:
        assert parse_scalar("[a,b]") == ["a", "b"]

    def test_invalid_yaml_raises(self) -> None:
        with pytest.raises(OverrideError, match="not valid YAML"):
            parse_scalar("{unclosed: ")


class TestParseOverride:
    def test_first_equals_split(self) -> None:
        path, value = parse_override("agent.model=a=b")
        assert path == "agent.model"
        assert value == "a=b"

    def test_missing_equals_raises(self) -> None:
        with pytest.raises(OverrideError, match="PATH=VALUE"):
            parse_override("agent.model")

    def test_empty_path_raises(self) -> None:
        with pytest.raises(OverrideError, match="path cannot be empty"):
            parse_override("=x")

    def test_empty_value_is_none(self) -> None:
        path, value = parse_override("agent.model=")
        assert path == "agent.model"
        assert value is None


class TestBuildOverridesAliasParity:
    """``--model`` and ``--driver`` are the only surviving aliases; everything else is ``-D``."""

    def test_model_alias_matches_dash_d(self) -> None:
        assert _overrides(model="opus") == _overrides(set_overrides=["agent.model=opus"])

    def test_driver_alias_matches_dash_d(self) -> None:
        assert _overrides(driver="docker") == _overrides(set_overrides=["sandbox.driver=docker"])

    def test_dash_d_value_coercion(self) -> None:
        assert _overrides(set_overrides=["run_limits.max_tool_calls=30"])["run_limits.max_tool_calls"] == 30
        assert _overrides(set_overrides=["agent.model=on"])["agent.model"] == "on"

    def test_empty_build_is_empty(self) -> None:
        assert _overrides() == {}


class TestBuildOverridesValidation:
    def test_typo_suggests_field(self) -> None:
        with pytest.raises(OverrideError, match="did you mean 'model'"):
            _overrides(set_overrides=["agent.modle=x"])

    def test_unknown_root_rejected(self) -> None:
        with pytest.raises(OverrideError, match="unknown override root"):
            _overrides(set_overrides=["foo.bar=1"])

    def test_alias_and_dash_d_collision_hard_errors(self) -> None:
        with pytest.raises(OverrideError, match=r"'agent\.model' set by both --model and -D"):
            _overrides(model="opus", set_overrides=["agent.model=sonnet"])

    def test_driver_alias_and_dash_d_collision(self) -> None:
        with pytest.raises(OverrideError, match=r"'sandbox\.driver' set by both --driver and -D"):
            _overrides(driver="docker", set_overrides=["sandbox.driver=tempdir"])

    def test_two_dash_d_collision_hard_errors(self) -> None:
        with pytest.raises(OverrideError, match="more than once"):
            _overrides(set_overrides=["run_limits.max_tool_calls=30", "run_limits.max_tool_calls=40"])

    def test_malformed_entry_raises(self) -> None:
        with pytest.raises(OverrideError, match="PATH=VALUE"):
            _overrides(set_overrides=["agent.model"])

    @pytest.mark.parametrize(
        ("agent_type", "set_overrides"),
        [(None, ["agent.type=vanishing", "agent.made_up_field=1"]), ("vanishing", ["agent.made_up_field=1"])],
        ids=["dash-d-type", "type-flag"],
    )
    def test_an_uninstalled_kind_is_named_before_a_field_only_it_would_declare(
        self, agent_type: str | None, set_overrides: list[str]
    ) -> None:
        with pytest.raises(OverrideError) as caught:
            _overrides(agent_type=agent_type, set_overrides=set_overrides)
        assert str(caught.value).startswith("unknown agent type 'vanishing'")

    def test_an_uninstalled_kind_with_no_agent_field_is_left_to_the_plan(self) -> None:
        assert _overrides(agent_type="vanishing", set_overrides=["run_limits.max_tool_calls=3"]) == {
            "run_limits.max_tool_calls": 3
        }


class TestCliAgentType:
    def test_dash_d_beats_the_flag(self) -> None:
        assert cli_agent_type({"agent.type": "codex"}, "pi") == "codex"

    def test_the_flag_applies_without_dash_d(self) -> None:
        assert cli_agent_type({}, "pi") == "pi"

    def test_neither_is_none(self) -> None:
        assert cli_agent_type({}, None) is None


class TestApplyOverrides:
    def test_sets_agent_model(self) -> None:
        task = _make_task()
        apply_overrides(task, {"agent.model": "opus"})
        assert task.agent is not None
        assert task.agent.model == "opus"

    def test_sdk_options_merge_preserves_existing(self) -> None:
        task = _make_task(agent=parse_agent_config(type="claude-code", sdk_options={"max_thinking_tokens": 1024}))
        apply_overrides(task, {"agent.sdk_options.effort": "high"})
        assert task.agent.sdk_options == {"max_thinking_tokens": 1024, "effort": "high"}  # type: ignore[union-attr]

    def test_run_limits_field_merge_keeps_other_keys(self) -> None:
        task = _make_task(run_limits=RunLimits(task_timeout=600))
        apply_overrides(task, {"run_limits.max_tool_calls": 30})
        assert task.run_limits is not None
        assert task.run_limits.max_tool_calls == 30
        assert task.run_limits.task_timeout == 600

    def test_run_limits_none_base(self) -> None:
        task = _make_task(run_limits=None)
        apply_overrides(task, {"run_limits.max_tool_calls": 5})
        assert task.run_limits is not None
        assert task.run_limits.max_tool_calls == 5

    def test_sandbox_driver(self) -> None:
        task = _make_task()
        apply_overrides(task, {"sandbox.driver": "docker"})
        assert task.sandbox.driver == "docker"

    def test_sandbox_nested_preserves_default_image(self) -> None:
        task = _make_task()
        default_image = task.sandbox.docker.image
        apply_overrides(task, {"sandbox.docker.network": "none"})
        assert task.sandbox.docker.network == "none"
        assert task.sandbox.docker.image == default_image

    def test_grade_isolation_via_dash_d(self) -> None:
        """`-D sandbox.docker.grade_isolation=fresh`: an adversarial agent, one run at a time."""
        task = _make_task()
        apply_overrides(task, {"sandbox.docker.grade_isolation": "fresh"})
        assert task.sandbox.docker.grade_isolation == "fresh"

    def test_env_passthrough_extra_appends_via_dash_d(self) -> None:
        task = _make_task(
            sandbox=SandboxConfig(driver="docker", docker=DockerDriverConfig(env_passthrough_extra=["BASE"]))
        )
        apply_overrides(task, {"sandbox.docker.env_passthrough_extra": ["CLI"]})
        assert task.sandbox.docker.env_passthrough_extra == ["BASE", "CLI"]

    @pytest.mark.parametrize(
        ("field", "hint"),
        [
            ("system_prompt_file", "system_prompt_file is not a field; paste the file's text into system_prompt."),
            ("context_window", "context_window is not a field; no task field sets the compact window."),
        ],
    )
    def test_a_removed_key_override_gives_its_hint(self, field: str, hint: str) -> None:
        task = _make_task(agent=parse_agent_config(type="claude-code", system_prompt="inherited"))
        with pytest.raises(OverrideError, match=re.escape(hint)) as raised:
            apply_overrides(task, {f"agent.{field}": "p.txt"})
        assert "did you mean" not in str(raised.value)
        with pytest.raises(OverrideError, match=re.escape(hint)):
            _overrides(set_overrides=[f"agent.{field}=p.txt"])

    def test_a_dash_d_agent_tools_is_refused_as_an_unknown_field(self) -> None:
        """No kind declares ``tools``: the offered set is ``allowed_tools``, so the merge refuses the key."""
        task = _make_task(agent=parse_agent_config(type="claude-code"))
        with pytest.raises(OverrideError, match="unknown field 'tools' under 'agent'") as raised:
            apply_overrides(task, {"agent.tools": ["Read"]})
        assert "supported by" not in str(raised.value)

    def test_agent_type_injection_switches_subclass(self) -> None:
        task = _make_task(agent=parse_agent_config(type="claude-code"))
        apply_overrides(task, {}, agent_type="codex")
        assert isinstance(task.agent, CodexAgentConfig)

    def test_sdk_options_on_codex_gives_the_codex_hint(self) -> None:
        task = _make_task(agent=parse_agent_config(type="codex"))
        with pytest.raises(
            OverrideError, match=re.escape("sdk_options is not a field of the codex agent; set agent.effort.")
        ) as raised:
            apply_overrides(task, {"agent.sdk_options.effort": "high"})
        assert "supported by" not in str(raised.value)

    def test_sdk_options_with_agent_type_codex_gives_the_codex_hint(self) -> None:
        task = _make_task(agent=parse_agent_config(type="claude-code"))
        with pytest.raises(
            OverrideError, match=re.escape("sdk_options is not a field of the codex agent; set agent.effort.")
        ):
            apply_overrides(task, {"agent.sdk_options.effort": "high"}, agent_type="codex")

    def test_a_kind_specific_field_on_another_kind_names_the_kinds_that_declare_it(self) -> None:
        task = _make_task(agent=parse_agent_config(type="codex"))
        with pytest.raises(
            OverrideError,
            match=re.escape(
                "agent.thinking_level is not a field of the 'codex' agent config; it is supported by: antigravity, pi."
            ),
        ):
            apply_overrides(task, {"agent.thinking_level": "high"})

    def test_a_claude_only_field_on_pi_names_claude_code(self) -> None:
        task = _make_task(agent=parse_agent_config(type="pi"))
        with pytest.raises(
            OverrideError,
            match=re.escape(
                "agent.claude_settings is not a field of the 'pi' agent config; it is supported by: claude-code."
            ),
        ):
            apply_overrides(task, {"agent.claude_settings": "settings.json"})

    def test_a_kind_specific_field_with_no_kind_set_names_the_kinds_that_declare_it(self) -> None:
        task = _make_task(agent=BaseAgentConfig())
        with pytest.raises(
            OverrideError,
            match=re.escape(
                "agent.thinking_level is not a field of no agent type is set; it is supported by: antigravity, pi."
            ),
        ):
            apply_overrides(task, {"agent.thinking_level": "high"})

    def test_a_field_every_kind_declares_is_never_refused(self) -> None:
        task = _make_task(agent=parse_agent_config(type="codex"))
        apply_overrides(task, {"agent.model": "gpt-pin"})
        assert task.agent is not None
        assert task.agent.model == "gpt-pin"

    def test_a_kind_specific_field_on_the_kind_that_declares_it_is_applied(self) -> None:
        task = _make_task(agent=parse_agent_config(type="pi"))
        apply_overrides(task, {"agent.thinking_level": "high"})
        assert task.agent.thinking_level == "high"

    def test_unknown_root_raises(self) -> None:
        task = _make_task()
        with pytest.raises(OverrideError, match="unknown override root 'foo'"):
            apply_overrides(task, {"foo.bar": 1})

    def test_unknown_key_raises_override_error(self) -> None:
        task = _make_task()
        with pytest.raises(OverrideError, match="did you mean 'model'"):
            apply_overrides(task, {"agent.modle": "x"})

    def test_list_replacement_via_value(self) -> None:
        task = _make_task()
        apply_overrides(task, {"agent.allowed_tools": ["Read", "Write"]})
        assert task.agent is not None
        assert task.agent.allowed_tools == ["Read", "Write"]

    def test_a_bad_value_is_an_override_error_naming_the_path(self) -> None:
        task = _make_task()
        with pytest.raises(OverrideError, match=r"-D sandbox\.driver"):
            apply_overrides(task, {"sandbox.driver": "bogus"})


class TestApplyOverridesLineage:
    def test_lineage_recorded_with_cli_source(self) -> None:
        task = _make_task()
        lineage: dict[str, LineageEntry] = {}
        apply_overrides(task, {"agent.model": "opus"}, lineage=lineage)
        entry = lineage["agent.model"]
        assert entry.source == "cli"
        assert entry.source_detail == "-D agent.model"

    def test_override_leaf_overwrites_lower_layer_lineage(self) -> None:
        task = _make_task()
        lineage = {"agent.model": LineageEntry(value="yaml-model", source="task")}
        apply_overrides(task, {"agent.model": "opus"}, lineage=lineage)
        assert lineage["agent.model"].source == "cli"
        assert lineage["agent.model"].source_detail == "-D agent.model"

    def test_agent_type_lineage_recorded(self) -> None:
        task = _make_task(agent=parse_agent_config(type="claude-code"))
        lineage: dict[str, LineageEntry] = {}
        apply_overrides(task, {}, agent_type="codex", lineage=lineage)
        assert lineage["agent.type"].source_detail == "--type"
        assert not isinstance(task.agent, ClaudeCodeAgentConfig)

    def test_agent_type_lineage_uses_dash_d_when_explicit(self) -> None:
        task = _make_task(agent=parse_agent_config(type="claude-code"))
        lineage: dict[str, LineageEntry] = {}
        apply_overrides(task, {"agent.type": "codex"}, agent_type="claude-code", lineage=lineage)
        assert lineage["agent.type"].source_detail == "-D agent.type"

    def test_cli_disallowed_tools_override(self) -> None:
        task = _make_task(agent=parse_agent_config(type="claude-code", disallowed_tools=["TodoWrite"]))
        lineage: dict[str, LineageEntry] = {}
        apply_overrides(task, {"agent.disallowed_tools": ["Bash"]}, lineage=lineage)
        assert task.agent is not None
        assert task.agent.disallowed_tools == ["Bash"]
        assert lineage["agent.disallowed_tools"].source == "cli"
        assert lineage["agent.disallowed_tools"].source_detail == "-D agent.disallowed_tools"

    def test_cli_sdk_option_override_records_the_leaf(self) -> None:
        task = _make_task(agent=parse_agent_config(type="claude-code", sdk_options={"effort": "low"}))
        lineage: dict[str, LineageEntry] = {}
        apply_overrides(task, {"agent.sdk_options.effort": "high"}, lineage=lineage)
        entry = lineage["agent.sdk_options.effort"]
        assert entry.source == "cli"
        assert entry.source_detail == "-D agent.sdk_options.effort"

    def test_three_simultaneous_overrides_all_land_with_cli_provenance(self) -> None:
        """The layer-5 seam applied over a task YAML."""
        task = _make_task(
            agent=parse_agent_config(type="claude-code", model="yaml-model"),
            run_limits=RunLimits(max_tool_calls=10),
        )
        lineage: dict[str, LineageEntry] = {}
        overrides = _overrides(
            model="cli-model", set_overrides=["run_limits.max_tool_calls=99", "sandbox.driver=docker"]
        )
        apply_overrides(task, overrides, lineage=lineage)
        assert task.agent is not None
        assert task.agent.model == "cli-model"
        assert task.run_limits is not None
        assert task.run_limits.max_tool_calls == 99
        assert task.sandbox.driver == "docker"
        assert {lineage[k].source for k in ("agent.model", "run_limits.max_tool_calls", "sandbox.driver")} == {"cli"}

    def test_preserves_layers_1_4_lineage_for_untouched_fields(self) -> None:
        task = _make_task(run_limits=RunLimits(max_tool_calls=10))
        lineage: dict[str, LineageEntry] = {
            "agent.model": LineageEntry(value="haiku", source="variant"),
            "run_limits.max_tool_calls": LineageEntry(value=10, source="task"),
        }
        apply_overrides(task, {"run_limits.turn_timeout": 45}, lineage=lineage)
        assert lineage["agent.model"].source == "variant"
        assert lineage["run_limits.max_tool_calls"].source == "task"
        assert lineage["run_limits.turn_timeout"].source == "cli"
        assert lineage["run_limits.turn_timeout"].source_detail == "-D run_limits.turn_timeout"


class TestResolutionLevel:
    """The override map applied to a resolved task through the engine."""

    def _task(
        self, sdk_options: dict[str, Any] | None = None, run_limits: dict[str, Any] | None = None
    ) -> TaskDefinition:
        return _make_task(
            agent=parse_agent_config(type="claude-code", **({"sdk_options": sdk_options} if sdk_options else {})),
            run_limits=RunLimits(**run_limits) if run_limits else None,
        )

    def test_sdk_option_merges_without_clobbering(self) -> None:
        task = self._task(sdk_options={"max_thinking_tokens": 1024})
        apply_overrides(task, _overrides(set_overrides=["agent.sdk_options.effort=high"]))
        assert task.agent.sdk_options == {"max_thinking_tokens": 1024, "effort": "high"}  # type: ignore[union-attr]

    def test_max_tool_calls_leaves_task_timeout_intact(self) -> None:
        task = self._task(run_limits={"task_timeout": 600})
        apply_overrides(task, _overrides(set_overrides=["run_limits.max_tool_calls=5"]))
        assert task.run_limits is not None
        assert task.run_limits.max_tool_calls == 5
        assert task.run_limits.task_timeout == 600

    def test_dash_d_run_limits_max_turns_is_accepted(self) -> None:
        task = self._task(run_limits={"task_timeout": 600})
        apply_overrides(task, _overrides(set_overrides=["run_limits.max_turns=5"]))
        assert task.run_limits is not None
        assert task.run_limits.max_turns == 5
        assert task.run_limits.task_timeout == 600

    def test_docker_working_dir_override(self) -> None:
        task = self._task()
        apply_overrides(task, _overrides(set_overrides=["sandbox.docker.working_dir=/root"]))
        assert task.sandbox.docker.working_dir == "/root"


class TestTheDockerUser:
    """`-D sandbox.docker.user=…` arrives YAML-parsed, so the model's strict type is the only guard."""

    def _applied(self, value: str) -> TaskDefinition:
        task = _make_task()
        apply_overrides(task, _overrides(set_overrides=[f"sandbox.docker.user={value}"]))
        return task

    def test_a_uid_resolves_to_the_int(self) -> None:
        assert self._applied("1000").sandbox.docker.user == 1000

    def test_root_resolves_to_the_string(self) -> None:
        assert self._applied("root").sandbox.docker.user == "root"

    @pytest.mark.parametrize("value", ["true", "1.0", "node", "0"])
    def test_a_value_that_is_not_a_uid_is_an_override_error_naming_the_field(self, value: str) -> None:
        with pytest.raises(OverrideError, match=r"-D sandbox\.docker\.user"):
            self._applied(value)

    def test_a_colon_pair_is_yaml_base_sixty(self) -> None:
        """YAML 1.1 reads `1000:10` as 1000 * 60 + 10: a valid uid, accepted as such."""
        assert self._applied("1000:10").sandbox.docker.user == 60010


def test_a_bool_run_limit_is_an_override_error_naming_the_field() -> None:
    task = _make_task()
    with pytest.raises(OverrideError, match=r"-D run_limits\.max_turns: Input should be a number, not a bool"):
        apply_overrides(task, _overrides(set_overrides=["run_limits.max_turns=true"]))
