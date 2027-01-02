"""What Codex honours of the uniform agent fields, and the native vocabulary its items speak.

Every permission mode runs the same way — `sandbox=full_access`, `approval_mode=deny_all`, which
is the run-autonomously-never-prompt mode — so the three tool and permission rows are
UNSUPPORTED: `plan` drops a field a task sets, with a warning, and `--strict` refuses it.
"""

from __future__ import annotations

from collections.abc import Mapping
from types import MappingProxyType

from coder_eval.spi import (
    Enforcement,
    HarnessContract,
    ObservationStatus,
    TimingBasis,
    UsageGranularity,
    VersionRange,
)


EXECUTABLE = "codex"
"""The binary the SDK spawns behind the runner's prefix, and the one `probe` asks for a version."""

SDK_PACKAGE = "openai-codex"
"""The distribution whose notifications the stream stores, named on every `stream_opened`."""

PINNED_SDK_VERSION = "0.156.1"
"""The `openai-codex` release this decoder and this launch were written against.

Named twice on purpose: `pyproject.toml` installs it and `preflight` compares the installed
distribution against this, the way the Claude plugin does."""

CLI_BIN_PACKAGE = "openai-codex-cli-bin"
"""The distribution that ships the `codex` binary the SDK launches under a local driver."""

MINIMUM_CLI_VERSION = PINNED_SDK_VERSION
"""The oldest `codex` this decoder reads, which is the binary the pinned SDK ships."""

BELOW_CLI_VERSION = "0.157.0"
"""The first `codex` this decoder refuses: a minor bump moves the app-server's own wire."""

STALL_SECONDS = 120
"""How long an open generation may go quiet before the runner calls the turn stalled."""

STREAM_MAX_RETRIES = 9
"""How many times the custom provider reconnects a dropped stream: the doubling backoff then waits
about 105 s, and its longest silence stays below `STALL_SECONDS` (ADR 0018#codex-stream-retries-ride-out).
The backoff starts at 0.2 s, so the longest silence is about 55 s, and the binary's default 5 reconnects
wait about 7 s. A plain HTTP 429 gets no retry from any value."""

APPROVAL_MODE = "deny_all"
"""Despite its name: never prompt, no reviewer, and refuse only escalations beyond the sandbox."""

SANDBOX_MODE = "full-access"
"""The same on every permission mode: the docker driver is the only OS-level write boundary."""

CUSTOM_PROVIDER_ID = "custom"
"""The provider id the thread config registers when `settings.codex_base_url` names an endpoint."""

WIRE_API = "responses"
"""Fixed, not an operator knob: the pinned binary rejects ``wire_api = "chat"``."""

CODEX_KEY_VAR = "CODEX_API_KEY"
"""The variable the custom provider's ``env_key`` names, so the binary finds its own credential."""

CODEX_HOME_VAR = "CODEX_HOME"
"""What the launch overlays so the app-server's state, and its rollouts, live in the environment."""

HOME_VAR = "HOME"
"""Set to the build's login-shell dir, when it has one, so codex's login shell keeps the mocks."""

ZDOTDIR_VAR = "ZDOTDIR"
"""The same dir for zsh, which selects its dotfiles by this rather than by HOME."""

CODEX_HOME_SUBDIR = ".codex"
"""Where `CODEX_HOME` points, under the agent HOME: the replicate's own under docker, the user's
on tempdir."""

SESSIONS_SUBDIR = "sessions"
"""Where the app-server writes a thread's rollout, under `CODEX_HOME`."""

AGENTS_SKILLS_SUBDIR = ".agents/skills"
"""Where Codex discovers a skill, relative to the workspace it scans upward from."""

ROLLOUT_NOTIFICATION = "coder_eval/rollout"
"""The method a mined rollout generation is stored under, so a replay reads it off the stream."""

THREAD_OPENED_NOTIFICATION = "coder_eval/thread_opened"
"""The method the app-server's ``thread/start`` or ``thread/resume`` response is stored under: its
``model`` is the model the server applied, which the SDK's public call does not return."""

COLLAB_ITEM = "collabAgentToolCall"
"""The item type of a multi-agent v1 call: a spawn, a `wait` or a message to a child."""

SUB_AGENT_ACTIVITY_ITEM = "subAgentActivity"
"""The item type a multi-agent v2 spawn arrives as, and every notice about a spawned child."""

SUB_AGENT_SPAWN_KIND = "started"
"""The `subAgentActivity.kind` that is the spawn itself. Lowercased, as read.

The other kinds (``completed``, ``interrupted``, ``interacted``) are notices about a child the
spawn already opened."""

TOOL_NAME_FOR_ITEM_TYPE: dict[str, str] = {
    "commandExecution": "Bash",
    "fileChange": "Write",
    COLLAB_ITEM: "Agent",
    "mcpToolCall": "Mcp",
    "dynamicToolCall": "Tool",
    "webSearch": "WebSearch",
    "imageGeneration": "ImageGeneration",
    "imageView": "ImageView",
}
"""Codex item type -> the canonical vocabulary every criterion is written against.

An unknown type keeps its own raw type as the canonical name, so a new Codex tool kind surfaces
instead of being dropped. A `webSearch` whose action is in `WEB_FETCH_ACTIONS` is `WebFetch`, not
the `WebSearch` this map gives (`items.item_tool_name`)."""

WEB_FETCH_ACTIONS = frozenset({"openPage", "findInPage"})
"""The `webSearch` action types that read a page, so the call is the canonical `WebFetch`."""

CONTENT_ITEM_TYPES = frozenset(
    {
        "reasoning",
        "agentMessage",
        "userMessage",
        "contextCompaction",
        "enteredReviewMode",
        "exitedReviewMode",
        "hookPrompt",
        "plan",
    }
)
"""Item types carrying transcript content or session metadata rather than a tool call.

Everything else streamed as ``item/started`` + ``item/completed`` is read as a tool call."""

ENDED_STATUSES: Mapping[str, ObservationStatus] = MappingProxyType({"failed": "error", "declined": "permission_denied"})
"""Item statuses that end a call in other than success: `failed` is an error, and `declined` is a call
that was refused, a permission denial."""

COLLAB_SPAWN_TOOL = "spawnagent"
"""The `collabAgentToolCall.tool` value that opens a NEW child thread. Lowercased, as read."""

REASONING_PLACEHOLDER = "_Reasoning hidden by OpenAI policy_"
"""What a text-less reasoning item becomes once its cut shows reasoning tokens were billed.

OpenAI never returns raw chain of thought, so the block is the only evidence the turn reasoned."""

ROLLOUT_FN_NAMES: dict[str, str] = {
    "exec_command": "Bash",
    "shell": "Bash",
    "shell_command": "Bash",
    "local_shell": "Bash",
    "apply_patch": "Write",
    "spawn_agent": "Agent",
    "wait_agent": "Agent",
}
"""Tool names for the raw function calls in a sub-agent's rollout, the only place they survive."""

ROLLOUT_TOOL_CALL_TYPES = frozenset({"function_call", "local_shell_call", "custom_tool_call"})
"""Rollout payload types that are a sub-agent tool CALL. Anything else is skipped."""

ROLLOUT_TOOL_OUTPUT_TYPES = frozenset({"function_call_output", "custom_tool_call_output"})
"""Rollout payload types that are a tool OUTPUT, paired to a call by ``call_id``."""

EXEC_TOOL = "exec"
"""The rollout name of a code-mode script call, whose commands come from the records it wrote."""

WAIT_TOOL = "wait"
"""The rollout name of the call that resumes a yielded script; its output is headed as a script's."""

SCRIPT_COMPLETED = "Script completed"
"""The first line of a script's output when the script ran to its end."""

SCRIPT_STOPPED = ("Script terminated", "Script running with cell ID")
"""The first lines of a script's output with no result: a `wait` stopped it, or it still ran at its yield."""

RECORD_EVENT = "item_completed"
"""The rollout `event_msg` type that records one command or one file change a script ran."""

COMMAND_RECORD = "CommandExecution"
"""The record item type of one shell command, with its own exit code."""

FILE_CHANGE_RECORD = "FileChange"
"""The record item type of one patch, whose ``changes`` are keyed by path."""

FORK_SETTINGS_EVENT = "thread_settings_applied"
"""The rollout `event_msg` type whose own ``thread_id`` starts a forked child's own history."""

CONTRACT = HarnessContract(
    system_prompt=Enforcement.ENFORCED,
    system_prompt_semantics="append",
    plugin_skills=Enforcement.ENFORCED,
    permission_mode=Enforcement.UNSUPPORTED,
    allowed_tools=Enforcement.UNSUPPORTED,
    disallowed_tools=Enforcement.UNSUPPORTED,
    cooperative_stop=True,
    reports_cost=False,
    honours_route=False,
    usage_granularity=UsageGranularity.GENERATION,
    timing_basis=TimingBasis.CLI_EPOCH_MS,
    reports_first_output_latency=True,
    sdk_package=SDK_PACKAGE,
    stall_seconds=STALL_SECONDS,
    version_range=VersionRange(minimum=MINIMUM_CLI_VERSION, below=BELOW_CLI_VERSION),
    empty_turn_exempt=False,
    home_dirs=(CODEX_HOME_SUBDIR,),
    session_resume=True,
)
"""``developer_instructions`` appends to Codex's own prompt, and every item carries its own stamp."""
