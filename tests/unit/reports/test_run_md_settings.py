"""`run.md`: the Agent Settings and Installed Tools sections.

The stored options are the JSON mapping a row carries, so the preset is written as that mapping.
"""

from __future__ import annotations

from typing import Any

import pytest

from coder_eval.reports.settings_view import collect_agent_settings_rows
from tests.unit.reports.conftest import render, row


_PRESET: dict[str, Any] = {"type": "preset", "preset": "claude_code", "exclude_dynamic_sections": True}


def test_generate_markdown_with_agent_settings() -> None:
    config = {
        "type": "claude-code",
        "permission_mode": "acceptEdits",
        "allowed_tools": ["Read", "Write", "Bash"],
        "model": "claude-sonnet-4-5-20250514",
    }

    md = render([row("task1", weighted_score=1.0, agent_config=config)])

    assert "## Agent Settings" in md
    assert "**Permission Mode**: acceptEdits" in md
    assert "**Allowed Tools**: Read, Write, Bash" in md
    assert "**Model**: claude-sonnet-4-5-20250514" in md


def test_generate_markdown_agent_settings_all_tools() -> None:
    config = {"type": "claude-code", "permission_mode": "bypassPermissions", "allowed_tools": None, "model": None}

    md = render([row("task1", weighted_score=1.0, agent_config=config)])

    assert "## Agent Settings" in md
    assert "**Permission Mode**: bypassPermissions" in md
    assert "**Allowed Tools**: (all)" in md
    assert "**Model**:" not in md.split("## Agent Settings", 1)[1]


def test_generate_markdown_with_sdk_options() -> None:
    options = {
        "permission_mode": "bypassPermissions",
        "allowed_tools": ["Read", "Write"],
        "model": "claude-sonnet-4-5-20250514",
        "max_turns": 50,
        "thinking": {"type": "enabled", "budget_tokens": 10000},
        "effort": "high",
        "mcp_servers": {"my-server": {"command": "node", "args": ["server.js"]}},
        "betas": ["context-1m-2025-08-07"],
        "max_budget_usd": 5.0,
    }

    md = render([row("task1", weighted_score=1.0, sdk_options=options)])

    assert "## Agent Settings" in md
    assert "**Permission Mode**: bypassPermissions" in md
    assert "**Allowed Tools**: Read, Write" in md
    assert "**Model**: claude-sonnet-4-5-20250514" in md
    assert "**Max Turns**: 50" in md
    assert "**Max Budget (USD)**: 5.0" in md
    assert "**Thinking**:" in md
    assert "**Effort**: high" in md
    assert "**MCP Servers**: my-server" in md
    assert "**Betas**: context-1m-2025-08-07" in md


def test_generate_markdown_sdk_options_preferred_over_agent_config() -> None:
    config = {"type": "claude-code", "permission_mode": "acceptEdits", "allowed_tools": None, "model": None}
    options = {
        "permission_mode": "bypassPermissions",
        "allowed_tools": ["Read"],
        "model": "claude-opus-4-20250514",
        "max_turns": 100,
    }

    md = render([row("task1", weighted_score=1.0, agent_config=config, sdk_options=options)])

    assert "**Permission Mode**: bypassPermissions" in md
    assert "**Allowed Tools**: Read" in md
    assert "**Model**: claude-opus-4-20250514" in md
    assert "**Max Turns**: 100" in md


def test_generate_markdown_sdk_options_defaults_hidden() -> None:
    options = {
        "permission_mode": "bypassPermissions",
        "allowed_tools": [],
        "model": None,
        "max_turns": None,
        "thinking": None,
        "effort": None,
        "mcp_servers": {},
        "betas": [],
        "max_budget_usd": None,
        "system_prompt": None,
    }

    md = render([row("task1", weighted_score=1.0, sdk_options=options)])

    assert "## Agent Settings" in md
    assert "**Permission Mode**: bypassPermissions" in md
    assert "**Allowed Tools**: (all)" in md
    for label in ("Max Turns", "Max Budget", "Thinking", "Effort", "MCP Servers", "Betas", "System Prompt"):
        assert f"**{label}" not in md


def test_agent_settings_rows_system_prompt_preset_shapes() -> None:
    """An append run stores a preset mapping: the appended text renders, never the mapping's repr;
    a bare preset has no row; a plain string is a replace run."""
    rows = dict(collect_agent_settings_rows({"system_prompt": _PRESET | {"append": "Be terse."}}, is_sdk=True))
    assert rows["System Prompt"] == "Be terse."
    assert "System Prompt Mode" not in rows

    rows = dict(collect_agent_settings_rows({"system_prompt": _PRESET}, is_sdk=True))
    assert "System Prompt" not in rows

    rows = dict(collect_agent_settings_rows({"system_prompt": "Grader."}, is_sdk=True))
    assert rows["System Prompt"] == "Grader."
    assert rows["System Prompt Mode"] == "replace"


def test_agent_settings_rows_prefer_the_recorded_semantics_marker() -> None:
    """The recorded mode wins over the stored shape, so a plain-string append run (Codex-style
    developer instructions) is not labelled ``replace``. The shape is only the fallback."""
    appended = {"system_prompt": _PRESET | {"append": "Be terse."}}
    rows = dict(collect_agent_settings_rows(appended, is_sdk=True, system_prompt_semantics="append"))
    assert rows["System Prompt Mode"] == "append"

    plain = {"system_prompt": "Be terse."}
    rows = dict(collect_agent_settings_rows(plain, is_sdk=True, system_prompt_semantics="append"))
    assert rows["System Prompt Mode"] == "append"

    rows = dict(collect_agent_settings_rows(plain, is_sdk=True))
    assert rows["System Prompt Mode"] == "replace"


def test_generate_markdown_system_prompt_preset_not_dict_repr() -> None:
    def options(system_prompt: dict[str, Any]) -> dict[str, Any]:
        return {"permission_mode": "bypassPermissions", "allowed_tools": [], "system_prompt": system_prompt}

    md = render([row("task1", weighted_score=1.0, sdk_options=options(_PRESET | {"append": "You are careful."}))])
    assert "**System Prompt**: You are careful." in md
    assert "{'type': 'preset'" not in md

    md = render([row("task1", weighted_score=1.0, sdk_options=options(_PRESET))])
    assert "**System Prompt**" not in md


def test_generate_markdown_no_agent_settings() -> None:
    assert "## Agent Settings" not in render([row("task1", weighted_score=1.0)])


def test_generate_markdown_with_installed_tools() -> None:
    tools = {"@uipath/cli": "0.1.5"}
    md = render([row("task1", installed_tools=tools), row("task2", installed_tools=tools)])

    assert "## Installed Tools" in md
    assert "| Task ID | Tool | Version |" in md
    assert "| task1 | @uipath/cli | 0.1.5 |" in md
    assert "| task2 | @uipath/cli | 0.1.5 |" in md


def test_generate_markdown_installed_tools_multiple_per_task() -> None:
    md = render([row("task1", installed_tools={"@uipath/cli": "0.1.5", "@uipath/sdk": "2.0.0"})])

    assert "## Installed Tools" in md
    assert "| task1 | @uipath/sdk | 2.0.0 |" in md
    assert "| task1 | @uipath/cli | 0.1.5 |" in md


def test_generate_markdown_no_installed_tools() -> None:
    assert "## Installed Tools" not in render([row("task1", weighted_score=1.0)])


@pytest.mark.parametrize("settings", [{"permission_mode": None}, {}], ids=["null", "missing"])
def test_a_harness_with_no_mode_renders_n_a(settings: dict[str, object]) -> None:
    assert dict(collect_agent_settings_rows(settings, is_sdk=False))["Permission Mode"] == "N/A"


@pytest.mark.parametrize(
    ("config", "line"),
    [
        ({"type": "codex", "model": "gpt-6.1-sol", "effort": "high"}, ("Effort", "high")),
        ({"type": "pi", "thinking_level": "medium"}, ("Thinking Level", "medium")),
        ({"type": "opencode", "variant": "max"}, ("Variant", "max")),
        ({"type": "claude-code", "sdk_options": {"effort": "low"}}, ("Effort", "low")),
    ],
    ids=["effort", "thinking-level", "variant", "effort-in-sdk-options"],
)
def test_a_harness_effort_field_shows_from_its_agent_config(config: dict[str, Any], line: tuple[str, str]) -> None:
    rows = collect_agent_settings_rows(config, is_sdk=False)

    assert [row for row in rows if row[0] == line[0]] == [line]


def test_the_effort_lines_follow_the_model_line() -> None:
    labels = [label for label, _ in collect_agent_settings_rows({"model": "m", "effort": "high"}, is_sdk=False)]

    assert labels.index("Effort") == labels.index("Model") + 1


def test_an_unset_effort_field_has_no_line() -> None:
    config = {"type": "opencode", "variant": None, "sdk_options": {"effort": None}}

    labels = {label for label, _ in collect_agent_settings_rows(config, is_sdk=False)}

    assert labels.isdisjoint({"Effort", "Thinking Level", "Variant"})


def test_a_stored_launch_options_effort_shows_once() -> None:
    rows = collect_agent_settings_rows({"permission_mode": "default", "effort": "high"}, is_sdk=True)

    assert [row for row in rows if row[0] == "Effort"] == [("Effort", "high")]
