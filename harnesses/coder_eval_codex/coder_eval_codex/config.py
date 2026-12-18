"""OpenAI Codex's ``agent:`` fields."""

from __future__ import annotations

from types import MappingProxyType
from typing import Literal

from pydantic import Field

from coder_eval.spi import BaseAgentConfig, PermissionMode


type CodexEffort = Literal["none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra"]
"""The members of the pinned SDK's `ReasoningEffort`.

Its own parser accepts any string, so this type is what refuses a typo."""


class CodexAgentConfig(BaseAgentConfig):
    """OpenAI Codex."""

    type: Literal["codex"]  # pyright: ignore[reportIncompatibleVariableOverride, reportGeneralTypeIssues] — the kind narrows the open base type and stays required

    removed_keys = MappingProxyType(
        {
            "tool_output_token_limit": (
                "tool_output_token_limit is not a field of the codex agent; the harness pins it at 10000."
            ),
            "sdk_options": "sdk_options is not a field of the codex agent; set agent.effort.",
        }
    )
    legacy_unset_keys = MappingProxyType({"tool_output_token_limit": 10_000, "sdk_options": {}})
    """The two keys that 0.12.19 writes for Codex."""

    permission_mode: PermissionMode | None = Field(
        default=None,
        description="Not read by this harness (its contract row is unsupported), so no mode is recorded.",
    )
    effort: CodexEffort | None = Field(
        default=None,
        description="Reasoning effort sent on each turn. None sends none, so the model's default applies.",
    )
