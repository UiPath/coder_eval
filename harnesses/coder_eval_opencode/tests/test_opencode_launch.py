"""`build_launch`: the argv, the injected config layer and the prompt file one turn travels with.

It tests the argv, the permission config and the skills the launch injects. No inherited
``OPENCODE_CONFIG_CONTENT`` is merged and no environment is seeded from ``os.environ``: R06
forbids both (arch#opencode-and-pi). The system-prompt instructions travel as a `config_files`
upload, which `test_conformance.py` reads back out of the environment.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

import pytest

from coder_eval.spi import (
    CANONICAL_TOOL_NAMES,
    BaseAgentConfig,
    CliLaunch,
    LaunchSpec,
    PermissionMode,
    Settings,
)
from coder_eval_opencode.config import OpenCodeAgentConfig
from coder_eval_opencode.contract import CONFIG_CONTENT_VAR, PERMISSION_KEYS, PROMPT_FILE
from coder_eval_opencode.harness import OpenCodeHarness
from coder_eval_opencode.launch import build_launch, permission_config


NON_TOOL_ALLOWS = {"external_directory": "allow", "doom_loop": "allow"}
"""What ``*`` also matches that an allowlist must re-allow."""

HOME = "/home/agent"
WORKSPACE = "/workspace/opencode"
PLUGIN_ROOT = "/scratch/plugins"
"""The three paths a case asserts about, named here rather than read off a shared fixture."""


def _launch(spec: LaunchSpec) -> CliLaunch:
    launch = build_launch(spec)
    assert isinstance(launch, CliLaunch)
    return launch


def _argv(spec: LaunchSpec) -> list[str]:
    return list(_launch(spec).argv)


def _injected(spec: LaunchSpec) -> dict[str, Any]:
    env = _launch(spec).env
    return json.loads(env[CONFIG_CONTENT_VAR]) if CONFIG_CONTENT_VAR in env else {}


def _permission(**fields: Any) -> dict[str, str]:
    return permission_config(OpenCodeAgentConfig(type="opencode", **fields))


class TestArgvConstruction:
    def test_the_defaults_include_auto_and_pure(self, spec: Callable[..., LaunchSpec]) -> None:
        argv = _argv(spec(home=HOME, model="deepseek/deepseek-v4-pro"))
        assert argv[:4] == ["opencode", "run", "--format", "json"]
        assert argv[argv.index("-m") + 1] == "deepseek/deepseek-v4-pro"
        assert argv[argv.index("--dir") + 1] == WORKSPACE
        assert "--auto" in argv
        assert "--pure" in argv

    def test_the_prompt_is_one_argv_element_after_a_dash_dash(self, spec: Callable[..., LaunchSpec]) -> None:
        """Shell safety: the prompt is never interpolated into a shell string."""
        argv = _argv(spec(prompt="rm -rf / ; echo $(whoami)"))
        assert argv[-2:] == ["--", "rm -rf / ; echo $(whoami)"]

    def test_pure_off_and_a_variant_reach_the_argv(self, spec: Callable[..., LaunchSpec]) -> None:
        argv = _argv(spec(pure=False, variant="high"))
        assert "--pure" not in argv
        assert argv[argv.index("--variant") + 1] == "high"

    def test_a_session_returns_as_the_session_flag(self, spec: Callable[..., LaunchSpec]) -> None:
        assert _argv(spec(session="ses_earlier"))[-4:-2] == ["--session", "ses_earlier"]

    def test_no_session_means_no_session_flag(self, spec: Callable[..., LaunchSpec]) -> None:
        assert "--session" not in _argv(spec())

    def test_another_kinds_config_is_refused(self, spec: Callable[..., LaunchSpec]) -> None:
        with pytest.raises(TypeError, match="takes OpenCodeAgentConfig"):
            _argv(spec(config=BaseAgentConfig(type="not-opencode")))


class TestSkillInjection:
    def test_every_skill_root_is_injected_in_order(self, spec: Callable[..., LaunchSpec]) -> None:
        roots = (f"{PLUGIN_ROOT}/skills", "/src/bare")
        assert _injected(spec(skill_roots=roots, home=HOME))["skills"] == {"paths": list(roots)}

    def test_nothing_staged_leaves_the_variable_off_entirely(self, spec: Callable[..., LaunchSpec]) -> None:
        assert _launch(spec()).env == {}


class TestSystemPromptInstructions:
    def test_the_prompt_travels_as_a_config_file_the_instructions_name(self, spec: Callable[..., LaunchSpec]) -> None:
        launch = _launch(spec(system_prompt="be terse", home=HOME))
        path = f"{HOME}/.coder_eval/opencode/{PROMPT_FILE}"
        assert launch.config_files == ((path, b"be terse"),)
        assert json.loads(launch.env[CONFIG_CONTENT_VAR])["instructions"] == [path]

    def test_the_prompt_never_reaches_the_argv(self, spec: Callable[..., LaunchSpec]) -> None:
        assert "be terse" not in _argv(spec(system_prompt="be terse"))

    def test_a_build_with_no_home_is_refused_by_name(self, spec: Callable[..., LaunchSpec]) -> None:
        with pytest.raises(ValueError, match="no agent HOME"):
            _argv(spec(system_prompt="be terse", home=None))

    def test_no_prompt_means_no_upload_and_no_home_is_needed(self, spec: Callable[..., LaunchSpec]) -> None:
        launch = _launch(spec(home=None))
        assert launch.config_files == ()
        assert launch.stdin is None


class TestTheHalvesTheRunnerOwns:
    def test_preflight_refuses_nothing_beyond_the_contract(self) -> None:
        """The CLI owns its own provider configuration, so a route is nothing to check."""
        assert OpenCodeHarness.preflight(OpenCodeAgentConfig(type="opencode"), Settings(), None) == []


class TestPermissionConfig:
    @pytest.mark.parametrize(
        ("fields", "expected"),
        [
            ({}, {}),
            ({"allowed_tools": []}, {}),
            ({"allowed_tools": ["Bash"]}, {"*": "deny", **NON_TOOL_ALLOWS, "bash": "allow"}),
            ({"disallowed_tools": ["Bash"]}, {"bash": "deny"}),
            ({"permission_mode": PermissionMode.PLAN}, {"edit": "deny", "bash": "deny"}),
            (
                {"allowed_tools": ["TodoWrite", "NotebookEdit"]},
                {"*": "deny", **NON_TOOL_ALLOWS, "todowrite": "allow"},
            ),
            ({"allowed_tools": ["NotebookEdit"]}, {"*": "deny", **NON_TOOL_ALLOWS}),
            (
                {"allowed_tools": ["Bash", "Write"], "disallowed_tools": ["Bash"]},
                {"*": "deny", **NON_TOOL_ALLOWS, "bash": "deny", "edit": "allow"},
            ),
            (
                {"allowed_tools": ["Bash", "Read"], "permission_mode": PermissionMode.PLAN},
                {"*": "deny", **NON_TOOL_ALLOWS, "bash": "deny", "read": "allow", "edit": "deny"},
            ),
        ],
    )
    def test_the_shapes(self, fields: dict[str, Any], expected: dict[str, str]) -> None:
        assert _permission(**fields) == expected

    def test_the_permission_map_covers_the_canonical_vocabulary(self) -> None:
        assert set(PERMISSION_KEYS) == CANONICAL_TOOL_NAMES
        assert PERMISSION_KEYS["NotebookEdit"] == ()
        assert PERMISSION_KEYS["Task"] == ("task",)

    def test_the_wildcard_deny_comes_first(self) -> None:
        """OpenCode applies the last matching rule, so ``*`` must be written before every allow."""
        assert next(iter(_permission(allowed_tools=["Read"]))) == "*"

    def test_the_write_shaped_tools_share_the_edit_key(self) -> None:
        assert PERMISSION_KEYS["Write"] == ("edit",)
        assert PERMISSION_KEYS["Edit"] == ("edit",)

    def test_the_rules_reach_the_injected_config(self, spec: Callable[..., LaunchSpec]) -> None:
        assert _injected(spec(disallowed_tools=["Bash"]))["permission"] == {"bash": "deny"}
