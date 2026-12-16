"""Web tools that the tool allowlists leave out are switched off on every harness that has a switch."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from coder_eval.agents.grok_build_agent import GrokBuildAgent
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
            (None, ["WebFetch"], False),
            ([*_NO_WEB, "WebFetch"], ["WebFetch"], False),
        ],
    )
    def test_web_fetch(self, allowed, disallowed, permitted):
        config = parse_agent_config(type=AgentKind.CLAUDE_CODE, allowed_tools=allowed, disallowed_tools=disallowed)
        assert config.permits_tool("WebFetch") is permitted
        assert config.permits_tool("WebFetch", scopes=True) is permitted

    @pytest.mark.parametrize(
        ("allowed", "disallowed", "scopes", "permitted"),
        [
            ([*_NO_WEB, "WebFetch(domain:example.com)"], None, True, True),
            ([*_NO_WEB, "WebFetch(domain:example.com)"], None, False, False),
            (None, ["WebFetch(domain:example.com)"], True, True),
            (None, ["WebFetch(domain:example.com)"], False, False),
        ],
    )
    def test_a_scoped_entry_restricts_unless_the_harness_scopes(self, allowed, disallowed, scopes, permitted):
        config = parse_agent_config(type=AgentKind.CLAUDE_CODE, allowed_tools=allowed, disallowed_tools=disallowed)
        assert config.permits_tool("WebFetch", scopes=scopes) is permitted

    @pytest.mark.parametrize(
        ("allowed", "disallowed", "permitted"),
        [
            (["shell", "web_search"], None, True),
            (None, ["WebSearch"], False),
            (None, ["web_search"], False),
            (["shell"], None, False),
        ],
    )
    def test_an_alias_names_the_same_tool(self, allowed, disallowed, permitted):
        config = parse_agent_config(type=AgentKind.CODEX, allowed_tools=allowed, disallowed_tools=disallowed)
        assert config.permits_tool("WebSearch", "web_search") is permitted


class TestRefusedWebTools:
    def test_canonical_names(self):
        config = parse_agent_config(type=AgentKind.CLAUDE_CODE, allowed_tools=[*_NO_WEB, "WebSearch"])
        assert config.refused_web_tools() == ["WebFetch"]

    def test_native_names(self):
        config = parse_agent_config(type=AgentKind.OPENCODE, model="p/m", allowed_tools=[*_NO_WEB, "webfetch"])
        native = {"bash": "Bash", "webfetch": "WebFetch", "websearch": "WebSearch"}
        assert config.refused_web_tools(native) == ["websearch"]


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

    def test_codex_s_own_name_for_it_leaves_it_on(self):
        assert "web_search" not in self._config(allowed_tools=["shell", "web_search"])

    def test_an_allowed_web_fetch_leaves_it_on_because_it_also_opens_pages(self):
        assert "web_search" not in self._config(allowed_tools=[*_NO_WEB, "WebFetch"])

    def test_a_denied_web_fetch_disables_it(self):
        assert self._config(disallowed_tools=["WebFetch"])["web_search"] == "disabled"


class TestOpenCode:
    def _config_content(
        self,
        monkeypatch: pytest.MonkeyPatch,
        inherited: str | None = None,
        skill_dirs: list[str] | None = None,
        **kwargs: Any,
    ) -> dict[str, Any] | None:
        if inherited is None:
            monkeypatch.delenv("OPENCODE_CONFIG_CONTENT", raising=False)
        else:
            monkeypatch.setenv("OPENCODE_CONFIG_CONTENT", inherited)
        agent = OpenCodeAgent(parse_agent_config(type=AgentKind.OPENCODE, model="p/m", **kwargs), task_id="t1")
        agent._skill_dirs = list(skill_dirs or [])
        content = agent._build_env().get("OPENCODE_CONFIG_CONTENT")
        return None if content is None else json.loads(content)

    def test_skills_and_web_denials_are_both_written(self, monkeypatch):
        config = self._config_content(monkeypatch, skill_dirs=["/skills/a"], allowed_tools=[*_NO_WEB, "Skill"])
        assert config == {
            "skills": {"paths": ["/skills/a"]},
            "permission": {"webfetch": "deny", "websearch": "deny", "codesearch": "deny"},
        }

    def test_the_denials_are_the_last_rules(self, monkeypatch):
        """OpenCode applies the last rule that matches, so an inherited later `*` must not win."""
        inherited = json.dumps({"permission": {"webfetch": "ask", "*": "allow"}})
        config = self._config_content(monkeypatch, inherited, disallowed_tools=["WebFetch"])
        assert list(config["permission"].items()) == [("*", "allow"), ("webfetch", "deny")]

    def test_an_inherited_permission_of_another_type_is_dropped_with_a_warning(self, monkeypatch, caplog):
        config = self._config_content(monkeypatch, json.dumps({"permission": ["x"]}), disallowed_tools=["WebFetch"])
        assert config["permission"] == {"webfetch": "deny"}
        assert "is not an object or a string" in caplog.text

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
    def _argv(self, tmp_path: Path, **kwargs: Any) -> list[str]:
        agent = PiAgent(parse_agent_config(type=AgentKind.PI, **kwargs))
        agent._session_dir = str(tmp_path)
        agent._session_id = "s1"
        return agent._build_argv("go")

    @pytest.mark.parametrize(
        ("allowed", "disallowed"),
        [(_NO_WEB, None), (None, ["WebFetch"]), (None, ["WebFetch(domain:example.com)"])],
    )
    def test_a_refused_web_fetch_is_excluded(self, tmp_path, allowed, disallowed):
        argv = self._argv(tmp_path, allowed_tools=allowed, disallowed_tools=disallowed)
        assert argv[argv.index("--exclude-tools") + 1] == "webfetch"

    def test_a_permitted_web_fetch_is_kept(self, tmp_path):
        assert "--exclude-tools" not in self._argv(tmp_path, allowed_tools=[*_NO_WEB, "WebFetch"])


class TestGrokBuild:
    def _argv(self, tmp_path: Path, **kwargs: Any) -> list[str]:
        agent = GrokBuildAgent(parse_agent_config(type=AgentKind.GROK_BUILD, **kwargs))
        agent.working_directory = str(tmp_path)
        agent._grok_home = str(tmp_path)
        agent._session_id = "s1"
        return agent._build_argv("prompt.txt", None)

    @pytest.mark.parametrize(("allowed", "disallowed"), [(_NO_WEB, None), (None, ["WebSearch"])])
    def test_a_refused_web_search_is_switched_off(self, tmp_path, allowed, disallowed):
        assert "--disable-web-search" in self._argv(tmp_path, allowed_tools=allowed, disallowed_tools=disallowed)

    def test_a_permitted_web_search_is_kept(self, tmp_path):
        argv = self._argv(tmp_path, allowed_tools=[*_NO_WEB, "WebSearch"])
        assert "--disable-web-search" not in argv
        assert argv[argv.index("--disallowed-tools") + 1] == "web_fetch"

    def test_refused_web_tools_are_removed_by_native_id(self, tmp_path):
        argv = self._argv(tmp_path, allowed_tools=_NO_WEB)
        assert argv[argv.index("--disallowed-tools") + 1] == "web_search,web_fetch"

    def test_no_tool_lists_keep_web_search(self, tmp_path):
        assert "--disable-web-search" not in self._argv(tmp_path)
