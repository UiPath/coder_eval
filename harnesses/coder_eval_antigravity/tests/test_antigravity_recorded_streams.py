"""The recorded Antigravity stream: what its golden cannot say.

What `live_smoke.jsonl` decodes and replays to is its golden, `live_smoke.expected.json`, which
`tests/contract/harness/test_stream_goldens.py` checks. A golden pins values, so what stays here is
the rule a regenerated golden could break unread: every bucket a live turn reports, and the one it
leaves unmeasured.

What the file may CARRY is checked in `tests/unit/live/test_recorded_fixtures.py`, through the
recorder's own gate.
"""

from __future__ import annotations

from pathlib import Path

from coder_eval.testing import assert_buckets, replay
from coder_eval_antigravity.decode import REPORTED_BUCKETS
from coder_eval_antigravity.harness import AntigravityHarness


REPO = Path(__file__).resolve().parents[3]
STREAMS = REPO / "tests" / "contract" / "harness" / "antigravity"


def test_the_recorded_turn_reports_every_bucket_and_books_no_cache_write() -> None:
    assert_buckets(replay(STREAMS / "live_smoke.jsonl", AntigravityHarness()), REPORTED_BUCKETS)
