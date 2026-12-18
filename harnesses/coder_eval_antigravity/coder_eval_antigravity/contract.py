"""What Antigravity honours of the uniform agent fields, and the native vocabulary its steps speak.

The SDK's own `Step` enums are mirrored here as the plain strings a stored line carries, so the
decoder reads a replayed line exactly as it reads a live one and imports nothing from the SDK.
"""

from __future__ import annotations

from coder_eval.spi import (
    Enforcement,
    HarnessContract,
    PermissionMode,
    TimingBasis,
    ToolNameMap,
    UsageGranularity,
)


SDK_PACKAGE = "google-antigravity"
"""The distribution whose steps the stream stores, named on every `stream_opened`."""

PINNED_SDK_VERSION = "0.1.24"
"""The `google-antigravity` release this decoder and this launch were written against.

Named twice on purpose: `pyproject.toml` installs it and `preflight` compares the installed
distribution against this, the way the Claude and Codex plugins do."""

DEFAULT_MODEL = "gemini-4-hydrogen"
"""What a run pins when neither the task nor `ANTIGRAVITY_MODEL` names a model: the pinned SDK's own
`models.DEFAULT_MODEL`."""

BINARY_IN_IMAGE = "/opt/antigravity/bin/localharness"
"""Where the framework image keeps the Linux `localharness`, which an isolated run spawns."""

STALL_SECONDS = 120
"""How long an open generation may go quiet before the runner calls the turn stalled."""

STEP_NOTIFICATION = "step"
"""The method one SDK `Step` is stored under, its `model_dump(mode="json")` as the params."""

SESSION_NOTIFICATION = "coder_eval/session"
"""The line the adapter notifies first: the conversation id the launch opened, as ``conversation_id``."""

IDLE_NOTIFICATION = "coder_eval/idle"
"""The line the adapter notifies when the SDK's own step stream ended on an idle conversation, or the
host closed a turn that waits on a backgrounded job.

The SDK also ends its stream quietly when the binary hangs up mid-turn, so the adapter's clean
end does not say the turn ended: this stored line does."""

USAGE_NOTIFICATION = "coder_eval/usage"
"""The conversation's cumulative usage, `total_usage.model_dump(mode="json")`, notified by the
adapter before the prompt, after a step that moved it, and after the stream."""

CONVERSATION_PREFIX = "coder-eval-"
"""The prefix of a minted conversation id. With a uuid4 hex after it the id is 43 characters of
``[a-z0-9-]``, and the harness wants at least 32."""

SESSIONS_SUBDIR = ".antigravity/sessions"
"""Where the harness keeps each conversation's ``<id>.db``, under the agent HOME."""

APP_DATA_SUBDIR = ".gemini/antigravity"
"""The harness's own app data, under the agent HOME rather than the host user's."""

TURN_END_TOOL = "finish"
"""The tool the harness ends a turn with."""

ALWAYS_ALLOWED_TOOLS = frozenset({TURN_END_TOOL, "schedule"})
"""Tools an allowlist never denies: ``finish`` ends a turn, and ``schedule`` is how the model
waits on a command it put in the background. A call the policy refuses still costs a turn."""

NONINTERACTIVE_ENV: dict[str, str] = {
    "CI": "1",
    "npm_config_yes": "true",
    "GIT_TERMINAL_PROMPT": "0",
    "DEBIAN_FRONTEND": "noninteractive",
    "PIP_NO_INPUT": "1",
    "PAGER": "cat",
    "GIT_PAGER": "cat",
}
"""The agent's env, so a command that would stop to ask answers itself or fails instead of
waiting. Fixed: the values replace any from the host or from ``env_passthrough``, because no
task field sets the agent's env and a launch never reads the host's (R06)."""

RESULT_ARG_KEYS = frozenset(
    {"exit_code", "combined_output", "diff_block", "output", "stdout", "stderr", "result", "results", "summary"}
)
"""Arguments the harness ADDS to a call when it completes: its result, never a model input.

The static backstop: a key that first appears on the call's DONE step is dropped as well. A
leaked result would reach every criterion that searches a call's parameters."""

ARG_RENAME: dict[str, dict[str, str]] = {
    "Bash": {"command_line": "command"},
    "LS": {"directory_path": "path"},
}
"""Per canonical tool, the native argument names renamed to the canonical ones. Unlisted keys pass."""

STATUS_ACTIVE = "ACTIVE"
STATUS_DONE = "DONE"
STATUS_ERROR = "ERROR"
TYPE_THINKING = "THINKING"
TYPE_TEXT_RESPONSE = "TEXT_RESPONSE"
SOURCE_MODEL = "MODEL"
SOURCE_SYSTEM = "SYSTEM"
TARGET_USER = "TARGET_USER"

AUTH_HTTP_CODES = frozenset({401, 403})
"""The HTTP codes of a SYSTEM error step that mean the credential. The SDK treats them as fatal."""

NATIVE_TO_CANONICAL: dict[str, str] = {
    "run_command": "Bash",
    "create_file": "Write",
    "edit_file": "Edit",
    "view_file": "Read",
    "search_directory": "Grep",
    "find_file": "Glob",
    "list_directory": "LS",
    "invoke_subagent": "Agent",
    "run_workflow": "Agent",
    "search_web": "WebSearch",
    "read_url_content": "WebFetch",
    "generate_image": "GenerateImage",
    "ask_question": "AskUserQuestion",
    "finish": "Finish",
}
"""Antigravity builtin tool -> the canonical vocabulary every criterion is written against.

An unmapped name passes through as its own canonical name, so a new builtin surfaces instead of
being dropped."""

TOOL_NAMES = ToolNameMap.from_inverse(
    NATIVE_TO_CANONICAL,
    no_equivalent=frozenset(
        {"NotebookEdit", "Skill", "TaskCreate", "TaskGet", "TaskList", "TaskUpdate", "TodoWrite", "ToolSearch"}
    ),
    ungranted=frozenset({"Agent"}),
)
"""The canonical vocabulary on Antigravity; ``Agent`` (and so ``Task``) cannot be in an allowlist.

A subagent's own tool calls are outside the root agent's policies, so an allowlist that names
``Agent`` asks for a subagent that no restriction holds (ADR 0018#antigravity-restriction-denies-subagent).
"""

SUBAGENT_CALLS: frozenset[str] = TOOL_NAMES.native(["Agent"])
"""The calls that run a subagent: one subagent, or a workflow script of them. A restriction denies
each (ADR 0018#antigravity-restriction-denies-subagent)."""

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
    usage_granularity=UsageGranularity.GENERATION,
    timing_basis=TimingBasis.TURN_CLOCK,
    permission_modes=frozenset({PermissionMode.PLAN, PermissionMode.BYPASS_PERMISSIONS}),
    sdk_package=SDK_PACKAGE,
    stall_seconds=STALL_SECONDS,
    empty_turn_exempt=False,
    home_dirs=(SESSIONS_SUBDIR, APP_DATA_SUBDIR),
    session_resume=True,
)
"""``system_instructions`` appends to the harness's own prompt, and the runner stamps every step."""
