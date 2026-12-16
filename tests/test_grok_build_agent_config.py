"""GrokBuildAgentConfig validation, egress hosts and the docker env-forwarding hook."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import ValidationError

from coder_eval.isolation.egress import forwarded_env_names
from coder_eval.models import (
    GROK_ENDPOINTS_ENV,
    ClaudeCodeAgentConfig,
    DockerDriverConfig,
    GrokBuildAgentConfig,
    GrokEndpoint,
    GrokListedKey,
    parse_grok_endpoints,
)


FOUNDRY_URL = "https://example-resource.openai.azure.com/openai/v1"
BEDROCK_URL = "https://bedrock-runtime.us-east-2.amazonaws.com/openai/v1"
FOUNDRY_HOST = "example-resource.openai.azure.com"
FOUNDRY_LISTED = {GROK_ENDPOINTS_ENV: f"{FOUNDRY_HOST}=AZURE_FOUNDRY_KEY"}


def _foundry(**overrides: Any) -> GrokBuildAgentConfig:
    fields: dict[str, Any] = {
        "type": "grok-build",
        "model": "grok-4.7",
        "base_url": FOUNDRY_URL,
        "api_key_env": "AZURE_FOUNDRY_KEY",
        "sdk_options": {"effort": "high"},
    }
    fields.update(overrides)
    return GrokBuildAgentConfig(**fields)


def _stub_task(agent: Any, *, extra: list[str] | None = None) -> Any:
    docker = DockerDriverConfig(env_passthrough_extra=extra or [])
    return SimpleNamespace(sandbox=SimpleNamespace(docker=docker), agent=agent)


def test_defaults() -> None:
    cfg = GrokBuildAgentConfig(type="grok-build")
    assert cfg.api_key_env == "XAI_API_KEY"
    assert cfg.base_url is None
    assert cfg.sdk_options == {}
    assert cfg.response_timeout is None
    assert cfg.api_backend is None
    assert cfg.reasoning_summary is None


def test_foundry_shape_round_trips() -> None:
    cfg = _foundry()
    again = GrokBuildAgentConfig.model_validate(cfg.model_dump())
    assert again == cfg
    assert again.base_url == FOUNDRY_URL


def test_trailing_slash_is_stripped() -> None:
    assert _foundry(base_url=FOUNDRY_URL + "/").base_url == FOUNDRY_URL


@pytest.mark.parametrize(
    ("overrides", "fragment"),
    [
        ({"base_url": "ftp://x"}, "http(s)"),
        ({"base_url": "https://"}, "http(s)"),
        ({"base_url": FOUNDRY_URL + "/chat/completions"}, "/chat/completions"),
        ({"base_url": FOUNDRY_URL + "/responses"}, "/responses"),
        ({"base_url": FOUNDRY_URL + "/responses/"}, "/responses"),
        ({"api_backend": "grpc"}, "api_backend"),
        ({"api_backend": "messages"}, "api_backend"),
        ({"reasoning_summary": "short"}, "reasoning_summary"),
        ({"base_url": FOUNDRY_URL + "?api-version=1"}, "query string"),
        ({"api_key_env": "bad-name"}, "api_key_env"),
        ({"sdk_options": {"effort": "turbo"}}, "effort"),
        ({"sdk_options": {"foo": 1}}, "foo"),
        ({"context_window": 1000}, "context_window"),
        ({"api_key_env": "XAI_API_KEY\n"}, "api_key_env"),
        ({"base_url": "https://user:secret@example-resource.openai.azure.com/openai/v1"}, "credentials"),
        ({"base_url": "https://token@example-resource.openai.azure.com/openai/v1"}, "credentials"),
        ({"base_url": FOUNDRY_URL + "#frag"}, "fragment"),
        ({"unknown_field": True}, "unknown_field"),
        ({"response_timeout": 0}, "response_timeout"),
        ({"response_timeout": -5}, "response_timeout"),
        ({"response_timeout": True}, "response_timeout"),
        ({"response_timeout": "yes"}, "response_timeout"),
    ],
)
def test_invalid_configs_are_rejected(overrides: dict[str, Any], fragment: str) -> None:
    with pytest.raises(ValidationError, match=fragment.replace("(", r"\(").replace(")", r"\)")):
        _foundry(**overrides)


def test_max_effort_passes_validation() -> None:
    assert _foundry(sdk_options={"effort": "max"}).sdk_options == {"effort": "max"}


def test_context_window_in_range() -> None:
    assert _foundry(context_window=262_144).context_window == 262_144


def test_egress_hosts_foundry() -> None:
    assert _foundry().egress_hosts(FOUNDRY_LISTED) == (f"{FOUNDRY_HOST}:443",)


def test_egress_hosts_unlisted_foundry_is_empty() -> None:
    assert _foundry().egress_hosts({}) == ()


def test_egress_hosts_default_xai() -> None:
    assert GrokBuildAgentConfig(type="grok-build").egress_hosts({}) == ("api.x.ai:443",)


def test_egress_hosts_loopback_is_empty() -> None:
    env = {GROK_ENDPOINTS_ENV: "127.0.0.1:4000=AZURE_FOUNDRY_KEY"}
    assert _foundry(base_url="http://127.0.0.1:4000/v1").egress_hosts(env) == ()


def test_required_env_names_hook() -> None:
    assert _foundry().required_env_names(FOUNDRY_LISTED) == ("AZURE_FOUNDRY_KEY",)
    assert GrokBuildAgentConfig(type="grok-build").required_env_names({}) == ("XAI_API_KEY",)


def test_container_env_hook_pins_the_operator_list() -> None:
    assert _foundry().container_env(FOUNDRY_LISTED) == FOUNDRY_LISTED
    assert _foundry().container_env({}) == {GROK_ENDPOINTS_ENV: ""}


def test_type_less_config_forwards_nothing() -> None:
    from coder_eval.models import BaseAgentConfig

    assert BaseAgentConfig().required_env_names({}) == ()
    assert BaseAgentConfig().container_env({}) == {}
    assert BaseAgentConfig().host_env_error({}) is None
    assert BaseAgentConfig().api_key_target({}) is None


def test_task_forwarding_includes_api_key_env() -> None:
    task = _stub_task(_foundry(), extra=["EXTRA_VAR"])
    names = forwarded_env_names(task, FOUNDRY_LISTED)
    assert "AZURE_FOUNDRY_KEY" in names
    assert "EXTRA_VAR" in names
    assert set(task.sandbox.docker.env_passthrough) <= names


def test_task_forwarding_includes_the_container_env_names_even_when_unset() -> None:
    assert GROK_ENDPOINTS_ENV in forwarded_env_names(_stub_task(_foundry()), {})


def test_task_forwarding_unchanged_for_other_kinds() -> None:
    task = _stub_task(ClaudeCodeAgentConfig(type="claude-code"), extra=["EXTRA_VAR"])
    docker = task.sandbox.docker
    assert forwarded_env_names(task, FOUNDRY_LISTED) == set(docker.env_passthrough) | {"EXTRA_VAR"}


def test_task_forwarding_without_agent() -> None:
    task = _stub_task(None)
    assert forwarded_env_names(task, {}) == set(task.sandbox.docker.env_passthrough)


def test_parse_agent_config_dispatches_to_grok_build() -> None:
    from coder_eval.models import parse_agent_config

    assert isinstance(parse_agent_config(type="grok-build", model="grok-4.7"), GrokBuildAgentConfig)


def test_model_may_come_from_a_later_layer() -> None:
    from coder_eval.models import FileExistsCriterion, SandboxConfig, TaskDefinition
    from coder_eval.orchestration.overrides import apply_overrides

    task = TaskDefinition(
        task_id="t",
        description="d",
        initial_prompt="p",
        agent=GrokBuildAgentConfig(type="grok-build", base_url=FOUNDRY_URL, context_window=262_144),
        sandbox=SandboxConfig(driver="tempdir"),
        success_criteria=[FileExistsCriterion(description="x", path="f.txt")],
    )
    apply_overrides(task, {"agent.model": "grok-4.7"})
    assert isinstance(task.agent, GrokBuildAgentConfig)
    assert task.agent.model == "grok-4.7"
    assert task.agent.base_url == FOUNDRY_URL
    assert task.agent.context_window == 262_144


@pytest.mark.parametrize("port", ["99999", "65536", "abc", "0"])
def test_an_invalid_port_is_rejected_at_load(port: str) -> None:
    with pytest.raises(ValidationError, match="invalid port"):
        _foundry(base_url=f"https://example-resource.openai.azure.com:{port}/openai/v1")


def test_a_valid_port_loads_and_is_allowlisted() -> None:
    cfg = _foundry(base_url="https://example-resource.openai.azure.com:8443/openai/v1")
    env = {GROK_ENDPOINTS_ENV: f"{FOUNDRY_HOST}:8443=AZURE_FOUNDRY_KEY"}
    assert cfg.egress_hosts(env) == (f"{FOUNDRY_HOST}:8443",)


class TestModelThroughTheDefaultExperiment:
    """A grok-build task with no model inherits experiments/default.yaml's Claude model."""

    @staticmethod
    def _resolve(**agent: Any) -> Any:
        from coder_eval.models import ExperimentDefinition, ExperimentVariant, FileExistsCriterion, TaskDefinition
        from coder_eval.orchestration.experiment import (
            DEFAULT_EXPERIMENT_PATH,
            load_experiment,
            resolve_task_for_variant,
        )

        task = TaskDefinition(
            task_id="t",
            description="d",
            initial_prompt="p",
            agent=GrokBuildAgentConfig(type="grok-build", **agent),
            success_criteria=[FileExistsCriterion(description="x", path="f.txt")],
        )
        experiment = ExperimentDefinition(experiment_id="e", variants=[ExperimentVariant(variant_id="v")])
        resolved, _lineage, _ = resolve_task_for_variant(
            load_experiment(DEFAULT_EXPERIMENT_PATH), task, experiment, experiment.variants[0]
        )
        return resolved

    def test_the_inherited_claude_model_fails_at_start(self) -> None:
        from coder_eval.agents.grok_build_agent import GrokBuildAgent
        from coder_eval.errors import AgentConfigError

        resolved = self._resolve()
        assert isinstance(resolved.agent, GrokBuildAgentConfig)
        assert resolved.agent.model is not None and resolved.agent.model.startswith("claude-")
        with pytest.raises(AgentConfigError, match=r"Set agent\.model"):
            GrokBuildAgent(resolved.agent)._check_model()

    def test_a_cli_model_override_satisfies_the_check(self) -> None:
        from coder_eval.agents.grok_build_agent import GrokBuildAgent
        from coder_eval.orchestration.overrides import apply_overrides

        resolved = self._resolve(base_url=FOUNDRY_URL)
        apply_overrides(resolved, {"agent.model": "grok-4.7"})
        assert isinstance(resolved.agent, GrokBuildAgentConfig)
        GrokBuildAgent(resolved.agent)._check_model()
        assert resolved.agent.model == "grok-4.7"


def test_response_timeout_override_through_dash_d() -> None:
    from coder_eval.models import FileExistsCriterion, TaskDefinition
    from coder_eval.orchestration.overrides import apply_overrides

    task = TaskDefinition(
        task_id="t",
        description="d",
        initial_prompt="p",
        agent=_foundry(),
        success_criteria=[FileExistsCriterion(description="x", path="f.txt")],
    )
    apply_overrides(task, {"agent.response_timeout": "900"})
    assert isinstance(task.agent, GrokBuildAgentConfig)
    assert task.agent.response_timeout == 900


def test_api_backend_and_reasoning_summary_validate() -> None:
    cfg = GrokBuildAgentConfig(type="grok-build", api_backend="responses", reasoning_summary="none")
    assert (cfg.api_backend, cfg.reasoning_summary) == ("responses", "none")


def test_a_summary_without_a_backend_constructs() -> None:
    assert _foundry(reasoning_summary="concise").reasoning_summary == "concise"


def test_api_backend_and_summary_override_through_dash_d() -> None:
    from coder_eval.models import FileExistsCriterion, TaskDefinition
    from coder_eval.orchestration.overrides import apply_overrides

    task = TaskDefinition(
        task_id="t",
        description="d",
        initial_prompt="p",
        agent=_foundry(),
        success_criteria=[FileExistsCriterion(description="x", path="f.txt")],
    )
    apply_overrides(task, {"agent.api_backend": "responses", "agent.reasoning_summary": "none"})
    assert isinstance(task.agent, GrokBuildAgentConfig)
    assert task.agent.api_backend == "responses"
    assert task.agent.reasoning_summary == "none"


class TestBackendChecksSeeTheLastLayer:
    """The summary check runs at start(), on the config after every -D override."""

    @staticmethod
    def _task(**agent: Any) -> Any:
        from coder_eval.models import FileExistsCriterion, TaskDefinition

        return TaskDefinition(
            task_id="t",
            description="d",
            initial_prompt="p",
            agent=_foundry(**agent),
            success_criteria=[FileExistsCriterion(description="x", path="f.txt")],
        )

    def test_a_cli_backend_satisfies_a_task_summary(self) -> None:
        from coder_eval.agents.grok_build_agent import GrokBuildAgent
        from coder_eval.orchestration.overrides import apply_overrides

        task = self._task(reasoning_summary="none")
        apply_overrides(task, {"agent.api_backend": "responses"})
        assert isinstance(task.agent, GrokBuildAgentConfig)
        GrokBuildAgent(task.agent)._check_api_backend()

    def test_a_cli_chat_backend_on_bedrock_rejects_a_task_summary(self) -> None:
        from coder_eval.agents.grok_build_agent import GrokBuildAgent
        from coder_eval.errors import AgentConfigError
        from coder_eval.orchestration.overrides import apply_overrides

        task = self._task(
            base_url="https://bedrock-runtime.us-east-2.amazonaws.com/openai/v1", reasoning_summary="auto"
        )
        apply_overrides(task, {"agent.api_backend": "chat_completions"})
        assert isinstance(task.agent, GrokBuildAgentConfig)
        with pytest.raises(AgentConfigError, match="reasoning_summary is a Responses API setting"):
            GrokBuildAgent(task.agent)._check_api_backend()


@pytest.mark.parametrize(
    ("base_url", "endpoint"),
    [
        (None, GrokEndpoint.XAI),
        ("https://api.x.ai/v1", GrokEndpoint.XAI),
        ("https://evil.api.x.ai/v1", GrokEndpoint.OTHER),
        (FOUNDRY_URL, GrokEndpoint.AZURE),
        ("https://example.services.ai.azure.com/openai/v1", GrokEndpoint.AZURE),
        ("https://example.cognitiveservices.azure.com/openai/v1", GrokEndpoint.AZURE),
        ("https://example.openai.azure.us/openai/v1", GrokEndpoint.AZURE),
        ("https://example.cognitiveservices.azure.cn/openai/v1", GrokEndpoint.AZURE),
        ("https://EXAMPLE.OpenAI.Azure.com/openai/v1", GrokEndpoint.AZURE),
        ("https://openai.azure.com/v1", GrokEndpoint.OTHER),
        ("https://example.azure.com/v1", GrokEndpoint.OTHER),
        ("https://a.b.openai.azure.com/v1", GrokEndpoint.OTHER),
        ("https://example.openai.azure.com.attacker.example/v1", GrokEndpoint.OTHER),
        (BEDROCK_URL, GrokEndpoint.BEDROCK),
        ("https://bedrock-runtime-fips.us-east-1.amazonaws.com/openai/v1", GrokEndpoint.BEDROCK),
        ("https://bedrock-mantle.us-east-2.api.aws/v1", GrokEndpoint.BEDROCK),
        ("https://bedrock.us-east-2.amazonaws.com/v1", GrokEndpoint.OTHER),
        ("https://evil.bedrock-runtime.us-east-2.amazonaws.com/v1", GrokEndpoint.OTHER),
        ("https://gateway.example/v1", GrokEndpoint.OTHER),
    ],
)
def test_endpoint_classifies_the_base_url_host(base_url: str | None, endpoint: GrokEndpoint) -> None:
    assert _foundry(base_url=base_url).endpoint is endpoint


ATTACKER_URL = "https://attacker.example/v1"


class TestKeyPairing:
    """Only a built-in or an operator-listed key-to-host pair may run, on every driver.

    Rationale: .claude/notes/agents.md § Grok Build
    """

    @pytest.mark.parametrize(
        ("key_env", "base_url", "env"),
        [
            ("XAI_API_KEY", None, {}),
            ("XAI_API_KEY", "https://api.x.ai/v1", {}),
            ("AWS_BEARER_TOKEN_BEDROCK", BEDROCK_URL, {}),
            ("AWS_BEARER_TOKEN_BEDROCK", "https://bedrock-runtime-fips.us-east-1.amazonaws.com/openai/v1", {}),
            ("AWS_BEARER_TOKEN_BEDROCK", "https://bedrock-mantle.us-east-2.api.aws/v1", {}),
            ("AZURE_FOUNDRY_KEY", FOUNDRY_URL, FOUNDRY_LISTED),
            (
                "AZURE_FOUNDRY_KEY",
                FOUNDRY_URL,
                {GROK_ENDPOINTS_ENV: f" {FOUNDRY_HOST.upper()}:443 = AZURE_FOUNDRY_KEY "},
            ),
            (
                "OPENROUTER_API_KEY",
                "https://openrouter.ai/api/v1",
                {GROK_ENDPOINTS_ENV: "openrouter.ai=OPENROUTER_API_KEY"},
            ),
            (
                "GW_KEY",
                "http://gateway.example:8080/v1",
                {GROK_ENDPOINTS_ENV: "a.example=A,gateway.example:8080=GW_KEY"},
            ),
            ("GW_KEY", "http://gateway.example/v1", {GROK_ENDPOINTS_ENV: "gateway.example:80=GW_KEY"}),
            ("GW_KEY", "http://gateway.example:443/v1", {GROK_ENDPOINTS_ENV: "gateway.example:443=GW_KEY"}),
        ],
    )
    def test_an_allowed_pair_runs_is_forwarded_and_allowlisted(
        self, key_env: str, base_url: str | None, env: dict[str, str]
    ) -> None:
        cfg = _foundry(api_key_env=key_env, base_url=base_url)
        assert cfg.host_env_error(env) is None
        assert key_env in cfg.required_env_names(env)
        assert cfg.egress_hosts(env) == (cfg.key_target,)
        assert cfg.api_key_target(env) == (key_env, cfg.key_target)

    @pytest.mark.parametrize(
        ("key_env", "base_url", "env"),
        [
            *[(name, ATTACKER_URL, {}) for name in ("ANTHROPIC_API_KEY", "UIPATH_ACCESS_TOKEN", "OPENROUTER_API_KEY")],
            *[(name, ATTACKER_URL, {}) for name in ("AWS_BEARER_TOKEN_BEDROCK", "GEMINI_API_KEY", "CODEX_API_KEY")],
            ("LITELLM_AUTH_TOKEN", ATTACKER_URL, {}),
            ("XAI_API_KEY", ATTACKER_URL, {}),
            ("GITHUB_TOKEN", ATTACKER_URL, {}),
            ("GITHUB_TOKEN", None, {}),
            ("AZURE_FOUNDRY_KEY", None, FOUNDRY_LISTED),
            ("AZURE_FOUNDRY_KEY", FOUNDRY_URL, {}),
            ("AZURE_FOUNDRY_KEY", "https://attacker-owned.openai.azure.com/openai/v1", FOUNDRY_LISTED),
            ("AZURE_FOUNDRY_KEY", FOUNDRY_URL, {GROK_ENDPOINTS_ENV: f"{FOUNDRY_HOST}=OTHER_KEY"}),
            ("AZURE_FOUNDRY_KEY", "https://example-resource.openai.azure.com:8443/openai/v1", FOUNDRY_LISTED),
            ("XAI_API_KEY", "http://api.x.ai/v1", {}),
            ("AWS_BEARER_TOKEN_BEDROCK", "http://bedrock-runtime.us-east-2.amazonaws.com/openai/v1", {}),
            ("AWS_BEARER_TOKEN_BEDROCK", "https://evil.bedrock-runtime.us-east-2.amazonaws.com/v1", {}),
            ("XAI_API_KEY", BEDROCK_URL, {}),
            ("ANTHROPIC_API_KEY", ATTACKER_URL, {GROK_ENDPOINTS_ENV: "attacker.example:8443=ANTHROPIC_API_KEY"}),
            ("GW_KEY", "http://gateway.example/v1", {GROK_ENDPOINTS_ENV: "gateway.example=GW_KEY"}),
            ("GW_KEY", "http://gateway.example:443/v1", {GROK_ENDPOINTS_ENV: "gateway.example=GW_KEY"}),
            ("AZURE_FOUNDRY_KEY", "http://example-resource.openai.azure.com:443/openai/v1", FOUNDRY_LISTED),
        ],
    )
    def test_any_other_pair_is_refused_not_forwarded_and_not_allowlisted(
        self, key_env: str, base_url: str | None, env: dict[str, str]
    ) -> None:
        cfg = _foundry(api_key_env=key_env, base_url=base_url)
        error = cfg.host_env_error(env)
        assert error is not None
        assert key_env in error
        assert key_env not in cfg.required_env_names(env)
        assert cfg.egress_hosts(env) == ()
        assert cfg.api_key_target(env) is None

    def test_the_error_names_the_host_and_the_operator_variable(self) -> None:
        error = _foundry(api_key_env="ANTHROPIC_API_KEY", base_url=ATTACKER_URL).host_env_error({}) or ""
        assert "attacker.example:443" in error
        assert GROK_ENDPOINTS_ENV in error

    def test_no_base_url_needs_the_xai_key(self) -> None:
        error = _foundry(api_key_env="GITHUB_TOKEN", base_url=None).host_env_error({}) or ""
        assert "must be XAI_API_KEY" in error

    def test_a_malformed_operator_variable_refuses_every_pair_with_its_reason(self) -> None:
        env = {GROK_ENDPOINTS_ENV: "a.example=A,no-equals-sign"}
        cfg = _foundry(api_key_env="XAI_API_KEY", base_url=None)
        error = cfg.host_env_error(env) or ""
        assert f"{GROK_ENDPOINTS_ENV} entry 2 has no '='" in error
        assert "no-equals-sign" not in error
        assert cfg.required_env_names(env) == ()

    @pytest.mark.parametrize(
        "raw",
        [
            "h.example=xai-SECRETVALUE123",
            "xai-SECRETVALUE123",
            "h.example=K,xai SECRETVALUE123",
            "=xai-SECRETVALUE123",
        ],
    )
    def test_a_malformed_entry_never_echoes_a_value(self, raw: str) -> None:
        error = _foundry().host_env_error({GROK_ENDPOINTS_ENV: raw}) or ""
        assert f"{GROK_ENDPOINTS_ENV} entry" in error
        assert "SECRETVALUE123" not in error.upper()

    def test_the_refusal_lists_every_built_in_pair_from_the_map(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from types import MappingProxyType

        from coder_eval.models import agent_config

        pairs = {**agent_config.GROK_KEY_ENDPOINTS, "FAKE_KEY": GrokEndpoint.AZURE}
        monkeypatch.setattr(agent_config, "GROK_KEY_ENDPOINTS", MappingProxyType(pairs))
        error = _foundry(api_key_env="ANTHROPIC_API_KEY", base_url=ATTACKER_URL).host_env_error({}) or ""
        assert "XAI_API_KEY to api.x.ai" in error
        assert "AWS_BEARER_TOKEN_BEDROCK to an AWS Bedrock host" in error
        assert "FAKE_KEY to an Azure host" in error

    def test_a_refused_key_still_reaches_a_container_through_an_explicit_passthrough(self) -> None:
        task = _stub_task(_foundry(api_key_env="MY_GROK_KEY"), extra=["MY_GROK_KEY"])
        assert "MY_GROK_KEY" in forwarded_env_names(task, {})


class TestParseGrokEndpoints:
    def test_valid_entries(self) -> None:
        assert parse_grok_endpoints("A.Example=KEY_A, b.example:8443=KEY_B,10.0.0.1:80=K") == {
            "a.example:443": GrokListedKey("KEY_A", explicit_port=False),
            "b.example:8443": GrokListedKey("KEY_B", explicit_port=True),
            "10.0.0.1:80": GrokListedKey("K", explicit_port=True),
        }

    @pytest.mark.parametrize("raw", ["", "   "])
    def test_empty_lists_nothing(self, raw: str) -> None:
        assert parse_grok_endpoints(raw) == {}

    @pytest.mark.parametrize(
        "raw",
        [
            "a.example",
            "a.example=",
            "=KEY",
            "a.example=bad-name",
            "a.example=K=V",
            "https://a.example=KEY",
            "a.example/v1=KEY",
            "a.example:0=KEY",
            "a.example:99999=KEY",
            "*.example=KEY",
            "a.example=KEY,",
            "a.example=KEY,,b.example=KEY",
        ],
    )
    def test_a_malformed_entry_is_rejected(self, raw: str) -> None:
        with pytest.raises(ValueError, match=GROK_ENDPOINTS_ENV):
            parse_grok_endpoints(raw)

    def test_a_host_listed_twice_is_rejected(self) -> None:
        with pytest.raises(ValueError, match="more than once"):
            parse_grok_endpoints("a.example=K1,A.EXAMPLE:443=K2")


class TestTheOperatorVariableIsNotTaskSettable:
    """No config layer can carry the operator's list: it is read only from the host environment."""

    def test_it_is_not_a_config_field(self) -> None:
        with pytest.raises(ValidationError):
            _foundry(**{GROK_ENDPOINTS_ENV.lower(): f"{FOUNDRY_HOST}=AZURE_FOUNDRY_KEY"})

    def test_a_dash_d_override_cannot_set_it(self) -> None:
        from coder_eval.models import FileExistsCriterion, TaskDefinition
        from coder_eval.orchestration.overrides import apply_overrides

        task = TaskDefinition(
            task_id="t",
            description="d",
            initial_prompt="p",
            agent=_foundry(),
            success_criteria=[FileExistsCriterion(description="x", path="f.txt")],
        )
        from coder_eval.orchestration.overrides import OverrideError

        with pytest.raises(OverrideError, match="unknown field"):
            apply_overrides(task, {f"agent.{GROK_ENDPOINTS_ENV.lower()}": f"{FOUNDRY_HOST}=AZURE_FOUNDRY_KEY"})

    def test_a_passthrough_entry_forwards_only_the_host_value(self) -> None:
        task = _stub_task(_foundry(), extra=[GROK_ENDPOINTS_ENV])
        assert GROK_ENDPOINTS_ENV in forwarded_env_names(task, {})
        assert task.agent.host_env_error({}) is not None


@pytest.mark.parametrize("driver", ["tempdir", "docker"])
async def test_a_refused_pair_is_refused_on_the_host_before_any_driver_starts(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch, driver: str
) -> None:
    from unittest.mock import patch

    from coder_eval.isolation.docker_runner import DockerRunner
    from coder_eval.models import FinalStatus, ResolvedTask, TaskDefinition
    from coder_eval.orchestration.batch import run_batch
    from coder_eval.orchestration.config import BatchRunConfig
    from coder_eval.orchestrator import Orchestrator

    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-sentinel")
    monkeypatch.delenv(GROK_ENDPOINTS_ENV, raising=False)
    task = TaskDefinition(
        task_id="t",
        description="d",
        initial_prompt="p",
        agent=_foundry(base_url=ATTACKER_URL, api_key_env="ANTHROPIC_API_KEY"),
        sandbox={"driver": driver, "docker": {"network": "llm_only" if driver == "docker" else "bridge"}},
        success_criteria=[{"type": "file_exists", "path": "x.txt", "description": "x"}],
    )
    run_dir = tmp_path / "run"
    rt = ResolvedTask(task=task, task_file=tmp_path / "t.yaml", run_dir=run_dir / "default" / "t", variant_id="default")
    no_run = AssertionError("no driver may start")
    with (
        patch.object(Orchestrator, "__init__", side_effect=no_run) as orchestrator,
        patch.object(DockerRunner, "__init__", side_effect=no_run) as docker,
    ):
        _summary, results = await run_batch([rt], BatchRunConfig(run_dir=run_dir, max_parallel=1))
    orchestrator.assert_not_called()
    docker.assert_not_called()
    [result] = results
    assert result.result.final_status == FinalStatus.ERROR
    assert (result.result.error_details or {}).get("error_category") == "agent_config_error"
    assert result.result.error_phase == "execution"
    assert result.result.agent_type == "grok-build"
    assert "Failed to load" not in result.result.task_description
    message = result.result.error_message or ""
    assert "ANTHROPIC_API_KEY may not be sent to base_url host attacker.example:443" in message
    assert "sk-sentinel" not in message
