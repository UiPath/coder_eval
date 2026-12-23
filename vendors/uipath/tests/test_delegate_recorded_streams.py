"""The recorded live Delegate stream: what its golden cannot say.

What the stream decodes and replays to is its golden,
`tests/contract/harness/delegate/live_smoke.expected.json`, which
`tests/contract/harness/test_stream_goldens.py` checks: the outcome, the five steps, the tool calls
and their statuses, the one session and the model the SDK chose. A golden pins values, so what
stays here are the rules a regenerated golden could break unread: every bucket the live run still
reports, and the SDK version the recording names.

What the file may CARRY is checked in `tests/unit/live/test_recorded_fixtures.py`, through the
recorder's own gate.
"""

from __future__ import annotations

import json
from pathlib import Path

from coder_eval.testing import assert_buckets, replay
from coder_eval_uipath.delegate.contract import CONTRACT
from coder_eval_uipath.delegate.harness import DelegateHarness


REPO = Path(__file__).resolve().parents[3]
RECORDING = REPO / "tests" / "contract" / "harness" / "delegate" / "live_smoke.jsonl"

REPORTED = {
    "uncached_input": "reported",
    "output": "reported",
    "cache_read": "reported",
    "cache_creation": "reported",
    "reasoning": "absent",
}
"""A usage line names the three prompt buckets and the completion tokens, and no reasoning count.

Measured on the recording of `tasks/delegate_smoke_test.yaml` on `gpt_5_6_luna`."""


def test_the_recording_names_the_sdk_version_the_probe_read() -> None:
    header = json.loads(RECORDING.read_text(encoding="utf-8").splitlines()[0])
    assert header["event"] == "stream_opened", "a stream opens with its header"
    assert header["harness_version"] == CONTRACT.version_range.minimum


def test_the_recorded_turn_reports_every_bucket() -> None:
    assert_buckets(replay(RECORDING, DelegateHarness()), REPORTED)
