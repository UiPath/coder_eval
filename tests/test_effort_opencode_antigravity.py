"""``agent.sdk_options.effort`` on OpenCode (sent as ``--variant``) and Antigravity (the thinking level)."""

from __future__ import annotations

from importlib.metadata import version
from typing import Any

import pytest
from pydantic import ValidationError

from coder_eval.agents import opencode_agent
from coder_eval.agents.opencode_agent import OpenCodeAgent, _listed_variants
from coder_eval.errors import AgentConfigError
from coder_eval.models import AgentKind, parse_agent_config
from coder_eval.reports.markdown import collect_agent_settings_rows


_LISTING = """amazon-bedrock/openai.gpt-oss-120b-1:0
{
  "id": "openai.gpt-oss-120b-1:0",
  "variants": {
    "low": {"reasoningEffort": "low"},
    "high": {"reasoningEffort": "high"}
  }
}
amazon-bedrock/qwen.qwen3-coder-next
{
  "id": "qwen.qwen3-coder-next",
  "variants": {}
}
"""


def _opencode(**config_kwargs: Any) -> OpenCodeAgent:
    config = parse_agent_config(
        type=AgentKind.OPENCODE, model="amazon-bedrock/openai.gpt-oss-120b-1:0", **config_kwargs
    )
    return OpenCodeAgent(config, task_id="t1")


@pytest.fixture
def listing(monkeypatch: pytest.MonkeyPatch):
    """Serve ``_list_model_variants`` from a fixed list (None: the listing failed)."""

    def _install(variants: list[str] | None) -> None:
        async def fake(*_args: Any) -> list[str] | None:
            return variants

        monkeypatch.setattr(opencode_agent, "_list_model_variants", fake)
        monkeypatch.setattr("shutil.which", lambda _name: "/usr/local/bin/opencode")

    return _install


class TestOpenCodeConfig:
    def test_an_effort_becomes_the_variant(self):
        agent = _opencode(sdk_options={"effort": "high"})
        argv = agent._build_argv("go")
        assert argv[argv.index("--variant") + 1] == "high"
        assert agent.get_environment_info()["opencode_variant"] == "high"

    def test_a_matching_variant_is_accepted(self):
        assert _opencode(variant="high", sdk_options={"effort": "high"}).config.effective_variant == "high"

    def test_a_different_variant_is_rejected(self):
        with pytest.raises(ValidationError, match="both set --variant"):
            parse_agent_config(type=AgentKind.OPENCODE, variant="low", sdk_options={"effort": "high"})

    def test_a_key_opencode_is_not_sent_is_rejected(self):
        with pytest.raises(ValidationError, match="are not OpenCode options"):
            parse_agent_config(type=AgentKind.OPENCODE, sdk_options={"max_thinking_tokens": 1024})

    def test_the_agent_settings_show_the_effort(self):
        config = parse_agent_config(type=AgentKind.OPENCODE, sdk_options={"effort": "high"})
        assert dict(collect_agent_settings_rows(config.model_dump(), is_sdk=False))["Effort"] == "high"


class TestOpenCodeVariantCheck:
    async def test_a_listed_variant_starts(self, listing, tmp_path):
        listing(["low", "high"])
        await _opencode(sdk_options={"effort": "high"}).start(str(tmp_path))

    async def test_an_unlisted_variant_fails_at_start(self, listing, tmp_path):
        listing(["low", "high"])
        with pytest.raises(AgentConfigError, match="has no variant 'max'"):
            await _opencode(sdk_options={"effort": "max"}).start(str(tmp_path))

    async def test_a_model_without_variants_fails_at_start(self, listing, tmp_path):
        listing([])
        with pytest.raises(AgentConfigError, match="its variants: none"):
            await _opencode(variant="high").start(str(tmp_path))

    async def test_a_failed_listing_only_warns(self, listing, tmp_path, caplog):
        listing(None)
        await _opencode(variant="high").start(str(tmp_path))
        assert "is not checked" in caplog.text


class TestListedVariants:
    def test_reads_the_model_block(self):
        assert _listed_variants(_LISTING, "amazon-bedrock/openai.gpt-oss-120b-1:0") == ["low", "high"]

    def test_a_model_with_no_variants_lists_none(self):
        assert _listed_variants(_LISTING, "amazon-bedrock/qwen.qwen3-coder-next") == []

    def test_an_unlisted_model_is_unknown(self):
        assert _listed_variants(_LISTING, "amazon-bedrock/other") is None


class TestAntigravityConfig:
    @pytest.mark.parametrize("effort", ["high", "xhigh"])
    def test_an_effort_sets_the_thinking_level(self, effort):
        config = parse_agent_config(type=AgentKind.ANTIGRAVITY, sdk_options={"effort": effort})
        assert config.effective_thinking_level == effort

    def test_without_an_effort_the_thinking_level_applies(self):
        assert parse_agent_config(type=AgentKind.ANTIGRAVITY).effective_thinking_level == "medium"

    def test_a_matching_thinking_level_is_accepted(self):
        config = parse_agent_config(type=AgentKind.ANTIGRAVITY, thinking_level="high", sdk_options={"effort": "high"})
        assert config.effective_thinking_level == "high"

    def test_a_different_thinking_level_is_rejected(self):
        with pytest.raises(ValidationError, match="both set the thinking level"):
            parse_agent_config(type=AgentKind.ANTIGRAVITY, thinking_level="low", sdk_options={"effort": "high"})

    def test_an_effort_overrides_the_default_thinking_level(self):
        config = parse_agent_config(type=AgentKind.ANTIGRAVITY, thinking_level="medium", sdk_options={"effort": "high"})
        assert config.effective_thinking_level == "high"

    def test_an_effort_survives_the_docker_task_round_trip(self):
        config = parse_agent_config(type=AgentKind.ANTIGRAVITY, sdk_options={"effort": "high"})
        reloaded = parse_agent_config(**config.model_dump(mode="json"))
        assert reloaded.effective_thinking_level == "high"

    @pytest.mark.parametrize("effort", ["max", 3])
    def test_an_effort_antigravity_does_not_have_is_rejected(self, effort):
        with pytest.raises(ValidationError, match=r"sdk_options\.effort must be"):
            parse_agent_config(type=AgentKind.ANTIGRAVITY, sdk_options={"effort": effort})

    def test_the_environment_info_records_the_effective_level(self):
        pytest.importorskip("google.antigravity")
        from coder_eval.agents.antigravity_agent import AntigravityAgent

        config = parse_agent_config(type=AgentKind.ANTIGRAVITY, sdk_options={"effort": "high"})
        info = AntigravityAgent(config).get_environment_info()
        assert info["antigravity_thinking_level"] == "high"
        assert info["antigravity_sdk_version"] == version("google-antigravity")
