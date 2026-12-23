"""Stored lines as the Delegate host writes them, and the stream one attempt of them stores.

A module of its own rather than ``conftest``: a vendor test that imports ``conftest`` by name
resolves to whichever package's comes first.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from typing import Any

from coder_eval.spi import AttemptOutcome, HarnessLine, Outcome, Trajectory, at_epoch_ms
from coder_eval.testing import harness_line, replay
from coder_eval_uipath.delegate.contract import MINIMUM_SDK_VERSION, USAGE_LINE
from coder_eval_uipath.delegate.harness import DelegateHarness


STAMP_MS = 1_768_467_600_000
"""`coder_eval.testing.STAMP` in epoch milliseconds, so an offset from it goes through the kernel's own seam (R05)."""

GAP_MS = 100
"""How far apart a replayed stream's lines are stored."""

S16_USAGE = (13369, 11737, 90, 168)
"""One real usage row: prompt, cached, creation and completion tokens."""


def event(**payload: Any) -> HarnessLine:
    """One stdout line of turn 1 that holds ``payload`` as its JSON object."""
    return harness_line(json.dumps(payload))


def usage(prompt: int, cached: int, creation: int, output: int) -> HarnessLine:
    """The ``coder_eval/usage`` line the host writes for one model call."""
    return event(
        type=USAGE_LINE,
        promptTokens=prompt,
        promptTokensCached=cached,
        cacheCreationTokens=creation,
        completionTokens=output,
        turnTokenUnits=prompt + output,
    )


def tool_call(call_id: str) -> HarnessLine:
    return event(type="tool_call", toolName="ExecuteBashCommand", toolId=call_id, toolArgs={}, toolStatus="pending")


def tool_result(call_id: str) -> HarnessLine:
    return event(
        type="tool_result",
        toolName="ExecuteBashCommand",
        toolId=call_id,
        toolResult={"content": "ok", "responseType": "text"},
        toolStatus="completed",
    )


def stream_of(lines: Sequence[HarnessLine], *, outcome: AttemptOutcome = Outcome.COMPLETED) -> list[str]:
    """What one attempt of these lines stored: the header, the attempt, the lines, the end."""
    stored = [
        _runner(
            "stream_opened",
            0,
            turn=0,
            attempt=0,
            raw_kind="cli_line",
            harness_kind=DelegateHarness.kind,
            harness_version=MINIMUM_SDK_VERSION,
        ),
        _runner("attempt_started", 0),
    ]
    stored += [
        json.dumps({"t": _at(GAP_MS * (index + 1)), "turn": 1, "attempt": 1, "src": line.src, "line": line.line})
        for index, line in enumerate(lines)
    ]
    stored.append(_runner("attempt_ended", GAP_MS * (len(lines) + 1), outcome=outcome, tool_calls=None, error=None))
    return stored


def replayed(lines: Sequence[HarnessLine], *, outcome: AttemptOutcome = Outcome.COMPLETED) -> Trajectory:
    """What a replay of these stored lines folds to, through a fresh harness."""
    return replay(stream_of(lines, outcome=outcome), DelegateHarness(), prompt="do it")


def _runner(event_name: str, offset_ms: int, *, turn: int = 1, attempt: int = 1, **payload: Any) -> str:
    return json.dumps(
        {"t": _at(offset_ms), "turn": turn, "attempt": attempt, "src": "runner", "event": event_name, **payload}
    )


def _at(offset_ms: int) -> str:
    found = at_epoch_ms(STAMP_MS + offset_ms)
    assert found is not None
    return found.isoformat()
