"""The environment variables the Antigravity harness reads, as its own `HarnessSettings`.

The session builds one instance from the environment (after ``.env``); `preflight` and the launch
read it with `AntigravitySettings.of`. The `.env` names are the ones core `Settings` used to hold.
"""

from __future__ import annotations

from pydantic import Field

from coder_eval.spi import CREDENTIAL, HarnessSettings


class AntigravitySettings(HarnessSettings):
    """The Gemini Developer API key and the model fallback."""

    gemini_api_key: str | None = Field(default=None, json_schema_extra=CREDENTIAL)
    """What the Gemini Developer API authenticates with. It reaches the harness inside the SDK's
    own handshake, never an argv."""

    antigravity_model: str | None = None
    """The fallback when a task pins no ``agent.model`` on Antigravity."""
