"""`PiDecoder`: one stored line in, facts out.

Every case that is lines in and facts out is a row of ``decode_cases.yaml``; what the golden
stream replays to is ``tests/contract/harness/pi/a_single_text_turn.expected.json``. What stays
here is what a row cannot say: a ``finish`` that must reset the decoder, a stream rewritten
before its replay, and the pure ``result_text`` helper.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from coder_eval.spi import Outcome
from coder_eval.testing import agent_extension, harness_line, replay, stored_stream
from coder_eval.testing.goldens import DecodeCase, assert_decode_case, decode_cases
from coder_eval_pi.decode import PiDecoder, result_text
from coder_eval_pi.harness import PiHarness


REPO = Path(__file__).resolve().parents[3]
HAPPY_STREAM = REPO / "tests" / "contract" / "harness" / "pi" / "a_single_text_turn.jsonl"
CASES = decode_cases(Path(__file__).with_name("decode_cases.yaml"), PiDecoder)

ERROR_END = '{"type": "turn_end", "message": {"usage": {"input": 0, "output": 0}, "stopReason": "error"}}'
CLOSED_TURN = ['{"type": "turn_start"}', '{"type": "turn_end", "message": {"usage": {"input": 1, "output": 1}}}']


@pytest.mark.parametrize("case", CASES, ids=[case.id for case in CASES])
def test_a_decode_case(case: DecodeCase) -> None:
    assert_decode_case(case, PiDecoder())


def test_a_reported_zero_on_tokens_no_rate_prices_is_unmeasured() -> None:
    """Pi reports ``cost.total: 0`` for a model its provider has no price for."""
    text = HAPPY_STREAM.read_text(encoding="utf-8")
    assert '\\"total\\": 0.001' in text, "the golden turn reports a cost to rewrite"
    trajectory = replay(text.replace('\\"total\\": 0.001', '\\"total\\": 0').splitlines(), PiHarness(), prompt="hi")
    entry = dict((trajectory.extra or {})["coder_eval"]["turns"][0])
    assert entry["usage"]["uncached_input"] == 100
    assert entry["cost"].get("usd") is None, "never a free $0.00"
    assert entry["cost"]["complete"] is False


@pytest.mark.parametrize("lines", [[ERROR_END], CLOSED_TURN], ids=["a pending error", "a closed turn"])
def test_finish_resets_what_the_turn_buffered(lines: list[str]) -> None:
    decoder = PiDecoder()
    for text in lines:
        decoder.decode(harness_line(text))
    assert decoder.finish(Outcome.CRASHED)
    assert decoder.finish(Outcome.COMPLETED) == []


def test_result_text_flattens_a_content_list() -> None:
    assert result_text({"content": [{"type": "text", "text": "a"}, {"type": "text", "text": "b"}]}) == "ab"


def test_result_text_keeps_none_and_stringifies_another_shape() -> None:
    assert (result_text(None), result_text(42)) == (None, "42")


def timed(*lines: tuple[float, dict[str, Any]]) -> list[float | None]:
    """The first-output latency of each agent step that one turn of these lines replays to."""
    steps = replay(stored_stream("pi", lines), PiHarness()).steps
    return [ext.first_output_latency_ms for step in steps if (ext := agent_extension(step)) is not None]


START = {"type": "turn_start"}
HEADERS = {"type": "message_start", "message": {"role": "assistant", "content": []}}


def update(kind: str) -> dict[str, Any]:
    return {"type": "message_update", "assistantMessageEvent": {"type": kind}}


def ended(stop: str = "stop") -> dict[str, Any]:
    return {"type": "turn_end", "message": {"usage": {"input": 1, "output": 1}, "stopReason": stop}}


def test_the_first_output_is_the_first_block_and_not_the_headers() -> None:
    lines = [(0, START), (40, HEADERS), (100, update("thinking_start")), (300, update("text_start")), (400, ended())]
    assert timed(*lines) == [100.0]


def test_each_try_of_a_retried_request_is_a_step_with_its_own_wait() -> None:
    assert timed(
        (0, START), (50, ended("error")),
        (60, START), (90, update("text_start")), (100, ended("error")),
        (200, START), (270, update("toolcall_start")), (300, ended()),
    ) == [None, 30.0, 70.0]  # fmt: skip


def test_a_duplicate_turn_end_takes_no_second_wait() -> None:
    assert timed((0, START), (100, update("text_start")), (200, ended()), (210, ended())) == [100.0, None]


def test_a_request_stopped_before_its_output_is_no_step() -> None:
    assert timed((0, START), (40, HEADERS)) == []
