"""What Claude Code honours of the uniform agent fields, and what its stream holds.

The stream stores the CLI's own stream-json lines, the decoder was written
against Claude Code 2.0.0 and later, a quiet generation is a stall after two minutes, and an
empty turn is a crash like any other harness's.
"""

from __future__ import annotations

from coder_eval.spi import (
    CANONICAL_TOOL_NAMES,
    Enforcement,
    HarnessContract,
    PermissionMode,
    TimingBasis,
    ToolNameMap,
    UsageGranularity,
    VersionRange,
)


EXECUTABLE = "claude"
"""The CLI the adapter spawns inside the environment, resolved through its PATH."""

SERVER_NAME = "coder_eval_judge"
"""The SDK MCP server that hosts the relayed in-process tools: a tool is ``mcp__coder_eval_judge__<name>``."""

SDK_OPTION_FIELDS: frozenset[str] = frozenset(
    {
        "add_dirs",
        "agents",
        "allowed_tools",
        "betas",
        "can_use_tool",
        "cli_path",
        "client_app",
        "continue_conversation",
        "cwd",
        "debug_stderr",
        "disallowed_tools",
        "effort",
        "enable_file_checkpointing",
        "env",
        "extra_args",
        "fallback_model",
        "fork_session",
        "forward_subagent_text",
        "hooks",
        "include_hook_events",
        "include_partial_messages",
        "load_timeout_ms",
        "max_budget_usd",
        "max_buffer_size",
        "max_thinking_tokens",
        "max_turns",
        "mcp_servers",
        "model",
        "output_format",
        "permission_mode",
        "permission_prompt_tool_name",
        "plugins",
        "resume",
        "resume_drops_turn",
        "resume_session_at",
        "sandbox",
        "session_id",
        "session_store",
        "session_store_flush",
        "setting_sources",
        "settings",
        "skills",
        "stderr",
        "strict_mcp_config",
        "system_prompt",
        "task_budget",
        "thinking",
        "tools",
        "user",
        "verbatim_prompts",
    }
)
"""The `ClaudeAgentOptions` field names at the pinned SDK, which `preflight` checks an
``sdk_options`` key against without importing the SDK."""

STALL_SECONDS = 120
"""How long an open generation may go quiet before the runner calls the turn stalled."""

MINIMUM_CLI_VERSION = "2.0.0"
"""The oldest CLI this decoder reads, which is the SDK's own ``MINIMUM_CLAUDE_CODE_VERSION``."""

TOOL_NAMES = ToolNameMap(names={name: (name,) for name in CANONICAL_TOOL_NAMES}, mcp_names=True)
"""Claude Code speaks the canonical names natively, MCP names included."""

CONTRACT = HarnessContract(
    system_prompt=Enforcement.ENFORCED,
    system_prompt_semantics="append",
    plugin_skills=Enforcement.ENFORCED,
    permission_mode=Enforcement.ENFORCED,
    allowed_tools=Enforcement.ENFORCED,
    disallowed_tools=Enforcement.ENFORCED,
    cooperative_stop=True,
    reports_cost=True,
    honours_route=True,
    usage_granularity=UsageGranularity.GENERATION,
    timing_basis=TimingBasis.TURN_CLOCK,
    reports_first_output_latency=True,
    permission_modes=frozenset(PermissionMode),
    stall_seconds=STALL_SECONDS,
    version_range=VersionRange(minimum=MINIMUM_CLI_VERSION),
    empty_turn_exempt=False,
    home_files=(".claude/settings.json",),
    login_files=(".claude/.credentials.json",),
    home_dirs=(".claude.json", ".claude.json.backup"),
    session_resume=True,
    credential_variables=("ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_API_KEY"),
)
"""Every uniform field reaches the SDK, and the CLI stamps nothing the kernel reads."""
