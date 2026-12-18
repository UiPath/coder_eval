"""The environment variable the Grok Build harness reads, as its own `HarnessSettings`.

The session builds one instance from the environment (after ``.env``); the launch reads it with
`GrokSettings.of`.
"""

from __future__ import annotations

from coder_eval.spi import HarnessSettings


class GrokSettings(HarnessSettings):
    """The endpoint of the direct route."""

    grok_base_url: str = "https://api.x.ai/v1"
    """The OpenAI-compatible endpoint that grok calls on the direct route, with the key in
    ``GROK_API_KEY``. A task cannot set it: a stored file must not choose the host that gets the key."""
