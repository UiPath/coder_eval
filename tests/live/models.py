"""The one map of which model a live run of each harness kind uses.

The live conftest, the bench's live module and the live corpus and adversarial tests read it. A
model is either fixed here or named by a variable, which is read when it is asked for: the live
suite loads ``.env`` only on its first credential check, after this module is imported.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass


HAIKU = "claude-haiku-4-5-20251001"
"""The default Claude model of a live run; the two-model case also runs a Sonnet sub-agent.
Never Opus: a live suite is a recurring bill."""

FLASH_LITE = "gemini-3.5-flash-lite"
"""The cheapest Gemini a live run uses. Antigravity names no model variable of its own."""

LUNA = "gpt_5_6_luna"
"""The cheapest Delegate id the backend accepts."""

GROK = "grok-4.7"
"""The model Grok Build runs: the Azure AI Foundry deployment name, which the Bedrock route
qualifies to the region's ``xai.`` inference profile."""

GATEWAY = "deepseek.v3.2"
"""The gateway model of the grok LiteLLM case: the model that
``tools/litellm_proxy/litellm-config.yaml`` names its cost lead, $0.74 / $2.22 per Mtok on Bedrock."""

CODEX_V2_SPAWNER = "gpt-5.6-terra"
"""The model the v2 sub-agent case runs, because the model selects the spawn shape
(ADR 0018#codex-v2-spawn-started-item)."""


@dataclass(frozen=True)
class LiveModel:
    """A fixed model, or the variable that names one. Exactly one of the two is set."""

    fixed: str | None = None
    variable: str | None = None
    on_bedrock: bool = False
    """Whether this kind runs on the Bedrock route when ``API_BACKEND=bedrock``; the route gives the
    model its Bedrock id."""

    def resolve(self, environ: Mapping[str, str] = os.environ) -> str | None:
        return self.fixed if self.variable is None else environ.get(self.variable) or None


LIVE_MODELS: dict[str, LiveModel] = {
    "claude-code": LiveModel(fixed=HAIKU, on_bedrock=True),
    "codex": LiveModel(variable="CODEX_MODEL"),
    "pi": LiveModel(variable="PI_SPIKE_MODEL"),
    "opencode": LiveModel(variable="OPENCODE_SPIKE_MODEL"),
    "antigravity": LiveModel(fixed=FLASH_LITE),
    "delegate": LiveModel(fixed=LUNA),
    "grok-build": LiveModel(fixed=GROK, on_bedrock=True),
}
