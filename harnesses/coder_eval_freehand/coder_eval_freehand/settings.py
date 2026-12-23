"""The environment variable the Freehand harness reads, as its own `HarnessSettings`.

The session builds one instance from the environment (after ``.env``); the launch reads it with
`FreehandSettings.of`.
"""

from __future__ import annotations

from coder_eval.spi import HarnessSettings


class FreehandSettings(HarnessSettings):
    """The endpoint of the OpenAI provider on the direct route."""

    freehand_openai_base_url: str | None = None
    """The OpenAI-compatible endpoint (an Azure OpenAI v1 endpoint, for example) that the OpenAI
    provider calls on the direct route, with the key in ``OPENAI_API_KEY``; ``None`` is Freehand's own
    default. A task cannot set it: a stored file must not choose the host that gets the key. The
    host is not a secret: a Freehand error summary can quote it, as it quotes ``api.openai.com``."""
