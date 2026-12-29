"""The Messages-API transport, the model-id translations and `route.py::transport_for`.

The one `urllib` POST is replaced by a scripted function, so no test touches the network; the
retry schedule's `asyncio.sleep` is replaced too, so a four-attempt case takes no wall time.
"""

from __future__ import annotations

import http.client
import json
from collections.abc import Callable, Mapping
from typing import Any

import pytest

from coder_eval.kernel.errors import JudgeInfrastructureError
from coder_eval.kernel.llm.litellm_transport import LiteLLMTransport
from coder_eval.kernel.llm.route import transport_for
from coder_eval.kernel.llm.transport import (
    ANTHROPIC_MESSAGES_URL,
    MAX_RETRIES,
    MessagesApiTransport,
    ToolSpec,
    last_tool_use,
    takes_a_forced_tool,
    takes_a_thinking_budget,
    text_blocks,
    to_anthropic_alias,
    to_bedrock_model,
    usage_from_messages_api,
    usage_from_openai,
)
from coder_eval.kernel.ports import ChatMessage
from coder_eval.schema.inputs.routing import BedrockRoute, DirectRoute, LiteLLMRoute
from coder_eval.schema.records.common import Usage
from coder_eval.schema.settings import Settings


TOOL = ToolSpec(name="submit_verdict", description="submit", input_schema={"type": "object"})

VERDICT_RESPONSE: dict[str, Any] = {
    "model": "claude-haiku-4-5-20251001",
    "stop_reason": "tool_use",
    "content": [
        {"type": "text", "text": "thinking"},
        {"type": "tool_use", "name": "submit_verdict", "input": {"score": 0.9, "rationale": "fine"}},
    ],
    "usage": {"input_tokens": 100, "output_tokens": 41, "cache_read_input_tokens": 7},
}

TRANSPORT_ERRORS = [
    pytest.param(OSError("connection reset"), id="oserror"),
    pytest.param(http.client.IncompleteRead(b"part"), id="incomplete_read"),
    pytest.param(http.client.BadStatusLine("garbage"), id="bad_status_line"),
    pytest.param(http.client.RemoteDisconnected("closed"), id="remote_disconnected"),
]
"""Faults a POST raises in place of a whole response: `OSError` (`RemoteDisconnected` is one), a bad
status line, and an `IncompleteRead` of a body cut short after the status line."""


class Scripted:
    """A POST function answering from a queue of ``(status, body)`` pairs and recording each call."""

    def __init__(self, *answers: tuple[int, object]) -> None:
        self.answers = list(answers)
        self.calls: list[tuple[str, dict[str, str], dict[str, Any]]] = []
        self.slept: list[float] = []
        self.timeouts: list[float] = []

    def post(self, url: str, headers: Mapping[str, str], body: Mapping[str, Any], timeout: float) -> tuple[int, bytes]:
        self.calls.append((url, dict(headers), dict(body)))
        self.timeouts.append(timeout)
        status, payload = self.answers.pop(0)
        if isinstance(payload, Exception):
            raise payload
        raw = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
        return status, raw

    async def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)


def direct(scripted: Scripted, **settings: Any) -> MessagesApiTransport:
    return MessagesApiTransport.direct(
        Settings(anthropic_api_key="sk-test", **settings), post=scripted.post, sleep=scripted.sleep
    )


def bedrock(scripted: Scripted, region: str = "eu-north-1") -> MessagesApiTransport:
    return MessagesApiTransport.bedrock(
        BedrockRoute(region=region),
        Settings(aws_bearer_token_bedrock="bearer-test"),  # noqa: S106
        post=scripted.post,
        sleep=scripted.sleep,
    )


async def ask(
    transport: MessagesApiTransport, model: str = "claude-haiku-4-5-20251001", temperature: float | None = 0.0
):
    return await transport.verdict(
        model=model, system="sys", user="usr", temperature=temperature, max_tokens=256, tool=TOOL
    )


class TestTheDirectEndpoint:
    async def test_it_posts_the_messages_body_with_the_key_in_a_header(self) -> None:
        scripted = Scripted((200, VERDICT_RESPONSE))
        reply = await ask(direct(scripted), model="anthropic.claude-haiku-4-5-20251001-v1:0", temperature=0.3)
        url, headers, body = scripted.calls[0]
        assert url == ANTHROPIC_MESSAGES_URL
        assert headers["x-api-key"] == "sk-test"
        assert headers["anthropic-version"] == "2023-06-01"
        assert body["model"] == "claude-haiku-4-5-20251001"
        assert body["temperature"] == 0.3
        assert body["max_tokens"] == 256
        assert isinstance(body["system"], str)
        assert body["tool_choice"] == {"type": "tool", "name": "submit_verdict"}
        assert body["tools"][0]["input_schema"] == {"type": "object"}
        assert "anthropic_version" not in body
        assert reply.arguments == {"score": 0.9, "rationale": "fine"}

    async def test_a_transport_without_a_temperature_sends_none(self) -> None:
        scripted = Scripted((200, VERDICT_RESPONSE))
        await ask(direct(scripted), temperature=None)
        assert "temperature" not in scripted.calls[0][2]

    async def test_a_model_that_refuses_a_forced_tool_gets_the_tool_strict_on_auto(self) -> None:
        scripted = Scripted((200, VERDICT_RESPONSE))
        reply = await ask(bedrock(scripted), model="us.anthropic.claude-sonnet-5-5")
        body = scripted.calls[0][2]
        assert body["tool_choice"] == {"type": "auto"}
        assert body["tools"] == [
            {
                "name": "submit_verdict",
                "description": "submit",
                "input_schema": {"type": "object", "additionalProperties": False},
                "strict": True,
            }
        ]
        assert TOOL.input_schema == {"type": "object"}
        assert reply.arguments == {"score": 0.9, "rationale": "fine"}

    async def test_a_model_that_takes_a_forced_tool_gets_it_forced(self) -> None:
        scripted = Scripted((200, VERDICT_RESPONSE))
        await ask(direct(scripted), model="claude-haiku-5-5")
        body = scripted.calls[0][2]
        assert body["tool_choice"] == {"type": "tool", "name": "submit_verdict"}
        assert body["tools"] == [
            {"name": "submit_verdict", "description": "submit", "input_schema": {"type": "object"}}
        ]

    @pytest.mark.parametrize("model", ["claude-haiku-5-5", "us.anthropic.claude-sonnet-5-5", "claude-opus-4-7"])
    async def test_a_model_that_takes_only_adaptive_thinking_gets_no_temperature(self, model: str) -> None:
        scripted = Scripted((200, VERDICT_RESPONSE))
        await ask(direct(scripted), model=model, temperature=0.0)
        assert "temperature" not in scripted.calls[0][2]

    async def test_no_api_key_is_an_infrastructure_error(self) -> None:
        with pytest.raises(JudgeInfrastructureError, match="ANTHROPIC_API_KEY"):
            MessagesApiTransport.direct(Settings(anthropic_api_key=None))

    @pytest.mark.parametrize(
        "build",
        [
            lambda **kw: MessagesApiTransport.direct(Settings(anthropic_api_key="sk-test"), **kw),
            lambda **kw: MessagesApiTransport.bedrock(
                BedrockRoute(region="eu-north-1"),
                Settings(aws_bearer_token_bedrock="bearer-test"),  # noqa: S106
                **kw,
            ),
        ],
        ids=["direct", "bedrock"],
    )
    @pytest.mark.parametrize(("keyword", "value"), [("timeout_seconds", 1), ("model_id", str)])
    async def test_a_keyword_other_than_post_or_sleep_is_refused(
        self, build: Callable[..., MessagesApiTransport], keyword: str, value: object
    ) -> None:
        with pytest.raises(TypeError, match=keyword):
            build(**{keyword: value})

    async def test_the_reply_carries_the_usage_and_the_model_the_endpoint_reported(self) -> None:
        reply = await ask(direct(Scripted((200, VERDICT_RESPONSE))))
        assert reply.usage == Usage(uncached_input=100, output=41, cache_read=7)
        assert reply.model == "claude-haiku-4-5-20251001"

    def test_the_repr_never_carries_the_credential(self) -> None:
        transport = direct(Scripted())
        assert "sk-test" not in repr(transport)


class TestTheBedrockEndpoint:
    async def test_it_posts_to_the_regional_invoke_url_with_the_bearer(self) -> None:
        scripted = Scripted((200, VERDICT_RESPONSE))
        await ask(bedrock(scripted), model="claude-haiku-4-5-20251001", temperature=0.0)
        url, headers, body = scripted.calls[0]
        assert (
            url
            == "https://bedrock-runtime.eu-north-1.amazonaws.com/model/eu.anthropic.claude-haiku-4-5-20251001-v1:0/invoke"
        )
        assert headers["Authorization"] == "Bearer bearer-test"
        assert body["anthropic_version"] == "bedrock-2023-05-31"
        assert "model" not in body
        assert body["temperature"] == 0.0

    async def test_a_version_suffix_reaches_the_url(self) -> None:
        """arch#judges: the version is part of the profile id; a stripped one is a 400 from Bedrock."""
        scripted = Scripted((200, VERDICT_RESPONSE))
        await ask(bedrock(scripted), model="anthropic.claude-haiku-4-5-20251001-v1:0")
        assert scripted.calls[0][0].endswith("/model/eu.anthropic.claude-haiku-4-5-20251001-v1:0/invoke")

    async def test_no_bearer_token_is_an_infrastructure_error(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("AWS_BEARER_TOKEN_BEDROCK", raising=False)
        with pytest.raises(JudgeInfrastructureError, match="aws_bearer_token_bedrock"):
            MessagesApiTransport.bedrock(BedrockRoute(region="eu-north-1"), Settings())

    async def test_a_route_without_a_region_is_an_infrastructure_error(self) -> None:
        with pytest.raises(JudgeInfrastructureError, match="names no AWS region"):
            bedrock(Scripted(), region="")

    async def test_an_empty_model_is_a_value_error(self) -> None:
        with pytest.raises(ValueError, match="empty model"):
            await ask(bedrock(Scripted((200, VERDICT_RESPONSE))), model="  ")


class TestRetries:
    async def test_a_429_is_retried_and_then_succeeds(self) -> None:
        scripted = Scripted((429, {"error": "slow down"}), (200, VERDICT_RESPONSE))
        reply = await ask(bedrock(scripted))
        assert reply.arguments is not None
        assert len(scripted.calls) == 2
        assert scripted.slept == [2.0]

    async def test_a_5xx_is_retried_until_the_schedule_runs_out(self) -> None:
        scripted = Scripted(*[(503, {"error": "down"})] * (MAX_RETRIES + 1))
        with pytest.raises(JudgeInfrastructureError, match=r"503.*after 4 attempts"):
            await ask(bedrock(scripted))
        assert scripted.slept == [2.0, 4.0, 8.0]

    @pytest.mark.parametrize("error", TRANSPORT_ERRORS)
    async def test_a_transport_error_is_retried_then_succeeds(self, error: Exception) -> None:
        scripted = Scripted((0, error), (200, VERDICT_RESPONSE))
        reply = await ask(direct(scripted))
        assert reply.arguments is not None
        assert len(scripted.calls) == 2

    @pytest.mark.parametrize("error", TRANSPORT_ERRORS)
    async def test_a_transport_error_that_persists_escalates_naming_it(self, error: Exception) -> None:
        scripted = Scripted(*[(0, error)] * (MAX_RETRIES + 1))
        with pytest.raises(
            JudgeInfrastructureError, match=rf"^model transport error: .*after {MAX_RETRIES + 1} attempts"
        ):
            await ask(direct(scripted))
        assert len(scripted.calls) == MAX_RETRIES + 1

    async def test_a_4xx_fails_immediately(self) -> None:
        scripted = Scripted((403, {"message": "forbidden"}))
        with pytest.raises(JudgeInfrastructureError, match="403"):
            await ask(bedrock(scripted))
        assert len(scripted.calls) == 1
        assert scripted.slept == []

    async def test_a_body_that_is_not_json_escalates(self) -> None:
        scripted = Scripted((200, b"<html>gateway</html>"))
        with pytest.raises(JudgeInfrastructureError, match="not valid JSON"):
            await ask(direct(scripted))

    async def test_a_body_that_is_not_an_object_escalates(self) -> None:
        scripted = Scripted((200, [1, 2, 3]))
        with pytest.raises(JudgeInfrastructureError, match="not a JSON object"):
            await ask(direct(scripted))

    async def test_a_content_that_is_not_a_list_escalates(self) -> None:
        scripted = Scripted((200, {"content": 1}))
        with pytest.raises(JudgeInfrastructureError, match="content is not a list"):
            await ask(direct(scripted))


class TestTheResponseParse:
    def test_the_last_submit_verdict_block_wins(self) -> None:
        response = {
            "content": [
                {"type": "tool_use", "name": "submit_verdict", "input": {"score": 0.1}},
                {"type": "tool_use", "name": "submit_verdict", "input": {"score": 0.9}},
            ]
        }
        assert last_tool_use(response, "submit_verdict") == ({"score": 0.9}, None)

    def test_another_tools_block_is_ignored(self) -> None:
        response = {"content": [{"type": "tool_use", "name": "other", "input": {"score": 0.5}}]}
        assert last_tool_use(response, "submit_verdict") == (None, "Judge did not call submit_verdict")

    def test_no_tool_use_at_all_says_the_stop_reason(self) -> None:
        response = {"content": [{"type": "text", "text": "prose"}], "stop_reason": "max_tokens"}
        assert last_tool_use(response, "submit_verdict") == (
            None,
            "Judge did not call submit_verdict (stop_reason: max_tokens)",
        )

    def test_a_non_object_input_is_an_invalid_call_not_a_missing_one(self) -> None:
        response = {"content": [{"type": "tool_use", "name": "submit_verdict", "input": "nope"}]}
        assert last_tool_use(response, "submit_verdict") == (None, "submit_verdict input must be an object")

    def test_empty_content(self) -> None:
        assert last_tool_use({"content": []}, "submit_verdict")[0] is None

    def test_text_blocks_join(self) -> None:
        response = {"content": [{"type": "text", "text": "a"}, {"type": "tool_use"}, {"type": "text", "text": "b"}]}
        assert text_blocks(response) == "ab"

    async def test_complete_joins_the_text_and_carries_the_usage(self) -> None:
        answer = {"content": [{"type": "text", "text": "OK"}], "usage": {"input_tokens": 18, "output_tokens": 4}}
        scripted = Scripted((200, answer))
        result = await direct(scripted).complete(
            model="claude-haiku-4-5-20251001", system="s", messages=[ChatMessage("user", "hi")], max_tokens=8
        )
        assert result.usage is not None
        assert (result.text, result.usage.uncached_input, result.usage.output) == ("OK", 18, 4)
        assert scripted.calls[0][2]["messages"] == [{"role": "user", "content": cached("hi")}]
        assert scripted.calls[0][2]["system"] == cached("s")
        assert "tools" not in scripted.calls[0][2]

    @pytest.mark.parametrize(
        ("stop_reason", "cut"),
        [
            ("max_tokens", "max_tokens"),
            ("model_context_window_exceeded", "model_context_window_exceeded"),
            ("refusal", "refusal"),
            ("end_turn", None),
            (None, None),
            (["max_tokens"], None),
        ],
    )
    async def test_a_cut_reply_names_its_stop_reason(self, stop_reason: Any, cut: str | None) -> None:
        result = await complete(direct(Scripted((200, TEXT_ANSWER | {"stop_reason": stop_reason}))))
        assert (result.text, result.cut) == ("OK", cut)

    async def test_complete_keeps_the_cache_buckets(self) -> None:
        usage = {
            "input_tokens": 18,
            "output_tokens": 4,
            "cache_creation_input_tokens": 30,
            "cache_read_input_tokens": 100,
        }
        scripted = Scripted((200, {"content": [{"type": "text", "text": "OK"}], "usage": usage}))
        result = await direct(scripted).complete(
            model="claude-haiku-4-5-20251001", system="s", messages=[ChatMessage("user", "hi")], max_tokens=8
        )
        assert result.usage == Usage(uncached_input=18, output=4, cache_creation=30, cache_read=100)

    async def test_complete_with_no_usage_block_has_no_usage(self) -> None:
        scripted = Scripted((200, {"content": [{"type": "text", "text": "OK"}]}))
        result = await direct(scripted).complete(
            model="claude-haiku-4-5-20251001", system="s", messages=[ChatMessage("user", "hi")], max_tokens=8
        )
        assert result.usage is None


def cached(text: str) -> list[dict[str, Any]]:
    return [{"type": "text", "text": text, "cache_control": {"type": "ephemeral"}}]


TEXT_ANSWER: dict[str, Any] = {"content": [{"type": "text", "text": "OK"}], "usage": {"output_tokens": 4}}


async def complete(transport: MessagesApiTransport, **thinking: int):
    return await transport.complete(
        model="claude-haiku-4-5-20251001", system="s", messages=[ChatMessage("user", "hi")], max_tokens=1024, **thinking
    )


class TestTheCachedPrefix:
    """`complete` marks the end of the system prompt and of the last message, and never an empty text."""

    async def test_only_the_last_message_is_marked_and_an_empty_system_is_sent_plain(self) -> None:
        scripted = Scripted((200, TEXT_ANSWER))
        messages = [ChatMessage("user", "a"), ChatMessage("assistant", "b"), ChatMessage("user", "c")]
        await bedrock(scripted).complete(model="claude-haiku-4-5-20251001", system="", messages=messages, max_tokens=8)
        body = scripted.calls[0][2]
        assert body["messages"] == [
            {"role": "user", "content": "a"},
            {"role": "assistant", "content": "b"},
            {"role": "user", "content": cached("c")},
        ]
        assert body["system"] == ""


class TestTheThinkingBudget:
    """``thinking_tokens`` is added to ``max_tokens``: one cap over the thinking and the text together."""

    async def test_a_thinking_budget_is_sent_and_added_to_the_text_bound(self) -> None:
        scripted = Scripted((200, TEXT_ANSWER))
        await complete(bedrock(scripted), thinking_tokens=2048)
        body = scripted.calls[0][2]
        assert body["max_tokens"] == 3072
        assert body["thinking"] == {"type": "enabled", "budget_tokens": 2048}

    @pytest.mark.parametrize(
        ("max_tokens", "seconds"), [(1024, 120.0), (3952, 120.0), (16384, 368.64)], ids=["default", "edge", "largest"]
    )
    async def test_a_large_reply_gets_the_time_to_finish(self, max_tokens: int, seconds: float) -> None:
        """The answer arrives whole, so a try that is too short is billed and made again."""
        scripted = Scripted((200, TEXT_ANSWER))
        await direct(scripted).complete(
            model="claude-sonnet-5-6",
            system="s",
            messages=[ChatMessage("user", "hi")],
            max_tokens=max_tokens,
            thinking_tokens=2048,
        )
        assert scripted.timeouts == [pytest.approx(seconds)]

    @pytest.mark.parametrize("model", ["claude-haiku-5-5", "anthropic.claude-sonnet-5-6"])
    async def test_a_model_that_refuses_a_budget_gets_adaptive_thinking_under_the_same_cap(self, model: str) -> None:
        scripted = Scripted((200, TEXT_ANSWER))
        await bedrock(scripted).complete(
            model=model, system="s", messages=[ChatMessage("user", "hi")], max_tokens=1024, thinking_tokens=2048
        )
        body = scripted.calls[0][2]
        assert body["thinking"] == {"type": "adaptive"}
        assert body["max_tokens"] == 3072
        assert "output_config" not in body

    async def test_an_effort_is_sent_beside_adaptive_thinking(self) -> None:
        scripted = Scripted((200, TEXT_ANSWER))
        await bedrock(scripted).complete(
            model="claude-haiku-5-5",
            system="s",
            messages=[ChatMessage("user", "hi")],
            max_tokens=1024,
            thinking_tokens=2048,
            effort="low",
        )
        body = scripted.calls[0][2]
        assert body["thinking"] == {"type": "adaptive"}
        assert body["output_config"] == {"effort": "low"}

    async def test_a_call_without_a_budget_sends_no_thinking(self) -> None:
        scripted = Scripted((200, TEXT_ANSWER))
        await complete(bedrock(scripted))
        body = scripted.calls[0][2]
        assert body["max_tokens"] == 1024
        assert "thinking" not in body

    async def test_the_text_of_a_thinking_answer_is_its_text_only(self) -> None:
        """The thinking is the simulator's own: the coding agent must not get it."""
        answer = {
            "content": [
                {"type": "thinking", "thinking": "The agent asked for the region.", "signature": "sig"},
                {"type": "text", "text": "Use eu-north-1."},
            ]
        }
        result = await complete(direct(Scripted((200, answer))), thinking_tokens=2048)
        assert result.text == "Use eu-north-1."

    async def test_a_model_that_refuses_thinking_is_an_infrastructure_error(self) -> None:
        """A 400 is the model's refusal, not an empty utterance."""
        scripted = Scripted((400, {"message": "thinking is not supported by this model"}))
        with pytest.raises(JudgeInfrastructureError, match=r"400 .*thinking is not supported"):
            await complete(bedrock(scripted), thinking_tokens=2048)
        assert len(scripted.calls) == 1


class TestWhichModelTakesAThinkingBudget:
    """The models that refuse ``budget_tokens`` take only adaptive thinking (ADR 0015#simulator-thinks-first)."""

    @pytest.mark.parametrize(
        "model",
        [
            "anthropic.claude-sonnet-4-6",
            "claude-haiku-4-5-20251001",
            "anthropic.claude-haiku-4-5-20251001-v1:0",
            "claude-opus-4-6",
            "claude-sonnet-4-20250514",
            "claude-opus-4-20250514",
            "claude-opus-4-1-20250805",
            "claude-3-7-sonnet-20250219",
            "arn:aws:bedrock:us-east-1:123456789012:application-inference-profile/abc",
        ],
    )
    def test_an_older_or_unknown_model_takes_it(self, model: str) -> None:
        assert takes_a_thinking_budget(model)

    @pytest.mark.parametrize(
        "model",
        [
            "claude-opus-4-7",
            "claude-opus-4-8",
            "claude-opus-5",
            "claude-opus-5-5",
            "claude-sonnet-5",
            "claude-sonnet-5-5",
            "us.anthropic.claude-sonnet-5-5",
            "global.anthropic.claude-opus-5-20260101-v1:0",
            "claude-haiku-5-5",
            "claude-fable-5-2",
            "claude-mythos-5-2",
            "claude-fable",
            "claude-fable-5",
            "claude-mythos-5",
            "us.anthropic.claude-fable-5-1-v1:0",
        ],
    )
    def test_a_model_that_takes_only_adaptive_thinking_does_not(self, model: str) -> None:
        assert not takes_a_thinking_budget(model)


class TestWhichModelTakesAForcedTool:
    """A model that refuses ``tool_choice`` of type ``tool`` gets the verdict tool on auto
    (ADR 0031#judge-tool-forced-where-taken)."""

    @pytest.mark.parametrize(
        "model",
        [
            "claude-opus-5",
            "claude-opus-5-20260101",
            "claude-fable-5",
            "claude-mythos-5",
            "claude-sonnet-5",
            "claude-sonnet-4-6",
            "claude-haiku-5-5",
            "anthropic.claude-haiku-4-5-20251001-v1:0",
            "claude-opus-4-7",
            "gpt-6-luna",
        ],
    )
    def test_a_model_that_takes_it(self, model: str) -> None:
        assert takes_a_forced_tool(model)

    @pytest.mark.parametrize(
        "model",
        [
            "claude-opus-5-5",
            "claude-opus-5-5-20260401",
            "eu.anthropic.claude-opus-5-5-v1:0",
            "claude-sonnet-5-5",
            "us.anthropic.claude-sonnet-5-5",
            "claude-sonnet-6",
            "claude-fable-5-1",
            "claude-fable-5-2",
            "claude-mythos-5-2",
            "claude-fable",
            "claude-mythos",
        ],
    )
    def test_a_model_that_refuses_it(self, model: str) -> None:
        assert not takes_a_forced_tool(model)


class TestUsageMapping:
    def test_the_messages_api_buckets_map_one_to_one(self) -> None:
        usage = usage_from_messages_api(
            {
                "usage": {
                    "input_tokens": 1,
                    "output_tokens": 2,
                    "cache_creation_input_tokens": 3,
                    "cache_read_input_tokens": 4,
                }
            }
        )
        assert usage == Usage(uncached_input=1, output=2, cache_creation=3, cache_read=4)

    def test_an_absent_bucket_stays_unmeasured(self) -> None:
        assert usage_from_messages_api({"usage": {"input_tokens": 5}}) == Usage(uncached_input=5)
        assert usage_from_messages_api({}) is None

    def test_the_openai_shape_takes_the_cached_prefix_out_of_the_prompt(self) -> None:
        usage = usage_from_openai(
            {"usage": {"prompt_tokens": 100, "completion_tokens": 41, "prompt_tokens_details": {"cached_tokens": 30}}}
        )
        assert usage == Usage(uncached_input=70, output=41, cache_read=30)

    @pytest.mark.parametrize(
        ("prompt", "details", "expected"),
        [
            (10, {"cached_tokens": 30}, Usage(output=1, cache_read=30)),
            (100, {"cached_tokens": None, "text_tokens": 100}, Usage(uncached_input=100, output=1)),
            (
                100,
                {"cached_tokens": 30, "cache_write_tokens": 20},
                Usage(uncached_input=50, output=1, cache_creation=20, cache_read=30),
            ),
            (None, {"cached_tokens": 30}, Usage(output=1, cache_read=30)),
        ],
        ids=["cache-over-prompt", "null-cached-count", "cache-write", "no-prompt"],
    )
    def test_the_openai_shape_takes_both_cache_buckets_out_of_the_prompt(
        self, prompt: int | None, details: dict[str, Any], expected: Usage
    ) -> None:
        response = {"usage": {"prompt_tokens": prompt, "completion_tokens": 1, "prompt_tokens_details": details}}
        assert usage_from_openai(response) == expected

    @pytest.mark.parametrize("value", ["x", -1])
    @pytest.mark.parametrize(
        ("key", "bucket"), [("cached_tokens", "cache_read"), ("cache_write_tokens", "cache_creation")]
    )
    def test_a_malformed_cache_bucket_leaves_it_and_the_fresh_slice_unmeasured(
        self, key: str, bucket: str, value: object
    ) -> None:
        usage = usage_from_openai(
            {"usage": {"prompt_tokens": 100, "completion_tokens": 1, "prompt_tokens_details": {key: value}}}
        )
        assert usage is not None
        assert usage.uncached_input is None
        assert getattr(usage, bucket) is None

    def test_the_openai_shape_without_a_cache_leaves_it_unmeasured(self) -> None:
        assert usage_from_openai({"usage": {"prompt_tokens": 18, "completion_tokens": 4}}) == Usage(
            uncached_input=18, output=4
        )

    def test_a_bool_is_not_a_count(self) -> None:
        assert usage_from_messages_api({"usage": {"input_tokens": True}}) == Usage()

    def test_a_malformed_bucket_is_unmeasured_and_its_siblings_survive(self) -> None:
        assert usage_from_messages_api({"usage": {"input_tokens": "NaN", "output_tokens": 5}}) == Usage(output=5)
        assert usage_from_messages_api({"usage": {"input_tokens": {}, "output_tokens": "x"}}) == Usage()

    def test_a_negative_count_is_unmeasured_in_both_shapes(self) -> None:
        assert usage_from_messages_api({"usage": {"input_tokens": -1}}) == Usage()
        assert usage_from_openai({"usage": {"prompt_tokens": -1, "completion_tokens": -1}}) == Usage()

    def test_a_whole_float_is_a_count_and_a_fractional_one_is_not(self) -> None:
        assert usage_from_messages_api({"usage": {"input_tokens": 5.0, "output_tokens": 2.5}}) == Usage(
            uncached_input=5
        )
        assert usage_from_openai({"usage": {"prompt_tokens": 5.0, "completion_tokens": 0.5}}) == Usage(uncached_input=5)


class TestModelIds:
    """The model-id translations."""

    def test_to_anthropic_alias_strips_vendor_prefix(self) -> None:
        assert to_anthropic_alias("anthropic.claude-sonnet-4-6") == "claude-sonnet-4-6"

    def test_to_anthropic_alias_strips_v1_suffix(self) -> None:
        assert to_anthropic_alias("anthropic.claude-sonnet-4-6-v1:0") == "claude-sonnet-4-6"

    def test_to_anthropic_alias_strips_v2_0_suffix(self) -> None:
        assert to_anthropic_alias("claude-sonnet-4-6-v2:0") == "claude-sonnet-4-6"

    def test_to_anthropic_alias_idempotent_on_bare_alias(self) -> None:
        assert to_anthropic_alias("claude-sonnet-4-6") == "claude-sonnet-4-6"

    def test_to_anthropic_alias_preserves_latest_suffix(self) -> None:
        assert to_anthropic_alias("claude-sonnet-4-6-latest") == "claude-sonnet-4-6-latest"

    @pytest.mark.parametrize("value", ["", "   ", "anthropic.", "anthropic.-v1"])
    def test_to_anthropic_alias_raises_on_empty(self, value: str) -> None:
        with pytest.raises(ValueError, match="empty model"):
            to_anthropic_alias(value)

    def test_to_bedrock_model_qualifies_bare_alias(self) -> None:
        assert to_bedrock_model("claude-sonnet-4-6", "eu-north-1") == "eu.anthropic.claude-sonnet-4-6"

    def test_to_bedrock_model_keeps_the_ids_own_version(self) -> None:
        """arch#judges: `anthropic.claude-haiku-4-5-20251001-v1:0` IS the profile; a stripped one is refused."""
        found = to_bedrock_model("anthropic.claude-haiku-4-5-20251001-v1:0", "eu-north-1")
        assert found == "eu.anthropic.claude-haiku-4-5-20251001-v1:0"

    def test_to_bedrock_model_qualifies_a_bare_dated_alias_without_adding_a_version(self) -> None:
        """Bedrock lists both shapes, so nothing can be added either: the caller names the profile."""
        assert to_bedrock_model("claude-sonnet-4-6", "us-east-1") == "us.anthropic.claude-sonnet-4-6"
        found = to_bedrock_model("claude-haiku-4-5-20251001-v1:0", "us-east-1")
        assert found == "us.anthropic.claude-haiku-4-5-20251001-v1:0"

    def test_to_bedrock_model_idempotent_on_a_versioned_qualified_id(self) -> None:
        pinned = "us.anthropic.claude-haiku-4-5-20251001-v1:0"
        assert to_bedrock_model(pinned, "eu-north-1") == pinned

    def test_to_bedrock_model_idempotent_on_qualified_id(self) -> None:
        assert to_bedrock_model("eu.anthropic.claude-sonnet-4-6", "eu-north-1") == "eu.anthropic.claude-sonnet-4-6"

    def test_to_bedrock_model_us_region_prefix(self) -> None:
        assert to_bedrock_model("claude-sonnet-4-6", "us-east-1") == "us.anthropic.claude-sonnet-4-6"

    def test_to_bedrock_model_raises_on_empty(self) -> None:
        with pytest.raises(ValueError, match="empty model"):
            to_bedrock_model("   ", "eu-north-1")


class TestTransportFor:
    def test_a_direct_route_with_a_key_is_the_messages_transport(self) -> None:
        transport = transport_for(DirectRoute(), Settings(anthropic_api_key="sk"))
        assert isinstance(transport, MessagesApiTransport)

    def test_a_direct_route_without_a_key_escalates(self) -> None:
        with pytest.raises(JudgeInfrastructureError, match="ANTHROPIC_API_KEY"):
            transport_for(DirectRoute(), Settings(anthropic_api_key=None))

    def test_no_route_is_none(self) -> None:
        assert transport_for(None, Settings()) is None

    def test_a_bedrock_route_is_the_messages_transport(self) -> None:
        transport = transport_for(BedrockRoute(region="eu-north-1"), Settings(aws_bearer_token_bedrock="b"))  # noqa: S106
        assert isinstance(transport, MessagesApiTransport)

    def test_a_litellm_route_is_the_library_transport(self) -> None:
        assert isinstance(transport_for(LiteLLMRoute(model="azure/x"), Settings()), LiteLLMTransport)
