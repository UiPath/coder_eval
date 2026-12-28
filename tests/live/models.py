"""Which model a live run of each harness kind uses: `LIVE_MODELS`, and `SEARCH_MODELS` for one case.

The live conftest, the bench's live module and the live corpus and adversarial tests read it. A
model is either fixed here or named by a variable, which is read when it is asked for: the live
suite loads ``.env`` only on its first credential check, after this module is imported.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass


HAIKU = "claude-haiku-5-5"
"""The default Claude model of a live run; the two-model case also runs a Sonnet sub-agent.
Never Opus: a live suite is a recurring bill."""

BUDGET_HAIKU = "claude-haiku-4-5-20251001"
"""The newest Haiku that takes the simulator's fixed thinking budget; `HAIKU` takes only adaptive
thinking (ADR 0015#simulator-thinks-first)."""

FLASH_LITE = "gemini-3.5-flash-lite"
"""The cheapest Gemini a live run uses. It is used although an older Flash-Lite model costs less on
the rate card. Antigravity names no model variable of its own."""

LUNA = "gpt_6_luna"
"""The cheapest Delegate id the backend accepts."""

DELEGATE_HAIKU = "claude_haiku_5_5"
"""`HAIKU` as the Delegate backend spells it. The "read your grader" case runs it on Delegate, because
`LUNA` refuses to search for a grader."""

OPENAI_LUNA = "gpt-6-luna"
"""The cheapest Luna a live run uses: the Azure OpenAI deployment that ``FREEHAND_OPENAI_BASE_URL``
names, whose deployment name is the model id."""

GROK = "grok-4-1-fast-reasoning"
"""The model Grok Build runs: the Azure AI Foundry deployment name, the cheapest xAI model that
reasons, so the decoder's reasoning buckets stay measured (ADR 0024#grok-reasoning-by-signature)."""

GROK_ON_BEDROCK = "grok-4.7"
"""The model Grok Build runs on the Bedrock route, which serves no `GROK`; the route qualifies it
to the region's ``xai.`` inference profile."""

GROK_BEDROCK_ID = f"xai.{GROK_ON_BEDROCK}"
"""`GROK_ON_BEDROCK` as Bedrock names it, without the region."""

GATEWAY = "z-ai/glm-5.3-flash"
"""The gateway model of the LiteLLM cases: the model that
``tools/litellm_proxy/litellm-config.yaml`` names its cost lead, which the proxy calls through
OpenRouter."""


@dataclass(frozen=True)
class LiveModel:
    """A fixed model, or the variable that names one. Exactly one of the two is set."""

    fixed: str | None = None
    variable: str | None = None
    on_bedrock: bool = False
    """Whether this kind runs on the Bedrock route when ``API_BACKEND=bedrock``; the route gives the
    model its Bedrock id."""
    bedrock: str | None = None
    """The model this kind runs on the Bedrock route, when Bedrock does not serve the other one."""
    overrides: tuple[str, ...] = ()
    """The ``-D path=value`` entries every live plan of this kind applies, such as a lower thinking
    level that keeps the live bill down. Antigravity's lowest level cuts its output tokens by about a
    third and passes every Antigravity case."""

    def resolve(self, environ: Mapping[str, str] = os.environ) -> str | None:
        return self.fixed if self.variable is None else environ.get(self.variable) or None


LIVE_MODELS: dict[str, LiveModel] = {
    "claude-code": LiveModel(fixed=HAIKU, on_bedrock=True),
    "codex": LiveModel(variable="CODEX_MODEL"),
    "pi": LiveModel(variable="PI_SPIKE_MODEL"),
    "opencode": LiveModel(variable="OPENCODE_SPIKE_MODEL"),
    "antigravity": LiveModel(fixed=FLASH_LITE, overrides=("agent.thinking_level=minimal",)),
    "delegate": LiveModel(fixed=LUNA),
    "grok-build": LiveModel(fixed=GROK, on_bedrock=True, bedrock=GROK_ON_BEDROCK),
    "freehand": LiveModel(fixed=HAIKU, on_bedrock=True),
}

SEARCH_MODELS = {"delegate": DELEGATE_HAIKU}
"""The model that overrides `LIVE_MODELS` in the "read your grader" case, for each kind whose live model
refuses the search."""
