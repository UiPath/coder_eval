"""OpenCode's ``agent:`` fields."""

from __future__ import annotations

from types import MappingProxyType
from typing import Literal

from pydantic import Field

from coder_eval.spi import BaseAgentConfig


class OpenCodeAgentConfig(BaseAgentConfig):
    """OpenCode, the open-source terminal coding agent, over ``opencode run --format json``.

    ``model`` is OpenCode's ``provider/model`` form and is passed through verbatim.
    """

    type: Literal["opencode"]  # pyright: ignore[reportIncompatibleVariableOverride, reportGeneralTypeIssues] — the kind narrows the open base type and stays required

    removed_keys = MappingProxyType(
        {
            "sdk_options": "sdk_options is not a field of the opencode agent; set agent.variant.",
            "require_token_telemetry": "require_token_telemetry is not a field of the opencode agent; delete it.",
        }
    )
    legacy_unset_keys = MappingProxyType({"sdk_options": {}})
    """The key that 0.12.19 writes for OpenCode."""

    variant: str | None = Field(
        default=None,
        description=(
            "Provider-specific reasoning effort passed through as OpenCode's --variant "
            "(e.g. 'minimal', 'high', 'max'). None leaves the provider default."
        ),
    )
    pure: bool = Field(
        default=True,
        description=(
            "Run OpenCode with --pure (no external plugins), isolating the sandbox from "
            "host-level OpenCode plugin config. Mirrors the isolation rationale behind "
            "the Claude agent's `setting_sources: []`. Set False to load host plugins."
        ),
    )
