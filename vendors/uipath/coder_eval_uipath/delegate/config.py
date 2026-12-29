"""Delegate's ``agent:`` fields."""

from __future__ import annotations

from types import MappingProxyType
from typing import Literal

from pydantic import Field

from coder_eval.spi import BaseAgentConfig, PermissionMode


type DelegateEffort = Literal["low", "medium", "high", "xhigh", "max"]  # noqa: R14 reason: the SDK's levels, not the Messages API's docs/adr/0015-tallies-suites-and-experiments.md#simulator-effort-adaptive-only
"""The reasoning-effort values the SDK accepts; it only warns on any other value."""


class DelegateAgentConfig(BaseAgentConfig):
    """UiPath's Delegate agent, over ``@uipath/delegate-sdk`` in a Node host per turn.

    ``model`` is a Delegate id with underscores (``gpt_6_luna``), passed through verbatim.
    """

    type: Literal["delegate"]  # pyright: ignore[reportIncompatibleVariableOverride, reportGeneralTypeIssues] — the kind narrows the open base type and stays required

    removed_keys = MappingProxyType(
        {
            "sdk_options": "sdk_options is not a field of the delegate agent; set agent.effort.",
            "session_id": "session_id is not a field of the delegate agent; each run starts a new session.",
        }
    )
    legacy_unset_keys = MappingProxyType({"sdk_options": {}, "session_id": None})
    """``sdk_options``, which 0.12.12 writes for Delegate, and ``session_id``, which 0.12.5 writes."""

    permission_mode: PermissionMode | None = Field(
        default=None,
        description="Not read by this harness (its contract row is unsupported), so no mode is recorded.",
    )

    effort: DelegateEffort | None = Field(
        default=None,
        description="Reasoning-effort tier sent as the SDK's effort (low/medium/high/xhigh/max). None sends none.",
    )
    project_id: str | None = Field(
        default=None,
        description=(
            "Client-side wiki-routing key (never sent to the backend). None means session-scoped "
            "wiki state under a server-assigned session id instead of a stable project directory."
        ),
    )
    enable_computer_use: bool = Field(
        default=False,
        description=(
            "Forwarded as the SDK's enableComputerUse. False (the default, and NOT the SDK's own "
            "default of True) drops screenshots/window-list/focused-element/UI-automation tools "
            "only — file, shell, Office and PDF tools are unaffected. Kept off by default because "
            "this is a headless eval harness: True requires macOS Accessibility/Screen-Recording "
            "grants that a CI runner does not have, and throws unconditionally on Linux."
        ),
    )
