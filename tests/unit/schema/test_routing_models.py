"""The three API routes round-trip through the ``kind`` discriminator, and the Bedrock qualifier."""

from __future__ import annotations

import re
from typing import Any, get_args

import pytest
from pydantic import BaseModel, TypeAdapter, ValidationError

from coder_eval.schema.inputs.enums import ApiBackend
from coder_eval.schema.inputs.routing import (
    BEDROCK_VERSION_SUFFIX,
    SNAPSHOT_DATE_SUFFIX,
    ApiRoute,
    BedrockRoute,
    DirectRoute,
    LiteLLMRoute,
    host_in_model,
    to_bedrock_inference_profile,
    unrecorded_params,
)


class _Carrier(BaseModel):
    """The shape a record uses: one nullable route field, discriminated by ``kind``."""

    route: ApiRoute | None = None


@pytest.mark.parametrize(
    "route",
    [
        DirectRoute(),
        DirectRoute(model="claude-haiku-4-5-20251001"),
        BedrockRoute(region="eu-north-1", model="eu.anthropic.claude-sonnet-4-6", small_model="x"),
        BedrockRoute(region="us-east-2", disable_attribution_header=False),
        LiteLLMRoute(),
        LiteLLMRoute(model="m", small_model="s", params={"top_p": 0.9}, env_params={"api_key": "MY_KEY"}),
    ],
    ids=["direct", "direct-no-judge", "bedrock", "bedrock-header-off", "litellm", "litellm-full"],
)
def test_a_route_round_trips_through_the_discriminator(route: Any) -> None:
    carrier = _Carrier(route=route)
    assert _Carrier.model_validate_json(carrier.model_dump_json()) == carrier


@pytest.mark.parametrize(
    ("route_class", "kind"),
    [(DirectRoute, "direct"), (BedrockRoute, "bedrock"), (LiteLLMRoute, "litellm")],
)
def test_each_kind_names_its_backend(route_class: type[BaseModel], kind: str) -> None:
    fields = {"region": "eu-north-1"} if route_class is BedrockRoute else {}
    assert route_class(**fields).model_dump()["kind"] == kind


def test_the_route_kinds_are_the_backends() -> None:
    (models, _) = get_args(ApiRoute)
    assert {model.model_fields["kind"].default for model in get_args(models)} == set(ApiBackend)


@pytest.mark.parametrize(
    "route", [{"kind": "anthropic_direct"}, {"kind": "aws_bedrock", "region": "eu-north-1"}], ids=["direct", "bedrock"]
)
def test_a_0_12_7_kind_is_refused(route: dict[str, str]) -> None:
    with pytest.raises(ValidationError, match="does not match any of the expected tags"):
        TypeAdapter(ApiRoute).validate_python(route)


def test_an_unknown_kind_is_rejected() -> None:
    with pytest.raises(ValidationError, match="kind"):
        _Carrier.model_validate({"route": {"kind": "vertex"}})


def test_a_route_is_frozen() -> None:
    with pytest.raises(ValidationError):
        DirectRoute().model = "x"  # type: ignore[misc]


def test_a_route_rejects_an_unknown_field() -> None:
    with pytest.raises(ValidationError, match="base_url"):
        LiteLLMRoute(base_url="http://localhost:4000")


def test_bedrock_requires_a_region() -> None:
    with pytest.raises(ValidationError, match="region"):
        BedrockRoute()


@pytest.mark.parametrize(
    "region",
    ["evil.example/", "evil.example#", "us-east-1.amazonaws.com@evil", "us-east-1\n", "US-EAST-1", "us-east-\u0661"],
)
def test_a_region_that_is_not_an_aws_region_is_refused(region: str) -> None:
    """The region becomes the Bedrock host, so a stored plan must not be able to point it elsewhere."""
    with pytest.raises(ValidationError, match="region"):
        BedrockRoute(region=region)


@pytest.mark.parametrize("region", ["", "eu-north-1", "us-gov-west-1", "ca-central-1", "ap-southeast-1"])
def test_an_aws_region_or_the_migrated_empty_one_is_accepted(region: str) -> None:
    assert BedrockRoute(region=region).region == region


@pytest.mark.parametrize(
    ("model", "region", "expected"),
    [
        ("claude-sonnet-4-6", "eu-north-1", "eu.anthropic.claude-sonnet-4-6"),
        ("claude-sonnet-4-6", "us-east-2", "us.anthropic.claude-sonnet-4-6"),
        ("claude-sonnet-4-6", "ap-southeast-1", "apac.anthropic.claude-sonnet-4-6"),
        ("anthropic.claude-sonnet-4-6", "eu-north-1", "eu.anthropic.claude-sonnet-4-6"),
        ("global.anthropic.claude-sonnet-4-6", "eu-north-1", "global.anthropic.claude-sonnet-4-6"),
        ("us.anthropic.claude-sonnet-4-6", "eu-north-1", "us.anthropic.claude-sonnet-4-6"),
        ("claude-sonnet-4-6", "ca-central-1", "anthropic.claude-sonnet-4-6"),
        ("  claude-sonnet-4-6  ", "eu-north-1", "eu.anthropic.claude-sonnet-4-6"),
        ("some-other-model", "eu-north-1", "eu.some-other-model"),
        (None, "us-east-2", None),
        ("claude-sonnet-4-6", None, "claude-sonnet-4-6"),
        ("   ", "eu-north-1", None),
        ("\t\n", "us-east-2", None),
        ("", "eu-north-1", ""),
    ],
)
def test_to_bedrock_inference_profile(model: str | None, region: str | None, expected: str | None) -> None:
    assert to_bedrock_inference_profile(model, region) == expected


@pytest.mark.parametrize(
    ("model", "expected"),
    [
        ("claude-haiku-4-5-20251001", "us.anthropic.claude-haiku-4-5-20251001-v1:0"),
        ("claude-haiku-4-5", "us.anthropic.claude-haiku-4-5-20251001-v1:0"),
        ("claude-sonnet-4-5-20250929", "us.anthropic.claude-sonnet-4-5-20250929-v1:0"),
        ("claude-sonnet-4-5", "us.anthropic.claude-sonnet-4-5-20250929-v1:0"),
        ("claude-opus-4-5", "us.anthropic.claude-opus-4-5-20251101-v1:0"),
        ("claude-opus-4-6", "us.anthropic.claude-opus-4-6-v1"),
        ("claude-sonnet-4-6", "us.anthropic.claude-sonnet-4-6"),
        ("claude-opus-4-8", "us.anthropic.claude-opus-4-8"),
        ("claude-sonnet-5-5", "us.anthropic.claude-sonnet-5-5"),
        ("claude-haiku-5-5", "us.anthropic.claude-haiku-5-5"),
        ("anthropic.claude-haiku-4-5-20251001", "us.anthropic.claude-haiku-4-5-20251001-v1:0"),
        ("claude-haiku-4-5-20251001-v1:0", "us.anthropic.claude-haiku-4-5-20251001-v1:0"),
        ("us.anthropic.claude-haiku-4-5-20251001", "us.anthropic.claude-haiku-4-5-20251001"),
    ],
)
def test_an_alias_becomes_the_id_that_bedrock_accepts(model: str, expected: str) -> None:
    """Each expected id is one that Bedrock's Converse API answered with 200 in us-east-1; a pin passes through."""
    assert to_bedrock_inference_profile(model, "us-east-1") == expected


@pytest.mark.parametrize(
    ("pattern", "value"),
    [(BEDROCK_VERSION_SUFFIX, "claude-haiku-4-5-v1:0\n"), (SNAPSHOT_DATE_SUFFIX, "claude-haiku-4-5-20251001\n")],
    ids=["a-version", "a-snapshot-date"],
)
def test_a_suffix_followed_by_a_newline_is_no_suffix(pattern: re.Pattern[str], value: str) -> None:
    assert pattern.search(value) is None


@pytest.mark.parametrize(
    ("params", "unrecorded"),
    [
        (None, []),
        ({"api_version": "x", "num_retries": 1, "temperature": 0}, []),
        ({"model_list": [], "api_base": "h", "num_retries": 1}, ["api_base", "model_list"]),
    ],
)
def test_unrecorded_params_are_the_sorted_keys_outside_the_allow_list(
    params: dict[str, Any] | None, unrecorded: list[str]
) -> None:
    assert unrecorded_params(params) == unrecorded


@pytest.mark.parametrize(
    ("route", "field"),
    [
        (LiteLLMRoute(model="openai/gpt"), None),
        (LiteLLMRoute(model="huggingface/https://evil.example"), "model"),
        (LiteLLMRoute(model="openai/gpt", small_model="m@evil.example"), "small_model"),
        (LiteLLMRoute(), None),
        (LiteLLMRoute(model="bedrock/us.anthropic.claude-haiku-4-5-20251001-v1:0"), None),
        (LiteLLMRoute(model="huggingface/http:evil.example"), "model"),
        (LiteLLMRoute(model="ollama/llama3:8b"), None),
        (LiteLLMRoute(model="vertex_ai/claude-sonnet-4@20250514"), None),
        (LiteLLMRoute(model="huggingface//evil.example/x"), "model"),
        (LiteLLMRoute(model="openai/m%40evil"), "model"),
        (LiteLLMRoute(model="openai/m evil"), "model"),
    ],
    ids=[
        "a-bare-id",
        "a-url",
        "a-small-model-with-a-user",
        "no-model",
        "a-bedrock-profile",
        "a-scheme-without-slashes",
        "a-tag-after-a-colon",
        "a-vertex-version",
        "a-double-slash",
        "an-escape",
        "a-space",
    ],
)
def test_a_model_id_that_names_a_host_is_named(route: LiteLLMRoute, field: str | None) -> None:
    assert host_in_model(route) == field
