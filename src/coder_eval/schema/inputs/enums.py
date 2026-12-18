"""The enumerations a task YAML file names: backends, permission modes, tool names, preservation."""

import re
from enum import StrEnum
from typing import Final


class ApiBackend(StrEnum):
    """Where an LLM call goes: the provider's own API, AWS Bedrock, or a LiteLLM endpoint."""

    DIRECT = "direct"
    BEDROCK = "bedrock"
    LITELLM = "litellm"


class PermissionMode(StrEnum):
    """How much the agent may do without asking."""

    DEFAULT = "default"
    ACCEPT_EDITS = "acceptEdits"
    PLAN = "plan"
    BYPASS_PERMISSIONS = "bypassPermissions"


CANONICAL_TOOL_NAMES: Final[frozenset[str]] = frozenset(
    {
        "Agent",
        "AskUserQuestion",
        "Bash",
        "Edit",
        "Glob",
        "Grep",
        "NotebookEdit",
        "Read",
        "Skill",
        "Task",
        "TaskCreate",
        "TaskGet",
        "TaskList",
        "TaskUpdate",
        "TodoWrite",
        "ToolSearch",
        "WebFetch",
        "WebSearch",
        "Write",
    }
)
"""The tool names ``allowed_tools`` / ``disallowed_tools`` accept.

The Claude Code tools a task may name: the coding tools the CLI lists in its ``system/init``
message, plus the names the task corpora use that the CLI does not list in headless mode
(``Agent``, ``AskUserQuestion``, ``Glob``, ``Grep``, ``TodoWrite``). ``Task`` and ``Agent`` both
name the subagent tool.
"""

TOOL_NAME_ALIASES: Final[dict[str, str]] = {"Task": "Agent"}
"""An older spelling of a tool name -> the canonical name of the same tool."""

PERMISSION_RULE: Final[re.Pattern[str]] = re.compile(r"(?P<tool>[A-Za-z]+)\(.*\)")
"""A Claude Code permission rule: ``Bash(git status:*)``, ``Read(./src/**)``."""

READ_ONLY_DENIED_TOOLS: Final[tuple[str, ...]] = ("Write", "Edit", "Bash")
"""The tool names every harness that honours ``permission_mode: plan`` denies."""

assert set(READ_ONLY_DENIED_TOOLS) <= CANONICAL_TOOL_NAMES, (  # noqa: S101 — totality, checked at import
    "READ_ONLY_DENIED_TOOLS must be canonical tool names"
)


class PreservationMode(StrEnum):
    """Whether a task's sandbox survives the run, and where it ran.

    ``MOVE_ON_WRITE`` runs in a temporary directory and moves the tree into the run
    directory's artifacts at the end; ``DIRECT_WRITE`` runs in that artifacts directory from the
    start; ``NONE`` keeps nothing.
    """

    NONE = "NONE"
    MOVE_ON_WRITE = "MOVE_ON_WRITE"
    DIRECT_WRITE = "DIRECT_WRITE"
