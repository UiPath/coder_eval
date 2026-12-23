"""Claude Code's ``agent:`` fields, which the harness plugin owns.

Rationale: docs/adr/0017-the-claude-code-harness.md#denylist-names-what-coder
"""

from __future__ import annotations

from typing import Any, Literal, Self

from pydantic import Field, field_validator, model_validator

from coder_eval.spi import (
    BaseAgentConfig,
    SettingSource,
    SystemPromptMode,
)


FRAMEWORK_OWNED_SDK_FIELDS: frozenset[str] = frozenset(
    {
        "model",
        "permission_mode",
        "allowed_tools",
        "disallowed_tools",
        "plugins",
        "system_prompt",
        "settings",
        "cwd",
        "env",
        "stderr",
        "debug_stderr",
        "resume",
        "resume_session_at",
        "resume_drops_turn",
        "session_id",
        "session_store",
        "session_store_flush",
        "continue_conversation",
        "fork_session",
        "max_budget_usd",
        "task_budget",
        "hooks",
        "mcp_servers",
        "cli_path",
        "client_app",
        "user",
        "max_buffer_size",
        "extra_args",
        "agents",
        "can_use_tool",
        "permission_prompt_tool_name",
        "tools",
        "sandbox",
        "skills",
        "add_dirs",
        "setting_sources",
        "include_partial_messages",
        "forward_subagent_text",
    }
)
"""SDK option keys coder-eval owns itself: each is a top-level field, a transport, lifecycle or
session knob the harness sets, a budget the kernel enforces, a code-injection surface (`hooks` too,
whose callables cannot cross into the adapter's process), a field that changes what the stream
carries (`forward_subagent_text`), or a field that only the SDK's own transport reads (`client_app`,
`user`, `max_buffer_size`). `preflight` adds the "is this an SDK field at all" half of the check."""


class ClaudeCodeAgentConfig(BaseAgentConfig):
    """Claude Code, over the ``claude-agent-sdk``."""

    type: Literal["claude-code"]  # pyright: ignore[reportIncompatibleVariableOverride, reportGeneralTypeIssues] — the kind narrows the open base type and stays required

    system_prompt_mode: SystemPromptMode = Field(
        default="append",
        description=(
            "How system_prompt combines with the Claude Code default prompt: 'append' layers it "
            "after the SDK 'claude_code' preset, keeping the default's behavioral guidance; "
            "'replace' sends it as the ENTIRE system prompt. Judge sub-agents force 'replace' so "
            "the scoring instrument never carries the coding-agent persona."
        ),
    )
    claude_settings: str | dict[str, Any] | None = Field(
        default=None,
        description=(
            "Claude Code settings passed via --settings. Accepts a JSON-serializable dict "
            "(inlined) or a file path string. Use permissions.deny to block tool access to "
            'specific paths: {"permissions": {"deny": ["Read(/some/path/**)"]}}. '
            "Merged deeply across config layers when both sides are dicts; a str/None value replaces."
        ),
    )
    sdk_options: dict[str, Any] = Field(
        default_factory=dict,
        description=(
            "Pass-through dict of Claude Code SDK ClaudeAgentOptions fields that coder_eval "
            "does not own directly (e.g. 'effort'). Keys must NOT be framework-managed "
            "(model/allowed_tools/permission_mode/...). Values are forwarded verbatim to the SDK."
        ),
    )
    setting_sources: list[SettingSource] | None = Field(
        default=None,
        description=(
            "Claude Code setting sources to load (e.g., ['project', 'user']). "
            "Set to [] for maximum isolation (no host settings or hooks) — used by judge agents and simulators. "
            "Defaults to None, which at runtime becomes ['project'] so .mcp.json is discovered. "
            "Users may override this value for custom setting loading behavior."
        ),
    )

    @field_validator("sdk_options")
    @classmethod
    def _validate_sdk_options_keys(cls, value: dict[str, Any]) -> dict[str, Any]:
        for key in value:
            if key in FRAMEWORK_OWNED_SDK_FIELDS:
                raise ValueError(
                    f"sdk_options key {key!r} is framework-managed: coder-eval sets or withholds it, or replaces "
                    + "the SDK transport that reads it; use the top-level field where one exists"
                )
        return value

    @model_validator(mode="after")
    def check_replace_mode_has_prompt(self) -> Self:
        """Reject ``system_prompt_mode: replace`` with no prompt to replace the default with.

        A blank prompt does not count, because ``_blank_prompt_is_no_prompt`` has already made it
        ``None``.
        """
        if self.system_prompt_mode == "replace" and self.system_prompt is None:
            raise ValueError(
                "system_prompt_mode='replace' requires system_prompt to be set — "
                + "there is no prompt to replace the Claude Code default with"
            )
        return self
