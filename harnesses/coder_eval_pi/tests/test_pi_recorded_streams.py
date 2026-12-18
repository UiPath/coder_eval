"""The recorded Pi streams: what their goldens cannot say.

What each stream decodes and replays to is its golden, `tests/contract/harness/pi/*.expected.json`,
which `tests/contract/harness/test_stream_goldens.py` checks: the outcomes, the steps, the tool
calls, the session id of each turn and the model Pi read back. A golden pins values, so what stays
here are the rules a regenerated golden could break unread: every bucket still reported, the
buckets adding up to Pi's own total, and a dialog that opens each turn with one user step.
"""

from __future__ import annotations

import json
from itertools import pairwise
from pathlib import Path

import pytest

from coder_eval.spi import HarnessLine, as_object, json_object
from coder_eval.testing import UserTurn, assert_buckets, replay
from coder_eval_pi.decode import turn_usage
from coder_eval_pi.harness import PiHarness


STREAMS = Path(__file__).resolve().parents[3] / "tests" / "contract" / "harness" / "pi"
REPORTED = dict.fromkeys(("uncached_input", "output", "cache_read", "cache_creation", "reasoning"), "reported")
"""All five: Pi requires every bucket but ``reasoning``, and the recorded provider reports that too."""

DIALOG = (
    "Ask me what I would like to do. Do not assume anything about the task — ignore any project context you can see.",
    'Repeat this as-is without anything else: "hello, world -- uipath is the best company in the world."',
)
"""What opened each turn of ``live_dialog``: no stored line holds an utterance (arch#dialog)."""

TOTALLED_TURN_ENDS = 15
"""How many ``turn_end`` lines across every Pi stream carry an int ``totalTokens``, so an empty glob fails."""


@pytest.mark.parametrize("name", ["live_smoke", "live_dialog"])
def test_a_recorded_turn_reports_every_bucket(name: str) -> None:
    assert_buckets(replay(STREAMS / f"{name}.jsonl", PiHarness()), REPORTED)


def test_the_decoded_buckets_add_up_to_the_reported_total() -> None:
    """Pi's ``totalTokens`` is input, output and both cache buckets: ``output`` already holds ``reasoning``."""
    checked = 0
    for path in sorted(STREAMS.glob("*.jsonl")):
        for line in _stdout_lines(path):
            event = json_object(line.line) or {}
            usage = as_object(as_object(event.get("message")).get("usage"))
            total = usage.get("totalTokens")
            if event.get("type") != "turn_end" or not isinstance(total, int):
                continue
            decoded = turn_usage(usage)
            buckets = (decoded.uncached_input, decoded.output, decoded.cache_read, decoded.cache_creation)
            assert None not in buckets, f"{path.name}: {decoded}"
            assert sum(bucket or 0 for bucket in buckets) == total, f"{path.name} turn {line.turn}: {decoded}"
            assert decoded.reasoning is None or decoded.output is None or decoded.reasoning <= decoded.output
            checked += 1
    assert checked == TOTALLED_TURN_ENDS


def test_a_recorded_dialog_opens_each_of_its_turns_with_one_user_step() -> None:
    trajectory = replay(STREAMS / "live_dialog.jsonl", PiHarness(), user_turns=[UserTurn(text) for text in DIALOG])
    sources = [step.source for step in trajectory.steps]
    assert sources[0] == "user", sources
    assert sources.count("user") == len(DIALOG), sources
    assert all(before != "user" or after != "user" for before, after in pairwise(sources)), sources


def _stdout_lines(path: Path) -> list[HarnessLine]:
    records = [json.loads(text) for text in path.read_text(encoding="utf-8").splitlines() if text.strip()]
    return [HarnessLine.model_validate(record) for record in records if record.get("src") == "stdout"]
