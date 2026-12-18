"""Grok Build's ``agent:`` fields."""

from __future__ import annotations

from typing import Literal

from pydantic import Field

from coder_eval.spi import BaseAgentConfig


type GrokEffort = Literal["none", "minimal", "low", "medium", "high", "xhigh", "max"]
"""The reasoning efforts grok 1.0.112 accepts."""


class GrokAgentConfig(BaseAgentConfig):
    """xAI's ``grok`` CLI (Grok Build), over ``grok --output-format streaming-json``.

    ``model`` is required: the launch writes one model entry for it in grok's ``config.toml``.
    """

    type: Literal["grok-build"]  # pyright: ignore[reportIncompatibleVariableOverride, reportGeneralTypeIssues] — the kind narrows the open base type and stays required

    effort: GrokEffort | None = Field(
        default=None,
        description="--reasoning-effort; unset sends none and the model default applies.",
    )
