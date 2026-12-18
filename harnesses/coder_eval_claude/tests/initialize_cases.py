"""The launches whose argv and ``initialize`` request are recorded in ``initialize_goldens/``.

Each case is one `LaunchSpec`: the option shapes of the conformance and launch suites, the
judge's own config with its verdict tool, and the wider shapes no suite builds (a resume, the
Bedrock and LiteLLM routes, the ``sdk_options`` that render flags). A golden holds what the SDK
in the host rendered for the case; `test_claude_adapter.py` holds the adapter to it.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from coder_eval.spi import BedrockRoute, LaunchSpec, LiteLLMRoute, PermissionMode, Settings
from coder_eval.testing.conformance import conformance_spec, judge_spec
from coder_eval_claude.config import ClaudeCodeAgentConfig


GOLDENS = Path(__file__).parent / "initialize_goldens"
"""One ``<case>.json`` per case: ``{"argv": [...], "initialize": {...}, "stdin": [...]}``, each
``request_id`` masked; ``stdin`` is every line the SDK wrote to the CLI, in order."""

WORKSPACE = "/workspace/claude"
"""The workspace a case names. Neither the argv nor the ``initialize`` request carries it."""

MASKED_ID = "<request_id>"
"""What a golden's ``request_id`` is replaced with: the SDK draws a new one per request."""

MARKER = "CONFORMANCE-MARKER-7f3a"
STAGED = ("/staged/plugins/probe-skill", "/staged/plugins/second")
TOKEN = "sk-not-a-real-token-0003"  # noqa: S105 — a fake value the argv must never carry


def _judge() -> LaunchSpec:
    """The agent judge's own launch: the floor forced on the default judge config, and its verdict tool."""
    return judge_spec(ClaudeCodeAgentConfig(type="claude-code"), workspace_cwd=WORKSPACE)


def _claude(spec_fields: Mapping[str, Any] | None = None, **config: Any) -> Callable[[], LaunchSpec]:
    def make() -> LaunchSpec:
        agent = ClaudeCodeAgentConfig(type="claude-code", **config)
        return conformance_spec(agent, workspace_cwd=WORKSPACE, **(spec_fields or {}))

    return make


CASES: Mapping[str, Callable[[], LaunchSpec]] = {
    "default": _claude(),
    "model": _claude(model="claude-haiku-4-5-20251001"),
    "system_prompt_append": _claude(system_prompt=MARKER),
    "system_prompt_replace": _claude(system_prompt=MARKER, system_prompt_mode="replace"),
    "plugin_skills": _claude({"staged_plugin_dirs": STAGED}),
    "allowed_tools": _claude(allowed_tools=["Bash", "Read"]),
    "allowed_tools_rules_and_mcp": _claude(allowed_tools=["Bash(git:*)", "Read", "mcp__server__tool"]),
    "allowed_tools_empty": _claude(allowed_tools=[]),
    "disallowed_tools": _claude(disallowed_tools=["WebFetch", "Agent"]),
    **{f"permission_mode_{mode.value}": _claude(permission_mode=mode) for mode in PermissionMode},
    "settings_dict": _claude(claude_settings={"permissions": {"deny": [f"Read({MARKER}/**)"]}}),
    "settings_path": _claude(claude_settings="/path/to/settings.json"),
    "setting_sources_empty": _claude(setting_sources=[]),
    "setting_sources_two": _claude(setting_sources=["project", "user"]),
    "sdk_options_effort": _claude(sdk_options={"effort": "low"}),
    "sdk_options_wide": _claude(
        sdk_options={
            "max_turns": 3,
            "betas": ["context-1m-2025-08-07"],
            "fallback_model": "claude-haiku-4-5-20251001",
            "max_thinking_tokens": 2000,
            "verbatim_prompts": True,
        }
    ),
    "resume": _claude({"session": "11111111-2222-3333-4444-555555555555"}),
    "bedrock": _claude(
        {
            "route": BedrockRoute(region="us-east-1", model="anthropic.claude-haiku"),
            "settings": Settings(aws_bearer_token_bedrock=TOKEN),
        },
        model="claude-sonnet-4-6",
    ),
    "litellm": _claude(
        {
            "route": LiteLLMRoute(model="claude-haiku-4-5-20251001"),
            "settings": Settings(litellm_base_url="https://gw.example", litellm_auth_token=TOKEN),
        }
    ),
    "isolation_container": _claude({"isolation": "container"}),
    "judge": _judge,
}
"""Each case's spec, by the golden's file name."""


def golden(name: str) -> dict[str, Any]:
    """The recorded ``argv`` and ``initialize`` body of case ``name``."""
    return json.loads((GOLDENS / f"{name}.json").read_text(encoding="utf-8"))


def masked(stdin_lines: list[str]) -> list[dict[str, Any]]:
    """Every line an SDK wrote to the CLI, parsed, with a request's ``request_id`` masked."""
    found = [json.loads(text) for text in stdin_lines]
    return [{**payload, "request_id": MASKED_ID} if "request_id" in payload else payload for payload in found]


def masked_initialize(stdin_lines: list[str]) -> dict[str, Any]:
    """The one ``initialize`` control request among the lines an SDK wrote, its ``request_id`` masked.

    Raises:
        AssertionError: the lines hold no ``initialize`` request, or more than one.
    """
    found = [
        payload
        for payload in masked(stdin_lines)
        if payload.get("type") == "control_request" and payload["request"].get("subtype") == "initialize"
    ]
    assert len(found) == 1, f"expected one initialize request, found {len(found)} in {stdin_lines}"
    return found[0]
