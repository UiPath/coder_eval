"""Claude Code's own ``agent:`` fields, and the half of the `sdk_options` check the SDK owns.

The framework-owned denylist refuses at load (it is a statement about coder-eval's fields), and
"is this an SDK field at all" is `preflight`'s, read off the pinned SDK's field list
(ADR 0017#denylist-names-what-coder).
"""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from coder_eval.spi import (
    SPI_VERSION,
    AdapterHarness,
    BaseAgentConfig,
    Enforcement,
    PermissionMode,
    PreflightProblem,
    Settings,
    TimingBasis,
    UsageGranularity,
)
from coder_eval_claude.config import FRAMEWORK_OWNED_SDK_FIELDS, ClaudeCodeAgentConfig
from coder_eval_claude.harness import SDK_OPTIONS_PATH, SKILLS_DENIED, SKILLS_NOT_OFFERED, ClaudeHarness
from coder_eval_claude.launch import PINNED_SDK_VERSION


def config(**fields: object) -> ClaudeCodeAgentConfig:
    return ClaudeCodeAgentConfig(type="claude-code", **fields)


class TestWhatTheHarnessDeclares:
    def test_the_kind_and_its_config_model(self) -> None:
        assert ClaudeHarness.kind == "claude-code"
        assert ClaudeHarness.config_model is ClaudeCodeAgentConfig
        assert ClaudeHarness.spi_version == SPI_VERSION
        assert issubclass(ClaudeHarness, AdapterHarness)
        assert ClaudeHarness.executable == "claude"

    def test_the_contract_enforces_every_uniform_field(self) -> None:
        contract = ClaudeHarness.contract
        assert contract.system_prompt is Enforcement.ENFORCED
        assert contract.system_prompt_semantics == "append"
        assert contract.plugin_skills is Enforcement.ENFORCED
        assert contract.allowed_tools is Enforcement.ENFORCED
        assert contract.disallowed_tools is Enforcement.ENFORCED
        assert contract.permission_modes == frozenset(PermissionMode)
        assert contract.cooperative_stop is True
        assert contract.reports_cost is True
        assert contract.usage_granularity is UsageGranularity.GENERATION
        assert contract.timing_basis is TimingBasis.TURN_CLOCK

    def test_the_stream_holds_cli_lines_and_the_decoder_names_its_versions(self) -> None:
        contract = ClaudeHarness.contract
        assert contract.raw_kind == "cli_line"
        assert contract.stall_seconds == 120
        assert contract.empty_turn_exempt is False
        assert contract.version_range is not None
        assert contract.version_range.contains("2.1.278 (Claude Code)")
        assert not contract.version_range.contains("1.9.0")

    def test_the_tool_map_speaks_the_canonical_names_and_mcp(self) -> None:
        names = ClaudeHarness.tool_names
        assert names is not None
        assert names.mcp_names is True
        assert names.names["Bash"] == ("Bash",)


class TestSdkOptions:
    @pytest.mark.parametrize("key", sorted(FRAMEWORK_OWNED_SDK_FIELDS))
    def test_every_framework_owned_key_is_refused(self, key: str) -> None:
        with pytest.raises(ValidationError, match="framework-managed"):
            config(sdk_options={key: "x"})

    @pytest.mark.parametrize(
        "key",
        ["hooks", "mcp_servers", "cli_path", "extra_args", "agents", "can_use_tool", "tools", "sandbox", "add_dirs"],
    )
    def test_a_security_critical_key_is_refused_at_load(self, key: str) -> None:
        """Allowing these through `sdk_options` would reopen what ``setting_sources: []`` closes."""
        with pytest.raises(ValidationError, match="framework-managed"):
            config(sdk_options={key: "x"})

    @pytest.mark.parametrize("key", ["client_app", "user", "max_buffer_size"])
    def test_a_key_only_the_sdks_own_connect_reads_is_refused(self, key: str) -> None:
        """The adapter spawns the CLI itself, so a field only the SDK's transport reads would be dropped."""
        with pytest.raises(ValidationError, match="framework-managed"):
            config(sdk_options={key: "x"})

    def test_preflight_refuses_a_key_the_sdk_has_no_field_for(self) -> None:
        (problem,) = ClaudeHarness.preflight(config(sdk_options={"not_a_real_field": 1}), Settings(), None)
        assert "not a ClaudeAgentOptions field" in problem.message
        assert problem.path == SDK_OPTIONS_PATH

    def test_preflight_accepts_a_real_sdk_field(self) -> None:
        assert ClaudeHarness.preflight(config(sdk_options={"effort": "medium"}), Settings(), None) == []

    def test_preflight_ignores_another_kinds_config(self) -> None:
        """`plan` asks every registered harness; only this one's config says anything here."""
        assert ClaudeHarness.preflight(BaseAgentConfig(), Settings(), None) == []

    def test_a_callable_value_is_accepted_at_construction(self) -> None:
        """A live test builds hooks in Python, which never pass through YAML."""

        def hook() -> None:
            return None

        assert config(sdk_options={"effort": hook}).sdk_options["effort"] is hook

    def test_the_default_is_an_empty_dict(self) -> None:
        assert config().sdk_options == {}


PLUGINS = [{"type": "local", "path": "/staged/skills"}]
"""One staged skills source, enough to turn the skills row on."""

SKILL_DENIED = PreflightProblem(SKILLS_DENIED, path="agent.disallowed_tools")
SKILL_NOT_OFFERED = PreflightProblem(SKILLS_NOT_OFFERED, path="agent.allowed_tools")


class TestStagedSkills:
    """A set list is the offered set, so staged skills need ``Skill`` in it and not denied."""

    def test_a_set_list_without_skill_is_refused_at_allowed_tools(self) -> None:
        problems = ClaudeHarness.preflight(config(plugins=PLUGINS, allowed_tools=["Read"]), Settings(), None)
        assert problems == [SKILL_NOT_OFFERED]

    @pytest.mark.parametrize(
        ("fields", "problems"),
        [
            ({"disallowed_tools": ["Skill"]}, [SKILL_DENIED]),
            ({"disallowed_tools": ["Skill"], "allowed_tools": ["Read"]}, [SKILL_DENIED]),
            ({"disallowed_tools": ["Skill"], "allowed_tools": ["Skill"]}, [SKILL_DENIED]),
            ({"disallowed_tools": ["Skill(foo)"]}, []),
            ({"allowed_tools": ["mcp__srv__x"]}, [SKILL_NOT_OFFERED]),
        ],
    )
    def test_the_skills_row_reads_the_deny_list_first(
        self, fields: dict[str, list[str]], problems: list[PreflightProblem]
    ) -> None:
        """A bare ``Skill`` deny is refused once, at its own list; a ``Skill(<name>)`` rule is not the tool."""
        assert ClaudeHarness.preflight(config(plugins=PLUGINS, **fields), Settings(), None) == problems

    @pytest.mark.parametrize("allowed", [["Read", "Skill"], [], None])
    def test_a_list_that_offers_skill_or_restricts_nothing_is_accepted(self, allowed: list[str] | None) -> None:
        assert ClaudeHarness.preflight(config(plugins=PLUGINS, allowed_tools=allowed), Settings(), None) == []

    def test_no_staged_skills_needs_no_skill(self) -> None:
        assert ClaudeHarness.preflight(config(allowed_tools=["Read"]), Settings(), None) == []

    def test_no_staged_skills_may_deny_skill(self) -> None:
        assert ClaudeHarness.preflight(config(disallowed_tools=["Skill"]), Settings(), None) == []

    def test_the_skills_row_comes_before_the_sdk_row(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr("importlib.metadata.version", lambda _name: "0.3.0")
        problems = ClaudeHarness.preflight(config(plugins=PLUGINS, allowed_tools=["Read"]), Settings(), None)
        assert [problem.path for problem in problems] == ["agent.allowed_tools", None]


class TestThePinnedSdk:
    def test_preflight_refuses_an_sdk_the_argv_read_was_never_verified_against(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A bump without a matching pin must refuse at `plan`, not crash every turn.

        The adapter reads a private command builder, so a different version is a guess; the
        adapter's ``initialized`` check of the kit stays as the last line of defence.
        """
        monkeypatch.setattr("importlib.metadata.version", lambda _name: "0.3.0")
        (problem,) = ClaudeHarness.preflight(config(), Settings(), None)
        assert (
            problem.message
            == f"claude-agent-sdk 0.3.0 is installed; this harness was verified against {PINNED_SDK_VERSION}"
        )
        assert problem.path is None

    def test_preflight_says_nothing_about_the_verified_sdk(self) -> None:
        assert ClaudeHarness.preflight(config(), Settings(), None) == []

    def test_the_sdk_row_comes_last_so_the_refusal_keeps_its_lineage_pointer(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """`plan` refuses on ``problems[0].path``, and only an `sdk_options` row carries one."""
        monkeypatch.setattr("importlib.metadata.version", lambda _name: "0.3.0")
        problems = ClaudeHarness.preflight(config(sdk_options={"not_a_real_field": 1}), Settings(), None)
        assert [problem.path for problem in problems] == [SDK_OPTIONS_PATH, None]


class TestSettingSources:
    def test_the_default_is_none_so_the_launch_can_choose_project(self) -> None:
        assert config(setting_sources=None).setting_sources is None

    def test_an_explicit_empty_list_is_kept(self) -> None:
        assert config(setting_sources=[]).setting_sources == []

    def test_a_custom_list_is_kept(self) -> None:
        assert config(setting_sources=["project", "user"]).setting_sources == ["project", "user"]


class TestSystemPromptMode:
    @pytest.mark.parametrize("blank", ["", "   \n\t "])
    def test_replace_requires_a_non_blank_prompt(self, blank: str) -> None:
        with pytest.raises(ValidationError, match="system_prompt_mode='replace' requires"):
            config(system_prompt_mode="replace")
        with pytest.raises(ValidationError, match="system_prompt_mode='replace' requires"):
            config(system_prompt=blank, system_prompt_mode="replace")

    def test_replace_with_a_prompt_is_accepted(self) -> None:
        assert config(system_prompt_mode="replace", system_prompt="be terse").system_prompt_mode == "replace"


class TestTools:
    def test_a_tools_key_is_refused_as_an_extra_key(self) -> None:
        """The offered set is allowed_tools; there is no separate field."""
        with pytest.raises(ValidationError, match="tools") as raised:
            config(tools=["Read"])
        assert raised.value.errors()[0]["type"] == "extra_forbidden"
