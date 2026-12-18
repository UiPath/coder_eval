"""`build_launch` and `GrokHarness.preflight`: the argv, the uploaded ``config.toml``, the env and
what `plan` refuses.

The config file is read back with `tomllib`, so a case asserts what grok would read, not the text.
The fake child of the conformance suite reads the uploaded files back out of the environment.
"""

from __future__ import annotations

import tomllib
from collections.abc import Callable
from dataclasses import replace
from typing import Any

import pytest

from coder_eval.spi import (
    ApiBackend,
    BaseAgentConfig,
    BedrockRoute,
    CliLaunch,
    CostTag,
    LaunchSpec,
    LiteLLMRoute,
    PermissionMode,
    ReplicateKey,
    Settings,
)
from coder_eval_grok.config import GrokAgentConfig
from coder_eval_grok.harness import GrokHarness
from coder_eval_grok.launch import build_launch, config_toml, tool_flags
from coder_eval_grok.settings import GrokSettings


HOME = "/home/agent"
WORKSPACE = "/workspace/grok"
HOME_ID = "0123abcd"
GROK_HOME = f"{HOME}/.coder_eval/grok/{HOME_ID}"
"""The paths a case asserts about, named here rather than read off a shared fixture."""

MODEL = "grok-4.7"
AZURE = "https://example-resource.openai.azure.com/openai/v1"
API_PATH = "GROK_BASE_URL names an API path: set the base URL, grok adds /chat/completions"
BEDROCK_TOKEN = "bedrock-token"  # noqa: S105 — a fake value the launch env is read back for
EU = BedrockRoute(region="eu-north-1", model="claude-x")
GATEWAY_MODEL = "deepseek.v3.2"
GATEWAY = LiteLLMRoute(model=GATEWAY_MODEL)
GATEWAY_TOKEN = "tok"  # noqa: S105 — a fake value the launch env is read back for
TAG = CostTag("run1", ReplicateKey(variant_id="default", task_id="smoke", replicate=0), "n0nce", 2, 3)


def _launch(spec: LaunchSpec) -> CliLaunch:
    return build_launch(spec, home_id=HOME_ID)


def _argv(spec: LaunchSpec) -> list[str]:
    return list(_launch(spec).argv)


def _attached(argv: list[str], flag: str) -> str:
    """The value of the one ``flag=value`` element: clap reads a separate value that starts with '-' as a flag."""
    [value] = [token.removeprefix(f"{flag}=") for token in argv if token.startswith(f"{flag}=")]
    return value


def _toml(spec: LaunchSpec) -> dict[str, Any]:
    return tomllib.loads(config_toml(spec, spec.config_as(GrokAgentConfig)))


def _entry(spec: LaunchSpec, model_id: str) -> dict[str, Any]:
    return _toml(spec)["model"][model_id]


def _flags(**fields: Any) -> list[str]:
    return tool_flags(GrokAgentConfig(type="grok-build", **fields))


def _bedrock_settings() -> Settings:
    return Settings(api_backend=ApiBackend.BEDROCK, aws_bearer_token_bedrock=BEDROCK_TOKEN)


def _gateway_settings() -> Settings:
    return Settings(
        api_backend=ApiBackend.LITELLM, litellm_base_url="http://proxy:4000/", litellm_auth_token=GATEWAY_TOKEN
    )


class TestArgv:
    def test_the_direct_argv_with_a_model_only(self, spec: Callable[..., LaunchSpec]) -> None:
        assert _argv(spec(model=MODEL)) == [
            "grok",
            "--prompt-file",
            f"{GROK_HOME}/prompt.md",
            "--verbatim",
            "--output-format",
            "streaming-json",
            "--cwd",
            WORKSPACE,
            "--trust",
            f"--model={MODEL}",
            "--always-approve",
        ]

    def test_an_effort_reaches_the_flag_and_the_model_entry(self, spec: Callable[..., LaunchSpec]) -> None:
        built = spec(model=MODEL, effort="high")
        argv = _argv(built)
        assert argv[argv.index("--reasoning-effort") + 1] == "high"
        entry = _entry(built, MODEL)
        assert entry["supports_reasoning_effort"] is True
        assert entry["reasoning_efforts"] == [{"value": "high", "label": "high"}]

    def test_no_effort_sends_no_flag_and_no_tier(self, spec: Callable[..., LaunchSpec]) -> None:
        built = spec(model=MODEL)
        assert "--reasoning-effort" not in _argv(built)
        assert {"supports_reasoning_effort", "reasoning_efforts"}.isdisjoint(_entry(built, MODEL))

    @pytest.mark.parametrize("prompt", ['be "terse"\nand end with $(whoami)', "- Be concise", "--version"])
    def test_the_system_prompt_is_one_attached_element(self, spec: Callable[..., LaunchSpec], prompt: str) -> None:
        """A YAML bullet list starts with '-': as a separate value, grok 1.0.112 exits 2 with a usage error."""
        assert f"--rules={prompt}" in _argv(spec(model=MODEL, system_prompt=prompt))

    def test_a_model_that_starts_with_a_hyphen_is_attached(self, spec: Callable[..., LaunchSpec]) -> None:
        assert _attached(_argv(spec(model="-x")), "--model") == "-x"

    def test_a_session_returns_as_the_attached_resume_flag_last(self, spec: Callable[..., LaunchSpec]) -> None:
        assert _argv(spec(model=MODEL, session="-s1"))[-1] == "--resume=-s1"

    def test_no_session_means_no_resume_flag(self, spec: Callable[..., LaunchSpec]) -> None:
        assert not any(token.startswith(("--resume", "-r")) for token in _argv(spec(model=MODEL)))

    def test_another_kinds_config_is_refused(self, spec: Callable[..., LaunchSpec]) -> None:
        with pytest.raises(TypeError, match="takes GrokAgentConfig"):
            _argv(spec(config=BaseAgentConfig(type="not-grok")))

    def test_a_build_with_no_home_is_refused_by_name(self, spec: Callable[..., LaunchSpec]) -> None:
        with pytest.raises(ValueError, match="no agent HOME"):
            _argv(spec(model=MODEL, home=None))


class TestToolFlags:
    @pytest.mark.parametrize(
        ("fields", "expected"),
        [
            ({}, ["--always-approve"]),
            ({"allowed_tools": ["Read"]}, ["--tools", "read_file", "--always-approve"]),
            (
                {"disallowed_tools": ["Bash"]},
                ["--disallowed-tools", "monitor,run_terminal_command", "--deny", "Bash", "--always-approve"],
            ),
            ({"disallowed_tools": ["Write"]}, ["--disallowed-tools", "write", "--always-approve"]),
            (
                {"disallowed_tools": ["Write", "Edit"]},
                ["--disallowed-tools", "search_replace,write", "--deny", "Edit", "--always-approve"],
            ),
            (
                {"permission_mode": PermissionMode.PLAN},
                [
                    "--disallowed-tools",
                    "monitor,run_terminal_command,search_replace,write",
                    "--deny",
                    "Bash",
                    "--deny",
                    "Edit",
                    "--permission-mode",
                    "plan",
                ],
            ),
            (
                {"allowed_tools": ["Read"], "permission_mode": PermissionMode.PLAN},
                [
                    "--tools",
                    "read_file",
                    "--disallowed-tools",
                    "monitor,run_terminal_command,search_replace,write",
                    "--deny",
                    "Bash",
                    "--deny",
                    "Edit",
                    "--permission-mode",
                    "plan",
                ],
            ),
        ],
    )
    def test_the_shapes(self, spec: Callable[..., LaunchSpec], fields: dict[str, Any], expected: list[str]) -> None:
        argv = _argv(spec(model=MODEL, **fields))
        assert argv[argv.index(f"--model={MODEL}") + 1 :] == expected

    def test_an_allowlist_drops_its_denied_natives(self) -> None:
        assert _flags(allowed_tools=["Bash", "Read"], disallowed_tools=["Bash"])[:2] == ["--tools", "read_file"]

    def test_task_is_the_agent_tools(self) -> None:
        assert _flags(disallowed_tools=["Task"]) == ["--disallowed-tools", "spawn_subagent,workflow"]


class TestConfigToml:
    def test_the_direct_entry_reads_the_endpoint_setting(self, spec: Callable[..., LaunchSpec]) -> None:
        parsed = _toml(spec(model=MODEL, harness_settings=GrokSettings(grok_base_url=AZURE)))
        assert parsed["models"] == {"default": MODEL}
        assert parsed["model"][MODEL] == {
            "model": MODEL,
            "base_url": AZURE,
            "env_key": "GROK_API_KEY",
            "api_backend": "chat_completions",
        }

    def test_no_setting_is_the_settings_default(self, spec: Callable[..., LaunchSpec]) -> None:
        default = GrokSettings.model_fields["grok_base_url"].default
        assert _entry(spec(model=MODEL), MODEL)["base_url"] == default == "https://api.x.ai/v1"

    def test_the_fixed_hardening_is_written(self, spec: Callable[..., LaunchSpec]) -> None:
        parsed = _toml(spec(model=MODEL))
        assert parsed["cli"] == {"auto_update": False}
        assert parsed["features"]["telemetry"] is False
        assert parsed["features"]["backend_tools"] is False
        assert parsed["compat"]["claude"]["hooks"] is False
        assert parsed["compat"]["codex"] == {"hooks": False, "skills": False}

    def test_the_skill_roots_are_the_skills_paths(self, spec: Callable[..., LaunchSpec]) -> None:
        roots = ("/scratch/plugins/skills", "/src/bare")
        assert _toml(spec(model=MODEL, skill_roots=roots))["skills"] == {"paths": list(roots)}

    def test_no_skill_root_writes_no_skills_table(self, spec: Callable[..., LaunchSpec]) -> None:
        assert "skills" not in _toml(spec(model=MODEL))

    def test_a_model_already_qualified_on_the_direct_route_is_passed_as_written(
        self, spec: Callable[..., LaunchSpec]
    ) -> None:
        built = spec(model="xai.grok-4.7")
        assert _attached(_argv(built), "--model") == "xai.grok-4.7"
        assert _toml(built)["models"] == {"default": "xai.grok-4.7"}

    @pytest.mark.parametrize(
        "value", ['a "quoted" value', "a \\ backslash", "two\nlines", "del \x7f here", "emoji \U0001f600"]
    )
    def test_every_string_round_trips(self, spec: Callable[..., LaunchSpec], value: str) -> None:
        """A value TOML rejects, or one that escapes its string, fails the read-back."""
        parsed = _toml(spec(model=value, harness_settings=GrokSettings(grok_base_url=value)))
        assert parsed["models"] == {"default": value}
        assert parsed["model"][value]["model"] == value
        assert parsed["model"][value]["base_url"] == value

    def test_no_model_writes_no_model_table_and_no_flag(self, spec: Callable[..., LaunchSpec]) -> None:
        """`test_every_kind_is_built` launches with no model, which preflight refuses at `plan`."""
        built = spec()
        assert not any(token.startswith(("--model", "-m")) for token in _argv(built))
        parsed = _toml(built)
        assert "models" not in parsed
        assert "model" not in parsed


class TestBedrock:
    def test_the_entry_names_the_regional_endpoint_and_the_responses_api(self, spec: Callable[..., LaunchSpec]) -> None:
        built = spec(model=MODEL, route=EU, settings=_bedrock_settings())
        parsed = _toml(built)
        assert parsed["models"] == {"default": "eu.xai.grok-4.7"}
        assert parsed["model"]["eu.xai.grok-4.7"] == {
            "model": "eu.xai.grok-4.7",
            "base_url": "https://bedrock-runtime.eu-north-1.amazonaws.com/openai/v1",
            "env_key": "AWS_BEARER_TOKEN_BEDROCK",
            "api_backend": "responses",
            "reasoning_summary": "none",
        }
        assert _attached(_argv(built), "--model") == "eu.xai.grok-4.7"

    def test_the_token_is_in_the_launch_env_only(self, spec: Callable[..., LaunchSpec]) -> None:
        launch = _launch(spec(model=MODEL, route=EU, settings=_bedrock_settings()))
        assert launch.env["AWS_BEARER_TOKEN_BEDROCK"] == BEDROCK_TOKEN
        assert all(BEDROCK_TOKEN not in arg for arg in launch.argv)
        assert all(BEDROCK_TOKEN.encode() not in body for _, body in launch.config_files)

    def test_the_route_model_is_never_read(self, spec: Callable[..., LaunchSpec]) -> None:
        launch = _launch(spec(model=MODEL, route=EU, settings=_bedrock_settings()))
        assert all("claude-x" not in arg for arg in launch.argv)
        assert all(b"claude-x" not in body for _, body in launch.config_files)
        assert "claude-x" not in launch.env.values()

    @pytest.mark.parametrize(
        ("model", "region", "expected"),
        [
            ("grok-4.7", "us-east-1", "us.xai.grok-4.7"),
            ("xai.grok-4.7", "us-east-1", "us.xai.grok-4.7"),
            ("us.xai.grok-4.7", "eu-north-1", "us.xai.grok-4.7"),
            ("global.xai.grok-4.7", "eu-north-1", "global.xai.grok-4.7"),
        ],
    )
    def test_the_model_is_qualified_to_a_profile(
        self, spec: Callable[..., LaunchSpec], model: str, region: str, expected: str
    ) -> None:
        argv = _argv(spec(model=model, route=BedrockRoute(region=region), settings=_bedrock_settings()))
        assert _attached(argv, "--model") == expected

    def test_the_direct_route_sends_no_bedrock_token(self, spec: Callable[..., LaunchSpec]) -> None:
        assert "AWS_BEARER_TOKEN_BEDROCK" not in _launch(spec(model=MODEL, settings=_bedrock_settings())).env


class TestTheGateway:
    def test_the_config_points_at_the_proxy(self, spec: Callable[..., LaunchSpec]) -> None:
        parsed = _toml(spec(route=GATEWAY, settings=_gateway_settings()))
        assert parsed["models"] == {"default": GATEWAY_MODEL}
        assert parsed["model"][GATEWAY_MODEL] == {
            "model": GATEWAY_MODEL,
            "base_url": "http://proxy:4000/v1",
            "env_key": "LITELLM_AUTH_TOKEN",
            "api_backend": "chat_completions",
        }

    def test_the_argv_names_the_route_model(self, spec: Callable[..., LaunchSpec]) -> None:
        assert _attached(_argv(spec(route=GATEWAY, settings=_gateway_settings())), "--model") == GATEWAY_MODEL

    def test_the_launch_env_carries_the_gateway_key(self, spec: Callable[..., LaunchSpec]) -> None:
        launch = _launch(spec(route=GATEWAY, settings=_gateway_settings()))
        assert launch.env.get("LITELLM_AUTH_TOKEN") == GATEWAY_TOKEN
        assert "AWS_BEARER_TOKEN_BEDROCK" not in launch.env
        assert all(GATEWAY_TOKEN.encode() not in body for _, body in launch.config_files)

    def test_the_cost_tag_is_an_extra_header(self, spec: Callable[..., LaunchSpec]) -> None:
        built = replace(spec(route=GATEWAY, settings=_gateway_settings()), cost_tag=TAG)
        assert _entry(built, GATEWAY_MODEL).get("extra_headers") == dict([TAG.header()])

    @pytest.mark.parametrize("route", [GATEWAY, None, EU], ids=["litellm", "direct", "bedrock"])
    def test_no_cost_tag_no_header(self, spec: Callable[..., LaunchSpec], route: Any) -> None:
        """A header that no proxy reads must not reach xAI, Azure or Bedrock."""
        parsed = _toml(spec(model=MODEL, route=route, settings=_gateway_settings()))
        assert "extra_headers" not in parsed["model"][parsed["models"]["default"]]

    def test_the_agent_model_is_sent_unqualified_on_the_gateway(self, spec: Callable[..., LaunchSpec]) -> None:
        built = spec(model="xai/grok-4.7", route=GATEWAY, settings=_gateway_settings())
        assert _attached(_argv(built), "--model") == "xai/grok-4.7"
        assert _toml(built)["models"] == {"default": "xai/grok-4.7"}
        assert _entry(built, "xai/grok-4.7")["base_url"] == "http://proxy:4000/v1"


class TestTheEffectiveModel:
    """The record names the id the launch sends; off Bedrock the model stays as written, so this never raises."""

    @pytest.mark.parametrize(
        ("route", "expected"),
        [
            (BedrockRoute(region="us-east-1"), "us.xai.grok-4.7"),
            (None, MODEL),
            (LiteLLMRoute(model="other"), MODEL),
        ],
        ids=["bedrock", "direct", "litellm"],
    )
    def test_it_is_the_id_the_launch_sends(self, route: Any, expected: str) -> None:
        config = GrokAgentConfig(type="grok-build", model=MODEL)
        assert GrokHarness.effective_model(config, route, None) == expected

    def test_the_bedrock_id_is_the_argv_model(self, spec: Callable[..., LaunchSpec]) -> None:
        built = spec(model=MODEL, route=EU, settings=_bedrock_settings())
        assert GrokHarness.effective_model(built.config, EU, None) == _attached(_argv(built), "--model")

    def test_no_model_is_none(self) -> None:
        assert GrokHarness.effective_model(GrokAgentConfig(type="grok-build"), EU, None) is None

    @pytest.mark.parametrize(("route", "expected"), [(GATEWAY, GATEWAY_MODEL), (None, None)], ids=["litellm", "direct"])
    def test_with_no_agent_model_it_is_the_gateway_model(self, route: Any, expected: str | None) -> None:
        assert GrokHarness.effective_model(GrokAgentConfig(type="grok-build"), route, None) == expected

    def test_the_gateway_id_is_the_argv_model(self, spec: Callable[..., LaunchSpec]) -> None:
        built = spec(route=GATEWAY, settings=_gateway_settings())
        assert GrokHarness.effective_model(built.config, GATEWAY, None) == _attached(_argv(built), "--model")


class TestTheGrokHome:
    def test_the_env_and_the_uploads_name_one_grok_home(self, spec: Callable[..., LaunchSpec]) -> None:
        built = spec(model=MODEL, prompt="the task")
        launch = _launch(built)
        assert launch.env == {"GROK_HOME": GROK_HOME, "GROK_DISABLE_AUTOUPDATER": "1", "GROK_MEMORY": "0"}
        assert launch.config_files == (
            (f"{GROK_HOME}/config.toml", config_toml(built, built.config_as(GrokAgentConfig)).encode()),
            (f"{GROK_HOME}/prompt.md", b"the task"),
        )
        assert launch.stdin is None
        assert launch.credentials is None

    def test_each_instance_has_its_own_grok_home_and_keeps_it(self, spec: Callable[..., LaunchSpec]) -> None:
        first, second = GrokHarness(), GrokHarness()
        built = spec(model=MODEL)

        def home_of(harness: GrokHarness) -> str:
            launch = harness.launch(built)
            assert launch is not None
            return launch.env["GROK_HOME"]

        assert home_of(first) != home_of(second)
        assert home_of(first) == home_of(first)


class TestPreflight:
    @pytest.mark.parametrize(
        ("fields", "backend", "path"),
        [
            ({}, ApiBackend.DIRECT, "agent.model"),
            ({"model": MODEL, "allowed_tools": []}, ApiBackend.DIRECT, "agent.allowed_tools"),
            ({"model": MODEL, "allowed_tools": ["Glob"]}, ApiBackend.DIRECT, "agent.allowed_tools"),
            (
                {"model": MODEL, "allowed_tools": ["Bash"], "permission_mode": PermissionMode.PLAN},
                ApiBackend.DIRECT,
                "agent.allowed_tools",
            ),
        ],
        ids=["no-model", "empty-allowlist", "no-native", "plan-denies-the-rest"],
    )
    def test_the_refusals(self, fields: dict[str, Any], backend: ApiBackend, path: str | None) -> None:
        config = GrokAgentConfig(type="grok-build", **fields)
        [problem] = GrokHarness.preflight(config, Settings(api_backend=backend), None)
        assert problem.path == path

    @pytest.mark.parametrize(("backend", "paths"), [(ApiBackend.LITELLM, []), (ApiBackend.DIRECT, ["agent.model"])])
    def test_no_model_is_refused_only_off_the_gateway(self, backend: ApiBackend, paths: list[str]) -> None:
        """On the gateway, ``LITELLM_MODEL`` is the model when the task sets none."""
        problems = GrokHarness.preflight(GrokAgentConfig(type="grok-build"), Settings(api_backend=backend), None)
        assert [problem.path for problem in problems] == paths

    def test_a_credential_in_the_direct_endpoint_is_refused_without_repeating_it(self) -> None:
        """The endpoint goes into the ``config.toml`` that grok saves in its home."""
        config = GrokAgentConfig(type="grok-build", model=MODEL)
        found = GrokSettings(grok_base_url="https://user:pw@h/v1")
        problems = GrokHarness.preflight(config, Settings(api_backend=ApiBackend.DIRECT), found)
        assert [problem.message for problem in problems] == [
            "GROK_BASE_URL carries a user name or password: put the key in GROK_API_KEY"
        ]

    @pytest.mark.parametrize(
        "path", ["/chat/completions", "/chat/completions/", "/responses", "/responses/"], ids=lambda path: path
    )
    def test_a_direct_endpoint_that_names_an_api_path_is_refused(self, path: str) -> None:
        """grok adds the API path to the base URL itself."""
        config = GrokAgentConfig(type="grok-build", model=MODEL)
        found = GrokSettings(grok_base_url=f"{AZURE}{path}")
        problems = GrokHarness.preflight(config, Settings(api_backend=ApiBackend.DIRECT), found)
        assert [(problem.message, problem.path) for problem in problems] == [(API_PATH, None)]

    @pytest.mark.parametrize("url", [AZURE, f"{AZURE}/", "https://h/v1/completions-archive"])
    def test_a_direct_base_url_passes(self, url: str) -> None:
        config = GrokAgentConfig(type="grok-build", model=MODEL)
        found = GrokSettings(grok_base_url=url)
        assert GrokHarness.preflight(config, Settings(api_backend=ApiBackend.DIRECT), found) == []

    @pytest.mark.parametrize("backend", [ApiBackend.BEDROCK, ApiBackend.LITELLM])
    def test_the_endpoint_is_not_checked_on_a_route_that_does_not_read_it(self, backend: ApiBackend) -> None:
        config = GrokAgentConfig(type="grok-build", model=MODEL)
        found = GrokSettings(grok_base_url="https://user:pw@h/v1")
        settings = Settings(api_backend=backend, litellm_base_url="http://proxy:4000")
        assert GrokHarness.preflight(config, settings, found) == []

    @pytest.mark.parametrize(
        ("url", "messages"),
        [
            (
                "http://u:pw@h:4000",
                ["LITELLM_BASE_URL carries a user name or password: put the key in LITELLM_AUTH_TOKEN"],
            ),
            (
                "http://h:4000?team=a",
                ["LITELLM_BASE_URL carries a query or fragment: put the key in LITELLM_AUTH_TOKEN"],
            ),
            ("http://h:4000/", []),
        ],
        ids=["userinfo", "query", "valid"],
    )
    def test_the_gateway_url_is_checked_without_repeating_it(self, url: str, messages: list[str]) -> None:
        """grok saves ``<LITELLM_BASE_URL>/v1`` in its ``config.toml``."""
        settings = Settings(api_backend=ApiBackend.LITELLM, litellm_base_url=url)
        problems = GrokHarness.preflight(GrokAgentConfig(type="grok-build", model=MODEL), settings, None)
        assert [problem.message for problem in problems] == messages

    def test_the_gateway_url_problem_comes_last(self) -> None:
        settings = Settings(api_backend=ApiBackend.LITELLM, litellm_base_url="http://u:pw@h:4000")
        problems = GrokHarness.preflight(GrokAgentConfig(type="grok-build", allowed_tools=[]), settings, None)
        assert [problem.path for problem in problems] == ["agent.allowed_tools", None]

    def test_the_endpoint_problem_comes_after_the_model(self) -> None:
        """`plan` refuses with the first problem's path, and the endpoint problem has none."""
        found = GrokSettings(grok_base_url="https://user:pw@h/v1")
        config = GrokAgentConfig(type="grok-build")
        problems = GrokHarness.preflight(config, Settings(api_backend=ApiBackend.DIRECT), found)
        assert [problem.path for problem in problems] == ["agent.model", None]

    @pytest.mark.parametrize("backend", list(ApiBackend))
    def test_a_valid_config_is_honoured(self, backend: ApiBackend) -> None:
        config = GrokAgentConfig(type="grok-build", model=MODEL, allowed_tools=["Read"])
        assert GrokHarness.preflight(config, Settings(api_backend=backend), None) == []
