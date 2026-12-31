"""How a judge reaches a model: one protocol, and the Messages-API transport over `urllib`.

`JudgeTransport` asks for one tool call (`verdict`) or a plain completion (`complete`).
The second is exactly `kernel.ports.Completion.complete`, so every transport is also the
`Completion` the dialog simulator injects. `MessagesApiTransport` serves both the Anthropic
endpoint and Bedrock from one request body and one response parse; they differ only in the URL,
the headers and one body key. No vendor SDK and no HTTP library enters the package (arch#package-layout).
"""

from __future__ import annotations

import asyncio
import http.client
import json
import logging
import re
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, Protocol

from coder_eval.kernel.errors import JudgeInfrastructureError, cut_head
from coder_eval.kernel.ports import ChatMessage, Completion, CompletionResult
from coder_eval.kernel.stored_line import as_object, fresh_input, token_count
from coder_eval.schema.inputs.routing import BEDROCK_VERSION_SUFFIX, BedrockRoute, to_bedrock_inference_profile
from coder_eval.schema.records.common import Usage
from coder_eval.schema.settings import Settings


logger = logging.getLogger(__name__)

CUT_STOP_REASONS = frozenset({"max_tokens", "model_context_window_exceeded", "refusal"})
"""The Messages API stop reasons that can end a reply before its last word."""

ANTHROPIC_MESSAGES_URL = "https://api.anthropic.com/v1/messages"
ANTHROPIC_VERSION = "2023-06-01"
BEDROCK_ANTHROPIC_VERSION = "bedrock-2023-05-31"

MAX_RETRIES = 3
INITIAL_DELAY_S = 2.0
BACKOFF_MULTIPLIER = 2.0
"""The judge's own retry schedule for a 429 or a 5xx: 0.12.7's values. `kernel/retry.py`
is keyed by `AgentErrorCategory`, and an HTTP status is not one."""

DEFAULT_TIMEOUT_S = 120.0

MIN_OUTPUT_TOKENS_PER_S = 50
"""The slowest generation that one try of `complete` waits for. The answer arrives whole, so a try
that ends before it is billed, and a retry is no faster."""

BODY_PREVIEW_CHARS = 500
"""How much of a failed response an error keeps."""

_ADAPTIVE_ONLY_FAMILY = re.compile(r"claude-(?:fable|mythos)(?![a-z])")
_VERSIONED_FAMILY = re.compile(r"claude-(opus|sonnet|haiku|fable|mythos)-(\d+)(?:-(\d{1,2}))?(?!\d)")
_FIRST_ADAPTIVE_ONLY = MappingProxyType({"opus": (4, 7), "sonnet": (5, 0), "haiku": (5, 0)})
_FIRST_NO_FORCED_TOOL = MappingProxyType({"opus": (5, 5), "sonnet": (5, 5), "fable": (5, 1), "mythos": (5, 1)})


@dataclass(frozen=True, slots=True)
class ToolSpec:
    """One tool a judge is told to call, in the vendor-neutral shape both wire formats derive from."""

    name: str
    description: str
    input_schema: Mapping[str, Any]


@dataclass(frozen=True, slots=True)
class ToolCallReply:
    """What a verdict tool call came back with.

    ``arguments`` is the LAST call of the named tool, or ``None`` with ``error`` saying why there
    was none. ``usage`` and ``model`` are whatever the provider reported (R04).
    """

    arguments: Mapping[str, Any] | None
    error: str | None
    usage: Usage | None
    model: str | None


class JudgeTransport(Completion, Protocol):
    """One model call, in either of the two shapes a judge needs."""

    async def verdict(
        self,
        *,
        model: str,
        system: str,
        user: str,
        temperature: float | None,
        max_tokens: int,
        tool: ToolSpec,
    ) -> ToolCallReply:
        """Ask for one call of ``tool`` and return its arguments.

        The call is forced where the model takes a forced tool call; a reply with no call gives
        ``arguments`` of ``None``. ``temperature`` of ``None`` sends no temperature.

        Raises:
            JudgeInfrastructureError: the endpoint could not be reached, kept refusing, or
                answered with something that is not a response.
        """
        ...


def to_anthropic_alias(model: str) -> str:
    """A vendor-prefixed id as the bare alias the Anthropic endpoint takes.

    Strips a leading ``anthropic.`` and a trailing ``-vN[:M]``; idempotent on a bare alias.

    Raises:
        ValueError: nothing is left.
    """
    stripped = model.strip().removeprefix("anthropic.")
    stripped = BEDROCK_VERSION_SUFFIX.sub("", stripped)
    if not stripped:
        raise ValueError(f"Cannot translate empty model to Anthropic alias (input={model!r})")
    return stripped


def to_bedrock_model(model: str, region: str) -> str:
    """A model id as the cross-region inference profile Bedrock invokes.

    `to_bedrock_inference_profile` gives a bare alias its Bedrock id and adds the vendor and the
    region prefixes; an id with a region prefix passes through unchanged.

    Raises:
        ValueError: nothing is left.
    """
    qualified = to_bedrock_inference_profile(model.strip(), region)
    if not qualified:
        raise ValueError(f"Cannot translate empty model to Bedrock id (input={model!r})")
    return qualified


def takes_a_thinking_budget(model: str) -> bool:
    """Whether ``model`` takes the ``thinking`` of type ``enabled`` with ``budget_tokens`` that
    `MessagesApiTransport.complete` sends (ADR 0015#simulator-thinks-first).

    The ``claude-`` part of a bare, Bedrock or region-prefixed id names the family and the
    version; a date or a ``-vN:M`` suffix is not a version. Fable, Mythos, Opus 4.7 and later,
    Sonnet 5 and later and Haiku 5 and later take only adaptive thinking, so they give ``False``.
    An id that names no such family, an older Claude model among them, gives ``True``.
    """
    if _ADAPTIVE_ONLY_FAMILY.search(model):
        return False
    match = _VERSIONED_FAMILY.search(model)
    if match is None:
        return True
    family, major, minor = match.groups()
    return (int(major), int(minor or 0)) < _FIRST_ADAPTIVE_ONLY[family]


def takes_a_temperature(model: str) -> bool:
    """Whether ``model`` takes the ``temperature`` that `MessagesApiTransport.verdict` sends
    (ADR 0031#adaptive-only-judge-no-temperature).

    A model that takes only adaptive thinking refuses a temperature that is not the default, so
    this is `takes_a_thinking_budget`.
    """
    return takes_a_thinking_budget(model)


def takes_a_forced_tool(model: str) -> bool:
    """Whether ``model`` takes the ``tool_choice`` of type ``tool`` that `MessagesApiTransport.verdict`
    sends (ADR 0031#judge-tool-forced-where-taken).

    The family and the version are read as `takes_a_thinking_budget` reads them. A versioned
    family at or above its entry in `_FIRST_NO_FORCED_TOOL` refuses it, and a Fable or Mythos id
    with no version refuses it. Every other id takes it.
    """
    match = _VERSIONED_FAMILY.search(model)
    if match is None:
        return not _ADAPTIVE_ONLY_FAMILY.search(model)
    family, major, minor = match.groups()
    cutoff = _FIRST_NO_FORCED_TOOL.get(family)
    return cutoff is None or (int(major), int(minor or 0)) < cutoff


def usage_from_messages_api(response: Mapping[str, Any]) -> Usage | None:
    """The Messages API's ``usage`` block as the record's five buckets; an absent key stays ``None``."""
    usage = response.get("usage")
    if not isinstance(usage, dict):
        return None
    return Usage(
        uncached_input=token_count(usage.get("input_tokens"), absent=None),
        output=token_count(usage.get("output_tokens"), absent=None),
        cache_creation=token_count(usage.get("cache_creation_input_tokens"), absent=None),
        cache_read=token_count(usage.get("cache_read_input_tokens"), absent=None),
    )


def usage_from_openai(response: Mapping[str, Any]) -> Usage | None:
    """An OpenAI-shaped ``usage`` block as the record's buckets.

    ``prompt_tokens`` is the whole prompt, the cached prefix and the cache write included (litellm
    adds both for Anthropic), so the fresh slice is the prompt less both. A bucket that the response
    leaves out or sets to ``null`` holds nothing and stays unmeasured in the record; a malformed
    bucket, or buckets above the prompt, leave the fresh slice unmeasured
    (ADR 0008#fresh-input-never-clipped).
    """
    usage = response.get("usage")
    if not isinstance(usage, dict):
        return None
    prompt = token_count(usage.get("prompt_tokens"), absent=None)
    details = as_object(usage.get("prompt_tokens_details"))
    cache = ("cached_tokens", "cache_write_tokens")
    read, write = (token_count(details.get(key), absent=None) for key in cache)
    fresh = fresh_input(prompt, *(token_count(details.get(key), absent=0) for key in cache))
    return Usage(
        uncached_input=fresh,
        output=token_count(usage.get("completion_tokens"), absent=None),
        cache_creation=write,
        cache_read=read,
    )


Post = Callable[[str, Mapping[str, str], Mapping[str, Any], float], tuple[int, bytes]]
"""One HTTPS POST: ``(url, headers, body, timeout)`` -> ``(status, body bytes)``. Blocking; it
runs in a thread. A test replaces it and no network is ever touched."""


def _post(url: str, headers: Mapping[str, str], body: Mapping[str, Any], timeout: float) -> tuple[int, bytes]:
    request = urllib.request.Request(  # noqa: S310 — the URL is one of the two https:// literals above
        url, data=json.dumps(body).encode("utf-8"), headers=dict(headers), method="POST"
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as answer:  # noqa: S310 — as above  # nosec B310
            return answer.status, answer.read()
    except urllib.error.HTTPError as error:
        return error.code, error.read()


class MessagesApiTransport:
    """The Anthropic Messages API over `urllib.request`, at either of the endpoints that speak it.

    The credential travels in a header and nowhere else: it is never logged, never part of a
    `repr`, and never part of what a judge is sent.
    """

    def __init__(
        self,
        *,
        url: str,
        headers: Mapping[str, str],
        body_extra: Mapping[str, Any],
        timeout_seconds: float = DEFAULT_TIMEOUT_S,
        post: Post = _post,
        sleep: Callable[[float], Any] = asyncio.sleep,
        model_id: Callable[[str], str] = to_anthropic_alias,
    ) -> None:
        self._url = url
        self._headers = dict(headers)
        self._body_extra = dict(body_extra)
        self._timeout = timeout_seconds
        self._post = post
        self._sleep = sleep
        self._model_id = model_id

    def __repr__(self) -> str:
        return f"{type(self).__name__}(url={self._url!r})"

    @classmethod
    def direct(
        cls, settings: Settings, *, post: Post = _post, sleep: Callable[[float], Any] = asyncio.sleep
    ) -> MessagesApiTransport:
        """The Anthropic endpoint under ``ANTHROPIC_API_KEY``.

        Raises:
            JudgeInfrastructureError: no key is configured.
        """
        if not settings.anthropic_api_key:
            raise JudgeInfrastructureError("the Anthropic model transport requires ANTHROPIC_API_KEY")
        return cls(
            url=ANTHROPIC_MESSAGES_URL,
            headers={
                "x-api-key": settings.anthropic_api_key,
                "anthropic-version": ANTHROPIC_VERSION,
                "Content-Type": "application/json",
            },
            body_extra={},
            post=post,
            sleep=sleep,
        )

    @classmethod
    def bedrock(
        cls,
        route: BedrockRoute,
        settings: Settings,
        *,
        post: Post = _post,
        sleep: Callable[[float], Any] = asyncio.sleep,
    ) -> MessagesApiTransport:
        """Bedrock's ``invoke`` endpoint under a bearer token, the model qualified per region.

        Raises:
            JudgeInfrastructureError: no bearer token is configured, or the route names no region.
        """
        if not settings.aws_bearer_token_bedrock:
            raise JudgeInfrastructureError("Bedrock requires aws_bearer_token_bedrock")
        region = route.region
        if not region:
            raise JudgeInfrastructureError("the Bedrock model route names no AWS region")
        return cls(
            url=f"https://bedrock-runtime.{region}.amazonaws.com/model/{{model}}/invoke",
            headers={
                "Authorization": f"Bearer {settings.aws_bearer_token_bedrock}",
                "Content-Type": "application/json",
                "Accept": "application/json",
            },
            body_extra={"anthropic_version": BEDROCK_ANTHROPIC_VERSION},
            model_id=lambda model: to_bedrock_model(model, region),
            post=post,
            sleep=sleep,
        )

    async def verdict(
        self,
        *,
        model: str,
        system: str,
        user: str,
        temperature: float | None,
        max_tokens: int,
        tool: ToolSpec,
    ) -> ToolCallReply:
        spec: dict[str, Any] = {"name": tool.name, "description": tool.description}
        if takes_a_forced_tool(model):
            spec["input_schema"] = dict(tool.input_schema)
            choice: dict[str, str] = {"type": "tool", "name": tool.name}
        else:
            spec["input_schema"] = {**dict(tool.input_schema), "additionalProperties": False}
            spec["strict"] = True
            choice = {"type": "auto"}
        body: dict[str, Any] = {
            "max_tokens": max_tokens,
            "system": system,
            "messages": [{"role": "user", "content": user}],
            "tools": [spec],
            "tool_choice": choice,
        }
        if temperature is not None and takes_a_temperature(model):
            body["temperature"] = temperature
        response = await self._send(model, body, timeout_seconds=self._timeout)
        arguments, error = last_tool_use(response, tool.name)
        return ToolCallReply(
            arguments=arguments,
            error=error,
            usage=usage_from_messages_api(response),
            model=model_of(response, model),
        )

    async def complete(
        self,
        *,
        model: str,
        system: str,
        messages: Sequence[ChatMessage],
        max_tokens: int,
        thinking_tokens: int | None = None,
        effort: str | None = None,
    ) -> CompletionResult:
        *earlier, last = messages
        body: dict[str, Any] = {
            "max_tokens": max_tokens,
            "system": _cached(system),
            "messages": [
                *({"role": message.role, "content": message.text} for message in earlier),
                {"role": last.role, "content": _cached(last.text)},
            ],
        }
        if thinking_tokens is not None:
            body["max_tokens"] = max_tokens + thinking_tokens
            body["thinking"] = (
                {"type": "enabled", "budget_tokens": thinking_tokens}
                if takes_a_thinking_budget(model)
                else {"type": "adaptive"}
            )
        if effort is not None:
            body["output_config"] = {"effort": effort}
        timeout = max(self._timeout, body["max_tokens"] / MIN_OUTPUT_TOKENS_PER_S)
        response = await self._send(model, body, timeout_seconds=timeout)
        stop = response.get("stop_reason")
        return CompletionResult(
            text=text_blocks(response),
            usage=usage_from_messages_api(response),
            model=model_of(response, model),
            cut=stop if isinstance(stop, str) and stop in CUT_STOP_REASONS else None,
        )

    async def _send(self, model: str, body: dict[str, Any], *, timeout_seconds: float) -> dict[str, Any]:
        """One request, retried on a throttle or a server fault, decoded as a JSON object.

        Raises:
            JudgeInfrastructureError: the transport failed, the retries ran out, the endpoint
                refused with a client error, or the body is not a JSON object.
        """
        model_id = self._model_id(model)
        url = self._url.format(model=model_id)
        payload = {**self._body_extra, **body}
        if "{model}" not in self._url:
            payload["model"] = model_id
        last = "no attempt was made"
        for attempt in range(MAX_RETRIES + 1):
            if attempt:
                await self._sleep(INITIAL_DELAY_S * (BACKOFF_MULTIPLIER ** (attempt - 1)))
            try:
                status, raw = await asyncio.to_thread(self._post, url, self._headers, payload, timeout_seconds)
            except (OSError, http.client.HTTPException) as error:
                last = f"model transport error: {error}"
                logger.warning("model call attempt %d/%d failed: %s", attempt + 1, MAX_RETRIES + 1, last)
                continue
            if status == 429 or status >= 500:
                last = f"model request failed: {status} {_body_preview(raw)}"
                logger.warning("model call attempt %d/%d failed: %s", attempt + 1, MAX_RETRIES + 1, last)
                continue
            if status >= 300:
                raise JudgeInfrastructureError(f"model request failed: {status} {_body_preview(raw)}")
            return _decode(raw)
        raise JudgeInfrastructureError(f"{last} (after {MAX_RETRIES + 1} attempts)")


def _cached(text: str) -> str | list[dict[str, Any]]:
    """``text`` as one block that ends a cached prefix. The API refuses the mark on an empty text."""
    return [{"type": "text", "text": text, "cache_control": {"type": "ephemeral"}}] if text else text


def _decode(raw: bytes) -> dict[str, Any]:
    try:
        data = json.loads(raw)
    except ValueError as error:
        raise JudgeInfrastructureError(f"model response is not valid JSON: {error}") from error
    if not isinstance(data, dict):
        raise JudgeInfrastructureError(
            f"model response is not a JSON object: {cut_head(str(data), BODY_PREVIEW_CHARS)}"
        )
    if not isinstance(data.get("content", []), list):
        raise JudgeInfrastructureError(f"model response content is not a list: {_body_preview(raw)}")
    return data


def _body_preview(raw: bytes) -> str:
    """The front of an error body, decoded whole first, so a cut never splits a character or a word."""
    return cut_head(raw.decode("utf-8", "replace"), BODY_PREVIEW_CHARS)


def model_of(response: Mapping[str, Any], fallback: str) -> str:
    """The model a response names, or ``fallback`` when it names none."""
    model = response.get("model")
    return model if isinstance(model, str) and model else fallback


def last_tool_use(response: Mapping[str, Any], name: str) -> tuple[Mapping[str, Any] | None, str | None]:
    """The LAST ``tool_use`` block named ``name``, or why there is none.

    A block whose ``input`` is not an object is an invalid call, not a missing one; a reply that
    stopped for ``max_tokens`` says so, because the fix is a bigger budget and not a better prompt.
    """
    last: Mapping[str, Any] | None = None
    seen = False
    for block in response.get("content") or []:
        if not isinstance(block, dict) or block.get("type") != "tool_use" or block.get("name") != name:
            continue
        seen = True
        arguments = block.get("input")
        last = arguments if isinstance(arguments, dict) else None
    if not seen:
        stop = response.get("stop_reason")
        suffix = f" (stop_reason: {stop})" if isinstance(stop, str) and stop != "tool_use" else ""
        return None, f"Judge did not call {name}{suffix}"
    if last is None:
        return None, f"{name} input must be an object"
    return last, None


def text_blocks(response: Mapping[str, Any]) -> str:
    """Every ``text`` block of a Messages API response, joined."""
    parts = [
        block["text"]
        for block in response.get("content") or []
        if isinstance(block, dict) and block.get("type") == "text" and isinstance(block.get("text"), str)
    ]
    return "".join(parts)
