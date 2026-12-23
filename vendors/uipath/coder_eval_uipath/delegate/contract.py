"""What Delegate honours of the uniform agent fields, and the vocabulary its host writes.

The SDK has no system prompt, no permission mode and no tool filter, so those four rows are
UNSUPPORTED: `plan` drops a field a task sets, with a warning, and `--strict` refuses it. Only
`plugin_skills` is enforced, through the SDK's ``bundledSkillsPath``: on tempdir, which gives one skill
root for each source, the host copies two or more roots, or one root that is a skill, into that one
folder.
"""

from __future__ import annotations

from typing import Any, Final

from coder_eval.spi import (
    Enforcement,
    HarnessContract,
    TimingBasis,
    UsageGranularity,
    VersionRange,
)


EXECUTABLE = "node"
"""What the runner spawns: Node, over the uploaded host script and the SDK's entry module."""

HOST_SUBPATH = ".coder_eval/delegate/host.mjs"
"""Where the host script lands, under the agent HOME."""

SKILLS_SUBPATH = ".coder_eval/delegate/skills"
"""Under the agent HOME, the folder of each harness instance into which the host copies the skill
roots that tempdir gives: two or more, or one root that is a skill."""

MINIMUM_SDK_VERSION = "1.202.0"
"""The oldest ``@uipath/delegate-sdk`` release this decoder reads, and the one measured."""

FIRST_REFUSED_SDK_VERSION = "1.203.0"
"""The first ``@uipath/delegate-sdk`` release whose ``sendMessage`` takes an options object; the host
passes a session id string."""

STALL_SECONDS = 120
"""How long an open generation may go quiet before the runner calls the turn stalled."""

USAGE_LINE = "coder_eval/usage"
"""The host's line for one model call's usage: one per entry of ``getTurnUsageHistory()``."""

INIT_LINE = "coder_eval/init"
"""The host's line after ``initialize()``, which names the model the SDK chose."""

RESULT_LINE = "coder_eval/result"
"""The host's last line of a turn that ended: the result and the session id."""

ERROR_LINE = "coder_eval/error"
"""The host's last line of a turn that failed, with its ``kind``."""

CONFIG_ERROR = "config"
"""The ``kind`` of an error line for a missing SDK, credential or backend, or a first stdin line
that is not the credentials message: never retried."""

AUTH_ERROR = "auth"
"""The ``kind`` of an error line for a token whose JWT ``exp`` has passed: never retried."""

CRASH_ERROR = "crash"
"""The ``kind`` of every other error line; its ``status``, when set, can name a more specific kind."""

SPENDING_LIMIT_ERROR_CODE = "monthly_spending_limit_exceeded"
"""The one ``errorCode`` of an SDK ``error`` event known to mean billing."""

NO_SUB_AGENTS: Final[dict[str, Any]] = {"agentTypes": []}
"""The ``toolSettings`` every request sends. With no agent type the SDK builds no ``Agent``,
``SendMessageToAgent`` or ``InterruptAgent`` tool, so no model call runs where its usage
is lost."""

SDK_ENV_CLEARED = ("BACKEND_URL", "DELEGATE_BUNDLED_SKILLS_PATH", "DELEGATE_UIPATH_SKILLS_PATH")
"""Names the SDK reads that the host deletes before it imports the SDK, so a stray one cannot
pick the backend or add skills."""

NATIVE_TOOL_NAMES: dict[str, str] = {
    "ReadFile": "Read",
    "WriteFile": "Write",
    "EditFile": "Edit",
    "ExecuteBashCommand": "Bash",
    "ExecutePowershellCommand": "Bash",
    "BackgroundCommand": "Bash",
    "Glob": "Glob",
    "Grep": "Grep",
    "ListFiles": "LS",
    "WebSearch": "WebSearch",
    "WebReader": "WebFetch",
    "Todo": "TodoWrite",
    "Agent": "Agent",
    "LoadSkill": "Skill",
}
"""The SDK's tool catalogue -> the canonical vocabulary. ``ReadFile``, ``WriteFile`` and
``ExecuteBashCommand`` are seen live; a name not listed passes through unchanged. ``LoadSkill``
is the SDK's skill loader: it reads the skill inside the call, so no ``SKILL.md`` read appears
in the stream."""

ARG_RENAMES: dict[str, dict[str, str]] = {"Skill": {"name": "skill"}}
"""Per canonical tool, the native argument keys that become the canonical ones. Only
``LoadSkill`` maps to ``Skill``; ``ExecuteSkillApi`` keeps its own name, so its ``name`` (an
API, not a skill) is not renamed."""

LIVE_CREDENTIAL_NAMES = (
    "DELEGATE_AUTH_TOKEN",
    "DELEGATE_TENANT_ID",
    "DELEGATE_ORG_ID",
    "DELEGATE_ORG_SLUG",
    "DELEGATE_TENANT_SLUG",
)
"""The credential the host builds the SDK ``auth`` from: the keys of its credentials line. The host
deletes each of them, and its bare form, from its environment before it loads the SDK."""

HOST_ENV_NAMES = ("DELEGATE_TELEMETRY_DISABLED",)
"""Every environment name ``host.mjs`` reads. The credential reaches the host on its first stdin
line and the backend in the request's options, never through its environment."""

CONTRACT = HarnessContract(
    system_prompt=Enforcement.UNSUPPORTED,
    plugin_skills=Enforcement.ENFORCED,
    permission_mode=Enforcement.UNSUPPORTED,
    allowed_tools=Enforcement.UNSUPPORTED,
    disallowed_tools=Enforcement.UNSUPPORTED,
    cooperative_stop=True,
    reports_cost=False,
    honours_route=False,
    usage_granularity=UsageGranularity.GENERATION,
    timing_basis=TimingBasis.TURN_CLOCK,
    stall_seconds=STALL_SECONDS,
    version_range=VersionRange(minimum=MINIMUM_SDK_VERSION, below=FIRST_REFUSED_SDK_VERSION),
    empty_turn_exempt=False,
    home_dirs=(HOST_SUBPATH,),
    session_resume=True,
)
"""A usage line bills one generation; the host stamps nothing, so the runner's clock bounds each window."""
