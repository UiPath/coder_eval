"""``views.last_call_context``: the prompt size of an attempt's last main-thread model call."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from coder_eval.harness.registry import registry
from coder_eval.schema.records import views
from coder_eval.schema.records.atif import Trajectory
from coder_eval.schema.records.common import Usage
from coder_eval.schema.records.extension import Requested
from coder_eval.testing import replay
from tests import factories


STREAMS = Path(__file__).parents[2] / "contract" / "harness"


def _replayed(kind: str, scenario: str, model: str) -> Trajectory:
    return replay(STREAMS / kind / f"{scenario}.jsonl", registry()[kind](), requested=Requested(model=model))


def _payloads(kind: str, scenario: str) -> list[dict[str, Any]]:
    lines = (json.loads(text) for text in (STREAMS / kind / f"{scenario}.jsonl").read_text().splitlines())
    return [json.loads(line["line"]) for line in lines if line.get("src") == "stdout"]


def test_a_claude_golden_gives_the_last_messages_prompt() -> None:
    (usage,) = [
        payload["message"]["usage"]
        for payload in _payloads("claude-code", "c_multi_emission_delta")
        if payload.get("type") == "assistant" and payload["message"]["id"] == "msg_B"
    ]
    expected = usage["input_tokens"] + usage["cache_creation_input_tokens"] + usage["cache_read_input_tokens"]
    trajectory = _replayed("claude-code", "c_multi_emission_delta", "mock-model")
    assert views.last_call_context(trajectory, 1, 1) == expected


def test_a_codex_golden_gives_the_last_generations_prompt() -> None:
    reports = [
        payload["params"]["token_usage"]["last"]
        for payload in _payloads("codex", "b_command_execution")
        if payload.get("method") == "thread/tokenUsage/updated"
    ]
    trajectory = _replayed("codex", "b_command_execution", "gpt-5-codex")
    assert views.last_call_context(trajectory, 1, 1) == reports[-1]["input_tokens"]


def test_the_emissions_of_one_message_count_once() -> None:
    steps = [
        factories.user_step(1, 1),
        factories.agent_step(2, 1, message_id="m", usage=Usage(uncached_input=5, cache_read=100, output=1)),
        factories.agent_step(3, 1, message_id="m", usage=Usage(output=4)),
    ]
    assert views.last_call_context(factories.trajectory(steps), 1, 1) == 105


def test_a_trailing_sub_agent_step_is_ignored() -> None:
    steps = [
        factories.user_step(1, 1),
        factories.agent_step(2, 1, usage=Usage(uncached_input=7, cache_read=3)),
        factories.agent_step(3, 1, thread_id="t1", usage=Usage(uncached_input=999)),
    ]
    assert views.last_call_context(factories.trajectory(steps), 1, 1) == 10


def test_an_attempt_with_no_step_or_no_input_measured_is_none() -> None:
    assert views.last_call_context(factories.trajectory([factories.user_step(1, 1)]), 1, 1) is None
    unmeasured = factories.trajectory([factories.user_step(1, 1), factories.agent_step(2, 1, usage=Usage(output=3))])
    assert views.last_call_context(unmeasured, 1, 1) is None
