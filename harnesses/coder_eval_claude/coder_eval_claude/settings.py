"""The environment variables the Claude Code harness reads, as its own `HarnessSettings`.

The session builds one instance from the environment (after ``.env``); the launch reads it with
`ClaudeSettings.of`.
"""

from __future__ import annotations

from coder_eval.spi import HarnessSettings


class ClaudeSettings(HarnessSettings):
    """The operator's sandbox statements for a host turn."""

    is_sandbox: str | None = None
    """``IS_SANDBOX``: the operator's statement that a root host is a disposable sandbox, so the
    CLI may run ``bypassPermissions`` as root. A string, because the launch must accept exactly
    what the CLI accepts (`launch.SANDBOX_ON`)."""

    claude_code_bubblewrap: str | None = None
    """``CLAUDE_CODE_BUBBLEWRAP``: the operator's statement that the host turn runs inside a
    bubblewrap sandbox, which the CLI also accepts at its root check. A string, because the launch
    must read it as the CLI reads it (`launch.BUBBLEWRAP_ON`)."""
