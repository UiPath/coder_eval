"""The local Grok Build smoke task loads, resolves to GrokBuildAgentConfig and validates, offline.

The task carries no endpoint and no ``smoke-pass`` tag: CI runners have no ``grok``
CLI and no Grok credentials, and the Azure Foundry URL is passed with ``-D``.
"""

from __future__ import annotations

from pathlib import Path

from coder_eval.models import GrokBuildAgentConfig
from coder_eval.orchestration.task_loader import load_task


_TASK = Path("tasks/grok_build_smoke_test.yaml")


def test_task_loads_and_resolves_to_grok_build_agent_config():
    task, _raw = load_task(_TASK)
    assert task.task_id == "grok_build_smoke_test"
    assert isinstance(task.agent, GrokBuildAgentConfig)
    assert task.agent.model == "grok-4.7"
    assert task.agent.sdk_options == {"effort": "low"}


def test_tracked_yaml_carries_no_endpoint():
    task, _raw = load_task(_TASK)
    assert isinstance(task.agent, GrokBuildAgentConfig)
    assert task.agent.base_url is None
    assert task.agent.api_key_env == "XAI_API_KEY"


def test_criteria_validate():
    task, _raw = load_task(_TASK)
    assert [c.type for c in task.success_criteria] == ["file_exists", "file_contains", "run_command"]


def test_not_in_ci_e2e_bucket():
    task, _raw = load_task(_TASK)
    assert "grok-build" in task.tags
    assert "smoke-pass" not in task.tags


def test_cli_overrides_point_it_at_azure_foundry():
    from coder_eval.orchestration.overrides import apply_overrides

    task, _raw = load_task(_TASK)
    apply_overrides(
        task,
        {
            "agent.base_url": "https://example-resource.openai.azure.com/openai/v1",
            "agent.api_key_env": "AZURE_FOUNDRY_KEY",
            "agent.sdk_options.effort": "high",
        },
    )
    assert isinstance(task.agent, GrokBuildAgentConfig)
    assert task.agent.base_url == "https://example-resource.openai.azure.com/openai/v1"
    assert task.agent.api_key_env == "AZURE_FOUNDRY_KEY"
    assert task.agent.sdk_options == {"effort": "high"}
    listed = {"CODER_EVAL_GROK_ENDPOINTS": "example-resource.openai.azure.com=AZURE_FOUNDRY_KEY"}
    assert task.agent.egress_hosts(listed) == ("example-resource.openai.azure.com:443",)
    assert task.agent.egress_hosts({}) == ()
