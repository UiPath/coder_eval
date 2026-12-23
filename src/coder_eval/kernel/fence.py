"""The fence that carries untrusted agent text into an evaluator's prompt, defined once.

The simulator and both judges put agent-authored text in front of a model. The text sits inside
a fenced block that it cannot close, so nothing it holds reads as the prompt's own prose
(rubric 19).
"""

from __future__ import annotations

import re


_BACKTICK_RUN = re.compile(r"`+")

AGENT_FILE_INFO = "agent-file"
AGENT_REPLY_INFO = "agent-reply"
AGENT_OUTPUT_INFO = "agent-output"
AGENT_TOOL_CALLS_INFO = "agent-tool-calls"
REFERENCE_INFO = "reference"
"""The one fence that carries grader material, not agent text."""


def fenced(text: str, *, info: str) -> str:
    """``text`` inside a fence longer than any run of backticks it holds, tagged ``info``.

    The fence is ``max(3, longest run + 1)`` backticks, so no run inside can end it. Empty text
    is still an empty block, never a missing one.
    """
    longest = max((len(run.group()) for run in _BACKTICK_RUN.finditer(text)), default=0)
    fence = "`" * max(3, longest + 1)
    return f"{fence}{info}\n{text}\n{fence}"
