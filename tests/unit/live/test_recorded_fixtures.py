"""Every committed live recording, re-read through the gate that wrote it, and re-scrubbed.

`harnesses/coder_eval_claude/tests/test_recorded_streams.py` pins what these files DECODE to. This
pins what they may CARRY, and it asks the recorder's own `refuse_leaks_in` rather than a second
list of needles, so the fixtures and the scrub can never drift apart. It rejoins each content
block first: the fragments the CLI streams a tool input in are how a host path reached the tree
once already.

Reading is not enough on its own. A recording is refused only by what `_LEAK` can NAME, and a
provider-stamped id has a stand-in but no pattern — three Claude recordings carried thirty-one
real Anthropic ids past this module for four phases. `test_a_committed_recording_is_at_the_scrub_s
_own_fixed_point` closes that: the scrub is idempotent over its own output, so a recording the
current rules would rewrite is one the current rules never wrote.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from coder_eval.testing.scrub import (
    FIXTURE_SKILLS,
    FIXTURE_TOOLS,
    INIT_KEPT,
    masked_paths,
    refuse_leaks_in,
    scrub_stream,
)
from tests.live.harness.conftest import every_live_secret


REPO = Path(__file__).resolve().parents[3]
STREAMS = REPO / "tests" / "contract" / "harness"
RECORDINGS = sorted(STREAMS.glob("*/live_*.jsonl"))
"""Every recording of every kind, found by glob so a new one cannot land outside the gate."""

EVERY_FIXTURE = sorted(STREAMS.glob("*/*.jsonl"))
"""Every stream of every kind committed, recorded or converted, whatever it is called."""

ROLLOUTS = sorted((REPO / "harnesses" / "coder_eval_codex" / "tests" / "rollouts").glob("*.jsonl"))
"""Every real Codex rollout committed as a parser fixture."""


def _init_lines(path: Path) -> list[dict[str, object]]:
    found: list[dict[str, object]] = []
    for text in path.read_text(encoding="utf-8").splitlines():
        line = json.loads(text).get("line")
        if not isinstance(line, str) or not line.startswith("{"):
            continue
        payload = json.loads(line)
        if payload.get("type") == "system" and payload.get("subtype") == "init":
            found.append(payload)
    return found


def test_there_are_recordings_to_check() -> None:
    assert [f"{path.parent.name}/{path.stem}" for path in RECORDINGS] == [
        "antigravity/live_smoke",
        "claude-code/live_auto_compaction",
        "claude-code/live_billing_error",
        "claude-code/live_broken_after_block",
        "claude-code/live_broken_before_block",
        "claude-code/live_dialog",
        "claude-code/live_hello_date",
        "claude-code/live_subagent",
        "claude-code/live_tool_call_cap",
        "codex/live_smoke",
        "codex/live_subagent",
        "codex/live_subagent_v2",
        "delegate/live_smoke",
        "freehand/live_smoke",
        "grok-build/live_smoke",
        "opencode/live_smoke",
        "pi/live_dialog",
        "pi/live_smoke",
    ]


@pytest.mark.parametrize("path", RECORDINGS, ids=[f"{path.parent.name}-{path.stem}" for path in RECORDINGS])
def test_a_committed_recording_passes_the_gate_that_wrote_it(path: Path) -> None:
    refuse_leaks_in(path, secrets=every_live_secret())


@pytest.mark.parametrize("path", RECORDINGS, ids=[f"{path.parent.name}-{path.stem}" for path in RECORDINGS])
def test_a_committed_recording_is_at_the_scrub_s_own_fixed_point(path: Path, tmp_path: Path) -> None:
    """Re-scrubbing a committed recording must change nothing in it.

    The scrub is idempotent over its own output — every stand-in is recognised as one — so a
    byte that moves here was written by rules older than the ones in the tree. That is exactly
    what a recording left unmasked by a rule added after it: the read-time gate cannot see it,
    because the gate only refuses what a `_LEAK` pattern can name.
    """
    again = scrub_stream(path, tmp_path / path.name, paths=masked_paths())
    assert again.read_bytes() == path.read_bytes(), f"{path} is not what the current scrub would write"


@pytest.mark.parametrize("path", EVERY_FIXTURE, ids=[f"{path.parent.name}-{path.stem}" for path in EVERY_FIXTURE])
def test_every_committed_stream_passes_the_gate_whatever_it_is_named(path: Path) -> None:
    """The gate is the directory's rule, not the `live_` prefix's.

    `RECORDINGS` globs `live_*`, so a recording committed under any other name would be read by
    no gate at all — which is how a host path reached the tree once already. This asks the same
    question of every file in the directory, so a new one is covered the day it lands.
    """
    refuse_leaks_in(path, secrets=every_live_secret())


@pytest.mark.parametrize("path", ROLLOUTS, ids=[path.stem for path in ROLLOUTS])
def test_a_committed_rollout_passes_the_gate(path: Path) -> None:
    refuse_leaks_in(path, secrets=every_live_secret())


def test_there_are_rollouts_to_check() -> None:
    assert [path.stem for path in ROLLOUTS] == ["v2_fork_child"]


@pytest.mark.parametrize("path", RECORDINGS, ids=[f"{path.parent.name}-{path.stem}" for path in RECORDINGS])
def test_a_committed_recording_carries_the_trimmed_init_line(path: Path) -> None:
    """A kind whose CLI writes no ``system/init`` line has nothing here to check, and says so."""
    for payload in _init_lines(path):
        assert set(payload) <= {*INIT_KEPT, "tools", "skills"}, sorted(payload)
        assert payload["tools"] == list(FIXTURE_TOOLS)
        assert payload["skills"] == list(FIXTURE_SKILLS)
