"""Constants and helpers shared by the subprocess CLI harnesses (Pi, OpenCode, Grok Build).

Rationale: .claude/notes/agents.md § Reaping the CLI harnesses
"""

from __future__ import annotations

import signal
from collections.abc import Callable
from typing import Any, Literal

from coder_eval.streaming.events import ToolEndStatus


# Grace period between SIGTERM and SIGKILL when tearing down the CLI subprocess.
# Doubles as the post-EOF exit grace in _settle_turn when no turn deadline is set.
TERM_GRACE_SECONDS = 5.0

# Resolved dynamically: SIGKILL does not exist on Windows, where the process-group
# sweep is a no-op and the direct-pid kill falls back to SIGTERM.
SIGKILL: signal.Signals = getattr(signal, "SIGKILL", signal.SIGTERM)

# How long to keep draining stdout/stderr after the CLI has been reaped: a CLI may
# leave an inherited pipe open, so every post-exit read is bounded.
DRAIN_SECONDS = 2.0

# ToolEndStatus -> CommandTelemetry.result_status (the persisted tri-state).
RESULT_STATUS: dict[ToolEndStatus, Literal["success", "error", "unknown"]] = {
    ToolEndStatus.OK: "success",
    ToolEndStatus.ERROR: "error",
    ToolEndStatus.PERMISSION_DENIED: "error",
    ToolEndStatus.UNRESOLVED: "unknown",
}


def coerce_token_count(value: Any, warn: Callable[..., None]) -> int:
    """Coerce one stream-supplied token count; count a non-number as 0.

    ``None`` is a legitimately absent bucket and is silent. A bool is never a token
    count (``int(True) == 1``). Any other unparseable value is schema drift: ``warn``
    is called with a ``%``-style message and its arguments.

    Rationale: .claude/notes/agents.md § Why token-shape drift warns instead of raising
    """
    if value is None:
        return 0
    if isinstance(value, bool) or not isinstance(value, int | float | str):
        warn("token count had unexpected type %s (%r); counted as 0", type(value).__name__, value)
        return 0
    try:
        return int(value)
    except (TypeError, ValueError):
        warn("token count %r was not parseable as an int; counted as 0", value)
        return 0
