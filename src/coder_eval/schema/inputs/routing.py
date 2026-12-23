"""Where an LLM call goes: the three API routes, as a discriminated union that fits on a record.

Resolution (`resolve/`) owns which route a run's settings produce, and whether its credentials
are complete. This module is the shape only.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Annotated, Any, Literal

from pydantic import ConfigDict, Field

from coder_eval.schema.inputs.base import Input
from coder_eval.schema.inputs.enums import ApiBackend


AWS_REGION_PATTERN = r"^[a-z]{2}(-gov|-iso[a-z]?)?-[a-z]+-[0-9]+$"
"""An AWS region such as ``eu-north-1``; ``[0-9]``, not ``\\d``, which would admit a non-ASCII
digit that IDNA encodes into the host."""

BEDROCK_REGION_PREFIXES: tuple[str, ...] = ("eu.", "us.", "apac.", "global.")
"""The region prefixes of a Bedrock cross-region inference-profile id."""

BEDROCK_VERSION_SUFFIX: re.Pattern[str] = re.compile(r"-v\d+(?::\d+)?\Z")
"""The version suffix of a Bedrock model id: ``-v1:0`` in ``anthropic.claude-haiku-4-5-20251001-v1:0``."""

SNAPSHOT_DATE_SUFFIX: re.Pattern[str] = re.compile(r"-[0-9]{8}\Z")
"""Eight trailing digits after a dash, as a snapshot date is written: ``claude-haiku-4-5-20251001``
is the snapshot of ``claude-haiku-4-5``."""

BEDROCK_MODEL_IDS: Mapping[str, str] = {
    "claude-haiku-4-5": "claude-haiku-4-5-20251001-v1:0",
    "claude-sonnet-4-5": "claude-sonnet-4-5-20250929-v1:0",
    "claude-opus-4-5": "claude-opus-4-5-20251101-v1:0",
    "claude-opus-4-6": "claude-opus-4-6-v1",
}
"""The Claude aliases whose Bedrock id the date rule cannot give, as Bedrock lists them.

Bedrock refuses each key as it is, and ``claude-opus-4-6`` takes ``-v1``, not ``-v1:0``.
"""


def to_bedrock_inference_profile(model: str | None, region: str | None) -> str | None:
    """Qualify a Claude alias into a Bedrock cross-region inference-profile id.

    A bare alias gets its Bedrock id (`bedrock_model_id`), the ``anthropic.`` vendor qualifier,
    then the region's prefix, so one model name works in every region. An id that already
    carries a known region prefix passes through unchanged, which is how a caller pins one
    specific profile.

    Examples:
        With ``region="eu-north-1"``: ``claude-sonnet-4-6`` and
        ``anthropic.claude-sonnet-4-6`` both become ``eu.anthropic.claude-sonnet-4-6``;
        ``claude-haiku-4-5-20251001`` becomes ``eu.anthropic.claude-haiku-4-5-20251001-v1:0``;
        ``us.anthropic.claude-sonnet-4-6`` is returned unchanged.
    """
    if not model or not region:
        return model
    model = model.strip()
    if not model:
        return None
    if model.startswith(BEDROCK_REGION_PREFIXES):
        return model
    alias = model.removeprefix("anthropic.")
    if alias.startswith("claude-"):
        model = f"anthropic.{bedrock_model_id(alias)}"
    region_lower = region.lower()
    if region_lower.startswith("eu-"):
        return f"eu.{model}"
    if region_lower.startswith("us-"):
        return f"us.{model}"
    if region_lower.startswith("ap-"):
        return f"apac.{model}"
    return model


def bedrock_model_id(alias: str) -> str:
    """The Bedrock id of a bare Claude alias, without the vendor and region qualifiers.

    An alias with a version suffix is the caller's own id. A listed alias takes its
    `BEDROCK_MODEL_IDS` entry; a dated alias (``-YYYYMMDD``) takes ``-v1:0``; any other alias
    is the Bedrock id as it is (``claude-sonnet-4-6``, ``claude-opus-4-8``).
    """
    if BEDROCK_VERSION_SUFFIX.search(alias):
        return alias
    if alias in BEDROCK_MODEL_IDS:
        return BEDROCK_MODEL_IDS[alias]
    return f"{alias}-v1:0" if SNAPSHOT_DATE_SUFFIX.search(alias) else alias


class DirectRoute(Input):
    """Straight to the provider, with no gateway between: the Anthropic API for a Claude model, or the
    endpoint that a harness's own settings name. The harness picks its own credential.

    A judge or a simulator on a direct route uses the ``ANTHROPIC_API_KEY`` of the host that makes
    the call.
    """

    model_config = ConfigDict(frozen=True)

    kind: Literal[ApiBackend.DIRECT] = ApiBackend.DIRECT
    model: str | None = Field(
        default=None, description="Where checker_context.api_route.model lands; the harness never reads it."
    )


class BedrockRoute(Input):
    """Through AWS Bedrock with bearer-token authentication.

    It carries no credential: a route flows through recorded state, and the token is a secret.
    Each consumer that needs it reads the settings itself.
    """

    model_config = ConfigDict(frozen=True)

    kind: Literal[ApiBackend.BEDROCK] = ApiBackend.BEDROCK
    region: str = Field(
        pattern=f"^$|{AWS_REGION_PATTERN}",
        description=(
            "An AWS region such as eu-north-1; the Bedrock host is built from it, and its prefix qualifies the "
            "model ids. Empty only in a migrated record that named none."
        ),
    )
    model: str | None = Field(default=None, description="Cross-region model id, e.g. eu.anthropic.claude-sonnet-4-6.")
    small_model: str | None = Field(default=None, description="Cross-region small-model id.")
    disable_attribution_header: bool = Field(
        default=True, description="Whether to drop the billing header Bedrock rejects as a reserved keyword."
    )


class LiteLLMRoute(Input):
    """Through the LiteLLM gateway, which serves the Anthropic and the OpenAI formats, or any provider the
    ``litellm`` library reaches.

    It carries no base URL and no credential, for the same reason :class:`BedrockRoute` does
    not. ``params`` is passed to the completion call verbatim; ``env_params`` maps a keyword
    name to the environment variable to read it from at call time, so a provider's secrets stay
    out of the task YAML and only ``env_params`` is safe to record.
    """

    model_config = ConfigDict(frozen=True)

    kind: Literal[ApiBackend.LITELLM] = ApiBackend.LITELLM
    model: str | None = Field(default=None, description="The provider's model id.")
    small_model: str | None = Field(default=None, description="The provider's small-model id.")
    params: dict[str, Any] | None = Field(default=None, description="Provider kwargs, passed through verbatim.")
    env_params: dict[str, str] | None = Field(
        default=None, description="Kwarg name -> the environment variable to read its value from at call time."
    )


RECORDED_ROUTE_PARAMS: frozenset[str] = frozenset({"api_version", "num_retries", "temperature"})
"""The ``LiteLLMRoute.params`` keys a recorded route may keep: call-shape kwargs that choose no host.

Every other key, a destination among them (``api_base``, ``base_url``, ``model_list``), is dropped
by ``migrate`` and refused by ``evaluate`` of a stored plan.
"""


_MODEL_ID = re.compile(r"[A-Za-z0-9._:/+-]+(?:@[0-9]+)?")
"""The characters a recorded model id may hold: a provider prefix, a name, a version, a region, and
a Vertex ``@<digits>`` version at the end."""

_SCHEME = re.compile(r"(?:^|/)(?:https?|wss?):", re.IGNORECASE)


def unrecorded_params(params: Mapping[str, Any] | None) -> list[str]:
    """The sorted keys of ``params`` outside :data:`RECORDED_ROUTE_PARAMS`; ``[]`` for ``None``."""
    return sorted(set(params or {}) - RECORDED_ROUTE_PARAMS)


def host_in_model(route: LiteLLMRoute) -> str | None:
    """The first of ``model`` and ``small_model`` that may name a host, or ``None``.

    LiteLLM reads a provider prefix and a URL out of a model id, so a recorded id can carry the
    host a judge sends this host's credentials to. An id is an allowlist of characters
    (`_MODEL_ID`) with no ``//`` and no segment that starts with a URL scheme; anything else (a
    scheme, a user, an escape) counts as a host.
    """
    for name, value in (("model", route.model), ("small_model", route.small_model)):
        if value is not None and (not _MODEL_ID.fullmatch(value) or "//" in value or _SCHEME.search(value)):
            return name
    return None


ApiRoute = Annotated[DirectRoute | BedrockRoute | LiteLLMRoute, Field(discriminator="kind")]
"""The ``kind`` is the backend's `ApiBackend` value (ADR 0003#route-kind-is-backend)."""
