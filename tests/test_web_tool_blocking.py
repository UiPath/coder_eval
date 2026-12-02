"""Web tools that the tool allowlists leave out are switched off on every harness that has a switch."""

from __future__ import annotations

import json
from typing import Any

import pytest

from coder_eval.agents.opencode_agent import OpenCodeAgent
from coder_eval.agents.pi_agent import PiAgent
from coder_eval.models import AgentKind, parse_agent_config


_NO_WEB = ["Bash", "Read", "Write", "Edit", "Glob", "Grep"]


class TestPermitsTool:
    @pytest.mark.parametrize(
        ("allowed", "disallowed", "permitted"),
        [
            (None, None, True),
            ([], None, True),
            (_NO_WEB, None, False),
            ([*_NO_WEB, "WebFetch"], None, True),
            ([*_NO_WEB, "WebFetch(domain:example.com)"], None, True),
            (None, ["WebFetch"], False),
            ([*_NO_WEB, "WebFetch"], ["WebFetch"], False),
        ],
    )
    def test_web_fetch(self, allowed, disallowed, permitted):
        config = parse_agent_config(type=AgentKind.CLAUDE_CODE, allowed_tools=allowed, disallowed_tools=disallowed)
        assert config.permits_tool("WebFetch") is permitted


class TestCodex:
    def _config(self, **kwargs: Any) -> dict[str, Any]:
        pytest.importorskip("openai_codex")
        from coder_eval.agents.codex_agent import CodexAgent

        return CodexAgent(parse_agent_config(type=AgentKind.CODEX, **kwargs))._build_thread_options().get("config", {})

    def test_an_allowlist_without_web_search_disables_it(self):
        assert self._config(allowed_tools=_NO_WEB)["web_search"] == "disabled"

    def test_a_denied_web_search_disables_it(self):
        assert self._config(disallowed_tools=["WebSearch"])["web_search"] == "disabled"

    def test_no_tool_lists_leave_it_on(self):
        assert "web_search" not in self._config()

    def test_an_allowed_web_search_leaves_it_on(self):
        assert "web_search" not in self._config(allowed_tools=[*_NO_WEB, "WebSearch"])


class TestOpenCode:
    def _config_content(self, monkeypatch: pytest.MonkeyPatch, inherited: str | None = None, **kwargs: Any):
        if inherited is None:
            monkeypatch.delenv("OPENCODE_CONFIG_CONTENT", raising=False)
        else:
            monkeypatch.setenv("OPENCODE_CONFIG_CONTENT", inherited)
        agent = OpenCodeAgent(parse_agent_config(type=AgentKind.OPENCODE, model="p/m", **kwargs), task_id="t1")
        content = agent._build_env().get("OPENCODE_CONFIG_CONTENT")
        return None if content is None else json.loads(content)

    def test_an_allowlist_without_web_tools_denies_them(self, monkeypatch):
        config = self._config_content(monkeypatch, allowed_tools=_NO_WEB)
        assert config["permission"] == {"webfetch": "deny", "websearch": "deny", "codesearch": "deny"}

    def test_only_the_left_out_tool_is_denied(self, monkeypatch):
        config = self._config_content(monkeypatch, allowed_tools=[*_NO_WEB, "WebSearch"])
        assert config["permission"] == {"webfetch": "deny"}

    def test_an_inherited_config_is_merged_into(self, monkeypatch):
        inherited = json.dumps({"permission": {"bash": "ask"}, "theme": "x"})
        config = self._config_content(monkeypatch, inherited, disallowed_tools=["WebFetch"])
        assert config == {"permission": {"bash": "ask", "webfetch": "deny"}, "theme": "x"}

    def test_an_inherited_permission_string_keeps_applying_to_every_other_tool(self, monkeypatch):
        config = self._config_content(monkeypatch, json.dumps({"permission": "ask"}), disallowed_tools=["WebFetch"])
        assert config["permission"] == {"*": "ask", "webfetch": "deny"}

    def test_no_tool_lists_leave_the_config_alone(self, monkeypatch):
        assert self._config_content(monkeypatch) is None


class TestPi:
    def _argv(self, tmp_path: Any, **kwargs: Any) -> list[str]:
        agent = PiAgent(parse_agent_config(type=AgentKind.PI, **kwargs))
        agent._session_dir = str(tmp_path)
        agent._session_id = "s1"
        return agent._build_argv("go")

    def test_an_allowlist_without_web_fetch_excludes_it(self, tmp_path):
        argv = self._argv(tmp_path, allowed_tools=_NO_WEB)
        assert argv[argv.index("--exclude-tools") + 1] == "webfetch"

    def test_an_allowed_web_fetch_is_kept(self, tmp_path):
        assert "--exclude-tools" not in self._argv(tmp_path, allowed_tools=[*_NO_WEB, "WebFetch"])
