"""The real LiteLLM library under this repository's warning filters.

``litellm`` is imported when the module is collected, so its own import-time warning filter is
gone when a test runs: pytest resets the filters for each test. ``mock_response`` is a provider
kwarg the route passes through, so LiteLLM answers the completion itself.
"""

from __future__ import annotations

from typing import ReadOnly, TypedDict

import litellm  # noqa: F401 — imported at collection; see the module docstring
import pytest
from pydantic import TypeAdapter

from coder_eval.kernel.llm.litellm_transport import LiteLLMTransport
from coder_eval.kernel.ports import ChatMessage
from coder_eval.schema.inputs.routing import LiteLLMRoute


async def test_a_real_offline_completion_passes_the_repositorys_warning_filters() -> None:
    transport = LiteLLMTransport(LiteLLMRoute(model="claude-haiku-4-5-20251001", params={"mock_response": "ok"}))
    reply = await transport.complete(
        model="anthropic/claude-haiku-4-5-20251001",
        system="s",
        messages=[ChatMessage(role="user", text="u")],
        max_tokens=10,
    )
    assert reply.text == "ok"


class _OneReadOnly(TypedDict):
    a: ReadOnly[int]


class _ManyReadOnly(TypedDict):
    a: ReadOnly[int]
    b: ReadOnly[int]


@pytest.mark.parametrize("shape", [_OneReadOnly, _ManyReadOnly], ids=["one", "many"])
def test_pydantics_readonly_warning_is_ignored_in_both_forms(shape: type) -> None:
    TypeAdapter(shape)
