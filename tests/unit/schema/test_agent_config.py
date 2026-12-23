"""The ``agent:`` block: the installer, dispatch by installed kind, and the ``sdk_options`` denylist.

The per-kind cases moved out with their config classes (`tests/unit/harness/test_kind_configs.py`
and each plugin's own suite); what stays is the base config and the machinery around it.
"""

from __future__ import annotations

import importlib.metadata
from collections.abc import Iterator
from typing import NoReturn

import pytest
from pydantic import BaseModel, ValidationError

from coder_eval.schema.inputs import agent_config
from coder_eval.schema.inputs.agent_config import (
    BaseAgentConfig,
    ResolvedAgentConfig,
    _reset_kind_configs,
    install_kind_config,
    kind_configs,
    kind_extra,
    package_extras,
    parse_agent_config,
)
from coder_eval.schema.inputs.enums import PermissionMode
from coder_eval.schema.inputs.task import TaskDefinition
from coder_eval_claude.config import ClaudeCodeAgentConfig
from coder_eval_pi.config import PiAgentConfig


CRITERIA = [{"type": "file_exists", "path": "x", "description": "x exists"}]


@pytest.fixture
def no_kinds_installed() -> Iterator[None]:
    """A process that imported `schema` and loaded no harness; the six are back afterwards."""
    from coder_eval.harness.registry import _reset_for_tests, load_harnesses

    _reset_kind_configs()
    try:
        yield
    finally:
        _reset_for_tests()
        load_harnesses()


@pytest.mark.parametrize(
    ("kind", "class_name"),
    [
        ("claude-code", "ClaudeCodeAgentConfig"),
        ("codex", "CodexAgentConfig"),
        ("antigravity", "AntigravityAgentConfig"),
        ("opencode", "OpenCodeAgentConfig"),
        ("pi", "PiAgentConfig"),
        ("grok-build", "GrokAgentConfig"),
        ("freehand", "FreehandAgentConfig"),
        ("none", "NoneAgentConfig"),
    ],
)
def test_dispatch_by_type(kind: str, class_name: str) -> None:
    assert type(parse_agent_config(type=kind)).__name__ == class_name


def test_no_type_yields_the_base_config() -> None:
    config = parse_agent_config(model="claude-haiku-4-5-20251001")
    assert type(config) is BaseAgentConfig
    assert config.type is None


def test_an_explicit_none_type_yields_the_base_config() -> None:
    assert type(parse_agent_config(type=None, model="x")) is BaseAgentConfig


@pytest.mark.parametrize("kind", ["", "nope", 7, ["claude-code"]], ids=["empty", "unknown", "int", "list"])
def test_an_unknown_kind_names_the_installed_kinds(kind: object) -> None:
    with pytest.raises(ValueError, match="unknown agent type") as caught:
        parse_agent_config(type=kind)
    assert "claude-code" in str(caught.value)


def test_no_install_hint_without_the_distribution(monkeypatch: pytest.MonkeyPatch) -> None:
    """A source tree on the path with no installed `coder-eval` gets the message with no hint."""

    def not_installed(name: str) -> NoReturn:
        raise importlib.metadata.PackageNotFoundError(name)

    monkeypatch.setattr(agent_config.importlib.metadata, "metadata", not_installed)
    assert package_extras() == ()
    assert kind_extra("codex") is None
    with pytest.raises(ValueError, match="unknown agent type 'nope'") as caught:
        parse_agent_config(type="nope")
    assert "pip install" not in str(caught.value)
    assert "the extras are" not in str(caught.value)


def test_parse_agent_config_without_an_installer_says_how_to_fix_it(no_kinds_installed: None) -> None:
    """A process that imported `schema` alone cannot build an ``agent:`` block."""
    with pytest.raises(LookupError, match="load_harnesses"):
        parse_agent_config(type="claude-code")


def test_a_bare_base_config_still_builds_without_an_installer(no_kinds_installed: None) -> None:
    """Only a kind needs the registry; a typeless layer-1 config must still resolve."""
    assert type(parse_agent_config(model="x")) is BaseAgentConfig


def test_installing_the_same_class_twice_is_a_no_op() -> None:
    install_kind_config("claude-code", kind_configs()["claude-code"])
    assert kind_configs()["claude-code"] is ClaudeCodeAgentConfig


def test_installing_a_different_class_for_a_kind_is_refused() -> None:
    with pytest.raises(TypeError, match="cannot shadow it"):
        install_kind_config("claude-code", PiAgentConfig)


def test_the_base_config_is_not_agentless() -> None:
    """An unresolved task that omits ``agent`` is not the agentless kind."""
    assert BaseAgentConfig.agentless is False


def test_sdk_options_accepts_any_other_key() -> None:
    config = parse_agent_config(type="claude-code", sdk_options={"effort": "low", "not_an_sdk_field": 1})
    assert isinstance(config, ClaudeCodeAgentConfig)
    assert config.sdk_options == {"effort": "low", "not_an_sdk_field": 1}


@pytest.mark.parametrize("kind", [None, "claude-code"])
def test_the_system_prompt_file_key_is_refused_with_its_fix(kind: str | None) -> None:
    with pytest.raises(ValidationError, match="paste the file's text into system_prompt"):
        parse_agent_config(type=kind, system_prompt_file="b")


def test_a_blank_prompt_becomes_none() -> None:
    assert parse_agent_config(type="codex", system_prompt="  \n ").system_prompt is None


def test_an_unknown_field_is_rejected() -> None:
    with pytest.raises(ValidationError, match="nonesuch"):
        parse_agent_config(type="codex", nonesuch=1)


def test_ignore_patterns_are_normalised() -> None:
    assert parse_agent_config(type="codex", ignore_patterns=["  dist  "]).ignore_patterns == ["dist"]


@pytest.mark.parametrize("entry", ["", "   ", "!"], ids=["empty", "blank", "bare-negation"])
def test_a_malformed_ignore_pattern_is_rejected(entry: str) -> None:
    with pytest.raises(ValidationError):
        parse_agent_config(type="codex", ignore_patterns=[entry])


class TestTheUnsetPermissionMode:
    def test_the_base_default_accepts_all_permissions(self) -> None:
        assert BaseAgentConfig().permission_mode is PermissionMode.BYPASS_PERMISSIONS

    @pytest.mark.parametrize(
        ("kind", "expected"), [("pi", PermissionMode.BYPASS_PERMISSIONS), ("codex", None)], ids=["pi", "codex"]
    )
    def test_an_explicit_null_is_unset(self, kind: str, expected: PermissionMode | None) -> None:
        config = parse_agent_config(type=kind, permission_mode=None)
        assert config.permission_mode is expected
        assert "permission_mode" not in config.model_fields_set

    def test_an_explicit_null_on_the_base_config_is_unset(self) -> None:
        config = BaseAgentConfig.model_validate({"permission_mode": None})
        assert config.permission_mode is PermissionMode.BYPASS_PERMISSIONS
        assert "permission_mode" not in config.model_fields_set

    def test_assigning_null_is_the_kind_default(self) -> None:
        config = parse_agent_config(type="pi", permission_mode="plan")
        config.permission_mode = None
        assert config.permission_mode is PermissionMode.BYPASS_PERMISSIONS

    def test_a_set_value_is_kept(self) -> None:
        assert parse_agent_config(type="pi", permission_mode="plan").permission_mode is PermissionMode.PLAN

    def test_an_unknown_value_is_refused(self) -> None:
        with pytest.raises(ValidationError, match="permission_mode"):
            parse_agent_config(type="pi", permission_mode="yolo")


def test_a_subclass_field_survives_a_dump_and_reparse() -> None:
    config = parse_agent_config(type="pi", thinking_level="xhigh")
    assert parse_agent_config(**config.model_dump()) == config


class _Carrier(BaseModel):
    """The annotation a persisted agent-config field uses."""

    agent: ResolvedAgentConfig | None = None


def test_resolved_agent_config_routes_a_dict_to_its_kind_class() -> None:
    assert isinstance(_Carrier.model_validate({"agent": {"type": "pi"}}).agent, PiAgentConfig)


def test_resolved_agent_config_passes_an_instance_through() -> None:
    built = parse_agent_config(type="pi", thinking_level="max")
    assert _Carrier(agent=built).agent is built


def test_resolved_agent_config_passes_none_through() -> None:
    assert _Carrier.model_validate({"agent": None}).agent is None


def test_resolved_agent_config_keeps_subclass_fields_on_a_round_trip() -> None:
    carrier = _Carrier.model_validate({"agent": {"type": "pi", "thinking_level": "xhigh"}})
    dumped = carrier.model_dump()
    assert dumped["agent"]["thinking_level"] == "xhigh"
    assert _Carrier.model_validate_json(carrier.model_dump_json()) == carrier


def test_resolved_agent_config_reports_an_unknown_kind() -> None:
    with pytest.raises(ValidationError, match="unknown agent type"):
        _Carrier.model_validate({"agent": {"type": "nope"}})


def test_task_definition_coerces_agent_dict_to_subclass() -> None:
    task = TaskDefinition(
        task_id="t1",
        description="d",
        initial_prompt="hi",
        agent={"type": "claude-code", "sdk_options": {"effort": "high"}},
        success_criteria=CRITERIA,
    )
    assert type(task.agent) is ClaudeCodeAgentConfig
    assert task.agent.sdk_options == {"effort": "high"}


def test_task_definition_round_trip_preserves_subclass_fields() -> None:
    """SerializeAsAny guard: subclass-only fields survive model_dump()/reload."""
    task = TaskDefinition(
        task_id="t1",
        description="d",
        initial_prompt="hi",
        agent={"type": "claude-code", "sdk_options": {"effort": "high"}, "claude_settings": {"a": 1}},
        success_criteria=CRITERIA,
    )
    dumped = task.model_dump()
    assert dumped["agent"]["sdk_options"] == {"effort": "high"}
    assert dumped["agent"]["claude_settings"] == {"a": 1}
    reloaded = TaskDefinition.model_validate(dumped)
    assert type(reloaded.agent) is ClaudeCodeAgentConfig
    assert reloaded.agent == task.agent


def test_task_definition_unknown_agent_type_raises() -> None:
    with pytest.raises(ValueError, match="unknown agent type 'nope'"):
        TaskDefinition(
            task_id="t1", description="d", initial_prompt="hi", agent={"type": "nope"}, success_criteria=CRITERIA
        )
