"""What OpenCode honours of the uniform agent fields, and how its permission keys are named.

The permission vocabulary is coarser than the tool vocabulary: one `edit` key governs every
write-shaped tool, and `*` also matches two things that are not tools at all, so an allowlist
re-allows those or it would restrict more than the tool list asked for.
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


EXECUTABLE = "opencode"
"""The CLI the runner spawns inside the environment, resolved through its PATH."""

STALL_SECONDS = 120
"""How long an open generation may go quiet before the runner calls the turn stalled."""

MINIMUM_CLI_VERSION = "1.18.0"
"""The oldest CLI this decoder reads, the one whose line shape is verified."""

CONFIG_CONTENT_VAR = "OPENCODE_CONFIG_CONTENT"
"""The variable OpenCode applies as a final local-scope config layer."""

PROMPT_FILE = "system_prompt.md"
"""What the `instructions` entry the launch injects is called under the agent HOME."""

PROMPT_SUBPATH = f".coder_eval/opencode/{PROMPT_FILE}"
"""Where the prompt file lands, under the agent HOME."""

NATIVE_TOOL_NAMES: dict[str, str] = {
    "bash": "Bash",
    "read": "Read",
    "write": "Write",
    "edit": "Edit",
    "patch": "Edit",
    "multiedit": "Edit",
    "glob": "Glob",
    "grep": "Grep",
    "list": "LS",
    "webfetch": "WebFetch",
    "websearch": "WebSearch",
    "todowrite": "TodoWrite",
    "todoread": "TodoRead",
    "task": "Agent",
    "apply_patch": "Write",
    "skill": "Skill",
}
"""OpenCode's own tool names -> the canonical vocabulary every criterion is written against.

``apply_patch`` is the GPT-family edit tool: this one harness's tool set varies by model."""

NO_EQUIVALENT = frozenset(
    {"AskUserQuestion", "NotebookEdit", "TaskCreate", "TaskGet", "TaskList", "TaskUpdate", "ToolSearch"}
)
"""The canonical names OpenCode has no tool for."""

ARG_RENAMES: dict[str, dict[str, str]] = {
    "Read": {"path": "file_path", "filePath": "file_path"},
    "Write": {"path": "file_path", "filePath": "file_path"},
    "Edit": {
        "path": "file_path",
        "filePath": "file_path",
        "oldString": "old_string",
        "newString": "new_string",
        "replaceAll": "replace_all",
    },
    "Skill": {"name": "skill"},
}
"""Per canonical tool, the native argument keys that become the canonical ones.

Both file-path spellings are mapped because the CLI has moved between them. The search tools
need no entry: `path` already means what it means on Claude."""

TOOL_NAMES = ToolNameMap.from_inverse(NATIVE_TOOL_NAMES, no_equivalent=NO_EQUIVALENT)

PERMISSION_KEY_FOR_TOOL: dict[str, str] = {
    "write": "edit",
    "patch": "edit",
    "multiedit": "edit",
    "apply_patch": "edit",
}
"""A native tool whose permission is governed by another key."""

NON_TOOL_PERMISSIONS: tuple[str, ...] = ("external_directory", "doom_loop")
"""What ``*`` also matches that is not a tool. An allowlist re-allows these."""

PERMISSION_KEYS: dict[str, tuple[str, ...]] = {
    canonical: tuple(sorted({PERMISSION_KEY_FOR_TOOL.get(tool, tool) for tool in natives}))
    for canonical, natives in TOOL_NAMES.names.items()
}
"""Each canonical tool name -> the permission keys that govern its OpenCode tools."""

CONTRACT = HarnessContract(
    system_prompt=Enforcement.ENFORCED,
    system_prompt_semantics="append",
    plugin_skills=Enforcement.ENFORCED,
    permission_mode=Enforcement.ENFORCED,
    allowed_tools=Enforcement.ENFORCED,
    disallowed_tools=Enforcement.ENFORCED,
    cooperative_stop=True,
    reports_cost=False,
    honours_route=False,
    usage_granularity=UsageGranularity.STEP,
    timing_basis=TimingBasis.CLI_EPOCH_MS,
    permission_modes=frozenset({PermissionMode.PLAN, PermissionMode.BYPASS_PERMISSIONS}),
    stall_seconds=STALL_SECONDS,
    version_range=VersionRange(minimum=MINIMUM_CLI_VERSION),
    empty_turn_exempt=False,
    home_dirs=(PROMPT_SUBPATH,),
    session_resume=True,
    credential_variables=("OPENROUTER_API_KEY",),
)
"""The system prompt joins the CLI's own as an `instructions` file, and the envelope stamps."""
