"""What Pi honours of the uniform agent fields, and the native vocabulary behind its tool flags.

Pi's search-by-pattern tool is ``find``; there is no ``glob`` in its set, and a criterion written
against the canonical ``Glob`` would score nothing without the mapping.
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


EXECUTABLE = "pi"
"""The CLI the runner spawns inside the environment, resolved through its PATH."""

STALL_SECONDS = 120
"""How long an open generation may go quiet before the runner calls the turn stalled."""

MINIMUM_CLI_VERSION = "0.85.0"
"""The oldest CLI this decoder reads, the one whose line shape is verified."""

SESSION_SUBDIR = ".pi/coder-eval-sessions"
"""Where ``--session-dir`` points, under the agent HOME, so it goes with the replicate."""

DEFAULT_TOOLS = frozenset({"read", "bash", "edit", "write"})
"""The native tools Pi runs with when no ``--tools`` or ``--no-tools`` is passed.

Pi 0.87.1's ``defaultActiveToolNames`` (``dist/core/sdk.js:140``); re-read it on a version bump."""

NATIVE_TOOL_NAMES: dict[str, str] = {
    "bash": "Bash",
    "read": "Read",
    "write": "Write",
    "edit": "Edit",
    "patch": "Edit",
    "multiedit": "Edit",
    "find": "Glob",
    "grep": "Grep",
    "list": "LS",
    "ls": "LS",
    "webfetch": "WebFetch",
    "todowrite": "TodoWrite",
    "todoread": "TodoRead",
    "task": "Agent",
}
"""Pi's own tool names -> the canonical vocabulary every criterion is written against."""

NO_EQUIVALENT = frozenset(
    {
        "AskUserQuestion",
        "NotebookEdit",
        "Skill",
        "TaskCreate",
        "TaskGet",
        "TaskList",
        "TaskUpdate",
        "ToolSearch",
        "WebSearch",
    }
)
"""The canonical names Pi has no tool for."""

ARG_RENAMES: dict[str, dict[str, str]] = {
    "Read": {"path": "file_path"},
    "Write": {"path": "file_path"},
    "Edit": {
        "path": "file_path",
        "oldString": "old_string",
        "newString": "new_string",
        "replaceAll": "replace_all",
    },
}
"""Per canonical tool, the native argument keys that become the canonical ones.

The search tools keep ``path``, which is already Claude's key there."""

TOOL_NAMES = ToolNameMap.from_inverse(NATIVE_TOOL_NAMES, no_equivalent=NO_EQUIVALENT)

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
    timing_basis=TimingBasis.TURN_CLOCK,
    reports_first_output_latency=True,
    permission_modes=frozenset({PermissionMode.PLAN, PermissionMode.BYPASS_PERMISSIONS}),
    stall_seconds=STALL_SECONDS,
    version_range=VersionRange(minimum=MINIMUM_CLI_VERSION),
    empty_turn_exempt=False,
    home_dirs=(SESSION_SUBDIR,),
    session_resume=True,
    credential_variables=("OPENROUTER_API_KEY",),
)
"""``--append-system-prompt`` appends to the CLI's own prompt, and Pi stamps nothing the kernel reads."""
