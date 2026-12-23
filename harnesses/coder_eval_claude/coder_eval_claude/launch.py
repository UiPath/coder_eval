"""The `ClaudeAgentOptions` one attempt runs under, as data, and the overlay the CLI is spawned with.

`options_data` gives the options as JSON values, the fields the framework owns set and
`agent.sdk_options` splatted last; `coder_eval_claude/adapter.py` rebuilds `ClaudeAgentOptions`
from it, renders the argv with the SDK's own command builder and runs the client, so the argv and
the client read one set of options. `offered_tools` derives the offered set (``--tools``) from
``allowed_tools``, and ``allowed_tools`` gains the workspace search rules when nothing restricts. `overlay`
is what the launch adds to the environment's own mapping: the route's own variables, the SDK's
entrypoint markers and the sandbox marker, and nothing of the host's — `PATH` travels as
`path_prepend` and `HOME` is the runner's. `root_host_refusal` is the CLI's own root check, made
before a host turn launches: a real uid of 0, ``bypassPermissions``, ``IS_SANDBOX`` not exactly ``1``
and ``CLAUDE_CODE_BUBBLEWRAP`` not truthy.

A credential value may sit in the overlay (the session sends it in the adapter's credentials
message); it must never reach the options, the argv, a log line or a stored record.

Rationale: docs/adr/0017-the-claude-code-harness.md#root-host-needs-is-sandbox
"""

from __future__ import annotations

import json
import os
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from coder_eval.spi import (
    PERMISSION_RULE,
    ApiRoute,
    BaseAgentConfig,
    BedrockRoute,
    DirectRoute,
    LaunchSpec,
    LiteLLMRoute,
    PermissionMode,
    Settings,
    SettingSource,
    to_bedrock_inference_profile,
)
from coder_eval_claude.config import ClaudeCodeAgentConfig
from coder_eval_claude.contract import SERVER_NAME
from coder_eval_claude.settings import ClaudeSettings


MCP_PREFIX = "mcp__"
"""An MCP tool's name prefix: ``--tools`` restricts the built-in tools only."""

ALWAYS_DENIED: tuple[str, ...] = ("ToolSearch", "Monitor")
"""Denied on every turn: ``ToolSearch``, so the Bedrock backend offers the same tool vocabulary as the
others; ``Monitor``, because it runs its command in the background whatever
``CLAUDE_CODE_DISABLE_BACKGROUND_TASKS`` says (ADR 0017#background-tasks-off)."""

SEARCH_RULES: tuple[str, ...] = ("Glob(./**)", "Grep(./**)")
"""Pre-approved when no built-in tool is restricted, which is an unset or empty list: CLI 2.1.346
offers Glob and Grep only when --allowedTools names them, and the rule approves them inside the
working directory only (ADR 0017#search-tools-always-approved). Under ``default`` or ``acceptEdits``
the CLI refuses a search outside it, as it refuses a ``Read`` there; under ``bypassPermissions``
every path is approved. A denied name stays denied, because the CLI's deny wins."""

DEFAULT_SETTING_SOURCES: list[SettingSource] = ["project"]
"""What an unset ``setting_sources`` becomes, so ``.mcp.json`` is still discovered."""

SDK_PACKAGE = "claude-agent-sdk"
"""The distribution the adapter reads a private method of."""

PINNED_SDK_VERSION = "0.2.193"
"""The SDK the adapter's `argv_of` reads a private method of. Re-verify `_build_command` before bumping it."""

RELAYED_SERVER: dict[str, Any] = {"type": "sdk", "name": SERVER_NAME}
"""The ``mcp_servers`` entry the adapter turns into the server over the relayed tools."""

SANDBOX_ON = "1"
"""The one ``IS_SANDBOX`` value CLI 2.1.346 reads as a sandbox at its root check: it compares the
raw string, so neither ``true`` nor a ``1`` with a space around it counts."""

BUBBLEWRAP_ON = frozenset({"1", "true", "yes", "on"})
"""The ``CLAUDE_CODE_BUBBLEWRAP`` values CLI 2.1.346 reads as true, after it lower-cases and strips the value."""

ROOT_HOST_REFUSAL = (
    "Claude Code refuses bypassPermissions as root outside a container: export IS_SANDBOX=1 on a "
    + "disposable host, or set agent.permission_mode: acceptEdits"
)
"""Why a root host turn does not launch: the message names the operator's two usual ways out."""


def options_data(spec: LaunchSpec) -> dict[str, Any]:
    """The vendor options for one attempt as JSON values: the config's uniform fields plus its `sdk_options`.

    Every framework-owned field is set here and `sdk_options` cannot name one (the config model
    refuses those keys), so the splat can only add a field coder-eval does not own; its values pass
    as written. An owned field left at the SDK's default is left out. The overlay is not an option:
    it travels on the launch.

    Raises:
        TypeError: the plan resolved another kind's config.
    """
    config = spec.config_as(ClaudeCodeAgentConfig)
    data: dict[str, Any] = {
        "cwd": Path(spec.workspace_cwd).as_posix(),
        "permission_mode": config.permission_mode.value if config.permission_mode is not None else None,
        "tools": offered_tools(config.allowed_tools),
        "allowed_tools": _allowed(config),
        "disallowed_tools": _disallowed(config),
        "model": effective_model(config, spec.route),
        "plugins": [{"type": "local", "path": path} for path in spec.staged_plugin_dirs] or None,
        "include_partial_messages": True,
        "system_prompt": system_prompt(config),
        "setting_sources": _setting_sources(config),
        "resume": spec.session,
        "settings": _settings_value(config),
        "mcp_servers": {SERVER_NAME: dict(RELAYED_SERVER)} if spec.in_process_tools else None,
    }
    return {**{name: value for name, value in data.items() if value is not None}, **config.sdk_options}


def root_host_refusal(spec: LaunchSpec) -> str | None:
    """`ROOT_HOST_REFUSAL` when the CLI would refuse the turn as root, else ``None``.

    A host turn as root (the real uid) under ``bypassPermissions`` needs, in the kind's own
    settings, ``IS_SANDBOX`` set to exactly `SANDBOX_ON` or ``CLAUDE_CODE_BUBBLEWRAP`` set to a
    value in `BUBBLEWRAP_ON`; a container turn gets ``IS_SANDBOX`` from `overlay`.

    Raises:
        TypeError: the plan resolved another kind's config.
    """
    config = spec.config_as(ClaudeCodeAgentConfig)
    settings = ClaudeSettings.of(spec.harness_settings)
    if (
        spec.isolation == "none"
        and _host_uid() == 0
        and config.permission_mode == PermissionMode.BYPASS_PERMISSIONS
        and settings.is_sandbox != SANDBOX_ON
        and (settings.claude_code_bubblewrap or "").strip().lower() not in BUBBLEWRAP_ON
    ):
        return ROOT_HOST_REFUSAL
    return None


def _host_uid() -> int | None:
    """The host's real uid, as the CLI reads it; ``None`` on Windows, which has none."""
    if sys.platform == "win32":
        return None
    return os.getuid()


def offered_tools(allowed: Sequence[str] | None) -> list[str] | None:
    """The built-in tools the CLI offers (``--tools``) for ``allowed_tools``, or ``None`` for its own set.

    Each entry once, in order: a permission rule gives its tool, an ``mcp__`` name is left out
    (its server offers it), and any other name passes as written. A list with no built-in name
    left offers no built-in tool; an unset or empty one restricts nothing.
    """
    if not allowed:
        return None
    offered: list[str] = []
    for name in allowed:
        if name.startswith(MCP_PREFIX):
            continue
        rule = PERMISSION_RULE.fullmatch(name)
        tool = rule["tool"] if rule is not None else name
        if tool not in offered:
            offered.append(tool)
    return offered


def _allowed(config: ClaudeCodeAgentConfig) -> list[str] | None:
    listed = list(config.allowed_tools or [])
    if offered_tools(listed) is None:
        listed += SEARCH_RULES
    return listed or None


def overlay(spec: LaunchSpec) -> dict[str, str]:
    """The environment overlay the CLI is spawned with: the route's variables and the markers.

    The environment puts it on top of its own mapping: locally the host's less `CLAUDECODE`, so
    the overlay does not filter `CLAUDECODE` itself. The OTEL trace carrier is not reproduced
    because coder-eval emits no spans, and neither is ``CLAUDE_CODE_SDK_READS_SESSION_STATE``,
    which the SDK's own spawn sets. Background tasks are off: a turn ends at its `result`
    line, so a sub-agent or a command the CLI moved to the background would be cut off. No task
    field sets the compact window, so a host value must not cap a run that the record shows as
    uncapped: the overlay blanks it, which the CLI reads as unset.
    """
    config = spec.config_as(ClaudeCodeAgentConfig)
    env = _route_env(spec.route, spec.settings)
    model = effective_model(config, spec.route)
    if model and not isinstance(spec.route, DirectRoute | None):
        env["ANTHROPIC_MODEL"] = model
    env["CLAUDE_CODE_ENTRYPOINT"] = "sdk-py"
    env["CLAUDE_AGENT_SDK_VERSION"] = PINNED_SDK_VERSION
    env["PWD"] = spec.workspace_cwd
    env["CLAUDE_CODE_DISABLE_BACKGROUND_TASKS"] = "1"
    env["CLAUDE_CODE_AUTO_COMPACT_WINDOW"] = ""
    if config.sdk_options.get("enable_file_checkpointing"):
        env["CLAUDE_CODE_ENABLE_SDK_FILE_CHECKPOINTING"] = "true"
    if spec.isolation == "container":
        env["IS_SANDBOX"] = SANDBOX_ON
    if spec.cost_tag is not None:
        header, value = spec.cost_tag.header()
        env["ANTHROPIC_CUSTOM_HEADERS"] = f"{header}: {value}"
    return env


def effective_model(config: BaseAgentConfig, route: ApiRoute | None) -> str | None:
    """The model that actually goes on the wire: the config's, else the route's default.

    On Bedrock a bare alias is qualified with the region's inference-profile prefix, so one
    configured value works across regions.
    """
    asked = config.model
    if isinstance(route, BedrockRoute):
        return to_bedrock_inference_profile(asked, route.region) or route.model
    if isinstance(route, LiteLLMRoute | DirectRoute):
        return asked or route.model
    return asked


def system_prompt(config: ClaudeCodeAgentConfig) -> str | dict[str, Any]:
    """The system-prompt value on the wire: the SDK's ``SystemPromptPreset`` with an append, or the whole prompt.

    ``None`` is never sent: the SDK maps it to an explicit empty prompt, which loses Claude
    Code's own behavioural guidance. ``replace`` always has a prompt, because the config model
    refuses the pair without one. The preset excludes the dynamic sections, which the SDK sends in
    its ``initialize`` request.
    """
    if config.system_prompt_mode == "replace" and config.system_prompt is not None:
        return config.system_prompt
    preset: dict[str, Any] = {"type": "preset", "preset": "claude_code", "exclude_dynamic_sections": True}
    if config.system_prompt is not None:
        preset["append"] = config.system_prompt
    return preset


def _setting_sources(config: ClaudeCodeAgentConfig) -> list[SettingSource]:
    """What the CLI loads: the configured sources, or ``project`` so ``.mcp.json`` is found."""
    if config.setting_sources is None:
        return list(DEFAULT_SETTING_SOURCES)
    return list(config.setting_sources)


def _disallowed(config: ClaudeCodeAgentConfig) -> list[str]:
    denied = list(config.disallowed_tools or [])
    return denied + [name for name in ALWAYS_DENIED if name not in denied]


def _settings_value(config: ClaudeCodeAgentConfig) -> str | None:
    """A dict is inlined as JSON; a string is a path the CLI reads itself."""
    if isinstance(config.claude_settings, dict):
        return json.dumps(config.claude_settings)
    return config.claude_settings


def _route_env(route: ApiRoute | None, settings: Settings) -> dict[str, str]:
    """The variables one route needs, and the inherited ones it must neutralise.

    An inherited Bedrock token makes the CLI select Bedrock by itself, so both of the other
    routes blank it rather than leave the choice to whatever the environment carried.
    """
    if isinstance(route, BedrockRoute):
        env = {
            "CLAUDE_CODE_USE_BEDROCK": "1",
            "AWS_BEARER_TOKEN_BEDROCK": settings.aws_bearer_token_bedrock or "",
            "AWS_REGION": route.region,
        }
        if route.disable_attribution_header:
            env["CLAUDE_CODE_ATTRIBUTION_HEADER"] = "0"
        if route.small_model:
            env["ANTHROPIC_SMALL_FAST_MODEL"] = route.small_model
        return env
    if isinstance(route, LiteLLMRoute):
        env = {
            "ANTHROPIC_BASE_URL": settings.litellm_base_url or "",
            "ANTHROPIC_AUTH_TOKEN": settings.litellm_auth_token or "",
            "ANTHROPIC_API_KEY": "",
            "CLAUDE_CODE_ATTRIBUTION_HEADER": "0",
            "AWS_BEARER_TOKEN_BEDROCK": "",
            "CLAUDE_CODE_USE_BEDROCK": "",
        }
        if route.small_model:
            env["ANTHROPIC_SMALL_FAST_MODEL"] = route.small_model
        return env
    return {"AWS_BEARER_TOKEN_BEDROCK": "", "CLAUDE_CODE_USE_BEDROCK": ""}
