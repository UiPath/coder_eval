"""Antigravity's ``agent:`` fields."""

from __future__ import annotations

from types import MappingProxyType
from typing import Literal

from pydantic import Field

from coder_eval.spi import BaseAgentConfig


type ThinkingLevel = Literal["minimal", "low", "medium", "high", "xhigh"]
"""Antigravity's reasoning effort, mirrored as a plain Literal so no vendor SDK is imported."""


class AntigravityAgentConfig(BaseAgentConfig):
    """Antigravity, Google's Gemini coding harness, authenticated with ``GEMINI_API_KEY``."""

    type: Literal["antigravity"]  # pyright: ignore[reportIncompatibleVariableOverride, reportGeneralTypeIssues] — the kind narrows the open base type and stays required

    removed_keys = MappingProxyType(
        {"sdk_options": "sdk_options is not a field of the antigravity agent; set agent.thinking_level."}
    )
    legacy_unset_keys = MappingProxyType({"sdk_options": {}})
    """The key that 0.12.19 writes for Antigravity."""

    thinking_level: ThinkingLevel = Field(
        default="medium",
        description=(
            "Gemini reasoning effort (minimal/low/medium/high/xhigh). 'medium' is Google's recommended "
            "daily-driver default — the API otherwise defaults to the more expensive 'high'."
        ),
    )
