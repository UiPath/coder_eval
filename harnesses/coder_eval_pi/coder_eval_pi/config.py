"""Pi's ``agent:`` fields."""

from __future__ import annotations

from typing import Literal

from pydantic import Field

from coder_eval.spi import BaseAgentConfig


type PiThinkingLevel = Literal["off", "minimal", "low", "medium", "high", "xhigh", "max"]
"""Pi's reasoning effort: wider than any other kind's, so it is its own Literal."""


class PiAgentConfig(BaseAgentConfig):
    """The ``pi`` Node coding agent, over ``pi -p --mode json``.

    ``model`` is Pi's provider-prefixed ``provider/model`` form, passed through verbatim.
    """

    type: Literal["pi"]  # pyright: ignore[reportIncompatibleVariableOverride, reportGeneralTypeIssues] — the kind narrows the open base type and stays required

    thinking_level: PiThinkingLevel = Field(
        default="medium",
        description="Pi reasoning effort passed as --thinking (off/minimal/low/medium/high/xhigh/max).",
    )
