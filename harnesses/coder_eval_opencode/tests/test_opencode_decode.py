"""`OpenCodeDecoder`: one stored line in, facts out.

The envelope, the token shape (as "the convention the ``total`` arbitrates": a malformed bucket
is unmeasured and the fold refuses it), the cross-harness normalization and the two-event tool
lifecycle are the rows of ``decode_cases.yaml``, over `decode(line)`. The transport, the process
teardown, the clock and the rate card are the runner's, the reducer's and `kernel/pricing.py`'s,
with their own suites (arch#opencode-and-pi). What stays here is what a row cannot
say: a ``finish`` that must reset the decoder, and a recorded stream rewritten before its replay.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from coder_eval.spi import Outcome
from coder_eval.testing import harness_line, replay
from coder_eval.testing.goldens import DecodeCase, assert_decode_case, decode_cases
from coder_eval_opencode.decode import OpenCodeDecoder
from coder_eval_opencode.harness import OpenCodeHarness


STREAM = (
    Path(__file__).resolve().parents[3] / "tests" / "contract" / "harness" / "opencode" / "a_single_text_turn.jsonl"
)
"""The golden text turn the reported-zero case rewrites."""

CASES = decode_cases(Path(__file__).with_name("decode_cases.yaml"), OpenCodeDecoder)


@pytest.mark.parametrize("case", CASES, ids=[case.id for case in CASES])
def test_a_decode_case(case: DecodeCase) -> None:
    assert_decode_case(case, OpenCodeDecoder())


def test_finish_resets_every_buffer() -> None:
    decoder = OpenCodeDecoder()
    for text in (
        '{"type": "step_start", "timestamp": 1770679016802, "sessionID": "ses_1", "part": {"messageID": "msg_1"}}',
        '{"type": "step_finish", "timestamp": 1770679016811, "sessionID": "ses_1", '
        '"part": {"messageID": "msg_1", "reason": "stop", "tokens": {"input": 1, "output": 1}}}',
    ):
        decoder.decode(harness_line(text))
    assert decoder.finish(Outcome.COMPLETED)
    assert decoder.finish(Outcome.COMPLETED) == []


class TestAReportedZero:
    """OpenCode reports ``cost: 0`` for a model its provider has no price for."""

    def test_a_reported_zero_on_tokens_no_rate_prices_is_unmeasured(self) -> None:
        """The replay names no model, so no rate prices the stream's tokens."""
        text = STREAM.read_text(encoding="utf-8")
        assert '\\"cost\\": 0.001' in text, "the golden turn reports a cost to rewrite"
        trajectory = replay(text.replace('\\"cost\\": 0.001', '\\"cost\\": 0').splitlines(), OpenCodeHarness())
        [entry] = (trajectory.extra or {})["coder_eval"]["turns"]
        assert entry["usage"]["output"], "the turn burned tokens"
        assert entry["cost"].get("usd") is None, "never a free $0.00"
        assert entry["cost"]["complete"] is False
