"""How a judge reaches a model: one protocol, and the Messages-API transport over `urllib`.

`JudgeTransport` asks for a forced tool call (`verdict`) or a plain completion (`complete`).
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
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Protocol

from coder_eval.kernel.errors import JudgeInfrastructureError, cut_head
from coder_eval.kernel.ports import ChatMessage, CompletionResult
from coder_eval.kernel.stored_line import token_count
from coder_eval.schema.inputs.routing import BEDROCK_VERSION_SUFFIX, BedrockRoute, to_bedrock_inference_profile
from coder_eval.schema.records.common import Usage
from coder_eval.schema.settings import Settings


logger = logging.getLogger(__name__)


ANTHROPIC_MESSAGES_URL = "https://api.anthropic.com/v1/messages"
ANTHROPIC_VERSION = "2023-06-01"
BEDROCK_ANTHROPIC_VERSION = "bedrock-2023-05-31"

MAX_RETRIES = 3
INITIAL_DELAY_S = 2.0
BACKOFF_MULTIPLIER = 2.0
"""The judge's own retry schedule for a 429 or a 5xx: 0.12.7's values. `kernel/retry.py`
is keyed by `AgentErrorCategory`, and an HTTP status is not one."""

DEFAULT_TIMEOUT_S = 120.0

BODY_PREVIEW_CHARS = 500
"""How much of a failed judge response an error keeps."""


@dataclass(frozen=True, slots=True)
class ToolSpec:
    """One tool a judge is told to call, in the vendor-neutral shape both wire formats derive from."""

    name: str
    description: str
    input_schema: Mapping[str, Any]


@dataclass(frozen=True, slots=True)
class ToolCallReply:
    """What a forced tool call came back with.

    ``arguments`` is the LAST call of the named tool, or ``None`` with ``error`` saying why there
    was none. ``usage`` and ``model`` are whatever the provider reported (R04).
    """

    arguments: Mapping[str, Any] | None
    error: str | None
    usage: Usage | None
    model: str | None


class JudgeTransport(Protocol):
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
        """Force one call of ``tool`` and return its arguments.

        ``temperature`` of ``None`` sends no temperature.

        Raises:
            JudgeInfrastructureError: the endpoint could not be reached, kept refusing, or
                answered with something that is not a response.
        """
        ...

    async def complete(
        self, *, model: str, system: str, messages: Sequence[ChatMessage], max_tokens: int
    ) -> CompletionResult:
        """`kernel.ports.Completion.complete`, so a transport is also a `Completion`."""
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

    ``prompt_tokens`` is the whole prompt, cached prefix included, so the fresh slice is the
    difference; the OpenAI response reports no cache write, so that bucket is never reported.
    """
    usage = response.get("usage")
    if not isinstance(usage, dict):
        return None
    prompt = token_count(usage.get("prompt_tokens"), absent=None)
    details = usage.get("prompt_tokens_details")
    cached = token_count(details.get("cached_tokens"), absent=None) if isinstance(details, dict) else None
    uncached = prompt if prompt is None or cached is None else max(prompt - cached, 0)
    return Usage(
        uncached_input=uncached, output=token_count(usage.get("completion_tokens"), absent=None), cache_read=cached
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
            raise JudgeInfrastructureError("the Anthropic judge transport requires ANTHROPIC_API_KEY")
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
            raise JudgeInfrastructureError("the Bedrock judge route names no AWS region")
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
        body: dict[str, Any] = {
            "max_tokens": max_tokens,
            "system": system,
            "messages": [{"role": "user", "content": user}],
            "tools": [{"name": tool.name, "description": tool.description, "input_schema": dict(tool.input_schema)}],
            "tool_choice": {"type": "tool", "name": tool.name},
        }
        if temperature is not None:
            body["temperature"] = temperature
        response = await self._send(model, body)
        arguments, error = last_tool_use(response, tool.name)
        return ToolCallReply(
            arguments=arguments,
            error=error,
            usage=usage_from_messages_api(response),
            model=model_of(response, model),
        )

    async def complete(
        self, *, model: str, system: str, messages: Sequence[ChatMessage], max_tokens: int
    ) -> CompletionResult:
        body: dict[str, Any] = {
            "max_tokens": max_tokens,
            "system": system,
            "messages": [{"role": message.role, "content": message.text} for message in messages],
        }
        response = await self._send(model, body)
        usage = usage_from_messages_api(response)
        return CompletionResult(
            text=text_blocks(response),
            input_tokens=usage.uncached_input if usage else None,
            output_tokens=usage.output if usage else None,
            model=model_of(response, model),
        )

    async def _send(self, model: str, body: dict[str, Any]) -> dict[str, Any]:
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
                status, raw = await asyncio.to_thread(self._post, url, self._headers, payload, self._timeout)
            except (OSError, http.client.HTTPException) as error:
                last = f"judge transport error: {error}"
                logger.warning("judge attempt %d/%d failed: %s", attempt + 1, MAX_RETRIES + 1, last)
                continue
            if status == 429 or status >= 500:
                last = f"judge request failed: {status} {_body_preview(raw)}"
                logger.warning("judge attempt %d/%d failed: %s", attempt + 1, MAX_RETRIES + 1, last)
                continue
            if status >= 300:
                raise JudgeInfrastructureError(f"judge request failed: {status} {_body_preview(raw)}")
            return _decode(raw)
        raise JudgeInfrastructureError(f"{last} (after {MAX_RETRIES + 1} attempts)")


def _decode(raw: bytes) -> dict[str, Any]:
    try:
        data = json.loads(raw)
    except ValueError as error:
        raise JudgeInfrastructureError(f"judge response is not valid JSON: {error}") from error
    if not isinstance(data, dict):
        raise JudgeInfrastructureError(
            f"judge response is not a JSON object: {cut_head(str(data), BODY_PREVIEW_CHARS)}"
        )
    if not isinstance(data.get("content", []), list):
        raise JudgeInfrastructureError(f"judge response content is not a list: {_body_preview(raw)}")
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
