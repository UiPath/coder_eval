"""The turn data the host builds for the adapter: the binary, the conversation, and the config.

It tests the effective model, the staged skills, the policy plan the uniform fields map to, the
key's channel and the conversation, over `build_launch`, `config_data` and `policy_plan`. The SDK
objects the adapter builds from this data are `test_antigravity_adapter.py`'s.

- No value is read from the host's ``os.environ`` (R06): the launch's env is fixed.
- Each attempt mints its own conversation, so nothing carries a conversation id across replicates.
- There is no environment info; the contract carries ``system_prompt_semantics`` and
  `test_registry.py` pins it.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any, Literal

import pytest
from antigravity_steps import KEY, explicit_settings

from coder_eval.spi import BaseAgentConfig, LaunchSpec, PermissionMode, Settings
from coder_eval_antigravity import adapter
from coder_eval_antigravity.config import AntigravityAgentConfig
from coder_eval_antigravity.contract import (
    BINARY_IN_IMAGE,
    DEFAULT_MODEL,
    IDLE_NOTIFICATION,
    NONINTERACTIVE_ENV,
    PINNED_SDK_VERSION,
    SESSION_NOTIFICATION,
    STEP_NOTIFICATION,
    USAGE_NOTIFICATION,
)
from coder_eval_antigravity.harness import NO_KEY, AntigravityHarness
from coder_eval_antigravity.launch import (
    KEY_VAR,
    METHODS,
    Conversation,
    build_launch,
    config_data,
    conversation_of,
    effective_model,
    packaged_binary,
    policy_plan,
)


class _NotAntigravity(BaseAgentConfig):
    """Another kind's resolved config, which this harness cannot launch."""

    type: Literal["antigravity"]  # pyright: ignore[reportIncompatibleVariableOverride, reportGeneralTypeIssues] — the kind narrows the open base type and stays required


CONVERSATION = Conversation(
    conversation_id="coder-eval-" + "a" * 32, save_dir="/home/agent/.antigravity/sessions", resume=False
)
STAGED = "/scratch/plugins"


class TestTheBinary:
    def test_a_local_run_names_the_binary_the_sdk_ships_by_path(self, spec: Callable[..., LaunchSpec]) -> None:
        binary = build_launch(spec()).request["binary"]
        assert binary == packaged_binary()
        assert Path(binary).name == ("localharness.exe" if os.name == "nt" else "localharness")
        assert os.access(binary, os.X_OK)

    def test_an_isolated_run_names_the_image_s_own(self, spec: Callable[..., LaunchSpec]) -> None:
        assert build_launch(spec(isolation="container")).request["binary"] == BINARY_IN_IMAGE

    def test_the_prompt_never_reaches_the_request(self, spec: Callable[..., LaunchSpec]) -> None:
        """The prompt travels in the turn message the host builds, not in the plugin's data."""
        assert "do the thing" not in json.dumps(build_launch(spec()).request)

    def test_the_launch_carries_the_noninteractive_env_and_no_file(self, spec: Callable[..., LaunchSpec]) -> None:
        """The SDK hands the harness its config over the websocket, so nothing is uploaded."""
        built = build_launch(spec())
        assert (dict(built.env), built.config_files) == (NONINTERACTIVE_ENV, ())
        assert (built.env["CI"], built.env["GIT_TERMINAL_PROMPT"], built.env["PAGER"]) == ("1", "0", "cat")

    def test_the_key_is_a_value_only_the_adapter_uses(self, spec: Callable[..., LaunchSpec]) -> None:
        """Not in the overlay, so no environment gets it; the request names the credential, not its value."""
        built = build_launch(spec())
        assert dict(built.credentials) == {KEY_VAR: KEY}
        assert built.request["key_credential"] == KEY_VAR
        assert KEY not in json.dumps(built.request)
        assert KEY not in built.env.values()

    def test_a_run_with_no_key_sends_none(self, spec: Callable[..., LaunchSpec]) -> None:
        assert dict(build_launch(spec(harness_settings=explicit_settings())).credentials) == {}

    def test_the_methods_are_the_contract_s_names(self, spec: Callable[..., LaunchSpec]) -> None:
        assert dict(build_launch(spec()).methods) == {
            "session": SESSION_NOTIFICATION,
            "usage": USAGE_NOTIFICATION,
            "step": STEP_NOTIFICATION,
            "idle": IDLE_NOTIFICATION,
        }

    def test_the_adapter_reads_the_same_methods_keys(self) -> None:
        keys = {adapter.SESSION_METHOD, adapter.USAGE_METHOD, adapter.STEP_METHOD, adapter.IDLE_METHOD}
        assert set(METHODS) == keys

    def test_the_request_is_json_values(self, spec: Callable[..., LaunchSpec]) -> None:
        request = build_launch(spec(allowed_tools=["Read"], skill_roots=(f"{STAGED}/skills",))).request
        assert json.loads(json.dumps(request)) == request

    def test_another_kinds_config_is_refused(self, spec: Callable[..., LaunchSpec]) -> None:
        with pytest.raises(TypeError, match="AntigravityAgentConfig"):
            build_launch(spec(config=_NotAntigravity(type="antigravity")))

    def test_the_harness_launch_refuses_a_build_with_no_home(self, spec: Callable[..., LaunchSpec]) -> None:
        """Refused at launch, which the runner records as a config error with no retry."""
        with pytest.raises(ValueError, match="no agent HOME"):
            AntigravityHarness().launch(spec(home=None))

    def test_each_launch_opens_its_own_conversation(self, spec: Callable[..., LaunchSpec]) -> None:
        first, second = (AntigravityHarness().launch(spec()).request["config"] for _ in range(2))
        assert first["conversation_id"] != second["conversation_id"]
        assert {**first, "conversation_id": None} == {**second, "conversation_id": None}


class TestTheConversation:
    def test_a_first_turn_mints_an_id_the_harness_accepts_and_creates_it(self, spec: Callable[..., LaunchSpec]) -> None:
        """At least 32 characters of ``[a-zA-Z0-9-]``; a first context with no mode would save nothing."""
        opened = conversation_of(spec())
        assert re.fullmatch(r"coder-eval-[0-9a-f]{32}", opened.conversation_id)
        assert len(opened.conversation_id) >= 32
        assert opened.resume is False

    def test_every_launch_mints_its_own(self, spec: Callable[..., LaunchSpec]) -> None:
        assert conversation_of(spec()).conversation_id != conversation_of(spec()).conversation_id

    def test_a_later_turn_resumes_the_session_the_runner_carried(self, spec: Callable[..., LaunchSpec]) -> None:
        resumed = conversation_of(spec(session="coder-eval-" + "b" * 32))
        assert (resumed.conversation_id, resumed.resume) == ("coder-eval-" + "b" * 32, True)

    def test_the_conversations_live_under_the_agent_home(self, spec: Callable[..., LaunchSpec]) -> None:
        assert conversation_of(spec(home="/root")).save_dir == "/root/.antigravity/sessions"

    def test_a_build_with_no_home_is_refused_by_name(self, spec: Callable[..., LaunchSpec]) -> None:
        with pytest.raises(ValueError, match="no agent HOME"):
            conversation_of(spec(home=None))


class TestTheConfigData:
    def test_effective_model_prefers_config_then_default(self, spec: Callable[..., LaunchSpec]) -> None:
        assert config_data(spec(model="gemini-3.5-flash-lite"), CONVERSATION)["model"] == "gemini-3.5-flash-lite"
        assert config_data(spec(), CONVERSATION)["model"] == DEFAULT_MODEL

    def test_the_model_setting_is_the_fallback_before_the_default(self, spec: Callable[..., LaunchSpec]) -> None:
        pinned = explicit_settings(gemini_api_key=KEY, antigravity_model="gemini-3.6-flash")
        assert config_data(spec(harness_settings=pinned), CONVERSATION)["model"] == "gemini-3.6-flash"

    @pytest.mark.parametrize("roots", [(f"{STAGED}/skills",), (f"{STAGED}/skills", "/src/bare"), ()])
    def test_start_delivers_every_skill_root(self, spec: Callable[..., LaunchSpec], roots: tuple[str, ...]) -> None:
        """``skills_paths`` is exactly the skill roots, and each one joins ``workspaces``.

        The binary confines file tools to ``workspaces`` (on the pinned SDK, unless the policies are
        ``allow_all``) and ``skills_paths`` feeds discovery only, so a skills root missing there is
        found and then denied on every read of its SKILL.md (arch#antigravity).
        """
        built = spec(skill_roots=roots)
        data = config_data(built, CONVERSATION)
        assert data["skills_paths"] == list(roots)
        assert data["workspaces"] == [built.workspace_cwd, *roots]

    @pytest.mark.parametrize("fields", [{}, {"allowed_tools": ["Read"]}, {"permission_mode": "plan"}])
    def test_the_subagents_are_the_sdk_s_default(self, spec: Callable[..., LaunchSpec], fields: dict[str, Any]) -> None:
        """A restriction denies the subagent call by policy instead
        (ADR 0018#antigravity-restriction-denies-subagent)."""
        assert "subagents" not in config_data(spec(**fields), CONVERSATION)

    def test_the_thinking_level_is_carried(self, spec: Callable[..., LaunchSpec]) -> None:
        assert config_data(spec(thinking_level="low"), CONVERSATION)["thinking_level"] == "low"

    def test_the_system_prompt_is_the_system_instructions(self, spec: Callable[..., LaunchSpec]) -> None:
        assert config_data(spec(system_prompt="be terse"), CONVERSATION)["system_instructions"] == "be terse"
        assert config_data(spec(), CONVERSATION)["system_instructions"] is None

    def test_a_new_conversation_is_created_and_a_carried_one_resumed(self, spec: Callable[..., LaunchSpec]) -> None:
        created = config_data(spec(), CONVERSATION)
        resumed = config_data(spec(), Conversation(CONVERSATION.conversation_id, CONVERSATION.save_dir, resume=True))
        assert (created["conversation_id"], created["save_dir"]) == (
            CONVERSATION.conversation_id,
            CONVERSATION.save_dir,
        )
        assert (created["resume"], resumed["resume"]) == (False, True)

    def test_the_harness_app_data_is_the_agent_s_not_the_host_user_s(self, spec: Callable[..., LaunchSpec]) -> None:
        """The SDK's default is the host user's ``~/.gemini/antigravity``, outside the environment."""
        assert config_data(spec(home="/root"), CONVERSATION)["app_data_dir"] == "/root/.gemini/antigravity"

    def test_a_build_with_no_home_is_refused(self, spec: Callable[..., LaunchSpec]) -> None:
        with pytest.raises(ValueError, match="no agent HOME"):
            config_data(spec(home=None), CONVERSATION)

    def test_another_kinds_config_is_refused(self, spec: Callable[..., LaunchSpec]) -> None:
        with pytest.raises(TypeError, match="AntigravityAgentConfig"):
            config_data(spec(config=_NotAntigravity(type="antigravity")), CONVERSATION)


class TestTheHarnesssEffectiveModel:
    @pytest.mark.parametrize("model", [None, "gemini-3.5-flash-lite"], ids=["no-model", "a-model"])
    @pytest.mark.parametrize("pinned", [None, "gemini-3.6-flash"], ids=["no-setting", "a-setting"])
    def test_it_is_the_model_the_launch_pins(
        self, agent_config: Callable[..., AntigravityAgentConfig], model: str | None, pinned: str | None
    ) -> None:
        config = agent_config(model=model)
        settings = explicit_settings(antigravity_model=pinned)
        assert AntigravityHarness.effective_model(config, None, settings) == effective_model(config, settings)

    def test_no_settings_is_their_defaults(self, agent_config: Callable[..., AntigravityAgentConfig]) -> None:
        assert AntigravityHarness.effective_model(agent_config(), None, None) == DEFAULT_MODEL


class TestThePolicyPlan:
    @pytest.mark.parametrize(
        ("fields", "expected"),
        [
            ({}, [("allow_all", "*")]),
            (
                {"allowed_tools": ["Bash"]},
                [
                    ("deny_all", "*"),
                    ("allow", "finish"),
                    ("allow", "run_command"),
                    ("allow", "schedule"),
                    ("deny", "invoke_subagent"),
                    ("deny", "run_workflow"),
                ],
            ),
            (
                {"allowed_tools": ["Read"]},
                [
                    ("deny_all", "*"),
                    ("allow", "finish"),
                    ("allow", "schedule"),
                    ("allow", "view_file"),
                    ("deny", "invoke_subagent"),
                    ("deny", "run_workflow"),
                ],
            ),
            (
                {"disallowed_tools": ["Bash"]},
                [("allow_all", "*"), ("deny", "run_command"), ("deny", "invoke_subagent"), ("deny", "run_workflow")],
            ),
            (
                {"disallowed_tools": ["Agent"]},
                [("allow_all", "*"), ("deny", "invoke_subagent"), ("deny", "run_workflow")],
            ),
            (
                {"disallowed_tools": ["Agent", "Bash"]},
                [("allow_all", "*"), ("deny", "run_command"), ("deny", "invoke_subagent"), ("deny", "run_workflow")],
            ),
            (
                {"permission_mode": "plan"},
                [
                    ("allow_all", "*"),
                    ("deny", "create_file"),
                    ("deny", "edit_file"),
                    ("deny", "run_command"),
                    ("deny", "invoke_subagent"),
                    ("deny", "run_workflow"),
                ],
            ),
            (
                {"allowed_tools": ["Skill"]},
                [
                    ("deny_all", "*"),
                    ("allow", "finish"),
                    ("allow", "schedule"),
                    ("deny", "invoke_subagent"),
                    ("deny", "run_workflow"),
                ],
            ),
            (
                {"allowed_tools": ["AskUserQuestion"]},
                [
                    ("deny_all", "*"),
                    ("allow", "ask_question"),
                    ("allow", "finish"),
                    ("allow", "schedule"),
                    ("deny", "invoke_subagent"),
                    ("deny", "run_workflow"),
                ],
            ),
            ({"allowed_tools": []}, [("allow_all", "*")]),
            (
                {"allowed_tools": ["Bash", "Read"], "disallowed_tools": ["Bash"]},
                [
                    ("deny_all", "*"),
                    ("allow", "finish"),
                    ("allow", "run_command"),
                    ("allow", "schedule"),
                    ("allow", "view_file"),
                    ("deny", "run_command"),
                    ("deny", "invoke_subagent"),
                    ("deny", "run_workflow"),
                ],
            ),
            (
                {"allowed_tools": ["Read"], "disallowed_tools": ["Read"]},
                [
                    ("deny_all", "*"),
                    ("allow", "finish"),
                    ("allow", "schedule"),
                    ("allow", "view_file"),
                    ("deny", "view_file"),
                    ("deny", "invoke_subagent"),
                    ("deny", "run_workflow"),
                ],
            ),
        ],
    )
    def test_the_plan_maps_the_uniform_fields(self, fields: dict[str, Any], expected: list[tuple[str, str]]) -> None:
        """A restriction ends with a deny of each subagent call."""
        assert policy_plan(AntigravityAgentConfig(type="antigravity", **fields)) == expected

    @pytest.mark.parametrize("mode", sorted(set(PermissionMode) - {PermissionMode.PLAN}))
    def test_non_plan_modes_stay_autonomous(self, mode: PermissionMode) -> None:
        """Only ``plan`` confines the harness; every other mode approves every call."""
        assert policy_plan(AntigravityAgentConfig(type="antigravity", permission_mode=mode)) == [("allow_all", "*")]

    def test_the_config_carries_the_plan_as_pairs(self, spec: Callable[..., LaunchSpec]) -> None:
        data = config_data(spec(allowed_tools=["Bash"], permission_mode="plan"), CONVERSATION)
        assert data["policies"] == [
            ["deny_all", "*"],
            ["allow", "finish"],
            ["allow", "run_command"],
            ["allow", "schedule"],
            ["deny", "create_file"],
            ["deny", "edit_file"],
            ["deny", "run_command"],
            ["deny", "invoke_subagent"],
            ["deny", "run_workflow"],
        ]


UNVERIFIED = f"google-antigravity 0.1.7 is installed; this harness was verified against {PINNED_SDK_VERSION}"
"""What `preflight` says when the installed SDK is 0.1.7."""


class TestTheVersionPin:
    def test_the_harness_pins_the_installed_sdk(self) -> None:
        import importlib.metadata

        assert dict(AntigravityHarness.pinned) == {"google-antigravity": PINNED_SDK_VERSION}
        assert importlib.metadata.version("google-antigravity") == PINNED_SDK_VERSION

    def test_the_pin_and_the_dependency_name_the_same_release(self) -> None:
        """Named twice on purpose: the dependency installs it and `preflight` compares it."""
        pyproject = Path(__file__).resolve().parents[1] / "pyproject.toml"
        assert f'google-antigravity=={PINNED_SDK_VERSION}"' in pyproject.read_text(encoding="utf-8")

    def test_another_installed_release_is_named(
        self, agent_config: Callable[..., AntigravityAgentConfig], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr("importlib.metadata.version", lambda _name: "0.1.7")
        problems = AntigravityHarness.preflight(agent_config(), Settings(), explicit_settings(gemini_api_key=KEY))
        assert [problem.message for problem in problems] == [UNVERIFIED]

    def test_a_missing_sdk_is_named(
        self, agent_config: Callable[..., AntigravityAgentConfig], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import importlib.metadata

        def missing(name: str) -> str:
            raise importlib.metadata.PackageNotFoundError(name)

        monkeypatch.setattr("importlib.metadata.version", missing)
        (problem,) = AntigravityHarness.preflight(agent_config(), Settings(), explicit_settings(gemini_api_key=KEY))
        assert "is not installed" in problem.message


class TestPreflight:
    def test_a_run_with_no_key_is_refused_at_plan(self, agent_config: Callable[..., AntigravityAgentConfig]) -> None:
        problems = AntigravityHarness.preflight(agent_config(), Settings(), explicit_settings())
        assert [problem.message for problem in problems] == [NO_KEY]

    def test_a_run_with_a_key_is_accepted(self, agent_config: Callable[..., AntigravityAgentConfig]) -> None:
        assert AntigravityHarness.preflight(agent_config(), Settings(), explicit_settings(gemini_api_key=KEY)) == []

    def test_a_denied_agent_is_accepted(self, agent_config: Callable[..., AntigravityAgentConfig]) -> None:
        config = agent_config(disallowed_tools=["Agent"])
        assert AntigravityHarness.preflight(config, Settings(), explicit_settings(gemini_api_key=KEY)) == []

    def test_the_key_row_comes_before_an_unverified_sdk(
        self, agent_config: Callable[..., AntigravityAgentConfig], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr("importlib.metadata.version", lambda _name: "0.1.7")
        problems = AntigravityHarness.preflight(agent_config(), Settings(), explicit_settings())
        assert [problem.message for problem in problems] == [NO_KEY, UNVERIFIED]

    async def test_no_installed_sdk_is_no_version_rather_than_a_crash(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """The runner refuses the missing package before the header; `probe` itself only says it has none."""
        import importlib.metadata

        def missing(name: str) -> str:
            raise importlib.metadata.PackageNotFoundError(name)

        monkeypatch.setattr("importlib.metadata.version", missing)
        assert await AntigravityHarness().probe(None) is None  # type: ignore[arg-type]

    async def test_the_version_a_run_records_is_the_sdk_s(self) -> None:
        """The binary ships inside the wheel and answers no ``--version``, so the SDK's release is the version."""
        assert await AntigravityHarness().probe(None) == PINNED_SDK_VERSION  # type: ignore[arg-type]
