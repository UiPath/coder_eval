"""The recorded Grok Build stream: what its golden cannot say.

What the stream decodes and replays to is its golden,
`tests/contract/harness/grok-build/live_smoke.expected.json`, which
`tests/contract/harness/test_stream_goldens.py` checks. A golden pins values, so what stays here
is the rule a regenerated golden could break unread: every bucket the live run still reports.

What the file may CARRY is checked in `tests/unit/live/test_recorded_fixtures.py`, through the
recorder's own gate.
"""

from __future__ import annotations

from pathlib import Path

from coder_eval.testing import assert_buckets, replay
from coder_eval_grok.harness import GrokHarness


REPO = Path(__file__).resolve().parents[3]
STREAMS = REPO / "tests" / "contract" / "harness" / "grok-build"

REPORTED = {
    "uncached_input": "reported",
    "output": "reported",
    "cache_read": "reported",
    "cache_creation": "reported",
    "reasoning": "reported",
}
"""All five: grok writes each bucket on every ``usage`` line, and a bucket it omits is unmeasured.

A decoder that stopped reading one would answer `None` and fail here, which no identity can see:
the totals move together with the buckets they are made of.
"""


def test_the_recorded_turn_reports_every_bucket() -> None:
    """The recording of `tasks/grok_build_smoke_test.yaml` on Azure AI Foundry `grok-4.7`."""
    assert_buckets(replay(STREAMS / "live_smoke.jsonl", GrokHarness()), REPORTED)
