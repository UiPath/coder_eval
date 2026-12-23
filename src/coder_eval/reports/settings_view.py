"""The Agent Settings and Installed Tools sections, shared by `run.md`, `run.html` and `task.html`.

The settings come from the launch options the harness built (``sdk_options``) when a row has
them, else from the resolved agent config.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any, Literal

from coder_eval.reports.templating import NOT_AVAILABLE, Line, Table, preview
from coder_eval.schema.records.index import RowSummary


SYSTEM_PROMPT_PREVIEW_CHARS = 200

_SDK_SCALARS = (
    ("max_turns", "Max Turns"),
    ("max_budget_usd", "Max Budget (USD)"),
    ("thinking", "Thinking"),
)

_EFFORT_KEYS = (("effort", "Effort"), ("thinking_level", "Thinking Level"), ("variant", "Variant"))


def resolve_agent_settings(rows: Sequence[RowSummary]) -> tuple[dict[str, Any] | None, bool]:
    """The first row with ``sdk_options``, else the first with ``agent_config``; and whether it was the former."""
    for row in rows:
        if row.sdk_options:
            return row.sdk_options, True
    for row in rows:
        if row.agent_config:
            return row.agent_config, False
    return None, False


def unwrap_system_prompt(value: object) -> tuple[str | None, Literal["replace"] | None]:
    """A stored ``system_prompt`` as ``(text, regime)``.

    An append run stores a preset mapping whose ``append`` holds the text; a replace run stores
    a plain string. The regime is a fallback for a run whose harness did not report one: only
    a plain string implies ``replace``.
    """
    if isinstance(value, dict):
        append = value.get("append")
        return (str(append) if append is not None else None), None
    if isinstance(value, str):
        return value, "replace"
    return None, None


def collect_agent_settings_rows(
    settings: dict[str, Any], is_sdk: bool, *, system_prompt_semantics: str | None = None
) -> list[tuple[str, str]]:
    """Ordered ``(label, value)`` pairs of an agent settings mapping, for every report surface.

    Each harness names its own effort field. Claude's ``agent_config`` holds its effort inside
    ``sdk_options``, so an ``effort`` that is not at the top level is read from there.
    """
    tools = settings.get("allowed_tools")
    mode = settings.get("permission_mode")
    rows: list[tuple[str, str]] = [
        ("Permission Mode", NOT_AVAILABLE if mode is None else str(mode)),
        ("Allowed Tools", ", ".join(tools) if tools else "(all)"),
    ]
    if model := settings.get("model"):
        rows.append(("Model", str(model)))
    for key, label in _EFFORT_KEYS:
        value = settings.get(key)
        if key == "effort" and value is None and isinstance(options := settings.get("sdk_options"), dict):
            value = options.get("effort")
        if value is not None:
            rows.append((label, str(value)))
    if is_sdk:
        rows.extend((label, str(settings[key])) for key, label in _SDK_SCALARS if settings.get(key) is not None)
        if mcp := settings.get("mcp_servers"):
            rows.append(("MCP Servers", ", ".join(mcp.keys()) if isinstance(mcp, dict) else str(mcp)))
        if betas := settings.get("betas"):
            rows.append(("Betas", ", ".join(betas)))
        text, inferred = unwrap_system_prompt(settings.get("system_prompt"))
        if text is not None:
            rows.append(("System Prompt", preview(text.replace("\n", " "), SYSTEM_PROMPT_PREVIEW_CHARS)))
        if mode := system_prompt_semantics or inferred:
            rows.append(("System Prompt Mode", mode))
    plugins = settings.get("plugins")
    if isinstance(plugins, list):
        paths = [p.get("path", "unknown") if isinstance(p, dict) else str(p) for p in plugins]
        rows.append(("Plugins", ", ".join(paths) if paths else "(none)"))
    return rows


def agent_settings(rows: Sequence[RowSummary]) -> tuple[Line, ...]:
    """The run's Agent Settings lines; empty when no row carries settings.

    The run has no recorded system-prompt mode of its own (each replicate has one, and
    `task.html` shows it), so only the mode the stored prompt's shape implies is shown here.
    """
    settings, is_sdk = resolve_agent_settings(rows)
    if settings is None:
        return ()
    return tuple(collect_agent_settings_rows(settings, is_sdk))


def installed_tools(rows: Sequence[RowSummary]) -> Table | None:
    """One ``(task, tool, version)`` row per installed package, by task then tool name."""
    body = tuple(
        (row.task_id, name, version)
        for row in rows
        if row.installed_tools
        for name, version in sorted(row.installed_tools.items())
    )
    return Table(header=("Task ID", "Tool", "Version"), rows=body) if body else None
