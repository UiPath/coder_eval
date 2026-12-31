"""The `litellm`-library transport.

A fake ``litellm`` module is installed in ``sys.modules`` for the call; the import happens inside
the call, so the "not installed" case is one `monkeypatch.setitem(sys.modules, "litellm", None)`.
"""

from __future__ import annotations

import json
import sys
from types import SimpleNamespace
from typing import Any

import pytest

from coder_eval.kernel.errors import JudgeInfrastructureError
from coder_eval.kernel.llm.litellm_transport import (
    INSTALL_HINT,
    LiteLLMTransport,
    last_function_call,
    resolve_env_params,
)
from coder_eval.kernel.llm.transport import ToolSpec
from coder_eval.kernel.ports import ChatMessage
from coder_eval.schema.inputs.routing import LiteLLMRoute
from coder_eval.schema.records.common import Usage


TOOL = ToolSpec(name="submit_verdict", description="submit", input_schema={"type": "object"})


class FakeLiteLLM:
    """The two names the transport reaches for: ``acompletion`` and whatever it raises."""

    def __init__(self, answer: dict[str, Any] | Exception) -> None:
        self.answer = answer
        self.calls: list[dict[str, Any]] = []
        self.suppress_debug_info = False

    async def acompletion(self, **kwargs: Any) -> object:
        self.calls.append(kwargs)
        if isinstance(self.answer, Exception):
            raise self.answer
        return SimpleNamespace(model_dump=lambda: self.answer)


def verdict_response(score: float = 0.5, rationale: str = "ok") -> dict[str, Any]:
    return {
        "model": "gpt-5.6-luna-snapshot-1",
        "choices": [
            {
                "message": {
                    "tool_calls": [
                        {
                            "function": {
                                "name": "submit_verdict",
                                "arguments": json.dumps({"score": score, "rationale": rationale}),
                            }
                        }
                    ]
                }
            }
        ],
        "usage": {"prompt_tokens": 100, "completion_tokens": 41},
    }


@pytest.fixture
def litellm(monkeypatch: pytest.MonkeyPatch) -> FakeLiteLLM:
    fake = FakeLiteLLM(verdict_response())
    monkeypatch.setitem(sys.modules, "litellm", fake)  # type: ignore[arg-type]
    return fake


def route(**overrides: Any) -> LiteLLMRoute:
    defaults: dict[str, Any] = {"model": "gpt-5.6-luna", "params": {"api_base": "http://gateway:4000", "api_key": "sk"}}
    return LiteLLMRoute(**(defaults | overrides))


async def ask(transport: LiteLLMTransport, model: str = "azure_ai/gpt-5.6-luna"):
    return await transport.verdict(model=model, system="s", user="u", temperature=None, max_tokens=10, tool=TOOL)


async def test_the_call_turns_off_litellms_provider_hint(litellm: FakeLiteLLM) -> None:
    await ask(LiteLLMTransport(route()))
    assert litellm.suppress_debug_info is True


class TestTheCall:
    async def test_it_calls_acompletion_with_the_openai_tool_shape(self, litellm: FakeLiteLLM) -> None:
        reply = await ask(LiteLLMTransport(route()))
        call = litellm.calls[0]
        assert call["model"] == "azure_ai/gpt-5.6-luna"
        assert call["messages"] == [{"role": "system", "content": "s"}, {"role": "user", "content": "u"}]
        assert call["tools"][0]["type"] == "function"
        assert call["tools"][0]["function"]["parameters"] == {"type": "object"}
        assert call["tool_choice"] == {"type": "function", "function": {"name": "submit_verdict"}}
        assert call["max_completion_tokens"] == 10
        assert call["drop_params"] is True
        assert reply.arguments == {"score": 0.5, "rationale": "ok"}

    async def test_the_criterions_temperature_is_sent(self, litellm: FakeLiteLLM) -> None:
        await LiteLLMTransport(route()).verdict(
            model="m", system="s", user="u", temperature=0.0, max_tokens=10, tool=TOOL
        )
        assert litellm.calls[0]["temperature"] == 0.0

    async def test_no_temperature_key_when_none(self, litellm: FakeLiteLLM) -> None:
        await ask(LiteLLMTransport(route()))
        assert "temperature" not in litellm.calls[0]

    async def test_params_may_carry_a_temperature(self, litellm: FakeLiteLLM) -> None:
        await ask(LiteLLMTransport(route(params={"temperature": 0.0})))
        assert litellm.calls[0]["temperature"] == 0.0

    async def test_the_routes_temperature_wins_over_the_criterions(self, litellm: FakeLiteLLM) -> None:
        await LiteLLMTransport(route(params={"temperature": 0.0})).verdict(
            model="m", system="s", user="u", temperature=0.7, max_tokens=10, tool=TOOL
        )
        assert litellm.calls[0]["temperature"] == 0.0

    async def test_params_pass_through_verbatim(self, litellm: FakeLiteLLM) -> None:
        await ask(LiteLLMTransport(route()))
        assert litellm.calls[0]["api_base"] == "http://gateway:4000"
        assert litellm.calls[0]["api_key"] == "sk"

    async def test_env_params_are_resolved_at_call_time(
        self, litellm: FakeLiteLLM, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("JUDGE_KEY", "from-env")
        await ask(LiteLLMTransport(route(params=None, env_params={"api_key": "JUDGE_KEY"})))
        assert litellm.calls[0]["api_key"] == "from-env"

    async def test_env_params_win_over_params(self, litellm: FakeLiteLLM, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("JUDGE_KEY", "from-env")
        await ask(LiteLLMTransport(route(env_params={"api_key": "JUDGE_KEY"})))
        assert litellm.calls[0]["api_key"] == "from-env"

    async def test_an_unset_env_var_is_an_infrastructure_error(
        self, litellm: FakeLiteLLM, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("JUDGE_KEY_MISSING", raising=False)
        with pytest.raises(JudgeInfrastructureError, match=r"JUDGE_KEY_MISSING.*not set"):
            await ask(LiteLLMTransport(route(env_params={"api_key": "JUDGE_KEY_MISSING"})))
        assert litellm.calls == []

    async def test_the_library_missing_is_an_infrastructure_error_with_the_hint(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setitem(sys.modules, "litellm", None)
        with pytest.raises(JudgeInfrastructureError, match="coder-eval\\[litellm\\]"):
            await ask(LiteLLMTransport(route()))

    async def test_a_library_error_is_wrapped(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setitem(sys.modules, "litellm", FakeLiteLLM(RuntimeError("gateway down")))  # type: ignore[arg-type]
        with pytest.raises(JudgeInfrastructureError, match="LiteLLM judge call failed: gateway down"):
            await ask(LiteLLMTransport(route()))

    async def test_the_reply_carries_the_usage_and_model(self, litellm: FakeLiteLLM) -> None:
        reply = await ask(LiteLLMTransport(route()))
        assert reply.usage is not None
        assert (reply.usage.uncached_input, reply.usage.output) == (100, 41)
        assert reply.model == "gpt-5.6-luna-snapshot-1"

    async def test_complete_uses_the_same_call_without_tools(self, monkeypatch: pytest.MonkeyPatch) -> None:
        fake = FakeLiteLLM(
            {"choices": [{"message": {"content": " OK "}}], "usage": {"prompt_tokens": 18, "completion_tokens": 4}}
        )
        monkeypatch.setitem(sys.modules, "litellm", fake)  # type: ignore[arg-type]
        result = await LiteLLMTransport(route()).complete(
            model="azure/gpt", system="s", messages=[ChatMessage("user", "hi")], max_tokens=8
        )
        assert result.usage is not None
        assert (result.text, result.usage.uncached_input, result.usage.output) == ("OK", 18, 4)
        assert "tools" not in fake.calls[0]
        assert fake.calls[0]["messages"] == [{"role": "system", "content": "s"}, {"role": "user", "content": "hi"}]

    @pytest.mark.parametrize(
        ("finish_reason", "cut"),
        [
            ("length", "length"),
            ("content_filter", "content_filter"),
            ("refusal", "refusal"),
            ("stop", None),
            (None, None),
        ],
    )
    async def test_a_cut_reply_names_its_finish_reason(
        self, monkeypatch: pytest.MonkeyPatch, finish_reason: str | None, cut: str | None
    ) -> None:
        fake = FakeLiteLLM({"choices": [{"message": {"content": "OK"}, "finish_reason": finish_reason}]})
        monkeypatch.setitem(sys.modules, "litellm", fake)  # type: ignore[arg-type]
        result = await LiteLLMTransport(route()).complete(
            model="azure/gpt", system="s", messages=[ChatMessage("user", "hi")], max_tokens=8
        )
        assert (result.text, result.cut) == ("OK", cut)

    async def test_complete_keeps_the_cache_buckets(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """The prompt holds both cache buckets, so the fresh slice is the prompt less both."""
        details = {"cached_tokens": 100, "cache_write_tokens": 30}
        usage = {"prompt_tokens": 148, "completion_tokens": 4, "prompt_tokens_details": details}
        fake = FakeLiteLLM({"choices": [{"message": {"content": "OK"}}], "usage": usage})
        monkeypatch.setitem(sys.modules, "litellm", fake)  # type: ignore[arg-type]
        result = await LiteLLMTransport(route()).complete(
            model="azure/gpt", system="s", messages=[ChatMessage("user", "hi")], max_tokens=8
        )
        assert result.usage == Usage(uncached_input=18, output=4, cache_creation=30, cache_read=100)

    async def test_complete_sends_no_thinking_and_keeps_the_text_bound(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """A gateway model's thinking parameter is not known, so the budget is not sent and not added."""
        fake = FakeLiteLLM({"choices": [{"message": {"content": "OK"}}]})
        monkeypatch.setitem(sys.modules, "litellm", fake)  # type: ignore[arg-type]
        await LiteLLMTransport(route()).complete(
            model="azure/gpt", system="s", messages=[ChatMessage("user", "hi")], max_tokens=8, thinking_tokens=2048
        )
        assert "thinking" not in fake.calls[0]
        assert fake.calls[0]["max_completion_tokens"] == 8

    def test_the_repr_carries_the_model_and_no_secret(self) -> None:
        assert repr(LiteLLMTransport(route())) == "LiteLLMTransport(model='gpt-5.6-luna')"

    def test_the_install_hint_names_the_extra(self) -> None:
        assert "pip install 'coder-eval[litellm]'" in INSTALL_HINT


class TestTheOpenAIParse:
    def test_the_last_named_call_wins(self) -> None:
        response = {
            "choices": [
                {
                    "message": {
                        "tool_calls": [
                            {"function": {"name": "submit_verdict", "arguments": '{"score": 0.1}'}},
                            {"function": {"name": "submit_verdict", "arguments": '{"score": 0.9}'}},
                        ]
                    }
                }
            ]
        }
        assert last_function_call(response, "submit_verdict") == ({"score": 0.9}, None)

    def test_undecodable_arguments_are_an_invalid_call(self) -> None:
        response = {
            "choices": [{"message": {"tool_calls": [{"function": {"name": "submit_verdict", "arguments": "{"}}]}}]
        }
        assert last_function_call(response, "submit_verdict") == (None, "submit_verdict input must be an object")

    def test_no_call_at_all(self) -> None:
        assert last_function_call({"choices": [{"message": {"content": "prose"}}]}, "submit_verdict") == (
            None,
            "Judge did not call submit_verdict",
        )

    def test_resolve_env_params_reads_only_the_named_variables(self) -> None:
        assert resolve_env_params({"api_key": "K"}, {"K": "v", "OTHER": "x"}) == {"api_key": "v"}
        assert resolve_env_params(None, {}) == {}
