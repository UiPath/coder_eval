"""The recorded Codex streams: what their goldens cannot say.

What each stream decodes and replays to is its golden, `tests/contract/harness/codex/*.expected.json`,
which `tests/contract/harness/test_stream_goldens.py` checks: the outcomes, the steps and threads,
the tool calls, the measured windows and the session each turn names. A golden pins values, so what
stays here are the rules a regenerated golden could break unread: every bucket a live run still
reports, the SDK header a replay needs, and the child's calls that only the mined rollout lines
carry.

What the files may CARRY is checked in `tests/unit/live/test_recorded_fixtures.py`, through the
recorder's own gate, because a second list of needles here would drift from the scrub.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from coder_eval.testing import assert_buckets, replay
from coder_eval_codex.contract import PINNED_SDK_VERSION, ROLLOUT_NOTIFICATION, SDK_PACKAGE
from coder_eval_codex.harness import CodexHarness
from coder_eval_codex.usage import REPORTED_BUCKETS


REPO = Path(__file__).resolve().parents[3]
STREAMS = REPO / "tests" / "contract" / "harness" / "codex"

LIVE = ("live_smoke", "live_subagent", "live_subagent_v2")
"""The recordings of `codex_hello_world.yaml`, and of `codex_subagent_test.yaml` spawned through v1
and through v2 (arch#codex)."""


def _nested_calls(path: Path) -> int:
    steps = replay(path, CodexHarness()).steps
    nested = [step for step in steps if step.source == "agent" and _extension(step).get("thread_id") is not None]
    return sum(len(step.tool_calls or []) for step in nested)


def _extension(step: Any) -> dict[str, Any]:
    return dict((step.extra or {}).get("coder_eval", {}))


def _method(record: dict[str, Any]) -> str | None:
    line = record.get("line")
    return json.loads(line).get("method") if record.get("src") == "stdout" and isinstance(line, str) else None


@pytest.mark.parametrize("name", LIVE)
def test_a_recorded_turn_reports_every_bucket(name: str) -> None:
    assert_buckets(replay(STREAMS / f"{name}.jsonl", CodexHarness()), REPORTED_BUCKETS)


@pytest.mark.parametrize("name", LIVE)
def test_a_recorded_turn_names_its_sdk_and_the_version_it_was_recorded_against(name: str) -> None:
    """A replay refuses an ``sdk_message`` stream without them."""
    header = json.loads((STREAMS / f"{name}.jsonl").read_text(encoding="utf-8").splitlines()[0])
    assert header["event"] == "stream_opened", "a stream opens with its header"
    assert (header["raw_kind"], header["sdk_package"], header["sdk_version"]) == (
        "sdk_message",
        SDK_PACKAGE,
        PINNED_SDK_VERSION,
    )


def test_the_childs_own_calls_are_read_off_the_mined_rollout_lines(tmp_path: Path) -> None:
    """Codex streams nothing of a child's work to the parent: the mined lines are all there is.

    Without them the replay falls back to the child's returned message, one text step with no
    call, so the nested call the recording carries can only have come from those lines.
    """
    source = STREAMS / "live_subagent.jsonl"
    records = [json.loads(text) for text in source.read_text(encoding="utf-8").splitlines()]
    unmined = tmp_path / "unmined.jsonl"
    kept = [record for record in records if _method(record) != ROLLOUT_NOTIFICATION]
    unmined.write_text("".join(f"{json.dumps(record)}\n" for record in kept), encoding="utf-8")
    assert len(kept) < len(records), "the recording carries mined rollout lines"
    assert _nested_calls(unmined) == 0
    assert _nested_calls(source) == 1


def test_a_resent_usage_notice_books_no_step_and_no_token_twice() -> None:
    """Before each reconnect the app-server sends the last usage notice again (ADR 0018#codex-resent-usage-no-turn).

    A booked copy is a phantom step, and its tokens make the steps add up to more than the total.
    """
    trajectory = replay(STREAMS / "i_reemitted_usage.jsonl", CodexHarness())
    assert len([step for step in trajectory.steps if step.source == "agent"]) == 2
    assert dict((trajectory.extra or {}).get("coder_eval", {})).get("reconciliation") is None


def test_a_message_without_deltas_is_the_turns_text() -> None:
    """A question that completes with no delta reaches ``agent_output`` (ADR 0018#codex-message-text-without-deltas).

    The simulated user reads ``agent_output``; the golden writes itself, so the value is pinned here.
    """
    trajectory = replay(STREAMS / "j_message_without_deltas.jsonl", CodexHarness())
    [turn] = dict((trajectory.extra or {}).get("coder_eval", {}))["turns"]
    assert turn["agent_output"] == "Where should I create it?Done."
