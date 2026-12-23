"""The recorded Freehand stream: what its golden cannot say.

What the stream decodes and replays to is its golden,
`tests/contract/harness/freehand/live_smoke.expected.json`, which
`tests/contract/harness/test_stream_goldens.py` checks. A golden pins values, so what stays here
is the rule a regenerated golden could break unread: each generation reads four buckets from its
journal `model_call` record, the turn carries the four buckets of `result.usage`, and the
generations add up to the turn with no residual, so no journal record is lost or read twice.

What the file may CARRY is checked in `tests/unit/live/test_recorded_fixtures.py`, through the
recorder's own gate.
"""

from __future__ import annotations

from pathlib import Path

from coder_eval.testing import assert_buckets, replay
from coder_eval_freehand.harness import FreehandHarness


REPO = Path(__file__).resolve().parents[3]
STREAMS = REPO / "tests" / "contract" / "harness" / "freehand"

MEASURED = ("uncached_input", "output", "cache_read", "cache_creation")
"""The buckets that the journal's ``model_call`` record and the cumulative ``result.usage`` measure."""

REPORTED = {**dict.fromkeys(MEASURED, "reported"), "reasoning": "absent"}
"""Each generation of the Haiku turn: Freehand writes a reasoning count of 0, which is ``None``."""


def test_the_recorded_turn_books_its_usage_on_each_generation_and_on_the_turn() -> None:
    """The recording of `tasks/freehand_smoke_test.yaml` on the Anthropic API with Haiku."""
    trajectory = replay(STREAMS / "live_smoke.jsonl", FreehandHarness())
    assert_buckets(trajectory, REPORTED)
    [turn] = (trajectory.extra or {})["coder_eval"]["turns"]
    usage = turn["usage"]
    assert all(isinstance(usage.get(bucket), int) for bucket in MEASURED), usage
    assert usage["output"] > 0, usage
    assert usage.get("reasoning") is None, usage
    assert turn.get("reconciliation") is None, turn.get("reconciliation")
