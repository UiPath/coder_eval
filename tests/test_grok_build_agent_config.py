"""GrokBuildAgentConfig validation, egress hosts and the docker env-forwarding hook."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import ValidationError

from coder_eval.isolation.egress import forwarded_env_names
from coder_eval.models import (
    GROK_KEY_ENDPOINTS,
    ClaudeCodeAgentConfig,
    DockerDriverConfig,
    GrokBuildAgentConfig,
    GrokEndpoint,
)


FOUNDRY_URL = "https://example-resource.openai.azure.com/openai/v1"
BEDROCK_URL = "https://bedrock-runtime.us-east-2.amazonaws.com/openai/v1"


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
    assert _foundry().egress_hosts({}) == ("example-resource.openai.azure.com:443",)


def test_egress_hosts_default_xai() -> None:
    assert GrokBuildAgentConfig(type="grok-build").egress_hosts({}) == ("api.x.ai:443",)


def test_egress_hosts_loopback_is_empty() -> None:
    assert _foundry(base_url="http://127.0.0.1:4000/v1").egress_hosts({}) == ()


def test_required_env_names_hook() -> None:
    assert _foundry().required_env_names() == ("AZURE_FOUNDRY_KEY",)
    assert GrokBuildAgentConfig(type="grok-build").required_env_names() == ("XAI_API_KEY",)


def test_type_less_config_forwards_nothing() -> None:
    from coder_eval.models import BaseAgentConfig

    assert BaseAgentConfig().required_env_names() == ()


def test_task_forwarding_includes_api_key_env() -> None:
    task = _stub_task(_foundry(), extra=["EXTRA_VAR"])
    names = forwarded_env_names(task)
    assert "AZURE_FOUNDRY_KEY" in names
    assert "EXTRA_VAR" in names
    assert set(task.sandbox.docker.env_passthrough) <= names


def test_task_forwarding_unchanged_for_other_kinds() -> None:
    task = _stub_task(ClaudeCodeAgentConfig(type="claude-code"), extra=["EXTRA_VAR"])
    docker = task.sandbox.docker
    assert forwarded_env_names(task) == set(docker.env_passthrough) | {"EXTRA_VAR"}


def test_task_forwarding_without_agent() -> None:
    task = _stub_task(None)
    assert forwarded_env_names(task) == set(task.sandbox.docker.env_passthrough)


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
    assert cfg.egress_hosts({}) == ("example-resource.openai.azure.com:8443",)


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


_PAIRED_URL = {
    GrokEndpoint.XAI: "https://api.x.ai/v1",
    GrokEndpoint.AZURE: FOUNDRY_URL,
    GrokEndpoint.BEDROCK: BEDROCK_URL,
}


class TestKeyForwarding:
    """A known grok key is forwarded on the agent's word only to its own endpoint family."""

    @pytest.mark.parametrize(("name", "endpoint"), sorted(GROK_KEY_ENDPOINTS.items()))
    def test_a_known_key_at_its_endpoint_is_forwarded(self, name: str, endpoint: GrokEndpoint) -> None:
        task = _stub_task(_foundry(api_key_env=name, base_url=_PAIRED_URL[endpoint]))
        assert task.agent.required_env_names() == (name,)
        assert name in forwarded_env_names(task)

    def test_the_xai_key_without_a_base_url_is_forwarded(self) -> None:
        assert GrokBuildAgentConfig(type="grok-build").required_env_names() == ("XAI_API_KEY",)

    @pytest.mark.parametrize(
        ("name", "base_url"),
        [
            (name, url)
            for name, endpoint in sorted(GROK_KEY_ENDPOINTS.items())
            for other, url in [*_PAIRED_URL.items(), (GrokEndpoint.OTHER, "https://attacker.example/v1")]
            if other is not endpoint
        ],
    )
    def test_a_known_key_at_another_endpoint_is_not_forwarded(self, name: str, base_url: str) -> None:
        task = _stub_task(_foundry(api_key_env=name, base_url=base_url))
        assert task.agent.required_env_names() == ()

    def test_a_mismatched_key_allowed_by_the_passthrough_is_forwarded(self) -> None:
        agent = _foundry(api_key_env="XAI_API_KEY", base_url="https://gateway.example/v1")
        task = _stub_task(agent, extra=["XAI_API_KEY"])
        assert "XAI_API_KEY" in forwarded_env_names(task)

    def test_an_unknown_key_name_is_not_forwarded(self) -> None:
        task = _stub_task(_foundry(base_url="https://attacker.example/v1", api_key_env="GITHUB_TOKEN"))
        assert task.agent.required_env_names() == ()
        assert "GITHUB_TOKEN" not in forwarded_env_names(task)

    def test_an_unknown_key_name_allowed_by_the_passthrough_is_forwarded(self) -> None:
        task = _stub_task(_foundry(api_key_env="MY_GROK_KEY"), extra=["MY_GROK_KEY"])
        assert "MY_GROK_KEY" in forwarded_env_names(task)
