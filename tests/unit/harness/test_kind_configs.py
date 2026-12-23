"""The kind configs after the move: each plugin's own ``agent:`` fields, read through the installer.

The Claude cases live in `harnesses/coder_eval_claude/tests/test_config.py`. The other kinds
answer the parametrised questions below, beside the registry; each kind's own cases are in its
package's `test_*_config.py`.
"""

from __future__ import annotations

from importlib.util import find_spec

import pytest
from pydantic import ValidationError

from coder_eval.harness.registry import registry
from coder_eval.schema.inputs.agent_config import BaseAgentConfig, kind_configs, parse_agent_config
from coder_eval.schema.inputs.enums import PermissionMode
from coder_eval.schema.inputs.harness_contract import Enforcement
from coder_eval_antigravity.config import AntigravityAgentConfig
from coder_eval_claude.config import ClaudeCodeAgentConfig
from coder_eval_codex.config import CodexAgentConfig
from coder_eval_freehand.config import FreehandAgentConfig
from coder_eval_grok.config import GrokAgentConfig
from coder_eval_none.config import NoneAgentConfig
from coder_eval_opencode.config import OpenCodeAgentConfig
from coder_eval_pi.config import PiAgentConfig


KIND_CONFIGS: list[type[BaseAgentConfig]] = [
    AntigravityAgentConfig,
    ClaudeCodeAgentConfig,
    CodexAgentConfig,
    FreehandAgentConfig,
    GrokAgentConfig,
    NoneAgentConfig,
    OpenCodeAgentConfig,
    PiAgentConfig,
]
KINDS = {"antigravity", "claude-code", "codex", "freehand", "grok-build", "none", "opencode", "pi"}

if find_spec("coder_eval_uipath") is not None:
    from coder_eval_uipath.delegate.config import DelegateAgentConfig

    KIND_CONFIGS.append(DelegateAgentConfig)
    KINDS.add("delegate")


def test_the_installed_map_holds_exactly_the_registered_kinds() -> None:
    assert set(kind_configs()) == KINDS


def test_every_installed_class_is_the_one_its_package_declares() -> None:
    assert set(kind_configs().values()) == set(KIND_CONFIGS)


@pytest.mark.parametrize("level", ["off", "minimal", "low", "medium", "high", "xhigh", "max"])
def test_pi_accepts_its_own_thinking_levels(level: str) -> None:
    assert parse_agent_config(type="pi", thinking_level=level).thinking_level == level  # type: ignore[attr-defined]


@pytest.mark.parametrize("level", ["off", "max"])
def test_antigravity_rejects_the_levels_only_pi_has(level: str) -> None:
    with pytest.raises(ValidationError):
        parse_agent_config(type="antigravity", thinking_level=level)


def test_antigravity_defaults_to_medium() -> None:
    assert parse_agent_config(type="antigravity").thinking_level == "medium"  # type: ignore[attr-defined]


@pytest.mark.parametrize("config_class", sorted(KIND_CONFIGS, key=lambda c: c.__name__))
def test_no_kind_config_carries_a_timing_field(config_class: type[BaseAgentConfig]) -> None:
    timing = [name for name in config_class.model_fields if name.endswith(("_ms", "_at", "_seconds"))]
    assert timing == []


@pytest.mark.parametrize("config_class", sorted(KIND_CONFIGS, key=lambda c: c.__name__))
def test_no_kind_config_names_a_vendor_sdk_type(config_class: type[BaseAgentConfig]) -> None:
    annotations = {str(field.annotation) for field in config_class.model_fields.values()}
    assert not any("claude_agent_sdk" in annotation or "google." in annotation for annotation in annotations)


@pytest.mark.parametrize("config_class", sorted(KIND_CONFIGS, key=lambda c: c.__name__))
def test_only_the_agentless_kind_declares_itself_agentless(config_class: type[BaseAgentConfig]) -> None:
    assert config_class.agentless is (config_class is NoneAgentConfig)


@pytest.mark.parametrize("config_class", sorted(KIND_CONFIGS, key=lambda c: c.__name__))
def test_a_kind_with_modes_accepts_all_and_a_kind_without_records_none(config_class: type[BaseAgentConfig]) -> None:
    (kind,) = (kind for kind, installed in kind_configs().items() if installed is config_class)
    enforced = registry()[kind].contract.permission_mode is Enforcement.ENFORCED
    expected = PermissionMode.BYPASS_PERMISSIONS if enforced else None
    assert config_class.model_fields["permission_mode"].default is expected
    assert parse_agent_config(type=kind).permission_mode is expected


@pytest.mark.parametrize("config_class", sorted(KIND_CONFIGS, key=lambda c: c.__name__))
def test_every_kind_drops_the_0_12_keys_of_the_base(config_class: type[BaseAgentConfig]) -> None:
    assert dict(config_class.legacy_unset_keys).items() >= {"context_window": None}.items()
