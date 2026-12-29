"""The simulator's thinking body against a real Messages API model (ADR 0015#simulator-thinks-first).

Each case runs on each Messages API route that has a credential. On `BUDGET_HAIKU`, the call with the
simulator's thinking budget must succeed, give back only the text block, and bill more output tokens
than a plain call, because the thinking is billed as output. On `HAIKU`, which takes only adaptive
thinking, the same call must answer, and the second call of a dialog must read the cached prompt.
"""

from __future__ import annotations

import uuid

import pytest

from coder_eval.harness.simulator import SIMULATOR_THINKING_TOKENS
from coder_eval.kernel.llm.route import transport_for
from coder_eval.kernel.llm.transport import JudgeTransport, takes_a_thinking_budget
from coder_eval.kernel.ports import ChatMessage
from coder_eval.schema.settings import Settings
from tests.live.grading.conftest import judge_route_named
from tests.live.models import BUDGET_HAIKU, HAIKU


pytestmark = pytest.mark.live

QUESTION = "What is 31 times 42? Reply with the number only."
ANSWER = "1302"
TEXT_TOKENS = 64
FACTS = "\n".join(f"Shelf {number} holds {number * 7 % 101} blue boxes." for number in range(400))
"""A prompt above the length below which `HAIKU` caches nothing."""

CACHE_TRIES = 3
"""How many fresh dialogs the case tries: Bedrock can route a second call to a place that does not hold
the cache. Each try has its own prompt, so no call reads what an earlier try wrote."""


@pytest.mark.parametrize("name", ["direct", "bedrock"])
async def test_a_thinking_call_answers_and_bills_the_thinking(name: str) -> None:
    assert takes_a_thinking_budget(BUDGET_HAIKU)
    route = judge_route_named(name)
    transport = transport_for(route.route, Settings())
    assert transport is not None
    messages = [ChatMessage(role="user", text=QUESTION)]
    plain = await transport.complete(model=BUDGET_HAIKU, system="", messages=messages, max_tokens=TEXT_TOKENS)
    thought = await transport.complete(
        model=BUDGET_HAIKU,
        system="",
        messages=messages,
        max_tokens=TEXT_TOKENS,
        thinking_tokens=SIMULATOR_THINKING_TOKENS,
    )
    assert ANSWER in thought.text, thought.text
    assert plain.usage is not None
    assert thought.usage is not None
    assert plain.usage.output is not None
    assert thought.usage.output is not None
    assert thought.usage.output > plain.usage.output, (plain.usage.output, thought.usage.output)


@pytest.mark.parametrize("effort", [None, "low"])
@pytest.mark.parametrize("name", ["direct", "bedrock"])
async def test_a_model_that_takes_only_adaptive_thinking_answers(name: str, effort: str | None) -> None:
    """Only the answer is asserted: the model decides whether it thinks."""
    assert not takes_a_thinking_budget(HAIKU)
    transport = transport_for(judge_route_named(name).route, Settings())
    assert transport is not None
    reply = await transport.complete(
        model=HAIKU,
        system="",
        messages=[ChatMessage(role="user", text=QUESTION)],
        max_tokens=1024,
        thinking_tokens=SIMULATOR_THINKING_TOKENS,
        effort=effort,
    )
    assert ANSWER in reply.text, reply.text


@pytest.mark.parametrize("name", ["direct", "bedrock"])
async def test_the_second_call_of_a_dialog_reads_the_cached_prompt(name: str) -> None:
    transport = transport_for(judge_route_named(name).route, Settings())
    assert transport is not None
    tries: list[tuple[int, int]] = []
    for _ in range(CACHE_TRIES):
        written, read = await _cache_of_two_calls(transport)
        assert written
        if read >= written:
            return
        tries.append((written, read))
    pytest.fail(f"no second call read the prompt that its first call cached; (written, read) tokens: {tries}")


async def _cache_of_two_calls(transport: JudgeTransport) -> tuple[int, int]:
    """The tokens that the first call of a new dialog wrote to the cache, and those that its second call read."""
    system = f"[{uuid.uuid4()}] Answer in one short sentence.\n{FACTS}"
    messages = [ChatMessage(role="user", text="How many boxes does shelf 1 hold?")]
    first = await transport.complete(
        model=HAIKU, system=system, messages=messages, max_tokens=1024, thinking_tokens=SIMULATOR_THINKING_TOKENS
    )
    assert first.text
    messages += [ChatMessage(role="assistant", text=first.text), ChatMessage(role="user", text="And shelf 2?")]
    second = await transport.complete(
        model=HAIKU, system=system, messages=messages, max_tokens=1024, thinking_tokens=SIMULATOR_THINKING_TOKENS
    )
    assert first.usage is not None
    assert second.usage is not None
    return first.usage.cache_creation or 0, second.usage.cache_read or 0
