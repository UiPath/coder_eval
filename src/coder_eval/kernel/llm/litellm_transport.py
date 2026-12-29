"""The judge transport over the `litellm` library, behind the ``[litellm]`` extra.

The library is imported inside each call and nowhere at module level, so the package imports
without it and a task that names a `litellm` route on a host without the extra fails with the
install hint rather than at import. The task author owns the call shape through
`LiteLLMRoute.params` and `env_params`; nothing here reads `Settings`.
"""

from __future__ import annotations

import json
import os
from collections.abc import Mapping, Sequence
from typing import Any

from coder_eval.kernel.errors import JudgeInfrastructureError
from coder_eval.kernel.llm.transport import DEFAULT_TIMEOUT_S, ToolCallReply, ToolSpec, model_of, usage_from_openai
from coder_eval.kernel.ports import ChatMessage, CompletionResult
from coder_eval.schema.inputs.routing import LiteLLMRoute


INSTALL_HINT = (
    "checker_context route 'litellm' needs the litellm library. Install with: pip install 'coder-eval[litellm]'"
)

CUT_FINISH_REASONS = frozenset({"length", "content_filter", "refusal"})
"""The finish reasons that can end a reply before its last word."""


class LiteLLMTransport:
    """`JudgeTransport` over ``litellm.acompletion``, which answers in the OpenAI shape whatever the provider.

    ``temperature`` is sent; ``drop_params`` strips it only for a model name LiteLLM knows rejects
    it. A route whose model rejects the criterion's value (a gateway alias of a reasoning model,
    extended thinking) sets ``temperature`` in its ``params``, which override the criterion.
    """

    def __init__(self, route: LiteLLMRoute, *, timeout_seconds: float = DEFAULT_TIMEOUT_S) -> None:
        self._route = route
        self._timeout = timeout_seconds

    def __repr__(self) -> str:
        return f"{type(self).__name__}(model={self._route.model!r})"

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
        openai_tool = {
            "type": "function",
            "function": {"name": tool.name, "description": tool.description, "parameters": dict(tool.input_schema)},
        }
        response = await self._call(
            model,
            [{"role": "system", "content": system}, {"role": "user", "content": user}],
            max_tokens,
            tools=[openai_tool],
            tool_choice={"type": "function", "function": {"name": tool.name}},
            **({"temperature": temperature} if temperature is not None else {}),
        )
        arguments, error = last_function_call(response, tool.name)
        return ToolCallReply(
            arguments=arguments,
            error=error,
            usage=usage_from_openai(response),
            model=model_of(response, model),
        )

    async def complete(
        self,
        *,
        model: str,
        system: str,
        messages: Sequence[ChatMessage],
        max_tokens: int,
        thinking_tokens: int | None = None,  # noqa: ARG002 — the protocol's shape; see the docstring
        effort: str | None = None,  # noqa: ARG002 — the protocol's shape; see the docstring
    ) -> CompletionResult:
        """`kernel.ports.Completion.complete`, which sends no thinking and no effort: a gateway
        model's parameters for them are not known here, so ``max_tokens`` is the whole bound."""
        chat = [{"role": "system", "content": system}, *({"role": m.role, "content": m.text} for m in messages)]
        response = await self._call(model, chat, max_tokens)
        return CompletionResult(
            text=message_text(response),
            usage=usage_from_openai(response),
            model=model_of(response, model),
            cut=cut_reason(response),
        )

    async def _call(self, model: str, messages: list[dict[str, str]], max_tokens: int, **extra: Any) -> dict[str, Any]:
        """One ``acompletion`` call, the route's kwargs applied last so ``env_params`` always wins.

        LiteLLM prints a provider hint to stdout for a model name it does not map, also after a
        successful call, so the call turns that off.

        Raises:
            JudgeInfrastructureError: the library is not installed, an ``env_params`` entry names
                an unset variable, or the call failed.
        """
        try:
            import litellm  # pyright: ignore[reportMissingImports] — the [litellm] extra
        except ImportError as error:
            raise JudgeInfrastructureError(INSTALL_HINT) from error
        litellm.suppress_debug_info = True

        kwargs: dict[str, Any] = {
            "model": model,
            "messages": messages,
            "max_completion_tokens": max_tokens,
            "timeout": self._timeout,
            "drop_params": True,
            **extra,
        }
        if self._route.params:
            kwargs.update(self._route.params)
        kwargs.update(resolve_env_params(self._route.env_params, os.environ))
        try:
            response: object = await litellm.acompletion(**kwargs)
        except Exception as error:
            raise JudgeInfrastructureError(f"LiteLLM judge call failed: {error}") from error
        dump = getattr(response, "model_dump", None)
        dumped = dump() if callable(dump) else response
        if not isinstance(dumped, dict):
            raise JudgeInfrastructureError(f"LiteLLM judge returned an unexpected response type: {type(response)}")
        return dumped


def resolve_env_params(env_params: Mapping[str, str] | None, environ: Mapping[str, str]) -> dict[str, str]:
    """``env_params`` (kwarg name -> variable name) as kwarg name -> value, read at call time.

    The resolved value is never stored on the route, only the variable's name is.

    Raises:
        JudgeInfrastructureError: a named variable is unset or empty.
    """
    resolved: dict[str, str] = {}
    for param, variable in (env_params or {}).items():
        value = environ.get(variable)
        if not value:
            raise JudgeInfrastructureError(
                f"checker_context.api_route.env_params[{param!r}] references env var {variable!r}, which is not set"
            )
        resolved[param] = value
    return resolved


def last_function_call(response: Mapping[str, Any], name: str) -> tuple[Mapping[str, Any] | None, str | None]:
    """The LAST tool call named ``name`` in an OpenAI-shaped response, or why there is none.

    OpenAI delivers tool arguments as a JSON string; one that will not decode to an object is an
    invalid call, not a missing one.
    """
    message = _first_choice(response).get("message")
    calls = message.get("tool_calls") if isinstance(message, dict) else None
    seen = False
    last: Mapping[str, Any] | None = None
    for call in calls or []:
        function = call.get("function") if isinstance(call, dict) else None
        if not isinstance(function, dict) or function.get("name") != name:
            continue
        seen = True
        arguments = function.get("arguments")
        try:
            decoded = json.loads(arguments) if isinstance(arguments, str) else None
        except ValueError:
            decoded = None
        last = decoded if isinstance(decoded, dict) else None
    if not seen:
        return None, f"Judge did not call {name}"
    if last is None:
        return None, f"{name} input must be an object"
    return last, None


def _first_choice(response: Mapping[str, Any]) -> Mapping[str, Any]:
    choices = response.get("choices") or []
    return choices[0] if choices and isinstance(choices[0], dict) else {}


def cut_reason(response: Mapping[str, Any]) -> str | None:
    """The first choice's finish reason when it is one of `CUT_FINISH_REASONS`, else ``None``."""
    reason = _first_choice(response).get("finish_reason")
    return reason if isinstance(reason, str) and reason in CUT_FINISH_REASONS else None


def message_text(response: Mapping[str, Any]) -> str:
    """The first choice's message content, or an empty string."""
    message = _first_choice(response).get("message")
    content = message.get("content") if isinstance(message, dict) else None
    return content.strip() if isinstance(content, str) else ""
