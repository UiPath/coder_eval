"""The recorded OpenCode stream: what its golden cannot say.

What each stream decodes and replays to is its golden,
`tests/contract/harness/opencode/*.expected.json`, which
`tests/contract/harness/test_stream_goldens.py` checks: the outcome, the steps, the tool calls and
the one session the envelopes name. A golden pins values, so what stays here is the rule a
regenerated golden could break unread: every bucket the live run still reports.

What the file may CARRY is checked in `tests/unit/live/test_recorded_fixtures.py`, through the
recorder's own gate, because a second list of needles here would drift from the scrub.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from coder_eval.spi import Usage
from coder_eval.testing import ReducerError, agent_extension, assert_buckets, replay
from coder_eval_opencode.harness import OpenCodeHarness


REPO = Path(__file__).resolve().parents[3]
STREAMS = REPO / "tests" / "contract" / "harness" / "opencode"

REPORTED = {
    "uncached_input": "reported",
    "output": "reported",
    "cache_read": "reported",
    "cache_creation": "reported",
    "reasoning": "reported",
}
"""All five: a bucket a ``step_finish`` tokens object omits is unmeasured, and the recording omits none.

A decoder that stopped reading one would answer `None` and fail here, which no identity can see:
the totals move together with the buckets they are made of.
"""


def test_the_recorded_turn_reports_every_bucket() -> None:
    """The recording of `tasks/opencode_smoke_test.yaml` on `azure/gpt-5.6-luna`."""
    assert_buckets(replay(STREAMS / "live_smoke.jsonl", OpenCodeHarness()), REPORTED)


def _without(tmp_path: Path, bucket: str, *, in_cache: bool = False) -> Path:
    """The tool-call golden, with ``bucket`` removed from its first ``tokens`` object."""
    lines, done = [], False
    for text in (STREAMS / "b_tool_call_resolved.jsonl").read_text(encoding="utf-8").splitlines():
        stored = json.loads(text)
        event = json.loads(stored["line"]) if "line" in stored else {}
        tokens = event.get("part", {}).get("tokens")
        if not done and isinstance(tokens, dict):
            (tokens["cache"] if in_cache else tokens).pop(bucket)
            stored["line"] = json.dumps(event)
            text, done = json.dumps(stored), True
        lines.append(text)
    assert done
    path = tmp_path / "stream.jsonl"
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def test_a_step_without_reasoning_is_refused_by_the_reducer(tmp_path: Path) -> None:
    """Its ``output`` is ``output + reasoning``, so it is unmeasured too; a live turn crashes."""
    with pytest.raises(ReducerError, match="sent a generation with output=None"):
        replay(_without(tmp_path, "reasoning"), OpenCodeHarness())


def _usages(path: Path) -> list[Usage]:
    trajectory = replay(path, OpenCodeHarness())
    return [ext.usage for step in trajectory.steps if (ext := agent_extension(step, main_only=True)) is not None]


def test_a_step_without_a_cache_write_replays_with_that_bucket_unmeasured(tmp_path: Path) -> None:
    """The nested total still subtracts the read it measured, so only the write's tokens move."""
    full = _usages(STREAMS / "b_tool_call_resolved.jsonl")
    usages = _usages(_without(tmp_path, "write", in_cache=True))
    assert full[0].uncached_input is not None
    assert full[0].cache_creation
    assert usages[0].cache_creation is None
    assert usages[0].cache_read == full[0].cache_read
    assert usages[0].uncached_input == full[0].uncached_input + full[0].cache_creation
    assert usages[1:] == full[1:]
