"""What one attempt is launched with: the options data and the overlay.

The options half is asserted on `options_data`, the JSON values the adapter rebuilds the SDK's
options from. What the SDK renders of them is `test_claude_adapter.py`'s, through the SDK's own
command builder, so no flag spelling there is a literal that suite invented.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

import pytest

from coder_eval.spi import (
    BaseAgentConfig,
    BedrockRoute,
    DirectRoute,
    InProcessTool,
    LaunchSpec,
    LiteLLMRoute,
    PermissionMode,
    Settings,
)
from coder_eval_claude import launch
from coder_eval_claude.contract import EXECUTABLE, SERVER_NAME
from coder_eval_claude.harness import ClaudeHarness
from coder_eval_claude.launch import (
    ALWAYS_DENIED,
    DEFAULT_SETTING_SOURCES,
    PINNED_SDK_VERSION,
    ROOT_HOST_REFUSAL,
    SEARCH_RULES,
    effective_model,
    offered_tools,
    options_data,
    overlay,
    root_host_refusal,
)
from coder_eval_claude.settings import ClaudeSettings


Built = Callable[..., Any]
Spec = Callable[..., LaunchSpec]

HOST_UID = launch._host_uid
"""The function itself, taken before the autouse `non_root_host` replaces it for each case."""


class TestTools:
    def test_allowed_tools_reach_the_options(self, built: Built) -> None:
        assert built(allowed_tools=["Read", "Write", "Bash"])["allowed_tools"] == ["Read", "Write", "Bash"]

    def test_disallowed_tools_reach_the_options(self, built: Built) -> None:
        assert built(disallowed_tools=["TodoWrite", "Agent"])["disallowed_tools"] == [
            "TodoWrite",
            "Agent",
            *ALWAYS_DENIED,
        ]

    def test_tool_search_and_monitor_are_denied_when_the_config_names_none(self, spec: Spec) -> None:
        one = spec()
        assert one.config.disallowed_tools is None
        assert options_data(one)["disallowed_tools"] == ["ToolSearch", "Monitor"]
        assert one.config.disallowed_tools is None, "the config itself is never mutated"

    def test_an_always_denied_tool_is_not_duplicated(self, built: Built) -> None:
        assert built(disallowed_tools=["Monitor", "Agent"])["disallowed_tools"] == ["Monitor", "Agent", "ToolSearch"]

    @pytest.mark.parametrize(
        ("allowed", "offered"),
        [
            (None, None),
            ([], None),
            (["Read", "Bash"], ["Read", "Bash"]),
            (["Bash(git:*)", "Read"], ["Bash", "Read"]),
            (["Bash(git:*)", "Bash(ls:*)", "Read", "Bash"], ["Bash", "Read"]),
            (["Task", "Agent"], ["Task", "Agent"]),
            (["mcp__srv__x"], []),
            (["mcp__server"], []),
            (["Read", "mcp__srv__x"], ["Read"]),
        ],
    )
    def test_the_offered_set_is_derived_from_allowed_tools(
        self, allowed: list[str] | None, offered: list[str] | None
    ) -> None:
        assert offered_tools(allowed) == offered

    def test_allowed_tools_restricts_and_pre_approves(self, built: Built) -> None:
        options = built(allowed_tools=["Bash(git:*)", "Read", "mcp__server__tool"])
        assert options["allowed_tools"] == ["Bash(git:*)", "Read", "mcp__server__tool"]
        assert options["tools"] == ["Bash", "Read"]

    @pytest.mark.parametrize("allowed", [None, []])
    def test_a_list_that_restricts_no_built_in_tool_passes_no_tool_set(
        self, built: Built, allowed: list[str] | None
    ) -> None:
        assert "tools" not in built(allowed_tools=allowed)

    def test_a_list_of_only_mcp_names_offers_no_built_in_tool(self, built: Built) -> None:
        """``tools=[]`` is the SDK's ``--tools=``: the server's tools stay offered, the web tools do not."""
        options = built(allowed_tools=["mcp__srv__x"])
        assert options["tools"] == []
        assert options["allowed_tools"] == ["mcp__srv__x"]

    def test_no_built_in_restriction_pre_approves_only_the_search_tools(self, built: Built) -> None:
        for allowed in (None, []):
            options = built(allowed_tools=allowed)
            assert "tools" not in options
            assert options["allowed_tools"] == [*(allowed or []), *SEARCH_RULES]

    def test_a_denied_tool_that_is_also_allowed_is_not_subtracted(self, built: Built) -> None:
        """The CLI applies --disallowedTools itself, and its deny wins."""
        options = built(allowed_tools=["Read", "Bash"], disallowed_tools=["Bash"])
        assert options["tools"] == ["Read", "Bash"]
        assert options["disallowed_tools"] == ["Bash", *ALWAYS_DENIED]


class TestSdkOptions:
    def test_max_turns_reaches_the_options(self, built: Built) -> None:
        assert built(sdk_options={"max_turns": 3})["max_turns"] == 3

    def test_max_turns_is_left_to_the_sdk(self, built: Built) -> None:
        assert "max_turns" not in built()

    def test_a_key_is_forwarded_verbatim(self, built: Built) -> None:
        assert built(sdk_options={"effort": "medium"})["effort"] == "medium"

    def test_a_none_value_is_forwarded_too(self, built: Built) -> None:
        """``sdk_options`` values pass as written; only an owned field at the SDK's default is left out."""
        assert built(sdk_options={"effort": None})["effort"] is None

    def test_an_empty_dict_adds_nothing(self, built: Built) -> None:
        assert "effort" not in built()


class TestClaudeSettings:
    def test_a_dict_is_serialised_to_json(self, built: Built) -> None:
        deny = {"permissions": {"deny": ["Read(/some/path/**)"]}}
        assert built(claude_settings=deny)["settings"] == json.dumps(deny)

    def test_a_string_passes_through_as_a_path(self, built: Built) -> None:
        assert built(claude_settings="/path/to/settings.json")["settings"] == "/path/to/settings.json"

    def test_the_default_is_the_sdks(self, built: Built) -> None:
        assert "settings" not in built()


class TestSystemPrompt:
    def test_a_prompt_appends_to_the_claude_code_preset(self, built: Built) -> None:
        assert built(system_prompt="You are a coding agent.")["system_prompt"] == {
            "type": "preset",
            "preset": "claude_code",
            "exclude_dynamic_sections": True,
            "append": "You are a coding agent.",
        }

    def test_no_prompt_sends_the_bare_preset(self, built: Built) -> None:
        """``None`` would render as ``--system-prompt=``, an explicit EMPTY prompt."""
        assert built()["system_prompt"] == {"type": "preset", "preset": "claude_code", "exclude_dynamic_sections": True}

    @pytest.mark.parametrize("blank", ["", "   \n\t "])
    def test_a_blank_prompt_is_treated_as_unset(self, built: Built, blank: str) -> None:
        assert "append" not in built(system_prompt=blank)["system_prompt"]

    def test_replace_mode_sends_the_plain_string(self, built: Built) -> None:
        options = built(system_prompt="You are a strict grader.", system_prompt_mode="replace")
        assert options["system_prompt"] == "You are a strict grader."


class TestSettingSources:
    def test_none_becomes_project(self, built: Built) -> None:
        assert built()["setting_sources"] == DEFAULT_SETTING_SOURCES

    def test_an_empty_list_is_kept(self, built: Built) -> None:
        assert built(setting_sources=[])["setting_sources"] == []

    def test_a_custom_list_is_kept(self, built: Built) -> None:
        assert built(setting_sources=["project", "user"])["setting_sources"] == ["project", "user"]


class TestTheRestOfTheOptions:
    def test_cwd_uses_the_posix_form(self, built: Built) -> None:
        """bash on Windows strips backslashes from an unquoted path, so a redirect would lose it."""
        cwd = built()["cwd"]
        assert isinstance(cwd, str)
        assert "\\" not in cwd

    def test_partial_messages_are_always_on(self, built: Built) -> None:
        """The per-emission snapshot undercounts output tenfold; the delta is what corrects it."""
        assert built()["include_partial_messages"] is True

    def test_the_session_resumes_when_the_runner_learnt_one(self, spec: Spec) -> None:
        assert options_data(spec(session="sess-1"))["resume"] == "sess-1"
        assert "resume" not in options_data(spec())

    def test_the_staged_plugin_directories_become_local_plugins(self, spec: Spec) -> None:
        options = options_data(spec(staged_plugin_dirs=("/w/plugins/alpha", "/w/plugins/beta")))
        assert options["plugins"] == [
            {"type": "local", "path": "/w/plugins/alpha"},
            {"type": "local", "path": "/w/plugins/beta"},
        ]

    def test_an_in_process_tool_names_the_relayed_server(self, spec: Spec, echo: InProcessTool) -> None:
        options = options_data(spec(in_process_tools=(echo,)))
        assert options["mcp_servers"] == {SERVER_NAME: {"type": "sdk", "name": SERVER_NAME}}
        assert "mcp_servers" not in options_data(spec())

    def test_the_options_are_json_values(self, spec: Spec, echo: InProcessTool) -> None:
        options = options_data(spec(in_process_tools=(echo,), system_prompt="be terse", claude_settings={"a": 1}))
        assert json.loads(json.dumps(options)) == options

    def test_another_kinds_config_is_refused(self, spec: Spec) -> None:
        with pytest.raises(TypeError, match="takes ClaudeCodeAgentConfig"):
            options_data(spec(config=BaseAgentConfig()))


class TestTheLaunch:
    def test_it_carries_the_options_the_cli_and_the_overlay(self, spec: Spec) -> None:
        one = spec(route=DirectRoute())
        launch = ClaudeHarness().launch(one)
        assert launch.request == {"options": options_data(one), "cli_path": EXECUTABLE}
        assert launch.env == overlay(one)
        assert launch.credentials == {}

    def test_no_credential_ever_reaches_the_request(self, spec: Spec) -> None:
        one = spec(
            route=LiteLLMRoute(),
            settings=Settings(litellm_base_url="https://gw.example", litellm_auth_token="sk-secret"),  # noqa: S106 — the fake value this test proves never escapes
        )
        launch = ClaudeHarness().launch(one)
        assert "sk-secret" not in json.dumps(launch.request)
        assert launch.env["ANTHROPIC_AUTH_TOKEN"] == "sk-secret"  # noqa: S105 — it travels on the overlay only


class TestTheRootHostRefusal:
    """CLI 2.1.346 refuses ``bypassPermissions`` as root unless ``IS_SANDBOX`` is exactly ``1`` or
    ``CLAUDE_CODE_BUBBLEWRAP`` is true."""

    @pytest.fixture
    def as_uid(self, monkeypatch: pytest.MonkeyPatch) -> Callable[[int | None], None]:
        def set_uid(uid: int | None) -> None:
            monkeypatch.setattr(launch, "_host_uid", lambda: uid)

        return set_uid

    @pytest.mark.parametrize(
        ("isolation", "uid", "mode", "is_sandbox", "refused"),
        [
            ("none", 0, PermissionMode.BYPASS_PERMISSIONS, None, True),
            ("none", 0, PermissionMode.BYPASS_PERMISSIONS, "", True),
            ("none", 0, PermissionMode.BYPASS_PERMISSIONS, "0", True),
            ("none", 0, PermissionMode.BYPASS_PERMISSIONS, "false", True),
            ("none", 0, PermissionMode.BYPASS_PERMISSIONS, "true", True),
            ("none", 0, PermissionMode.BYPASS_PERMISSIONS, "YES", True),
            ("none", 0, PermissionMode.BYPASS_PERMISSIONS, " on ", True),
            ("none", 0, PermissionMode.BYPASS_PERMISSIONS, " 1 ", True),
            ("none", 0, PermissionMode.BYPASS_PERMISSIONS, "1", False),
            ("container", 0, PermissionMode.BYPASS_PERMISSIONS, None, False),
            ("none", 1000, PermissionMode.BYPASS_PERMISSIONS, None, False),
            ("none", None, PermissionMode.BYPASS_PERMISSIONS, None, False),
            ("none", 0, PermissionMode.ACCEPT_EDITS, None, False),
            ("none", 0, PermissionMode.DEFAULT, None, False),
            ("none", 0, PermissionMode.PLAN, None, False),
        ],
    )
    def test_only_a_root_host_bypass_turn_without_the_sandbox_statement_is_refused(
        self,
        spec: Spec,
        as_uid: Callable[[int | None], None],
        isolation: str,
        uid: int | None,
        mode: PermissionMode,
        is_sandbox: str | None,
        refused: bool,
    ) -> None:
        as_uid(uid)
        one = spec(isolation=isolation, permission_mode=mode, harness_settings=ClaudeSettings(is_sandbox=is_sandbox))
        assert root_host_refusal(one) == (ROOT_HOST_REFUSAL if refused else None)

    @pytest.mark.parametrize(
        ("bubblewrap", "refused"),
        [
            ("1", False),
            ("true", False),
            (" YES ", False),
            ("on", False),
            ("0", True),
            ("false", True),
            ("foo", True),
            ("", True),
            (None, True),
        ],
    )
    def test_a_truthy_bubblewrap_statement_lets_a_root_host_bypass_turn_launch(
        self, spec: Spec, as_uid: Callable[[int | None], None], bubblewrap: str | None, refused: bool
    ) -> None:
        """The CLI reads ``CLAUDE_CODE_BUBBLEWRAP`` as true for ``1``, ``true``, ``yes`` or ``on`` in any case."""
        as_uid(0)
        one = spec(harness_settings=ClaudeSettings(claude_code_bubblewrap=bubblewrap))
        assert root_host_refusal(one) == (ROOT_HOST_REFUSAL if refused else None)

    def test_a_spec_without_harness_settings_is_refused_whatever_the_shell_says(
        self, spec: Spec, as_uid: Callable[[int | None], None], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A caller that passes no `harness_settings` gets the defaults; the launch never reads the shell."""
        as_uid(0)
        monkeypatch.setenv("IS_SANDBOX", "1")
        assert root_host_refusal(spec()) == ROOT_HOST_REFUSAL

    def test_the_launch_raises_the_refusal(self, spec: Spec, as_uid: Callable[[int | None], None]) -> None:
        """The attempt turns the error into ``AGENT_CONFIG_ERROR`` before anything is spawned."""
        as_uid(0)
        with pytest.raises(ValueError, match=r"^Claude Code refuses bypassPermissions as root outside a container"):
            ClaudeHarness().launch(spec())

    def test_the_launch_goes_ahead_with_the_sandbox_statement(
        self, spec: Spec, as_uid: Callable[[int | None], None]
    ) -> None:
        as_uid(0)
        one = spec(harness_settings=ClaudeSettings(is_sandbox="1"))
        assert ClaudeHarness().launch(one).env == overlay(one)

    def test_the_host_uid_is_the_real_uid(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """The CLI's root check reads ``process.getuid()``, the real uid, not the effective one."""
        monkeypatch.setattr(launch.sys, "platform", "linux")
        monkeypatch.setattr(launch.os, "getuid", lambda: 0, raising=False)
        monkeypatch.setattr(launch.os, "geteuid", lambda: 1000, raising=False)
        assert HOST_UID() == 0

    def test_windows_has_no_host_uid(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(launch.sys, "platform", "win32")
        assert HOST_UID() is None


class TestTheSettings:
    def test_the_harness_declares_its_settings(self) -> None:
        assert ClaudeHarness.settings_model is ClaudeSettings

    def test_is_sandbox_is_read_from_its_own_variable(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("IS_SANDBOX", "1")
        assert ClaudeSettings().is_sandbox == "1"

    def test_bubblewrap_is_read_from_its_own_variable(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("CLAUDE_CODE_BUBBLEWRAP", "true")
        assert ClaudeSettings().claude_code_bubblewrap == "true"

    def test_an_empty_variable_reads_as_unset(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("IS_SANDBOX", "")
        assert ClaudeSettings().is_sandbox is None


class TestTheOverlay:
    def test_a_direct_route_neutralises_the_inherited_bedrock_pair(self, spec: Spec) -> None:
        """An inherited Bedrock token makes the CLI select Bedrock by itself."""
        found = overlay(spec(route=DirectRoute()))
        assert found["AWS_BEARER_TOKEN_BEDROCK"] == ""
        assert found["CLAUDE_CODE_USE_BEDROCK"] == ""
        assert "ANTHROPIC_BASE_URL" not in found

    def test_no_route_is_read_as_the_direct_one(self, spec: Spec) -> None:
        assert overlay(spec())["CLAUDE_CODE_USE_BEDROCK"] == ""

    @pytest.mark.parametrize("route", [DirectRoute(model="route-model"), None])
    def test_a_direct_route_names_no_model_in_the_environment(self, spec: Spec, route: Any) -> None:
        """``--model`` on the argv already carries the effective model, so nothing repeats it.

        0.12.7 sets ``ANTHROPIC_MODEL`` here from the ROUTE's model, which the config's own
        model overrides — a second source that could disagree with what the CLI was told. Bedrock
        and LiteLLM still need it: their arms select the backend with it.
        """
        one = spec(model="config-model", route=route)
        assert "ANTHROPIC_MODEL" not in overlay(one)
        assert effective_model(one.config, one.route) == "config-model"
        assert options_data(one)["model"] == "config-model", "the argv is the one source"

    def test_a_bedrock_route_sets_its_three_and_qualifies_the_model(self, spec: Spec) -> None:
        one = spec(
            model="claude-sonnet-4-6",
            route=BedrockRoute(region="eu-north-1"),
            settings=Settings(aws_bearer_token_bedrock="bedrock-token"),  # noqa: S106 — a fake value the overlay is read back for
        )
        found = overlay(one)
        assert found["CLAUDE_CODE_USE_BEDROCK"] == "1"
        assert found["AWS_BEARER_TOKEN_BEDROCK"] == "bedrock-token"  # noqa: S105 — a fake value the overlay is read back for
        assert found["AWS_REGION"] == "eu-north-1"
        assert found["CLAUDE_CODE_ATTRIBUTION_HEADER"] == "0"
        assert found["ANTHROPIC_MODEL"] == "eu.anthropic.claude-sonnet-4-6"
        assert effective_model(one.config, one.route) == "eu.anthropic.claude-sonnet-4-6"

    def test_a_bedrock_route_that_keeps_the_attribution_header_and_names_no_small_model(self, spec: Spec) -> None:
        found = overlay(spec(route=BedrockRoute(region="us-east-1", disable_attribution_header=False)))
        assert "CLAUDE_CODE_ATTRIBUTION_HEADER" not in found
        assert "ANTHROPIC_SMALL_FAST_MODEL" not in found

    def test_a_bedrock_route_carries_its_small_model(self, spec: Spec) -> None:
        found = overlay(spec(route=BedrockRoute(region="us-east-1", small_model="small-bedrock")))
        assert found["ANTHROPIC_SMALL_FAST_MODEL"] == "small-bedrock"

    def test_a_litellm_route_points_at_the_gateway_and_blanks_the_key(self, spec: Spec) -> None:
        found = overlay(
            spec(
                route=LiteLLMRoute(small_model="small"),
                settings=Settings(litellm_base_url="https://gw.example", litellm_auth_token="gw-token"),  # noqa: S106 — a fake value the overlay is read back for
            )
        )
        assert found["ANTHROPIC_BASE_URL"] == "https://gw.example"
        assert found["ANTHROPIC_AUTH_TOKEN"] == "gw-token"  # noqa: S105 — a fake value the overlay is read back for
        assert found["ANTHROPIC_API_KEY"] == ""
        assert found["ANTHROPIC_SMALL_FAST_MODEL"] == "small"
        assert found["AWS_BEARER_TOKEN_BEDROCK"] == ""

    @pytest.mark.parametrize("route", [DirectRoute(), BedrockRoute(region="us-east-1"), LiteLLMRoute()])
    def test_every_route_blanks_a_host_compact_window(self, spec: Spec, route: Any) -> None:
        """No task field sets the window, so a host value would cap a run the record shows as uncapped."""
        assert overlay(spec(route=route))["CLAUDE_CODE_AUTO_COMPACT_WINDOW"] == ""

    def test_the_sdk_markers_are_always_there(self, spec: Spec, workspace: str) -> None:
        found = overlay(spec())
        assert found["CLAUDE_CODE_ENTRYPOINT"] == "sdk-py"
        assert found["CLAUDE_AGENT_SDK_VERSION"] == PINNED_SDK_VERSION
        assert found["PWD"] == workspace

    def test_background_tasks_are_off_so_a_turn_holds_its_own_work(self, spec: Spec) -> None:
        """A backgrounded sub-agent would still run when the turn's `result` line ends the turn."""
        assert overlay(spec())["CLAUDE_CODE_DISABLE_BACKGROUND_TASKS"] == "1"

    def test_the_sandbox_marker_is_container_only(self, spec: Spec) -> None:
        """The CLI refuses to run as root without it under docker.

        Root is the opt-out of the uid 1000 default."""
        assert "IS_SANDBOX" not in overlay(spec(isolation="none"))
        assert overlay(spec(isolation="container"))["IS_SANDBOX"] == "1"

    def test_home_and_path_are_never_the_plugins_to_set(self, spec: Spec) -> None:
        """`HOME` is the build's and `PATH` travels as `path_prepend`."""
        found = overlay(spec())
        assert "HOME" not in found
        assert "PATH" not in found

    def test_file_checkpointing_follows_the_sdk_option(self, spec: Spec) -> None:
        assert "CLAUDE_CODE_ENABLE_SDK_FILE_CHECKPOINTING" not in overlay(spec())
        one = spec(sdk_options={"enable_file_checkpointing": True})
        assert overlay(one)["CLAUDE_CODE_ENABLE_SDK_FILE_CHECKPOINTING"] == "true"

    def test_the_overlay_is_no_option(self, spec: Spec) -> None:
        """Its credential-named entries reach the adapter in the credentials message only."""
        assert "env" not in options_data(spec(route=DirectRoute()))


class TestTheEffectiveModel:
    def test_the_config_wins_over_the_routes_default(self, spec: Spec) -> None:
        one = spec(model="claude-haiku-4-5-20251001", route=DirectRoute(model="other"))
        assert effective_model(one.config, one.route) == "claude-haiku-4-5-20251001"

    def test_the_route_answers_when_the_config_names_none(self, spec: Spec) -> None:
        one = spec(route=DirectRoute(model="route-model"))
        assert effective_model(one.config, one.route) == "route-model"

    def test_nothing_named_is_none(self, spec: Spec) -> None:
        one = spec()
        assert effective_model(one.config, one.route) is None

    @pytest.mark.parametrize("model", [None, "claude-haiku-4-5"], ids=["no-model", "a-model"])
    @pytest.mark.parametrize(
        "route",
        [None, DirectRoute(model="r"), BedrockRoute(region="eu-north-1"), LiteLLMRoute(model="gateway-model")],
        ids=["no-route", "direct", "bedrock", "litellm"],
    )
    def test_the_harnesss_effective_model_is_the_one_the_launch_pins(
        self, spec: Spec, route: Any, model: str | None
    ) -> None:
        config = spec(model=model).config
        assert ClaudeHarness.effective_model(config, route, None) == effective_model(config, route)
