"""`PiDecoder`: one stored line in, facts out.

Every case that is lines in and facts out is a row of ``decode_cases.yaml``; what the golden
stream replays to is ``tests/contract/harness/pi/a_single_text_turn.expected.json``. What stays
here is what a row cannot say: a ``finish`` that must reset the decoder, a stream rewritten
before its replay, and the pure ``result_text`` helper.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from coder_eval.spi import Outcome
from coder_eval.testing import harness_line, replay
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
