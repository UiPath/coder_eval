"""The environment variables the Codex harness reads, as its own `HarnessSettings`.

The session builds one instance from the environment (after ``.env``); `preflight` and the launch
read it with `CodexSettings.of`. The `.env` names are the ones core `Settings` used to hold.
"""

from __future__ import annotations

from pydantic import Field

from coder_eval.spi import CREDENTIAL, HarnessSettings


class CodexSettings(HarnessSettings):
    """The Codex model fallback, credential and custom endpoint."""

    codex_model: str | None = None
    """The fallback when a task pins no ``agent.model`` on Codex."""

    codex_api_key: str | None = Field(default=None, json_schema_extra=CREDENTIAL)
    """What the Codex app-server authenticates with. It reaches the binary through the SDK's own
    login request, never through an argv and never through a stored line."""

    codex_base_url: str | None = None
    """A custom Codex endpoint. Set, it routes the run through a model provider whose ``model`` is
    the operator's own deployment name, so `agent.model` becomes required."""

    codex_api_version: str | None = None
    """The ``api-version`` query parameter Azure's Responses endpoint needs on every request.
    Other endpoints leave it unset."""
