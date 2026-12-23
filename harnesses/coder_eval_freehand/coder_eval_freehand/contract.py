"""What Freehand honours of the uniform agent fields, and the names its launch writes.

Freehand has one tool, ``bash``, and no tool list, so no tool field is enforced
(ADR 0025#freehand-bash-is-canonical-bash). It reports its usage for each model call, from its session
journal (ADR 0025#freehand-usage-from-journal).
"""

from __future__ import annotations

from typing import Final, Literal, NamedTuple

from coder_eval.spi import Enforcement, HarnessContract, TimingBasis, UsageGranularity, VersionRange


EXECUTABLE = "freehand"
"""The CLI the runner spawns inside the environment, resolved through its PATH."""

MINIMUM_CLI_VERSION = "0.1.5"
"""The oldest CLI this decoder reads, the one whose line shape is verified."""

STALL_SECONDS = 300
"""How long an open generation may go quiet before the runner calls the turn stalled: Freehand's own
retry wait writes one ``retry`` line and then nothing (ADR 0025#freehand-home-per-replicate)."""

STREAM_IDLE_MS = 120_000
"""How long Freehand waits on a silent stream before it connects again, in milliseconds as its
``config.json`` takes it: 120 s, below `STALL_SECONDS`, so Freehand connects again before the runner
stops the turn."""

type ProviderName = Literal["anthropic", "openai"]
"""The model APIs a Freehand agent can use: the Anthropic Messages API and the OpenAI Responses API."""

HOME_SUBPATH = ".coder_eval/freehand"
"""The folder under the agent HOME that holds each harness instance's own ``FREEHAND_HOME``."""

JOURNAL_STREAM = "journal"
"""The stream name of each followed session journal."""

JOURNAL_GLOB = "sessions/*/log/journal.jsonl"
"""Each session journal under ``FREEHAND_HOME``: no flag names the session folder, so the launch follows
a pattern (ADR 0026#followed-file-names-stream-path)."""

ANTHROPIC_KEY = "ANTHROPIC_API_KEY"
"""The variable the Anthropic provider reads its key from on the direct route."""

OPENAI_KEY = "OPENAI_API_KEY"
"""The variable the OpenAI provider reads its key from on the direct route."""

HOME_VAR = "HOME"
"""Set to the build's login-shell folder, when it has one, so the login shell of each ``bash`` call
keeps the mocks."""

ZDOTDIR_VAR = "ZDOTDIR"
"""The same folder for zsh, which selects its dotfiles by this rather than by HOME."""

BEARER_VAR = "ANTHROPIC_AUTH_TOKEN"
"""The variable the Anthropic SDK sends as a bearer token when it is set; every launch blanks it."""

BEDROCK_BASE_URL = "https://bedrock-runtime.{region}.amazonaws.com/anthropic"
"""The Anthropic Messages endpoint of Bedrock in one region."""

BEDROCK_KEY_VAR = "AWS_BEARER_TOKEN_BEDROCK"
"""The variable Freehand reads its key from on the Bedrock route; the launch env sets it from the settings."""

GATEWAY_KEY_VAR = "LITELLM_AUTH_TOKEN"
"""The variable Freehand reads its gateway key from; the launch env sets it from the settings."""

RESPONSES_PATH = "/responses"
"""The path Freehand's OpenAI provider adds to its base URL."""


class Provider(NamedTuple):
    """How one provider reaches Freehand: its ``--provider`` value, its direct-route key variable, and
    what the launch appends to ``LITELLM_BASE_URL``."""

    flag: str
    key_variable: str
    gateway_path: str


PROVIDERS: Final[dict[ProviderName, Provider]] = {
    "anthropic": Provider("anthropic", ANTHROPIC_KEY, ""),
    "openai": Provider("openai-responses", OPENAI_KEY, "/v1"),
}

CONFIG_JSON: Final[dict[str, object]] = {
    "cache_keepalive_s": 0,
    "unbounded_connection_retries": False,
    "stream_idle_timeout_ms": STREAM_IDLE_MS,
}
"""The ``config.json`` every launch uploads into ``FREEHAND_HOME`` (ADR 0025#freehand-home-per-replicate)."""

NATIVE_TOOL_NAMES: Final[dict[str, str]] = {"bash": "Bash"}
"""Freehand's own tool names -> the canonical vocabulary; another native name keeps itself."""

CONTRACT = HarnessContract(
    system_prompt=Enforcement.UNSUPPORTED,
    plugin_skills=Enforcement.ENFORCED,
    permission_mode=Enforcement.UNSUPPORTED,
    allowed_tools=Enforcement.UNSUPPORTED,
    disallowed_tools=Enforcement.UNSUPPORTED,
    cooperative_stop=True,
    reports_cost=False,
    honours_route=True,
    usage_granularity=UsageGranularity.GENERATION,
    timing_basis=TimingBasis.TURN_CLOCK,
    stall_seconds=STALL_SECONDS,
    version_range=VersionRange(minimum=MINIMUM_CLI_VERSION),
    empty_turn_exempt=False,
    home_dirs=(HOME_SUBPATH,),
    session_resume=True,
    credential_variables=(ANTHROPIC_KEY, OPENAI_KEY),
)
"""The class order of the keys; `FreehandHarness.contract_for` puts the configured provider's key first."""
