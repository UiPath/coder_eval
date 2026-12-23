"""What Grok Build honours of the uniform agent fields, and how its tools are named.

grok's deny rules work by class, not by tool: its ``bash`` class holds every tool that runs a
shell, ``monitor`` included, and its ``edit`` class holds both write-shaped tools (ADR
0024#grok-deny-by-class).
"""

from __future__ import annotations

from coder_eval.spi import (
    Enforcement,
    HarnessContract,
    PermissionMode,
    TimingBasis,
    ToolNameMap,
    UsageGranularity,
    VersionRange,
)


EXECUTABLE = "grok"
"""The CLI the runner spawns inside the environment, resolved through its PATH."""

MINIMUM_CLI_VERSION = "1.0.112"
"""The oldest CLI this decoder reads, the one whose line shape is verified."""

STALL_SECONDS = 120
"""How long an open generation may go quiet before the runner calls the turn stalled."""

HOME_SUBPATH = ".coder_eval/grok"
"""The folder under the agent HOME that holds each harness instance's own ``GROK_HOME``."""

CREDENTIAL = "GROK_API_KEY"
"""The variable grok reads its key from on the direct route, as ``env_key`` names it."""

BEDROCK_BASE_URL = "https://bedrock-runtime.{region}.amazonaws.com/openai/v1"
"""The OpenAI-compatible endpoint of Bedrock in one region."""

BEDROCK_KEY_VAR = "AWS_BEARER_TOKEN_BEDROCK"
"""The variable grok reads its key from on the Bedrock route."""

GATEWAY_KEY_VAR = "LITELLM_AUTH_TOKEN"
"""The variable that grok reads its gateway key from; the launch env sets it from the settings."""

GATEWAY_PATH = "/v1"
"""What grok appends to ``LITELLM_BASE_URL``: the proxy serves Chat Completions under it."""

XAI_PREFIX = "xai."
"""The vendor qualifier of an xAI model id on Bedrock."""

NATIVE_TOOL_NAMES: dict[str, str] = {
    "run_terminal_command": "Bash",
    "monitor": "Bash",
    "read_file": "Read",
    "write": "Write",
    "search_replace": "Edit",
    "grep": "Grep",
    "list_dir": "LS",
    "todo_write": "TodoWrite",
    "spawn_subagent": "Agent",
    "workflow": "Agent",
    "ask_user_question": "AskUserQuestion",
}
"""grok's own tool names -> the canonical vocabulary every criterion is written against.

``monitor`` runs a shell command, and a ``workflow`` script starts sub-agents."""

NO_EQUIVALENT = frozenset(
    {
        "Glob",
        "NotebookEdit",
        "Skill",
        "TaskCreate",
        "TaskGet",
        "TaskList",
        "TaskUpdate",
        "ToolSearch",
        "WebFetch",
        "WebSearch",
    }
)
"""The canonical names grok has no tool for. With ``backend_tools = false`` it has no web tool."""

ARG_RENAMES: dict[str, dict[str, str]] = {"Read": {"target_file": "file_path"}, "LS": {"target_directory": "path"}}
"""Per canonical tool, the native argument keys that become the canonical ones."""

TOOL_NAMES = ToolNameMap.from_inverse(NATIVE_TOOL_NAMES, no_equivalent=NO_EQUIVALENT)

EDIT_CLASS = frozenset({"Write", "Edit"})
"""The canonical names that grok's ``edit`` deny class holds."""

CONTRACT = HarnessContract(
    system_prompt=Enforcement.ENFORCED,
    system_prompt_semantics="append",
    plugin_skills=Enforcement.ENFORCED,
    permission_mode=Enforcement.ENFORCED,
    allowed_tools=Enforcement.ENFORCED,
    disallowed_tools=Enforcement.ENFORCED,
    cooperative_stop=True,
    reports_cost=False,
    hidden_model_calls=True,
    honours_route=True,
    usage_granularity=UsageGranularity.GENERATION,
    timing_basis=TimingBasis.TURN_CLOCK,
    permission_modes=frozenset({PermissionMode.PLAN, PermissionMode.BYPASS_PERMISSIONS}),
    stall_seconds=STALL_SECONDS,
    version_range=VersionRange(minimum=MINIMUM_CLI_VERSION),
    empty_turn_exempt=False,
    home_dirs=(HOME_SUBPATH,),
    session_resume=True,
    credential_variables=(CREDENTIAL,),
)
"""The system prompt joins grok's own through ``--rules``, and grok stamps no line."""
