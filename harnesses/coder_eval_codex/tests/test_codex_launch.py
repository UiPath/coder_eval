"""The app-server the adapter's SDK is told to spawn, and the thread it is told to open.

It tests the approval mode, the sandbox, the system prompt, the custom provider routing, the
thread options and the cache-write bucketing's launch half, over `build_launch` and
`thread_options`.

A launch env is an overlay over the environment's own base and never the host's (R06), and the
adapter copies skills inside the environment (the conformance suite's `plugin_skills` probe is its
gate). So the overlay names `CODEX_HOME` and, with a key, the key; the key is a credential of the
launch and never part of its request.

The bucketing cases live with the decoder, where the buckets are read.
"""

from __future__ import annotations

import json
import os
from collections.abc import Callable
from pathlib import Path
from typing import Literal, get_args

import pytest
from openai_codex.api import ReasoningEffort  # pyright: ignore[reportPrivateImportUsage]
from pydantic import ValidationError

from coder_eval.spi import BaseAgentConfig, LaunchSpec, Settings
from coder_eval.testing.conformance import credentials_message
from coder_eval_codex import adapter
from coder_eval_codex.config import CodexAgentConfig, CodexEffort
from coder_eval_codex.contract import (
    AGENTS_SKILLS_SUBDIR,
    APPROVAL_MODE,
    CODEX_HOME_VAR,
    CODEX_KEY_VAR,
    CUSTOM_PROVIDER_ID,
    EXECUTABLE,
    HOME_VAR,
    PINNED_SDK_VERSION,
    SANDBOX_MODE,
    STREAM_MAX_RETRIES,
    THREAD_OPENED_NOTIFICATION,
    WIRE_API,
    ZDOTDIR_VAR,
)
from coder_eval_codex.harness import CodexHarness
from coder_eval_codex.launch import (
    APP_SERVER_ARGV,
    PINNED_LIMITS,
    THREAD_OPENED_METHOD,
    build_launch,
    cli_bin_dir,
    codex_home,
    custom_provider,
    effective_model,
    provider_overrides,
    sessions_root,
    thread_options,
)
from coder_eval_codex.settings import CodexSettings


class _NotCodex(BaseAgentConfig):
    """Another kind's resolved config, which this harness cannot launch."""

    type: Literal["codex"]  # pyright: ignore[reportIncompatibleVariableOverride, reportGeneralTypeIssues] — the kind narrows the open base type and stays required


KEY = "sk-not-a-real-key-0001"
BASE_URL = "https://example-resource.openai.azure.com/openai/v1"


def _argv(spec: LaunchSpec) -> list[str]:
    return list(build_launch(spec).request["binary_argv"])


def _holds(argv: list[str], pairs: tuple[str, ...]) -> bool:
    """``pairs`` stand in ``argv`` side by side, in order."""
    return any(tuple(argv[i : i + len(pairs)]) == pairs for i in range(len(argv)))


class TestArgvConstruction:
    def test_the_binary_runs_as_the_app_server_over_stdio(self, spec: Callable[..., LaunchSpec]) -> None:
        assert tuple(_argv(spec())[1:]) == APP_SERVER_ARGV

    def test_the_curated_plugin_sync_is_switched_off(self, spec: Callable[..., LaunchSpec]) -> None:
        """Otherwise every start `git fetch`es a repository that changes over time (arch#codex).

        An unpinned remote input makes two identical runs a month apart differ, which is the one
        thing replay-equals-live exists to rule out."""
        assert _holds(_argv(spec()), ("-c", "features.plugins=false"))

    def test_the_pinned_limits_name_the_keys_the_binary_reads(self) -> None:
        """The binary ignores a misspelled key, so the names are literals."""
        assert PINNED_LIMITS == ("-c", "tool_output_token_limit=10000", "-c", 'web_search="disabled"')

    @pytest.mark.parametrize("base_url", [None, BASE_URL], ids=["default-endpoint", "custom-provider"])
    def test_every_app_server_pins_the_output_cap_and_web_search_off(
        self, spec: Callable[..., LaunchSpec], settings: Callable[..., CodexSettings], base_url: str | None
    ) -> None:
        argv = _argv(spec(model="gpt-5.4", harness_settings=settings(codex_base_url=base_url)))
        assert _holds(argv, PINNED_LIMITS)

    def test_a_local_run_names_the_binary_the_sdk_ships_by_path(self, spec: Callable[..., LaunchSpec]) -> None:
        """The `codex` a developer has on PATH is routinely an older release than the pinned SDK."""
        argv = _argv(spec(isolation="none"))
        name = f"{EXECUTABLE}.exe" if os.name == "nt" else EXECUTABLE
        assert argv[0] == f"{cli_bin_dir()}/{name}"
        assert Path(argv[0]).is_file()

    def test_an_isolated_run_names_it_by_name(self, spec: Callable[..., LaunchSpec]) -> None:
        """That host path is not in the container; the image pins the version PATH resolves."""
        assert _argv(spec(isolation="container"))[0] == EXECUTABLE

    def test_the_prompt_never_reaches_the_argv(self, spec: Callable[..., LaunchSpec]) -> None:
        """It is the turn's own input, sent in the turn request; an argv would leak it to a process list."""
        assert "do the thing" not in _argv(spec())

    def test_another_kinds_config_is_refused(self, spec: Callable[..., LaunchSpec]) -> None:
        with pytest.raises(TypeError, match="CodexAgentConfig"):
            build_launch(spec(config=_NotCodex(type="codex")))


class TestTheProviderOnTheAppServer:
    """openai-codex 0.167 refuses every turn when only the thread names a custom provider."""

    def test_a_base_url_selects_the_provider_on_the_app_server(
        self, spec: Callable[..., LaunchSpec], settings: Callable[..., CodexSettings]
    ) -> None:
        argv = _argv(spec(model="gpt-5.4", harness_settings=settings(codex_base_url=BASE_URL)))
        assert argv[1 + len(APP_SERVER_ARGV) :] == [
            "-c",
            'model_provider="custom"',
            "-c",
            'model_providers.custom.name="Custom"',
            "-c",
            f'model_providers.custom.base_url="{BASE_URL}"',
            "-c",
            'model_providers.custom.env_key="CODEX_API_KEY"',
            "-c",
            f'model_providers.custom.wire_api="{WIRE_API}"',
            "-c",
            f"model_providers.custom.stream_max_retries={STREAM_MAX_RETRIES}",
        ]

    def test_the_custom_provider_reconnects_the_pinned_times(
        self, spec: Callable[..., LaunchSpec], settings: Callable[..., CodexSettings]
    ) -> None:
        """An integer on the argv and in the thread config: the binary refuses a string for the key at start."""
        found = settings(codex_base_url=BASE_URL)
        built = spec(model="gpt-5.4", harness_settings=found)
        assert _holds(_argv(built), ("-c", f"model_providers.custom.stream_max_retries={STREAM_MAX_RETRIES}"))
        retries = thread_options(built, found)["config"]["model_providers"][CUSTOM_PROVIDER_ID]["stream_max_retries"]
        assert (type(retries), retries) == (int, 9)

    def test_an_api_version_is_a_nested_key(self, settings: Callable[..., CodexSettings]) -> None:
        overrides = provider_overrides(
            custom_provider(settings(codex_base_url=BASE_URL, codex_api_version="2026-01-01"))
        )
        assert overrides[-2:] == ("-c", 'model_providers.custom.query_params.api-version="2026-01-01"')

    def test_a_quote_in_a_value_stays_inside_its_string(self) -> None:
        assert (
            provider_overrides({"base_url": 'https://x/"y'})[-1] == r'model_providers.custom.base_url="https://x/\"y"'
        )

    def test_a_character_past_the_basic_plane_is_written_as_itself(self) -> None:
        """A JSON surrogate pair is no TOML escape, and codex then rewrites the value without an error."""
        assert provider_overrides({"base_url": "https://x/y\U0001f600"})[-1] == (
            'model_providers.custom.base_url="https://x/y\U0001f600"'
        )

    def test_del_in_a_value_is_escaped(self) -> None:
        """TOML forbids a literal DEL in a basic string, and JSON leaves it literal."""
        assert provider_overrides({"base_url": "https://x/\x7fy"})[-1] == (
            'model_providers.custom.base_url="https://x/\\u007fy"'
        )

    def test_the_default_endpoint_adds_no_override(
        self, spec: Callable[..., LaunchSpec], settings: Callable[..., CodexSettings]
    ) -> None:
        assert tuple(_argv(spec(harness_settings=settings()))[1:]) == APP_SERVER_ARGV

    def test_the_key_never_reaches_the_argv(
        self, spec: Callable[..., LaunchSpec], settings: Callable[..., CodexSettings]
    ) -> None:
        argv = _argv(spec(model="gpt-5.4", harness_settings=settings(codex_base_url=BASE_URL, codex_api_key=KEY)))
        assert all(KEY not in arg for arg in argv)

    def test_the_app_server_and_the_thread_name_one_provider(
        self, spec: Callable[..., LaunchSpec], settings: Callable[..., CodexSettings]
    ) -> None:
        found = settings(codex_base_url=BASE_URL, codex_api_version="2026-01-01")
        launch = build_launch(spec(model="gpt-5.4", harness_settings=found))
        thread = launch.request["thread_options"]
        assert provider_overrides(thread["config"]["model_providers"][thread["model_provider"]]) == tuple(
            launch.request["binary_argv"][1 + len(APP_SERVER_ARGV) :]
        )


class TestTheEnvironmentOverlay:
    def test_the_overlay_names_the_codex_home_and_nothing_else(self, spec: Callable[..., LaunchSpec]) -> None:
        launch = build_launch(spec())
        assert dict(launch.env) == {CODEX_HOME_VAR: "/home/agent/.codex"}

    def test_the_key_is_a_credential_of_the_overlay_and_never_in_the_request(
        self, spec: Callable[..., LaunchSpec], settings: Callable[..., CodexSettings]
    ) -> None:
        """The app-server reads it from its environment, and the adapter logs in with it (arch#codex).

        A credential-named overlay entry is what the credentials message carries, so the launch
        holds no adapter-only copy of it.
        """
        built = spec(harness_settings=settings(codex_api_key=KEY, codex_base_url=BASE_URL))
        launch = build_launch(built)
        assert dict(launch.env) == {CODEX_HOME_VAR: "/home/agent/.codex", CODEX_KEY_VAR: KEY}
        assert dict(launch.credentials) == {}
        assert credentials_message(launch, built, {})["values"] == {CODEX_KEY_VAR: KEY}
        assert launch.request["login_credential"] == CODEX_KEY_VAR
        assert KEY not in json.dumps(dict(launch.request))

    def test_no_key_is_no_credential(self, spec: Callable[..., LaunchSpec]) -> None:
        launch = build_launch(spec())
        assert (dict(launch.credentials), CODEX_KEY_VAR in launch.env) == ({}, False)

    def test_a_build_with_no_home_is_refused_by_name(self, spec: Callable[..., LaunchSpec]) -> None:
        with pytest.raises(ValueError, match="no agent HOME"):
            build_launch(spec(home=None))

    def test_the_rollouts_live_under_that_home(self, spec: Callable[..., LaunchSpec]) -> None:
        built = spec()
        assert sessions_root(built) == f"{codex_home(built)}/sessions"

    def test_under_docker_the_home_and_the_rollouts_are_the_containers_own(
        self, spec: Callable[..., LaunchSpec]
    ) -> None:
        """The container's HOME is ``/root``: the overlay and the walk `after` runs both
        name a path inside the container, never the host's own HOME."""
        built = spec(home="/root", isolation="container")
        assert dict(build_launch(built).env) == {CODEX_HOME_VAR: "/root/.codex"}
        assert sessions_root(built) == "/root/.codex/sessions"


class TestTheRequest:
    def test_it_carries_the_thread_the_home_and_the_skills_as_json_values(
        self, spec: Callable[..., LaunchSpec], settings: Callable[..., CodexSettings]
    ) -> None:
        built = spec(skill_roots=("/staged/skills",), session="thread-1")
        launch = build_launch(built)
        data = {key: value for key, value in launch.request.items() if key not in ("binary_argv", "thread_options")}
        assert data == {
            "session": "thread-1",
            "workspace_cwd": built.workspace_cwd,
            "codex_home": "/home/agent/.codex",
            "skill_roots": ["/staged/skills"],
            "skills_target": f"{built.workspace_cwd}/{AGENTS_SKILLS_SUBDIR}",
            "login_credential": CODEX_KEY_VAR,
            "effort": None,
        }
        assert launch.request["thread_options"] == thread_options(built, settings())
        assert json.loads(json.dumps(dict(launch.request))) == dict(launch.request)

    def test_the_thread_open_method_is_the_contracts(self, spec: Callable[..., LaunchSpec]) -> None:
        assert dict(build_launch(spec()).methods) == {THREAD_OPENED_METHOD: THREAD_OPENED_NOTIFICATION}

    def test_the_adapter_reads_the_same_methods_key(self) -> None:
        assert adapter.THREAD_OPENED_METHOD == THREAD_OPENED_METHOD


class TestTheEffort:
    def test_a_set_effort_is_in_the_request(self, spec: Callable[..., LaunchSpec]) -> None:
        assert build_launch(spec(effort="high")).request["effort"] == "high"

    def test_an_unknown_effort_is_refused_at_load(self) -> None:
        """The SDK's own `ReasoningEffort` parser accepts any string, so the config type is what refuses it."""
        with pytest.raises(ValidationError, match="effort"):
            CodexAgentConfig(type="codex", effort="bogus")  # type: ignore[arg-type]

    def test_the_values_are_the_pinned_sdks_members(self) -> None:
        """An SDK bump that adds or drops a member fails here, so the copy in `config.py` cannot drift."""
        assert set(get_args(CodexEffort.__value__)) == {member.value for member in ReasoningEffort}


class TestTheLoginShellHome:
    """Codex runs every command in a login shell, which resets PATH; the build's login-shell dir
    restores the mocks. The other login-shell cases are in ``tests/unit/env/test_home.py``."""

    def test_build_codex_env_sets_home_and_pins_codex_home(self, spec: Callable[..., LaunchSpec]) -> None:
        env = dict(build_launch(spec(login_shell_home="/scratch/login-shell")).env)
        assert env[HOME_VAR] == "/scratch/login-shell"
        assert env[ZDOTDIR_VAR] == "/scratch/login-shell"
        assert env[CODEX_HOME_VAR] == "/home/agent/.codex"

    def test_build_codex_env_without_login_home_leaves_home_alone(self, spec: Callable[..., LaunchSpec]) -> None:
        env = dict(build_launch(spec()).env)
        assert HOME_VAR not in env
        assert ZDOTDIR_VAR not in env


class TestApprovalMode:
    def test_the_approval_mode_is_deny_all(self) -> None:
        """Despite the name: never prompt, no reviewer, refuse only escalations beyond the sandbox."""
        assert APPROVAL_MODE == "deny_all"

    @pytest.mark.parametrize("mode", ["acceptEdits", "plan", "bypassPermissions", "default"])
    def test_every_permission_mode_resolves_to_deny_all(
        self, spec: Callable[..., LaunchSpec], settings: Callable[..., CodexSettings], mode: str
    ) -> None:
        """The contract says `permission_mode` is unsupported, so the mode changes nothing here."""
        built = spec(permission_mode=mode)
        assert thread_options(built, settings())["approval_mode"] == APPROVAL_MODE


class TestSandboxAlwaysFullAccess:
    def test_the_sandbox_is_full_access(
        self, spec: Callable[..., LaunchSpec], settings: Callable[..., CodexSettings]
    ) -> None:
        """The docker driver is the only OS-level write boundary; a tempdir is a directory."""
        assert thread_options(spec(), settings())["sandbox"] == SANDBOX_MODE


class TestSystemPrompt:
    def test_it_is_forwarded_as_developer_instructions(
        self, spec: Callable[..., LaunchSpec], settings: Callable[..., CodexSettings]
    ) -> None:
        options = thread_options(spec(system_prompt="be terse"), settings())
        assert options["developer_instructions"] == "be terse"

    def test_no_system_prompt_omits_the_key_entirely(
        self, spec: Callable[..., LaunchSpec], settings: Callable[..., CodexSettings]
    ) -> None:
        """``base_instructions`` — a full replacement — is deliberately never offered."""
        options = thread_options(spec(), settings())
        assert "developer_instructions" not in options
        assert "base_instructions" not in options


class TestCustomProviderRouting:
    def test_no_base_url_means_no_provider(self, settings: Callable[..., CodexSettings]) -> None:
        assert custom_provider(settings()) is None

    def test_a_base_url_registers_a_custom_provider_and_selects_it(
        self, spec: Callable[..., LaunchSpec], settings: Callable[..., CodexSettings]
    ) -> None:
        options = thread_options(spec(model="gpt-5.4"), settings(codex_base_url=BASE_URL))
        assert options["model_provider"] == CUSTOM_PROVIDER_ID
        provider = options["config"]["model_providers"][CUSTOM_PROVIDER_ID]
        assert provider["base_url"] == BASE_URL

    def test_the_model_falls_back_to_the_codex_model_setting(
        self, spec: Callable[..., LaunchSpec], settings: Callable[..., CodexSettings]
    ) -> None:
        assert thread_options(spec(), settings(codex_model="gpt-5.4"))["model"] == "gpt-5.4"

    def test_the_task_model_wins_over_the_setting(
        self, spec: Callable[..., LaunchSpec], settings: Callable[..., CodexSettings]
    ) -> None:
        assert thread_options(spec(model="gpt-5.5"), settings(codex_model="gpt-5.4"))["model"] == "gpt-5.5"

    @pytest.mark.parametrize("model", [None, "gpt-5.5"], ids=["no-model", "a-model"])
    @pytest.mark.parametrize("pinned", [None, "gpt-5.4"], ids=["no-setting", "a-setting"])
    def test_the_harnesss_effective_model_is_the_one_the_launch_pins(
        self,
        agent_config: Callable[..., CodexAgentConfig],
        settings: Callable[..., CodexSettings],
        model: str | None,
        pinned: str | None,
    ) -> None:
        config, codex = agent_config(model=model), settings(codex_model=pinned)
        assert CodexHarness.effective_model(config, None, codex) == effective_model(config, codex)

    def test_no_api_version_omits_the_query_params(self, settings: Callable[..., CodexSettings]) -> None:
        provider = custom_provider(settings(codex_base_url=BASE_URL))
        assert provider is not None
        assert "query_params" not in provider

    def test_an_api_version_is_injected_as_a_query_param(self, settings: Callable[..., CodexSettings]) -> None:
        """Azure's Responses endpoint requires it on every request."""
        provider = custom_provider(settings(codex_base_url=BASE_URL, codex_api_version="2026-01-01"))
        assert provider is not None
        assert provider["query_params"] == {"api-version": "2026-01-01"}

    def test_an_empty_api_version_falls_back_to_none(self, settings: Callable[..., CodexSettings]) -> None:
        provider = custom_provider(settings(codex_base_url=BASE_URL, codex_api_version=""))
        assert provider is not None
        assert "query_params" not in provider

    def test_the_wire_api_is_fixed_to_responses(self, settings: Callable[..., CodexSettings]) -> None:
        """Not an operator knob: the pinned binary rejects ``chat`` as unsupported."""
        provider = custom_provider(settings(codex_base_url=BASE_URL))
        assert provider is not None
        assert provider["wire_api"] == WIRE_API

    def test_the_provider_names_the_variable_the_binary_reads_its_key_from(
        self, settings: Callable[..., CodexSettings]
    ) -> None:
        provider = custom_provider(settings(codex_base_url=BASE_URL, codex_api_key=KEY))
        assert provider is not None
        assert provider["env_key"] == "CODEX_API_KEY"
        assert KEY not in json.dumps(provider)


class TestThreadOptions:
    def test_a_run_with_no_model_pins_none(
        self, spec: Callable[..., LaunchSpec], settings: Callable[..., CodexSettings]
    ) -> None:
        assert "model" not in thread_options(spec(), settings())

    def test_allowed_tools_do_not_reach_the_thread_config(
        self, spec: Callable[..., LaunchSpec], settings: Callable[..., CodexSettings]
    ) -> None:
        """The contract refuses them at `plan`; nothing here would honour one anyway."""
        options = thread_options(spec(model="gpt-5.4"), settings())
        assert json.dumps(options).find("allowed") == -1

    def test_the_default_run_carries_exactly_the_sandbox_and_the_approval_mode(
        self, spec: Callable[..., LaunchSpec], settings: Callable[..., CodexSettings]
    ) -> None:
        assert set(thread_options(spec(), settings())) == {"sandbox", "approval_mode"}

    def test_no_provider_config_is_sent_when_no_endpoint_is_named(
        self, spec: Callable[..., LaunchSpec], settings: Callable[..., CodexSettings]
    ) -> None:
        assert "config" not in thread_options(spec(model="gpt-5.4"), settings())


class TestTheVersionPins:
    def test_the_sdk_and_its_binary_package_are_pinned_to_one_release(self) -> None:
        assert dict(CodexHarness.pinned) == {
            "openai-codex": PINNED_SDK_VERSION,
            "openai-codex-cli-bin": PINNED_SDK_VERSION,
        }

    def test_the_installed_pair_is_the_pinned_one(
        self, agent_config: Callable[..., CodexAgentConfig], settings: Callable[..., CodexSettings]
    ) -> None:
        assert CodexHarness.preflight(agent_config(), Settings(), settings()) == []

    def test_two_drifted_pins_are_two_problems_sdk_first(
        self,
        agent_config: Callable[..., CodexAgentConfig],
        settings: Callable[..., CodexSettings],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr("importlib.metadata.version", lambda _name: "0.1.0")
        problems = CodexHarness.preflight(agent_config(), Settings(), settings(codex_base_url=BASE_URL))
        assert [problem.path for problem in problems] == ["agent.model", None, None]
        assert [problem.message.split()[0] for problem in problems[1:]] == ["openai-codex", "openai-codex-cli-bin"]

    def test_the_pin_and_the_dependency_name_the_same_release(self) -> None:
        """Named twice on purpose: the dependency installs it and `preflight` compares it."""
        pyproject = Path(__file__).resolve().parents[1] / "pyproject.toml"
        assert f'openai-codex=={PINNED_SDK_VERSION}"' in pyproject.read_text(encoding="utf-8")


class TestTheEndpointOnTheArgv:
    @pytest.mark.parametrize(
        "url",
        ["https://user:secret@gateway.example/v1", "https://token@gateway.example/v1"],
        ids=["user-and-password", "user-only"],
    )
    def test_a_credential_in_the_url_is_refused_without_repeating_it(
        self, agent_config: Callable[..., CodexAgentConfig], settings: Callable[..., CodexSettings], url: str
    ) -> None:
        """The URL goes on the app-server's argv, which a process list shows."""
        problems = CodexHarness.preflight(agent_config(model="gpt-5.4"), Settings(), settings(codex_base_url=url))
        assert [problem.message for problem in problems] == [
            "CODEX_BASE_URL carries a user name or password: put the key in CODEX_API_KEY"
        ]

    @pytest.mark.parametrize(
        "url",
        ["https://gateway.example/v1?api-key=secret", "https://gateway.example/v1#secret"],
        ids=["query", "fragment"],
    )
    def test_a_query_or_fragment_is_refused_without_repeating_it(
        self, agent_config: Callable[..., CodexAgentConfig], settings: Callable[..., CodexSettings], url: str
    ) -> None:
        """A token there would reach the argv too; `CODEX_API_VERSION` carries the one query a provider needs."""
        problems = CodexHarness.preflight(agent_config(model="gpt-5.4"), Settings(), settings(codex_base_url=url))
        assert [problem.message for problem in problems] == [
            "CODEX_BASE_URL carries a query or fragment: set CODEX_API_VERSION for the api-version, "
            + "and put the key in CODEX_API_KEY"
        ]

    def test_a_malformed_port_is_refused(
        self, agent_config: Callable[..., CodexAgentConfig], settings: Callable[..., CodexSettings]
    ) -> None:
        found = settings(codex_base_url="https://gateway.example:notaport/v1")
        problems = CodexHarness.preflight(agent_config(model="gpt-5.4"), Settings(), found)
        assert [problem.message for problem in problems] == ["CODEX_BASE_URL has a malformed host or port"]

    def test_a_url_with_no_scheme_is_refused(
        self, agent_config: Callable[..., CodexAgentConfig], settings: Callable[..., CodexSettings]
    ) -> None:
        found = settings(codex_base_url="gateway.example/v1")
        problems = CodexHarness.preflight(agent_config(model="gpt-5.4"), Settings(), found)
        assert [problem.message for problem in problems] == ["CODEX_BASE_URL must be an http(s) URL with a host"]

    def test_a_missing_model_is_still_the_first_problem(
        self, agent_config: Callable[..., CodexAgentConfig], settings: Callable[..., CodexSettings]
    ) -> None:
        found = settings(codex_base_url="https://user:secret@gateway.example/v1")
        problems = CodexHarness.preflight(agent_config(), Settings(), found)
        assert [problem.path for problem in problems] == ["agent.model", None]


class TestPreflight:
    def test_a_custom_endpoint_with_no_model_is_refused_at_plan(
        self, agent_config: Callable[..., CodexAgentConfig], settings: Callable[..., CodexSettings]
    ) -> None:
        """The model is a deployment name there; 0.12.7 only warns about it."""
        from coder_eval_codex.harness import CodexHarness

        problems = CodexHarness.preflight(agent_config(), Settings(), settings(codex_base_url=BASE_URL))
        assert [problem.path for problem in problems] == ["agent.model"]

    def test_a_custom_endpoint_with_a_model_is_accepted(
        self, agent_config: Callable[..., CodexAgentConfig], settings: Callable[..., CodexSettings]
    ) -> None:
        from coder_eval_codex.harness import CodexHarness

        assert (
            CodexHarness.preflight(agent_config(model="gpt-5.4"), Settings(), settings(codex_base_url=BASE_URL)) == []
        )

    def test_the_setting_is_enough_of_a_model(
        self, agent_config: Callable[..., CodexAgentConfig], settings: Callable[..., CodexSettings]
    ) -> None:
        from coder_eval_codex.harness import CodexHarness

        found = settings(codex_base_url=BASE_URL, codex_model="gpt-5.4")
        assert CodexHarness.preflight(agent_config(), Settings(), found) == []

    def test_the_default_endpoint_needs_no_model(
        self, agent_config: Callable[..., CodexAgentConfig], settings: Callable[..., CodexSettings]
    ) -> None:
        from coder_eval_codex.harness import CodexHarness

        assert CodexHarness.preflight(agent_config(), Settings(), settings()) == []


def test_the_kind_hosts_no_in_process_tool() -> None:
    """An agent judge cannot ride this kind: `resolve/checks.py` refuses it at `plan` (arch#judges)."""
    assert CodexHarness.hosts_in_process_tools is False
