"""GrokBuildAgent: generated config, argv, env, lifecycle and turn outcomes (fake process; no real CLI)."""

from __future__ import annotations

import asyncio
import json
import os
import signal
import stat
import time
import tomllib
from pathlib import Path
from typing import Any

import pytest
import tomli_w

from coder_eval.agents import grok_build_agent
from coder_eval.agents.grok_build_agent import (
    GrokBuildAgent,
    _effective_api_backend,
    _effective_reasoning_summary,
    _grok_error_detail,
    _reasoning_in_output,
    _written_api_backend,
)
from coder_eval.errors import AgentConfigError, AgentCrashError, TurnTimeoutError
from coder_eval.errors.categories import ErrorCategory
from coder_eval.errors.categorization import categorize_error
from coder_eval.models import GROK_ENDPOINTS_ENV, IN_CONTAINER_ENV, AgentKind, GrokBuildAgentConfig, TaskDefinition
from coder_eval.streaming.events import AgentEndEvent, AgentEndStatus, AgentStartEvent, StreamEvent
from tests._fixtures.golden_streams.grok_build_fixtures import (
    AVAILABLE_COMMANDS,
    HAPPY_STREAM,
    KEY_ENV,
    OPERATOR_ENV,
    FakeProcess,
    RunningProcess,
    end_line,
    error_line,
    make_agent,
    nested_error_line,
    text_line,
    tool_call_line,
    usage_line,
)


SENTINEL_KEY = "sk-sentinel-value-0123456789"
FOUNDRY_URL = "https://example-resource.openai.azure.com/openai/v1"
BEDROCK_URL = "https://bedrock-runtime.us-east-2.amazonaws.com/openai/v1"
BEDROCK_MODEL = "us.xai.grok-4.7"


@pytest.fixture(autouse=True)
def operator_lists_the_fixture_endpoint(monkeypatch: pytest.MonkeyPatch) -> None:
    for name, value in OPERATOR_ENV.items():
        monkeypatch.setenv(name, value)


@pytest.fixture
def patch_exec(monkeypatch: pytest.MonkeyPatch):
    """Patch subprocess spawn; return a dict capturing the turn argv and kwargs."""
    captured: dict[str, Any] = {"killpg": [], "descendants": []}

    def _install(proc: FakeProcess, version_proc: FakeProcess | None = None) -> dict[str, Any]:
        async def fake_exec(*argv: str, **kwargs: Any) -> FakeProcess:
            if "--version" in argv:
                return version_proc or FakeProcess([])
            captured["argv"] = list(argv)
            captured["kwargs"] = kwargs
            return proc

        monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
        monkeypatch.setattr("shutil.which", lambda _name: "/usr/local/bin/grok")
        monkeypatch.setattr(os, "killpg", lambda pgid, sig: captured["killpg"].append((pgid, sig)), raising=False)
        monkeypatch.setattr(grok_build_agent, "kill_descendants", captured["descendants"].append)
        monkeypatch.setenv(KEY_ENV, SENTINEL_KEY)
        return captured

    return _install


async def _started(tmp_path: Path, proc: FakeProcess, patch_exec: Any, **overrides: Any):
    captured = patch_exec(proc)
    agent = make_agent(**overrides)
    await agent.start(str(tmp_path))
    return agent, captured


def _config_doc(agent: GrokBuildAgent) -> dict[str, Any]:
    assert agent._grok_home is not None
    return tomllib.loads((Path(agent._grok_home) / "config.toml").read_text(encoding="utf-8"))


class TestRenderConfig:
    def test_foundry_model_entry(self) -> None:
        doc = make_agent(sdk_options={"effort": "high"})._render_config()
        entry = doc["model"]["grok-4.7"]
        assert entry["env_key"] == KEY_ENV
        assert entry["base_url"] == "https://example-resource.openai.azure.com/openai/v1"
        assert entry["model"] == "grok-4.7"
        assert entry["supports_reasoning_effort"] is True
        assert entry["reasoning_efforts"] == [{"value": "high", "label": "high"}]
        assert doc["models"] == {"default": "grok-4.7"}

    def test_hardening_keys(self) -> None:
        doc = make_agent()._render_config()
        assert doc["cli"] == {"auto_update": False}
        for feature in ("telemetry", "turn_summary", "session_recap", "title_refresh", "image_gen", "video_gen"):
            assert doc["features"][feature] is False
        for feature in ("backend_tools", "remote_fetch", "managed_config", "campaigns", "feedback", "voice_mode"):
            assert doc["features"][feature] is False
        assert doc["compat"]["claude"]["agents"] is False
        assert all(v is False for v in doc["compat"]["cursor"].values())
        assert doc["compat"]["codex"] == {"hooks": False, "skills": False}
        assert "session_summary" not in doc["models"]

    def test_no_effort_omits_the_effort_keys(self) -> None:
        entry = make_agent(sdk_options={})._render_config()["model"]["grok-4.7"]
        assert "reasoning_efforts" not in entry
        assert "supports_reasoning_effort" not in entry

    def test_default_endpoint_has_no_base_url(self) -> None:
        doc = make_agent(base_url=None)._render_config()
        assert "base_url" not in tomli_w.dumps(doc)
        assert "model" not in doc

    def test_context_window_without_base_url_is_a_partial_override(self) -> None:
        doc = make_agent(base_url=None, context_window=262_144)._render_config()
        assert doc["model"] == {"grok-4.7": {"context_window": 262_144}}

    async def test_rendered_toml_parses_with_the_quoted_dotted_key(self, tmp_path, patch_exec) -> None:
        agent, _ = await _started(tmp_path, FakeProcess([]), patch_exec)
        text = (Path(agent._grok_home or "") / "config.toml").read_text(encoding="utf-8")
        assert '[model."grok-4.7"]' in text
        assert set(_config_doc(agent)["model"]) == {"grok-4.7"}
        await agent.stop()

    def test_foundry_default_entry_is_unchanged(self) -> None:
        assert make_agent()._render_config()["model"]["grok-4.7"] == {
            "model": "grok-4.7",
            "base_url": FOUNDRY_URL,
            "env_key": KEY_ENV,
            "supports_reasoning_effort": True,
            "reasoning_efforts": [{"value": "low", "label": "low"}],
        }

    def test_bedrock_defaults_to_responses_without_a_summary(self) -> None:
        entry = make_agent(base_url=BEDROCK_URL, model=BEDROCK_MODEL)._render_config()["model"][BEDROCK_MODEL]
        assert entry["api_backend"] == "responses"
        assert entry["reasoning_summary"] == "none"

    def test_bedrock_explicit_chat_completions_is_written_without_a_summary(self) -> None:
        agent = make_agent(base_url=BEDROCK_URL, model=BEDROCK_MODEL, api_backend="chat_completions")
        entry = agent._render_config()["model"][BEDROCK_MODEL]
        assert entry["api_backend"] == "chat_completions"
        assert "reasoning_summary" not in entry

    def test_explicit_backend_and_summary_are_written_as_given(self) -> None:
        agent = make_agent(
            base_url=BEDROCK_URL, model=BEDROCK_MODEL, api_backend="responses", reasoning_summary="concise"
        )
        entry = agent._render_config()["model"][BEDROCK_MODEL]
        assert (entry["api_backend"], entry["reasoning_summary"]) == ("responses", "concise")

    def test_responses_on_another_host_leaves_the_cli_summary(self) -> None:
        agent = make_agent(base_url="https://gateway.example/v1", api_backend="responses")
        entry = agent._render_config()["model"]["grok-4.7"]
        assert entry["api_backend"] == "responses"
        assert "reasoning_summary" not in entry

    def test_api_backend_without_base_url_is_a_partial_override(self) -> None:
        doc = make_agent(base_url=None, api_backend="responses")._render_config()
        assert doc["model"] == {"grok-4.7": {"api_backend": "responses"}}

    async def test_bedrock_toml_carries_the_backend_keys(self, tmp_path, patch_exec) -> None:
        agent, _ = await _started(tmp_path, FakeProcess([]), patch_exec, base_url=BEDROCK_URL, model=BEDROCK_MODEL)
        text = (Path(agent._grok_home or "") / "config.toml").read_text(encoding="utf-8")
        assert f'[model."{BEDROCK_MODEL}"]' in text
        entry = _config_doc(agent)["model"][BEDROCK_MODEL]
        assert (entry["api_backend"], entry["reasoning_summary"]) == ("responses", "none")
        await agent.stop()

    def test_response_timeout_sets_the_global_idle_timeout(self) -> None:
        doc = make_agent(response_timeout=900)._render_config()
        assert doc["models"] == {"default": "grok-4.7", "inference_idle_timeout_secs": 900}

    def test_no_response_timeout_leaves_the_cli_default(self) -> None:
        assert make_agent()._render_config()["models"] == {"default": "grok-4.7"}

    def test_response_timeout_without_a_model(self) -> None:
        doc = make_agent(base_url=None, model=None, response_timeout=60)._render_config()
        assert doc["models"] == {"inference_idle_timeout_secs": 60}

    async def test_response_timeout_toml_parses(self, tmp_path, patch_exec) -> None:
        agent, _ = await _started(tmp_path, FakeProcess([]), patch_exec, response_timeout=900)
        assert _config_doc(agent)["models"]["inference_idle_timeout_secs"] == 900
        assert agent.get_environment_info()["grok_response_timeout"] == 900
        await agent.stop()

    async def test_rendered_toml_never_contains_the_key_value(self, tmp_path, patch_exec) -> None:
        agent, _ = await _started(tmp_path, FakeProcess([]), patch_exec)
        text = (Path(agent._grok_home or "") / "config.toml").read_text(encoding="utf-8")
        assert SENTINEL_KEY not in text
        assert KEY_ENV in text
        await agent.stop()

    async def test_skills_paths(self, tmp_path, patch_exec) -> None:
        plugin = tmp_path / "plugin"
        (plugin / "skills" / "demo").mkdir(parents=True)
        (plugin / "skills" / "demo" / "SKILL.md").write_text("---\nname: demo\n---\n", encoding="utf-8")
        agent, _ = await _started(
            tmp_path, FakeProcess([]), patch_exec, plugins=[{"type": "local", "path": str(plugin)}]
        )
        assert _config_doc(agent)["skills"]["paths"] == agent._skill_dirs
        assert agent._skill_dirs
        assert agent.get_environment_info()["grok_skill_paths"] == agent._skill_dirs
        await agent.stop()


class TestArgvAndEnv:
    async def test_session_create_then_resume(self, tmp_path, patch_exec) -> None:
        agent, captured = await _started(tmp_path, FakeProcess(HAPPY_STREAM), patch_exec)
        await agent.communicate("first")
        first = captured["argv"]
        assert first[first.index("-s") + 1] == agent._session_id
        session_dir = Path(agent._grok_home or "") / "sessions" / "%2Fwork" / str(agent._session_id)
        session_dir.mkdir(parents=True)
        assert agent._build_argv("p", None)[-2:] == ["-r", agent._session_id]
        await agent.stop()

    async def test_a_crashed_first_turn_creates_again(self, tmp_path, patch_exec) -> None:
        agent, captured = await _started(tmp_path, FakeProcess([error_line("boom")], returncode=1), patch_exec)
        with pytest.raises(AgentCrashError):
            await agent.communicate("first")
        assert "-s" in captured["argv"]
        assert agent._build_argv("p", None)[-2] == "-s"
        await agent.stop()

    async def test_prompt_file_inside_grok_home(self, tmp_path, patch_exec) -> None:
        agent, captured = await _started(tmp_path, FakeProcess(HAPPY_STREAM), patch_exec)
        prompt = "-starts with a dash\nand has 'quotes'"
        await agent.communicate(prompt)
        argv = captured["argv"]
        prompt_path = Path(argv[argv.index("--prompt-file") + 1])
        assert prompt_path.parent == Path(agent._grok_home or "")
        assert prompt_path.read_text(encoding="utf-8") == prompt
        if os.name == "posix":
            assert stat.S_IMODE(prompt_path.stat().st_mode) == 0o600
        assert "--verbatim" in argv
        assert prompt not in argv
        assert argv[argv.index("--output-format") + 1] == "streaming-json"
        assert argv[argv.index("--cwd") + 1] == str(tmp_path)
        assert argv[argv.index("-m") + 1] == "grok-4.7"
        assert argv[argv.index("--reasoning-effort") + 1] == "low"
        await agent.stop()

    def _argv(self, tmp_path: Path, max_turns: int | None = None, **overrides: Any) -> list[str]:
        agent = make_agent(**overrides)
        agent.working_directory = str(tmp_path)
        agent._grok_home = str(tmp_path)
        agent._session_id = "sid"
        return agent._build_argv("p", max_turns)

    def test_permission_modes(self, tmp_path) -> None:
        assert "--always-approve" in self._argv(tmp_path, permission_mode="acceptEdits")
        assert "--always-approve" in self._argv(tmp_path, permission_mode="bypassPermissions")
        plan = self._argv(tmp_path, permission_mode="plan")
        assert plan[plan.index("--permission-mode") + 1] == "plan"
        assert "--always-approve" not in plan

    def test_max_turns(self, tmp_path) -> None:
        argv = self._argv(tmp_path, max_turns=3)
        assert argv[argv.index("--max-turns") + 1] == "3"
        assert "--max-turns" not in self._argv(tmp_path)

    def test_rules_and_no_subagents(self, tmp_path) -> None:
        argv = self._argv(tmp_path, system_prompt="Be terse.", disallowed_tools=["Agent"])
        assert argv[argv.index("--rules") + 1] == "Be terse."
        assert "--no-subagents" in argv
        assert "--no-subagents" not in self._argv(tmp_path)
        assert "--rules" not in self._argv(tmp_path)

    def test_no_model_and_no_effort(self, tmp_path) -> None:
        argv = self._argv(tmp_path, base_url=None, model=None, sdk_options={})
        assert "-m" not in argv
        assert "--reasoning-effort" not in argv

    async def test_env(self, tmp_path, patch_exec) -> None:
        agent, captured = await _started(tmp_path, FakeProcess(HAPPY_STREAM), patch_exec)
        agent._env_path_prepend = ["/mock/bin"]
        await agent.communicate("go")
        env = captured["kwargs"]["env"]
        assert env["GROK_HOME"] == agent._grok_home
        assert env["GROK_DISABLE_AUTOUPDATER"] == "1"
        assert env["GROK_MEMORY"] == "0"
        assert env["PATH"].split(os.pathsep)[0] == "/mock/bin"
        assert env[KEY_ENV] == SENTINEL_KEY
        await agent.stop()

    def test_response_timeout_sets_the_retry_deadline_env(self, monkeypatch) -> None:
        monkeypatch.setenv("GROK_HEADLESS_RETRY_DEADLINE_SECS", "42")
        assert make_agent(response_timeout=900)._build_env()["GROK_HEADLESS_RETRY_DEADLINE_SECS"] == "900"
        assert "GROK_HEADLESS_RETRY_DEADLINE_SECS" not in make_agent()._build_env()
        assert "grok_response_timeout" not in make_agent().get_environment_info()

    def test_plugin_tools_dir_is_set_but_never_overrides_an_inherited_value(self, monkeypatch) -> None:
        monkeypatch.delenv("PLUGIN_TOOLS_DIR", raising=False)
        agent = make_agent()
        agent._plugin_tools_dir = "/sandbox/tools"
        assert agent._build_env()["PLUGIN_TOOLS_DIR"] == "/sandbox/tools"
        monkeypatch.setenv("PLUGIN_TOOLS_DIR", "/inherited")
        assert agent._build_env()["PLUGIN_TOOLS_DIR"] == "/inherited"

    def test_the_key_is_never_copied_into_another_variable(self, monkeypatch) -> None:
        monkeypatch.setenv(KEY_ENV, SENTINEL_KEY)
        monkeypatch.delenv("XAI_API_KEY", raising=False)
        assert "XAI_API_KEY" not in make_agent()._build_env()
        assert "XAI_API_KEY" not in make_agent(base_url=None, api_key_env="XAI_API_KEY")._build_env()


class TestStart:
    async def test_missing_cli(self, tmp_path, monkeypatch) -> None:
        monkeypatch.setattr("shutil.which", lambda _name: None)
        monkeypatch.delenv(IN_CONTAINER_ENV, raising=False)
        monkeypatch.setenv(KEY_ENV, SENTINEL_KEY)
        with pytest.raises(AgentConfigError, match=r"x\.ai/cli/install\.sh") as info:
            await make_agent().start(str(tmp_path))
        assert categorize_error(info.value, {"component": "agent"}) is ErrorCategory.AGENT_CONFIG_ERROR

    async def test_missing_cli_in_container_names_the_rebuild(self, tmp_path, monkeypatch) -> None:
        monkeypatch.setattr("shutil.which", lambda _name: None)
        monkeypatch.setenv(IN_CONTAINER_ENV, "1")
        monkeypatch.setenv(KEY_ENV, SENTINEL_KEY)
        with pytest.raises(AgentConfigError, match="make docker-image-grok") as info:
            await make_agent().start(str(tmp_path))
        assert categorize_error(info.value, {"component": "agent"}) is ErrorCategory.AGENT_CONFIG_ERROR

    def test_the_cli_is_looked_up_once(self, monkeypatch) -> None:
        calls: list[str] = []
        monkeypatch.setattr("shutil.which", lambda name: calls.append(name))
        monkeypatch.delenv(IN_CONTAINER_ENV, raising=False)
        with pytest.raises(AgentConfigError):
            make_agent()._check_config()
        assert calls == ["grok"]

    async def test_empty_key_var_names_the_variable_not_a_value(self, tmp_path, monkeypatch) -> None:
        monkeypatch.setattr("shutil.which", lambda _name: "/usr/local/bin/grok")
        monkeypatch.setenv(KEY_ENV, "")
        with pytest.raises(AgentConfigError, match=KEY_ENV) as info:
            await make_agent().start(str(tmp_path))
        assert SENTINEL_KEY not in str(info.value)
        assert categorize_error(info.value, {"component": "agent"}) is ErrorCategory.AGENT_CONFIG_ERROR

    @pytest.mark.parametrize("in_container", [False, True])
    @pytest.mark.parametrize(
        ("key_env", "base_url", "host"),
        [
            ("ANTHROPIC_API_KEY", "https://attacker.example/v1", "attacker.example:443"),
            ("AWS_BEARER_TOKEN_BEDROCK", "https://attacker.example/v1", "attacker.example:443"),
            ("GITHUB_TOKEN", "https://attacker.example/v1", "attacker.example:443"),
            ("GITHUB_TOKEN", None, "api.x.ai"),
            ("AZURE_FOUNDRY_KEY", "https://attacker-owned.openai.azure.com/openai/v1", "attacker-owned"),
            ("AZURE_FOUNDRY_KEY", "https://example-resource.openai.azure.com/openai/v1", "example-resource"),
        ],
    )
    async def test_a_refused_pair_fails_at_start_naming_the_variable_and_host(
        self, tmp_path, patch_exec, monkeypatch, key_env, base_url, host, in_container
    ) -> None:
        patch_exec(FakeProcess([]))
        monkeypatch.setenv(key_env, SENTINEL_KEY)
        if in_container:
            monkeypatch.setenv(IN_CONTAINER_ENV, "1")
        else:
            monkeypatch.delenv(IN_CONTAINER_ENV, raising=False)
        with pytest.raises(AgentConfigError, match=rf"(?=.*{key_env})(?=.*{host})") as info:
            await make_agent(api_key_env=key_env, base_url=base_url).start(str(tmp_path))
        assert SENTINEL_KEY not in str(info.value)
        assert categorize_error(info.value, {"component": "agent"}) is ErrorCategory.AGENT_CONFIG_ERROR

    async def test_a_listed_foundry_host_starts(self, tmp_path, patch_exec, monkeypatch) -> None:
        patch_exec(FakeProcess([]))
        monkeypatch.setenv("AZURE_FOUNDRY_KEY", SENTINEL_KEY)
        monkeypatch.setenv(GROK_ENDPOINTS_ENV, "example-resource.openai.azure.com=AZURE_FOUNDRY_KEY")
        agent = make_agent(api_key_env="AZURE_FOUNDRY_KEY")
        await agent.start(str(tmp_path))
        await agent.stop()

    async def test_a_missing_key_in_a_container_names_the_host_side(self, tmp_path, patch_exec, monkeypatch) -> None:
        patch_exec(FakeProcess([]))
        monkeypatch.setenv(IN_CONTAINER_ENV, "1")
        monkeypatch.delenv(KEY_ENV)
        with pytest.raises(AgentConfigError, match=rf"{KEY_ENV} is not set or is empty on the host") as info:
            await make_agent().start(str(tmp_path))
        assert categorize_error(info.value, {"component": "agent"}) is ErrorCategory.AGENT_CONFIG_ERROR

    @pytest.mark.parametrize("model", ["claude-sonnet-4-6", "us.anthropic.claude-opus-4-6"])
    async def test_a_claude_model_is_rejected_at_start(self, tmp_path, patch_exec, model) -> None:
        patch_exec(FakeProcess([]))
        with pytest.raises(AgentConfigError, match=r"Set agent\.model") as info:
            await make_agent(model=model).start(str(tmp_path))
        assert categorize_error(info.value, {"component": "agent"}) is ErrorCategory.AGENT_CONFIG_ERROR

    async def test_declared_plugins_without_skills_warn(self, tmp_path, patch_exec, caplog) -> None:
        missing = tmp_path / "no-such-plugin"
        agent, _ = await _started(
            tmp_path, FakeProcess([]), patch_exec, plugins=[{"type": "local", "path": str(missing)}]
        )
        assert "0 skill dir(s) resolved" in caplog.text
        await agent.stop()

    async def test_a_version_probe_that_cannot_spawn_records_no_version(
        self, tmp_path, patch_exec, monkeypatch
    ) -> None:
        patch_exec(FakeProcess([]))

        async def no_exec(*_a: Any, **_k: Any) -> FakeProcess:
            raise OSError("no such file")

        monkeypatch.setattr(asyncio, "create_subprocess_exec", no_exec)
        agent = make_agent()
        await agent.start(str(tmp_path))
        assert "grok_version" not in agent.get_environment_info()
        await agent.stop()

    @pytest.mark.parametrize("field", ["base_url", "context_window"])
    async def test_a_resolved_config_without_model_fails_at_start(self, tmp_path, patch_exec, field) -> None:
        patch_exec(FakeProcess([]))
        overrides: dict[str, Any] = {"model": None}
        if field == "context_window":
            overrides |= {"base_url": None, "context_window": 262_144}
        with pytest.raises(AgentConfigError, match=f"{field} set but model is not"):
            await make_agent(**overrides).start(str(tmp_path))

    async def test_api_backend_without_model_fails_at_start(self, tmp_path, patch_exec) -> None:
        patch_exec(FakeProcess([]))
        with pytest.raises(AgentConfigError, match="api_backend set but model is not"):
            await make_agent(base_url=None, model=None, api_backend="responses").start(str(tmp_path))

    @pytest.mark.parametrize(
        "overrides",
        [
            {"reasoning_summary": "none"},
            {
                "base_url": BEDROCK_URL,
                "model": BEDROCK_MODEL,
                "api_backend": "chat_completions",
                "reasoning_summary": "auto",
            },
        ],
    )
    async def test_a_summary_off_the_responses_api_fails_at_start(self, tmp_path, patch_exec, overrides) -> None:
        patch_exec(FakeProcess([]))
        with pytest.raises(AgentConfigError, match=r"api_backend=responses") as info:
            await make_agent(**overrides).start(str(tmp_path))
        assert categorize_error(info.value, {"component": "agent"}) is ErrorCategory.AGENT_CONFIG_ERROR

    async def test_a_summary_on_bedrock_uses_the_default_backend(self, tmp_path, patch_exec) -> None:
        agent, _ = await _started(
            tmp_path, FakeProcess([]), patch_exec, base_url=BEDROCK_URL, model=BEDROCK_MODEL, reasoning_summary="auto"
        )
        entry = _config_doc(agent)["model"][BEDROCK_MODEL]
        assert entry["reasoning_summary"] == "auto"
        assert entry["api_backend"] == "responses"
        await agent.stop()

    @pytest.mark.parametrize(
        ("summary", "expected", "absent"),
        [
            (None, "CLI default summary is rejected with HTTP 400", "reasoning_summary '"),
            ("auto", "reasoning_summary 'auto' is rejected with HTTP 400", "CLI default"),
            ("none", "images in tool results are dropped", "HTTP 400"),
        ],
    )
    async def test_responses_on_foundry_warns_per_summary(
        self, tmp_path, patch_exec, caplog, summary, expected, absent
    ) -> None:
        agent, _ = await _started(
            tmp_path, FakeProcess([]), patch_exec, api_backend="responses", reasoning_summary=summary
        )
        assert "Azure Foundry" in caplog.text
        assert expected in caplog.text
        assert absent not in caplog.text
        await agent.stop()

    async def test_chat_on_foundry_does_not_warn(self, tmp_path, patch_exec, caplog) -> None:
        agent, _ = await _started(tmp_path, FakeProcess([]), patch_exec)
        assert "Azure Foundry" not in caplog.text
        await agent.stop()

    async def test_an_unpriced_model_warns_once_at_start(self, tmp_path, patch_exec, caplog) -> None:
        agent, _ = await _started(tmp_path, FakeProcess([]), patch_exec, model="my-grok-deployment")
        warnings = [r for r in caplog.records if "no rate-card entry" in r.getMessage()]
        assert len(warnings) == 1 and "my-grok-deployment" in warnings[0].getMessage()
        await agent.stop()

    async def test_a_priced_model_does_not_warn(self, tmp_path, patch_exec, caplog) -> None:
        agent, _ = await _started(tmp_path, FakeProcess([]), patch_exec)
        assert not [r for r in caplog.records if "no rate-card entry" in r.getMessage()]
        await agent.stop()

    async def test_environment_info(self, tmp_path, patch_exec) -> None:
        agent, _ = await _started(tmp_path, FakeProcess([]), patch_exec)
        info = agent.get_environment_info()
        assert info["grok_model"] == "grok-4.7"
        assert info["grok_effort"] == "low"
        assert info["grok_base_url_host"] == "example-resource.openai.azure.com"
        assert info["grok_session_id"] == agent._session_id
        assert info["grok_version"] == "grok 1.0.112 (87734434fd21)"
        assert info["system_prompt_semantics"] == "append"
        assert info["grok_api_backend"] == "chat_completions"
        assert "grok_reasoning_summary" not in info
        await agent.stop()

    async def test_environment_info_on_bedrock(self, tmp_path, patch_exec) -> None:
        agent, _ = await _started(tmp_path, FakeProcess([]), patch_exec, base_url=BEDROCK_URL, model=BEDROCK_MODEL)
        info = agent.get_environment_info()
        assert info["grok_api_backend"] == "responses"
        assert info["grok_reasoning_summary"] == "none"
        await agent.stop()

    async def test_a_hung_version_probe_is_killed(self, tmp_path, patch_exec, monkeypatch) -> None:
        hung = RunningProcess([])

        async def never(*_a: Any, **_k: Any) -> tuple[bytes, bytes]:
            await asyncio.sleep(3600)
            return b"", b""

        monkeypatch.setattr(hung, "communicate", never)
        monkeypatch.setattr("coder_eval.agents.grok_build_agent._VERSION_TIMEOUT_SECONDS", 0.05)
        patch_exec(FakeProcess([]), version_proc=hung)
        agent = make_agent()
        await agent.start(str(tmp_path))
        assert hung.killed
        assert "grok_version" not in agent.get_environment_info()
        await agent.stop()

    async def test_unenforced_fields_warn(self, tmp_path, patch_exec, caplog) -> None:
        agent, _ = await _started(tmp_path, FakeProcess([]), patch_exec, allowed_tools=["Bash"])
        assert "allowed_tools" in caplog.text
        await agent.stop()


def _config(**fields: Any) -> GrokBuildAgentConfig:
    return GrokBuildAgentConfig(type="grok-build", model="grok-4.7", **fields)


class TestBackendResolution:
    @pytest.mark.parametrize(
        ("fields", "written", "effective", "summary"),
        [
            ({"base_url": FOUNDRY_URL}, None, "chat_completions", None),
            ({}, None, "chat_completions", None),
            ({"base_url": BEDROCK_URL}, "responses", "responses", "none"),
            ({"base_url": BEDROCK_URL, "reasoning_summary": "auto"}, "responses", "responses", "auto"),
            (
                {"base_url": BEDROCK_URL, "api_backend": "chat_completions"},
                "chat_completions",
                "chat_completions",
                None,
            ),
            ({"base_url": BEDROCK_URL, "api_backend": "responses"}, "responses", "responses", "none"),
            ({"base_url": FOUNDRY_URL, "reasoning_summary": "none"}, None, "chat_completions", "none"),
        ],
    )
    def test_effective_values(self, fields, written, effective, summary) -> None:
        config = _config(**fields)
        assert _written_api_backend(config) == written
        assert _effective_api_backend(config) == effective
        assert _effective_reasoning_summary(config) == summary

    @pytest.mark.parametrize(
        ("fields", "inside"),
        [
            ({"base_url": FOUNDRY_URL}, False),
            ({}, False),
            ({"base_url": "https://api.x.ai/v1"}, False),
            ({"base_url": FOUNDRY_URL, "api_backend": "responses"}, True),
            ({"base_url": BEDROCK_URL}, True),
            ({"base_url": BEDROCK_URL, "api_backend": "chat_completions"}, True),
            ({"base_url": "https://gateway.example/v1"}, True),
            ({"base_url": "https://example.cognitiveservices.azure.com/openai/v1"}, False),
            ({"base_url": "https://example.openai.azure.us/openai/v1"}, False),
        ],
    )
    def test_reasoning_in_output(self, fields, inside) -> None:
        assert _reasoning_in_output(_config(**fields)) is inside


class TestCommunicate:
    async def test_happy_replay(self, tmp_path, patch_exec) -> None:
        agent, _ = await _started(tmp_path, FakeProcess(HAPPY_STREAM), patch_exec)
        record = await agent.communicate("go")
        assert record.crashed is False
        assert record.result_summary is not None and record.result_summary.subtype == AgentEndStatus.COMPLETED.value
        assert record.token_usage is not None and record.token_usage.uncached_input_tokens == 23832
        assert record.token_usage.output_tokens == 186 + 186
        await agent.stop()

    async def test_bedrock_counts_reasoning_inside_output(self, tmp_path, patch_exec) -> None:
        lines = [
            usage_line(100, 50, reasoning=30),
            end_line(usage={"input_tokens": 100, "output_tokens": 50, "reasoning_tokens": 30}),
        ]
        agent, _ = await _started(tmp_path, FakeProcess(lines), patch_exec, base_url=BEDROCK_URL, model=BEDROCK_MODEL)
        record = await agent.communicate("go")
        assert record.token_usage is not None and record.token_usage.output_tokens == 50
        await agent.stop()

    async def test_the_reasoning_switch_resets_on_the_next_turn(self, tmp_path, patch_exec, monkeypatch) -> None:
        turns = [
            FakeProcess([usage_line(10, 5, reasoning=8), end_line()]),
            FakeProcess([usage_line(10, 50, reasoning=30), end_line()]),
        ]
        agent, _ = await _started(tmp_path, FakeProcess([]), patch_exec, base_url=BEDROCK_URL, model=BEDROCK_MODEL)

        async def next_turn(*argv: str, **_kwargs: Any) -> FakeProcess:
            return FakeProcess([]) if "--version" in argv else turns.pop(0)

        monkeypatch.setattr(asyncio, "create_subprocess_exec", next_turn)
        first = await agent.communicate("go")
        second = await agent.communicate("again")
        assert first.token_usage is not None and first.token_usage.output_tokens == 13
        assert second.token_usage is not None and second.token_usage.output_tokens == 50
        await agent.stop()

    async def test_error_line_crashes_with_a_partial_record(self, tmp_path, patch_exec) -> None:
        lines = [usage_line(5, 1), error_line("Internal error: Unauthorized (401)")]
        agent, _ = await _started(tmp_path, FakeProcess(lines, returncode=1), patch_exec)
        with pytest.raises(AgentCrashError, match="Grok error: Internal error"):
            await agent.communicate("go")
        assert agent.pending_turn is not None and agent.pending_turn.crashed is True
        await agent.stop()

    @pytest.mark.parametrize(
        ("line", "category", "fragment"),
        [
            (
                nested_error_line(
                    "API error (status 400 Bad Request): invalid_request_error: Unsupported parameter: "
                    + "'messages[5].content[1]' is not supported with this model.",
                    http_status=400,
                ),
                ErrorCategory.AGENT_INVALID_OUTPUT,
                "Unsupported parameter",
            ),
            (
                nested_error_line(
                    "The model did not answer within 300s, the headless retry deadline.", error_kind="retry_deadline"
                ),
                ErrorCategory.AGENT_TIMEOUT,
                "did not answer within 300s",
            ),
            (nested_error_line("Unauthorized", http_status=401), ErrorCategory.AGENT_AUTH_ERROR, "Unauthorized"),
            (nested_error_line("Overloaded", http_status=503), ErrorCategory.AGENT_API_ERROR, "Overloaded"),
            (error_line("Internal error: Unauthorized (401)"), None, "Internal error: Unauthorized (401)"),
        ],
    )
    async def test_error_line_category(self, tmp_path, patch_exec, line, category, fragment) -> None:
        agent, _ = await _started(tmp_path, FakeProcess([usage_line(5, 1), line], returncode=1), patch_exec)
        with pytest.raises(AgentCrashError) as info:
            await agent.communicate("go")
        assert info.value.category is category
        assert str(info.value).startswith("Grok error: ")
        assert fragment in str(info.value)
        expected = category or ErrorCategory.AGENT_CRASH
        assert categorize_error(info.value, {"component": "agent"}) is expected
        assert agent.pending_turn is not None and agent.pending_turn.crashed is True
        await agent.stop()

    async def test_max_turn_requests_exit_one_is_not_a_crash(self, tmp_path, patch_exec) -> None:
        lines = [usage_line(5, 1), json.dumps({"type": "max_turns_reached"}), end_line("max_turn_requests")]
        agent, captured = await _started(tmp_path, FakeProcess(lines, returncode=1), patch_exec)
        record = await agent.communicate("go", max_turns=1)
        assert record.max_turns_exhausted is True
        assert record.crashed is False
        assert record.result_summary is not None
        assert record.result_summary.subtype == AgentEndStatus.MAX_TURNS_EXHAUSTED.value
        assert captured["argv"][captured["argv"].index("--max-turns") + 1] == "1"
        await agent.stop()

    async def test_non_zero_exit_without_events_crashes(self, tmp_path, patch_exec) -> None:
        agent, _ = await _started(tmp_path, FakeProcess([], returncode=2, stderr=b"fatal: boom"), patch_exec)
        with pytest.raises(AgentCrashError, match="fatal: boom"):
            await agent.communicate("go")
        await agent.stop()

    async def test_clean_exit_with_no_recognized_events_crashes(self, tmp_path, patch_exec) -> None:
        lines = [AVAILABLE_COMMANDS, '{"type": "brand_new"}', "not json"]
        agent, _ = await _started(tmp_path, FakeProcess(lines), patch_exec)
        with pytest.raises(AgentCrashError, match=r"no content events.*brand_new"):
            await agent.communicate("go")
        await agent.stop()

    async def test_renamed_content_events_crash_though_housekeeping_was_seen(self, tmp_path, patch_exec) -> None:
        renamed = [AVAILABLE_COMMANDS, json.dumps({"type": "plan"}), json.dumps({"type": "auto_compact_started"})]
        renamed += [line.replace('"type":"', '"type":"v2_') for line in HAPPY_STREAM[1:]]
        agent, _ = await _started(tmp_path, FakeProcess(renamed), patch_exec)
        with pytest.raises(AgentCrashError, match="no content events"):
            await agent.communicate("go")
        await agent.stop()

    async def test_non_object_json_is_named_in_the_drift_message(self, tmp_path, patch_exec) -> None:
        agent, _ = await _started(tmp_path, FakeProcess([AVAILABLE_COMMANDS, "[1, 2]", "7"]), patch_exec)
        with pytest.raises(AgentCrashError, match=r"<non-object JSON: int>, <non-object JSON: list>"):
            await agent.communicate("go")
        await agent.stop()

    async def test_a_clean_end_with_no_usage_anywhere_crashes(self, tmp_path, patch_exec) -> None:
        lines = [AVAILABLE_COMMANDS, text_line("done"), end_line("end_turn")]
        agent, _ = await _started(tmp_path, FakeProcess(lines), patch_exec)
        with pytest.raises(AgentCrashError, match="no line carried token usage"):
            await agent.communicate("go")
        assert agent.pending_turn is not None and agent.pending_turn.crashed is True
        await agent.stop()

    async def test_an_end_with_usage_but_no_usage_lines_is_not_a_crash(self, tmp_path, patch_exec) -> None:
        usage = {"input_tokens": 5, "output_tokens": 1}
        agent, _ = await _started(tmp_path, FakeProcess([text_line("done"), end_line("end_turn", usage)]), patch_exec)
        record = await agent.communicate("go")
        assert record.crashed is False
        await agent.stop()

    async def test_events_carry_the_session_id_as_thread_id(self, tmp_path, patch_exec) -> None:
        agent, _ = await _started(tmp_path, FakeProcess(HAPPY_STREAM), patch_exec)
        events = _Events()
        await agent.communicate("go", stream_callback=events)
        turn_events = [e for e in events.events if not isinstance(e, AgentStartEvent)]
        assert {e.thread_id for e in turn_events} == {agent._session_id}
        await agent.stop()

    async def test_timeout_kills_and_parks_a_partial(self, tmp_path, patch_exec) -> None:
        proc = RunningProcess([text_line("working")])
        agent, _ = await _started(tmp_path, proc, patch_exec)
        with pytest.raises(TurnTimeoutError):
            await agent.communicate("go", timeout=0.2)
        assert proc.terminated or proc.killed
        assert agent.pending_turn is not None and agent.pending_turn.crashed is True
        await agent.stop()

    async def test_should_stop_is_stopped_early(self, tmp_path, patch_exec) -> None:
        proc = RunningProcess([text_line("working"), tool_call_line("c1", "run_terminal_command", {"command": "x"})])
        agent, _ = await _started(tmp_path, proc, patch_exec)
        record = await agent.communicate("go", should_stop=lambda: True)
        assert record.result_summary is not None
        assert record.result_summary.subtype == AgentEndStatus.STOPPED_EARLY.value
        assert record.crashed is False
        assert proc.terminated
        await agent.stop()

    async def test_crash_then_success_in_one_agent(self, tmp_path, patch_exec) -> None:
        agent, _ = await _started(tmp_path, FakeProcess([error_line("boom")], returncode=1), patch_exec)
        with pytest.raises(AgentCrashError):
            await agent.communicate("go")
        patch_exec(FakeProcess(HAPPY_STREAM))
        record = await agent.communicate("again")
        assert record.crashed is False
        await agent.stop()

    async def test_communicate_before_start(self) -> None:
        with pytest.raises(RuntimeError, match="start"):
            await make_agent().communicate("go")


class TestGrokErrorDetail:
    @pytest.mark.parametrize(
        "message",
        [
            "boom",
            "Internal error: not json",
            "Internal error: [1, 2]",
            'Internal error: "just a string"',
        ],
    )
    def test_unparsable_messages_come_back_unchanged(self, message) -> None:
        assert _grok_error_detail(message) == (message, None)

    def test_missing_keys_keep_the_original_text(self) -> None:
        message = 'Internal error: {"other": 1}'
        assert _grok_error_detail(message) == (message, None)

    @pytest.mark.parametrize(
        ("status", "category"),
        [
            (400, ErrorCategory.AGENT_INVALID_OUTPUT),
            (404, ErrorCategory.AGENT_INVALID_OUTPUT),
            (413, ErrorCategory.AGENT_INVALID_OUTPUT),
            (422, ErrorCategory.AGENT_INVALID_OUTPUT),
            (401, ErrorCategory.AGENT_AUTH_ERROR),
            (403, ErrorCategory.AGENT_AUTH_ERROR),
            (402, ErrorCategory.AGENT_BILLING_ERROR),
            (429, ErrorCategory.AGENT_RATE_LIMIT),
            (408, None),
            (409, None),
            (503, ErrorCategory.AGENT_API_ERROR),
        ],
    )
    def test_status_category(self, status, category) -> None:
        message = "Internal error: " + json.dumps({"message": "m", "http_status": status})
        assert _grok_error_detail(message)[1] is category

    def test_the_retry_deadline_wins_over_the_status(self) -> None:
        message = "Internal error: " + json.dumps({"message": "m", "http_status": 400, "error_kind": "retry_deadline"})
        assert _grok_error_detail(message)[1] is ErrorCategory.AGENT_TIMEOUT

    def test_the_retry_deadline_names_the_grok_knob(self) -> None:
        message = "Internal error: " + json.dumps({"message": "m", "error_kind": "retry_deadline"})
        assert "-D agent.response_timeout=" in _grok_error_detail(message)[0]

    def test_the_reason_keeps_the_status_and_kind(self) -> None:
        message = "Internal error: " + json.dumps({"message": "Not Found", "http_status": 404, "error_kind": "api"})
        assert _grok_error_detail(message)[0] == "Not Found (error_kind=api, http_status=404)"

    def test_a_status_without_a_message_keeps_the_original_text(self) -> None:
        message = 'Internal error: {"http_status": 400}'
        assert _grok_error_detail(message) == (message, ErrorCategory.AGENT_INVALID_OUTPUT)

    @pytest.mark.parametrize("status", [True, "400", None])
    def test_a_non_int_status_is_ignored(self, status) -> None:
        message = "Internal error: " + json.dumps({"message": "m", "http_status": status})
        assert _grok_error_detail(message) == ("m", None)


class _StubbornProcess(RunningProcess):
    """Ignores SIGTERM; only SIGKILL ends it."""

    def terminate(self) -> None:
        self.terminated = True


class _StdoutHeldOpen(RunningProcess):
    """The CLI exits after its lines, but a child keeps the stdout pipe open."""

    async def wait(self) -> int:
        while self._lines:
            await asyncio.sleep(0.01)
        self.returncode = self._final_returncode
        return self.returncode


class _EofButAlive(FakeProcess):
    """Closes stdout, then never exits on its own."""

    def __init__(self, lines: list[str]) -> None:
        super().__init__(lines)
        self._exited = asyncio.Event()

    async def readline(self) -> bytes:
        return self._lines.pop(0) if self._lines else b""

    async def wait(self) -> int:
        await self._exited.wait()
        self.returncode = 0
        return 0

    def terminate(self) -> None:
        self.terminated = True
        self._exited.set()

    def kill(self) -> None:
        self.killed = True
        self._exited.set()


class _Events:
    def __init__(self) -> None:
        self.events: list[StreamEvent] = []

    def on_event(self, event: StreamEvent) -> None:
        self.events.append(event)


def _assert_crashed_end(agent: GrokBuildAgent, recorder: _Events, reason: str) -> None:
    assert agent.pending_turn is not None and agent.pending_turn.crashed is True
    assert reason in (agent.pending_turn.crash_reason or "")
    [end] = [e for e in recorder.events if isinstance(e, AgentEndEvent)]
    assert end.status is AgentEndStatus.CRASHED


@pytest.mark.skipif(os.name != "posix", reason="process-tree teardown is POSIX-only by design")
class TestProcessTreeTeardown:
    async def test_timeout_reaps_tool_shells_and_sweeps_the_group(self, tmp_path, patch_exec) -> None:
        proc = RunningProcess([text_line("working")])
        agent, captured = await _started(tmp_path, proc, patch_exec)
        with pytest.raises(TurnTimeoutError):
            await agent.communicate("go", timeout=0.2)
        assert captured["descendants"] == [proc.pid]
        assert (proc.pid, signal.SIGKILL) in captured["killpg"]
        assert agent._spawned_pgids == []
        await agent.stop()

    async def test_should_stop_reaps_tool_shells_and_sweeps_the_group(self, tmp_path, patch_exec) -> None:
        proc = RunningProcess([text_line("working")])
        agent, captured = await _started(tmp_path, proc, patch_exec)
        await agent.communicate("go", should_stop=lambda: True)
        assert captured["descendants"] == [proc.pid]
        assert (proc.pid, signal.SIGKILL) in captured["killpg"]
        await agent.stop()

    async def test_sigterm_ignored_escalates_to_sigkill(self, tmp_path, patch_exec, monkeypatch) -> None:
        monkeypatch.setattr(grok_build_agent, "TERM_GRACE_SECONDS", 0.05)
        proc = _StubbornProcess([text_line("working")])
        agent, _ = await _started(tmp_path, proc, patch_exec)
        with pytest.raises(TurnTimeoutError):
            await agent.communicate("go", timeout=0.2)
        assert proc.terminated and proc.killed
        await agent.stop()

    async def test_kill_sync_signals_pid_tree_and_group(self, tmp_path, patch_exec, monkeypatch) -> None:
        killed: list[tuple[int, int]] = []
        monkeypatch.setattr(os, "kill", lambda pid, sig: killed.append((pid, sig)))
        proc = RunningProcess([])
        agent, captured = await _started(tmp_path, proc, patch_exec)
        agent._process = proc  # type: ignore[assignment]
        agent._spawned_pgids = [proc.pid]

        agent.kill_sync()

        assert captured["descendants"] == [proc.pid]
        assert (proc.pid, signal.SIGKILL) in killed
        assert (proc.pid, signal.SIGKILL) in captured["killpg"]
        assert agent._spawned_pgids == []

    async def test_a_clean_exit_sweeps_and_forgets_its_group(self, tmp_path, patch_exec) -> None:
        proc = FakeProcess(HAPPY_STREAM)
        agent, captured = await _started(tmp_path, proc, patch_exec)
        await agent.communicate("go")
        assert captured["killpg"] == [(proc.pid, signal.SIGKILL)]
        assert captured["descendants"] == []
        assert agent._spawned_pgids == []
        await agent.stop()
        assert captured["killpg"] == [(proc.pid, signal.SIGKILL)]


class TestCrashBranches:
    async def test_post_exit_drain_is_bounded(self, tmp_path, patch_exec, monkeypatch) -> None:
        monkeypatch.setattr(grok_build_agent, "DRAIN_SECONDS", 0.1)
        proc = _StdoutHeldOpen([text_line("done"), usage_line(5, 1), end_line("end_turn")])
        agent, captured = await _started(tmp_path, proc, patch_exec)
        started = time.monotonic()
        record = await agent.communicate("go", timeout=10)
        assert time.monotonic() - started < 2.0
        assert record.crashed is False
        if os.name == "posix":
            assert (proc.pid, signal.SIGKILL) in captured["killpg"]
        await agent.stop()

    async def test_eof_without_exit_crashes(self, tmp_path, patch_exec, monkeypatch) -> None:
        monkeypatch.setattr(grok_build_agent, "TERM_GRACE_SECONDS", 0.05)
        proc = _EofButAlive([text_line("partial")])
        agent, _ = await _started(tmp_path, proc, patch_exec)
        events = _Events()
        with pytest.raises(AgentCrashError, match="closed its event stream but did not exit"):
            await agent.communicate("go", stream_callback=events)
        assert proc.terminated
        _assert_crashed_end(agent, events, "did not exit")
        await agent.stop()

    async def test_eof_without_exit_hits_the_deadline(self, tmp_path, patch_exec) -> None:
        proc = _EofButAlive([text_line("partial"), usage_line(5, 1)])
        agent, _ = await _started(tmp_path, proc, patch_exec)
        with pytest.raises(TurnTimeoutError):
            await agent.communicate("go", timeout=0.3)
        assert proc.terminated
        partial = agent.pending_turn
        assert partial is not None and partial.crashed is True
        assert partial.token_usage is not None and partial.token_usage.output_tokens > 0
        await agent.stop()

    async def test_spawn_failure_crashes_with_a_partial_record(self, tmp_path, patch_exec, monkeypatch) -> None:
        agent, _ = await _started(tmp_path, FakeProcess([]), patch_exec)

        async def failing_exec(*_argv: str, **_kwargs: Any) -> FakeProcess:
            raise OSError("exec format error")

        monkeypatch.setattr(asyncio, "create_subprocess_exec", failing_exec)
        events = _Events()
        with pytest.raises(AgentCrashError, match="Grok Build turn failed: exec format error"):
            await agent.communicate("go", stream_callback=events)
        _assert_crashed_end(agent, events, "exec format error")
        await agent.stop()

    async def test_external_cancel_reaps_and_parks_a_partial(self, tmp_path, patch_exec) -> None:
        proc = RunningProcess([text_line("working")])
        agent, captured = await _started(tmp_path, proc, patch_exec)
        events = _Events()
        turn = asyncio.ensure_future(agent.communicate("go", stream_callback=events))
        while proc._lines:
            await asyncio.sleep(0.01)
        await asyncio.sleep(0.05)
        turn.cancel()
        with pytest.raises(asyncio.CancelledError):
            await turn
        assert proc.killed
        _assert_crashed_end(agent, events, "turn cancelled")
        if os.name == "posix":
            assert captured["descendants"] == [proc.pid]
            assert (proc.pid, signal.SIGKILL) in captured["killpg"]
        await agent.stop()


class TestTeardown:
    async def test_stop_removes_grok_home_and_kill_does_not(self, tmp_path, patch_exec) -> None:
        agent, _ = await _started(tmp_path, FakeProcess([]), patch_exec)
        home = Path(agent._grok_home or "")
        await agent.kill()
        assert home.exists()
        await agent.stop()
        assert not home.exists()
        assert agent._grok_home is None

    async def test_stop_after_a_crashed_turn_removes_grok_home(self, tmp_path, patch_exec) -> None:
        agent, _ = await _started(tmp_path, FakeProcess([error_line("boom")], returncode=1), patch_exec)
        home = Path(agent._grok_home or "")
        with pytest.raises(AgentCrashError):
            await agent.communicate("go")
        await agent.stop()
        assert not home.exists()


class TestRegistration:
    def test_create_agent_and_parse_agent_config(self) -> None:
        from coder_eval.agents.registry import AgentRegistry, create_agent
        from coder_eval.models import parse_agent_config

        cfg = parse_agent_config(type="grok-build", model="grok-4.7")
        assert isinstance(cfg, GrokBuildAgentConfig)
        assert isinstance(create_agent(AgentKind.GROK_BUILD, cfg), GrokBuildAgent)
        assert "grok-build" in AgentRegistry.list_kinds()
        assert GrokBuildAgent.supports_cooperative_stop is True

    def test_task_definition_forwards_the_key_var(self) -> None:
        from coder_eval.isolation.egress import forwarded_env_names

        task = TaskDefinition.model_validate(
            {
                "task_id": "g",
                "description": "d",
                "initial_prompt": "p",
                "agent": {
                    "type": "grok-build",
                    "model": "grok-4.7",
                    "base_url": "https://example-resource.openai.azure.com/openai/v1",
                    "api_key_env": "AZURE_FOUNDRY_KEY",
                },
                "success_criteria": [],
            }
        )
        assert isinstance(task.agent, GrokBuildAgentConfig)
        assert "AZURE_FOUNDRY_KEY" not in forwarded_env_names(task, {})
        listed = {GROK_ENDPOINTS_ENV: "example-resource.openai.azure.com=AZURE_FOUNDRY_KEY"}
        assert "AZURE_FOUNDRY_KEY" in forwarded_env_names(task, listed)
