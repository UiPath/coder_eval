"""Stored lines as the adapter writes them, and the settings every case builds explicitly.

Shared by the decode, adapter and conformance suites. A module of its own rather than ``conftest``:
a plugin test that imports ``conftest`` by name resolves to whichever plugin's comes first.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from typing import Any

from google.antigravity.connections.local.event_processor import LocalConnectionStep
from google.antigravity.types import StepSource, StepStatus, StepTarget, StepType, ToolCall, UsageMetadata

from coder_eval.spi import AttemptOutcome, HarnessLine, HarnessSource, Outcome, at_epoch_ms
from coder_eval.testing import harness_line, replay
from coder_eval_antigravity.contract import (
    IDLE_NOTIFICATION,
    PINNED_SDK_VERSION,
    SDK_PACKAGE,
    SESSION_NOTIFICATION,
    STEP_NOTIFICATION,
    USAGE_NOTIFICATION,
)
from coder_eval_antigravity.harness import AntigravityHarness
from coder_eval_antigravity.settings import AntigravitySettings


STAMP_MS = 1_768_467_600_000
"""`coder_eval.testing.STAMP` in epoch milliseconds, so an offset from it goes through the kernel's own seam (R05)."""

KEY = "gemini-not-a-real-key-0001"
"""A credential no real endpoint accepts, so finding it proves the path it took."""

GAP_MS = 100
"""How far apart a stream's lines are stored when a case names no offsets of its own."""

CONVERSATION = "coder-eval-0123456789abcdef0123456789abcdef"
"""A conversation id in the shape the launch mints."""

type Payload = dict[str, Any]


def explicit_settings(**fields: Any) -> AntigravitySettings:
    """An `AntigravitySettings` with every name spelled out, so no shell value reaches a case.

    Building one reads ``os.environ``, and this plugin's `preflight` and `build_launch` read
    ``GEMINI_API_KEY`` and ``ANTIGRAVITY_MODEL`` off it.
    """
    return AntigravitySettings(**({"gemini_api_key": None, "antigravity_model": None} | fields))


def step(
    kind: str,
    status: str,
    *,
    source: str = "MODEL",
    target: str = "TARGET_USER",
    tool_calls: list[dict[str, Any]] | None = None,
    content: str = "",
    content_delta: str = "",
    thinking: str = "",
    error: str = "",
    step_index: int = 0,
    trajectory_id: str = "",
    http_code: int = 0,
) -> dict[str, Any]:
    """One step as the adapter stores it: the SDK's own `LocalConnectionStep`, dumped the way the adapter dumps it."""
    built = LocalConnectionStep(
        id=f"{trajectory_id}:{step_index}" if trajectory_id else str(step_index),
        step_index=step_index,
        type=StepType(kind),
        source=StepSource(source),
        target=StepTarget(target),
        status=StepStatus(status),
        content=content,
        content_delta=content_delta,
        thinking=thinking,
        tool_calls=[ToolCall(**found) for found in tool_calls or []],
        error=error,
        trajectory_id=trajectory_id,
        http_code=http_code,
    )
    return built.model_dump(mode="json")


def call(name: str, cid: str | None, args: dict[str, Any]) -> dict[str, Any]:
    """One tool call inside a step, as the SDK dumps it."""
    return {"name": name, "args": args, "id": cid, "canonical_path": None, "server_name": None}


def usage(prompt: int, cached: int, candidates: int, thoughts: int) -> dict[str, Any]:
    """One Gemini usage report, every count spelled, as the SDK dumps it."""
    return {
        "prompt_token_count": prompt,
        "cached_content_token_count": cached,
        "candidates_token_count": candidates,
        "thoughts_token_count": thoughts,
        "total_token_count": prompt + candidates + thoughts,
    }


def stored(payload: dict[str, Any], *, src: HarnessSource = "stdout", turn: int = 1) -> HarnessLine:
    """One stored line carrying ``payload``, as the runner writes it."""
    return harness_line(json.dumps(payload), src=src, turn=turn)


def step_line(payload: dict[str, Any], *, turn: int = 1) -> HarnessLine:
    """One stored step line."""
    return stored({"method": STEP_NOTIFICATION, "params": payload}, turn=turn)


def session_payload(conversation: str = CONVERSATION) -> Payload:
    """The line the adapter stores first."""
    return {"method": SESSION_NOTIFICATION, "params": {"conversation_id": conversation}}


def idle_payload() -> Payload:
    """The line the adapter stores when the SDK's stream ended on an idle conversation."""
    return {"method": IDLE_NOTIFICATION, "params": {}}


def steps_of(*steps: dict[str, Any]) -> list[Payload]:
    """The stored lines of steps that billed nothing: no reading at all, as a hand-written stream."""
    return [{"method": STEP_NOTIFICATION, "params": found} for found in steps]


def usage_payload(total: dict[str, Any]) -> Payload:
    """The reading the adapter stores: the conversation's cumulative usage, as the SDK dumps it."""
    return {"method": USAGE_NOTIFICATION, "params": UsageMetadata(**total).model_dump(mode="json")}


def metered(*items: dict[str, Any], baseline: dict[str, Any] | None = None) -> list[Payload]:
    """The lines the adapter stores for these steps, with a reading wherever the SDK billed.

    An item is a step, or a `usage` report that means "the SDK billed this much after the
    previous step". The first line is the opening reading (a new conversation's counts are all
    ``None``, or ``baseline`` for a resumed one); each report adds to the running total.
    """
    running = dict(baseline or {})
    payloads = [usage_payload(running)]
    for item in items:
        if "prompt_token_count" in item:
            running = {key: (running.get(key) or 0) + count for key, count in item.items()}
            payloads.append(usage_payload(running))
        else:
            payloads.append({"method": STEP_NOTIFICATION, "params": item})
    return payloads


def stream_of(
    stored_payloads: Sequence[Payload],
    *,
    at_ms: Sequence[int] | None = None,
    outcome: AttemptOutcome = Outcome.COMPLETED,
) -> list[str]:
    """The lines one attempt stored: a session line first, these payloads, and the idle line last.

    Pass `metered` for a turn that billed, or `steps_of` for one with no reading at all. ``at_ms``
    places each STEP that many milliseconds after the attempt opened, and a reading takes the
    stamp of the line before it, since the adapter stores it right after; the runner stamps every fact
    under `TURN_CLOCK`, so these offsets are the whole of the timing.
    """
    payloads = [session_payload(), *stored_payloads]
    steps = sum(1 for payload in stored_payloads if payload["method"] == STEP_NOTIFICATION)
    placed = iter(at_ms if at_ms is not None else [GAP_MS * (index + 1) for index in range(steps)])
    offsets = [1]
    for payload in stored_payloads:
        offsets.append(next(placed) if payload["method"] == STEP_NOTIFICATION else offsets[-1])
    if outcome is Outcome.COMPLETED:
        payloads.append(idle_payload())
        offsets.append(offsets[-1] + 1)
    closed = offsets[-1] + GAP_MS
    lines = [
        _runner(
            "stream_opened",
            0,
            turn=0,
            attempt=0,
            raw_kind="sdk_message",
            harness_kind="antigravity",
            harness_version=PINNED_SDK_VERSION,
            sdk_package=SDK_PACKAGE,
            sdk_version=PINNED_SDK_VERSION,
        ),
        _runner("attempt_started", 0),
    ]
    lines += [
        json.dumps({"t": _at(offset), "turn": 1, "attempt": 1, "src": "stdout", "line": json.dumps(payload)})
        for payload, offset in zip(payloads, offsets, strict=True)
    ]
    lines.append(_runner("attempt_ended", closed, outcome=outcome, tool_calls=None, error=None))
    return lines


def replayed(
    stored_payloads: Sequence[Payload],
    *,
    at_ms: Sequence[int] | None = None,
    outcome: AttemptOutcome = Outcome.COMPLETED,
) -> Any:
    """What a replay of these stored payloads folds to, through a fresh harness."""
    return replay(stream_of(stored_payloads, at_ms=at_ms, outcome=outcome), AntigravityHarness(), prompt="do it")


def extension(node: Any) -> dict[str, Any]:
    """A step's ``coder_eval`` extension, or a call's, as the plain object the record holds."""
    return dict((node.extra or {}).get("coder_eval", {}))


def agent_steps(trajectory: Any) -> list[Any]:
    return [found for found in trajectory.steps if found.source == "agent"]


def _at(offset_ms: int) -> str:
    found = at_epoch_ms(STAMP_MS + offset_ms)
    assert found is not None
    return found.isoformat()


def _runner(event: str, offset_ms: int, *, turn: int = 1, attempt: int = 1, **payload: Any) -> str:
    return json.dumps(
        {"t": _at(offset_ms), "turn": turn, "attempt": attempt, "src": "runner", "event": event, **payload}
    )
