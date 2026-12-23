"""Freehand's ``agent:`` fields."""

from __future__ import annotations

from typing import Literal

from pydantic import Field

from coder_eval.spi import BaseAgentConfig, PermissionMode
from coder_eval_freehand.contract import ProviderName


class FreehandAgentConfig(BaseAgentConfig):
    """The ``freehand`` CLI of the ``freehand-ai`` package, over ``freehand -p - --json``.

    ``model`` is required on the direct backend: Freehand's own default model is not a cheap one.
    """

    type: Literal["freehand"]  # pyright: ignore[reportIncompatibleVariableOverride, reportGeneralTypeIssues] — the kind narrows the open base type and stays required

    provider: ProviderName = Field(
        default="anthropic",
        description="The model API: the Anthropic Messages API, or the OpenAI Responses API.",
    )
    permission_mode: PermissionMode | None = Field(
        default=None,
        description="Not read by this harness (its contract row is unsupported), so no mode is recorded.",
    )
