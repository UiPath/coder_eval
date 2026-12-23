"""The simulator's thinking body against a real Messages API model (ADR 0015#simulator-thinks-first).

One plain call and one call with the simulator's thinking budget, on `BUDGET_HAIKU`, on each Messages API
route that has a credential. The thinking call must succeed, give back only the text block, and
bill more output tokens than the plain call, because the thinking is billed as output.
"""

from __future__ import annotations

import pytest

from coder_eval.harness.simulator import SIMULATOR_THINKING_TOKENS
from coder_eval.kernel.llm.route import transport_for
from coder_eval.kernel.llm.transport import takes_a_thinking_budget
from coder_eval.kernel.ports import ChatMessage
from coder_eval.schema.settings import Settings
from tests.live.grading.conftest import judge_route_named
from tests.live.models import BUDGET_HAIKU


pytestmark = pytest.mark.live

QUESTION = "What is 31 times 42? Reply with the number only."
ANSWER = "1302"
TEXT_TOKENS = 64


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
