"""The recorded Claude Code streams: what their goldens cannot say.

What each stream decodes and replays to is its golden,
`tests/contract/harness/claude-code/*.expected.json`, which
`tests/contract/harness/test_stream_goldens.py` checks: the outcomes, the steps and threads, the
tool calls, the skills and MCP tools the run applied, and the error a billing refusal names. A
golden pins values, so what stays here are the rules a regenerated golden could break unread:
every bucket a live run still reports, the first-output wait of each request that the CLI recovered,
and a dialog that opens each turn with one user step, replayed with the utterances the run really sent.

What the files may CARRY is checked in `tests/unit/live/test_recorded_fixtures.py`, through the
recorder's own gate, because a second list of needles here would drift from the scrub.
"""

from __future__ import annotations

import json
from itertools import pairwise
from pathlib import Path

import pytest

from coder_eval.testing import UserTurn, agent_extension, assert_buckets, replay
from coder_eval_claude.harness import ClaudeHarness


REPO = Path(__file__).resolve().parents[3]
STREAMS = REPO / "tests" / "contract" / "harness" / "claude-code"

REPORTED = {"uncached_input": "reported", "output": "reported", "cache_read": "reported"}
"""What 2.1.278 sends on every main-thread emission, and what a blinded decoder would lose."""

OPENER = (
    "Ask me what I would like to do. Do not assume anything about the task \u2014 "
    "ignore any project context you can see."
)
SECOND_UTTERANCE = 'Repeat this as-is without anything else: "hello, world -- uipath is the best company in the world."'
DIALOG = (OPENER, SECOND_UTTERANCE)
"""What opened each turn of ``live_dialog``: the task's pinned prompt, then the simulator's.

A user utterance is host state and no stored line is it, so a dialog replay is told them (arch#dialog). They
are not read back off the record either — that would compare this file with itself.
`test_the_dialog_replays_with_the_utterances_the_run_really_sent` is what holds them: Claude
Code is prompted over ``stdin``, which the runner tees, so the recording itself says what was
sent."""

LIVE = ("live_hello_date", "live_subagent", "live_tool_call_cap", "live_dialog", "live_billing_error")
"""The recordings against the real API: three single turns, a two-turn dialog and a billing refusal.
The recordings against a local stub are in ``FIRST_OUTPUT_WAITS``."""


def _utterances(name: str) -> list[UserTurn]:
    return [UserTurn(text) for text in DIALOG] if name == "live_dialog" else []


FIRST_OUTPUT_WAITS = {
    "live_broken_after_block": [200.0, 200.0],
    "live_broken_before_block": [500.0],
    "live_auto_compaction": [200.0, 200.0, 400.0],
}
"""Each main step's wait, at the 100 ms line spacing of a recording. A break after a finished block starts
a new request, a break before one stays in its request, and a compaction restarts the request it delayed."""


@pytest.mark.parametrize("name", FIRST_OUTPUT_WAITS)
def test_a_recovered_request_keeps_its_own_first_output_wait(name: str) -> None:
    steps = replay(STREAMS / f"{name}.jsonl", ClaudeHarness()).steps
    waits = [ext.first_output_latency_ms for step in steps if (ext := agent_extension(step)) is not None]
    assert waits == [pytest.approx(wait) for wait in FIRST_OUTPUT_WAITS[name]]


@pytest.mark.parametrize("name", LIVE)
def test_a_recorded_turn_reports_every_bucket(name: str) -> None:
    trajectory = replay(STREAMS / f"{name}.jsonl", ClaudeHarness(), user_turns=_utterances(name))
    assert_buckets(trajectory, REPORTED)


def test_the_dialog_replays_with_the_utterances_the_run_really_sent() -> None:
    """`user_turns` is data this file supplies, so something has to check it against the stream.

    Claude Code is prompted over ``stdin`` and the runner tees that pipe, so the recording holds
    every prompt the driver sent — which is not a user step and reaches no decoder. Reading the
    utterances back off the replayed record instead would compare the suite with itself
    (arch#dialog). The pi recording cannot make this claim: its prompt is an argv token.
    """
    assert _prompts_sent("live_dialog") == list(DIALOG)


def test_a_recorded_dialog_opens_each_of_its_turns_with_one_user_step() -> None:
    """A dialog alternates: the user speaks, the agent answers, and the next turn opens again.

    Not one agent step per turn — a real turn has several — so the claim is that the trajectory
    begins with a user step, holds exactly one per turn, and never files two in a row.
    """
    trajectory = replay(STREAMS / "live_dialog.jsonl", ClaudeHarness(), user_turns=_utterances("live_dialog"))
    sources = [step.source for step in trajectory.steps]
    assert sources[0] == "user", sources
    assert sources.count("user") == len(DIALOG), sources
    assert all(before != "user" or after != "user" for before, after in pairwise(sources)), sources


def _prompts_sent(name: str) -> list[str]:
    """Every prompt the runner teed onto ``stdin``, in order, as the recording stored it."""
    found: list[str] = []
    for text in (STREAMS / f"{name}.jsonl").read_text(encoding="utf-8").splitlines():
        record = json.loads(text)
        if record.get("src") != "stdin":
            continue
        payload = json.loads(record["line"])
        if payload.get("type") == "user":
            found.append(str(payload["message"]["content"]))
    return found
