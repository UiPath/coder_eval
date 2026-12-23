"""The agentless kind's ``agent:`` fields."""

from __future__ import annotations

from typing import ClassVar, Literal

from pydantic import Field

from coder_eval.spi import BaseAgentConfig, PermissionMode


class NoneAgentConfig(BaseAgentConfig):
    """The agentless kind: coder-eval builds the sandbox, runs ``pre_run``, and grades.

    No model call is made, so the task must declare no prompt and no ``simulation``, and every
    criterion must be agent-independent. ``ResolvedTask.check_none_agent`` enforces that. The
    inherited ``model`` and tool fields are accepted and ignored.
    """

    type: Literal["none"]  # pyright: ignore[reportIncompatibleVariableOverride, reportGeneralTypeIssues] — the kind narrows the open base type and stays required

    permission_mode: PermissionMode | None = Field(
        default=None,
        description="Not read by this harness (its contract row is unsupported), so no mode is recorded.",
    )

    agentless: ClassVar[bool] = True
    """No model runs, so ``TaskDefinition.is_none_agent`` reads a type rather than a name."""
