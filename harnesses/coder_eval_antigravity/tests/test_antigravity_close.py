"""The host's close at 0.8 of the budget (ADR 0018#antigravity-runs-local-harness), against the fake adapter of the kit.

`AntigravityHarness.during` reads the decoder on the host and sends a ``close`` line; the
backgrounded-job live case only sees the turn end, which the runner's deadline would also give.
So the case here reads the requests the fake adapter received: a ``close`` arrives at 0.8 of the
budget after the turn request, or when the reply finishes after that, and no ``deadline_expired`` is
written. A turn whose decoder does not
wait on a job, and a turn the runner stopped, get no close. A turn with no budget waits
`NO_BUDGET_CLOSE_SECONDS` instead.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest
from antigravity_steps import KEY, call, explicit_settings, idle_payload, session_payload, step

import coder_eval_adapter.base
from coder_eval.spi import Outcome
from coder_eval.testing import harness_line
from coder_eval.testing.conformance import (
    AdapterFiles,
    Conformance,
    RunnerBudgets,
    adapter_turn,
    conformance_environment,
    conformance_spec,
    run_conformance,
)
from coder_eval.testing.fake_adapter import FAKE_REQUESTS_NAME, read_fake_requests, write_fake_adapter
from coder_eval_adapter.base import CLOSE, TURN
from coder_eval_antigravity import harness as harness_module
from coder_eval_antigravity.config import AntigravityAgentConfig
from coder_eval_antigravity.contract import STEP_NOTIFICATION
from coder_eval_antigravity.harness import CLOSE_FRACTION, AntigravityHarness


BUDGET_SECONDS = 2.0
"""The turn budget of every case; the close is due at `CLOSE_FRACTION` of it."""

CLOSE_TOLERANCE_SECONDS = 0.1
"""How far from its due time the close may arrive."""

NO_BUDGET_WAIT_SECONDS = 0.4
"""What a case sets `NO_BUDGET_CLOSE_SECONDS` to, so no case waits the real bound."""

BUDGETS = RunnerBudgets(turn_timeout_s=BUDGET_SECONDS, interrupt_seconds=2.0, reap_seconds=2.0)

RUNNING_CALL = step(
    "TOOL_CALL",
    "ACTIVE",
    target="TARGET_ENVIRONMENT",
    tool_calls=[call("run_command", "bg1", {"command_line": "sleep 617"})],
)
"""A command the model backgrounded: its call stays ACTIVE."""

FINISHED_REPLY = step("TEXT_RESPONSE", "DONE", content="started", content_delta="started")
REPLY_IN_PROGRESS = step("TEXT_RESPONSE", "ACTIVE", content_delta="star")

WAITING = [
    session_payload(),
    *({"method": STEP_NOTIFICATION, "params": found} for found in (RUNNING_CALL, FINISHED_REPLY)),
]
"""A finished reply over a call still ACTIVE: the turn waits on a backgrounded job."""

STILL_REPLYING = [
    session_payload(),
    *({"method": STEP_NOTIFICATION, "params": found} for found in (RUNNING_CALL, REPLY_IN_PROGRESS)),
]
"""A model still writing its reply over a call still ACTIVE: not a turn that waits on a job."""


def _body(payloads: list[dict[str, Any]]) -> str:
    """Notify ``payloads``, wait for the host's close, then notify the idle line, as the adapter does."""
    return (
        f"for payload in json.loads({json.dumps(payloads)!r}):\n"
        "    emit(payload)\n"
        "await wait_close()\n"
        f"emit(json.loads({json.dumps(idle_payload())!r}))\n"
    )


async def _run(tmp_path: Path, payloads: list[dict[str, Any]]) -> tuple[Conformance, list[tuple[float, Any]]]:
    module = write_fake_adapter(tmp_path / "fake", _body(payloads))
    files = AdapterFiles(Path(coder_eval_adapter.base.__file__).parent, module)
    async with conformance_environment(tmp_path / "case", task_id="plugin/antigravity", adapter=files) as environment:
        spec = conformance_spec(
            AntigravityAgentConfig(type="antigravity"),
            workspace_cwd=str(environment.workspace_root),
            home=str(tmp_path / "home"),
            harness_settings=explicit_settings(gemini_api_key=KEY),
        )
        result = await run_conformance(
            AntigravityHarness(), spec, env=environment, fake_dir=tmp_path / "bin", budgets=BUDGETS
        )
    return result, read_fake_requests(tmp_path / "fake" / FAKE_REQUESTS_NAME)


def _arrivals(requests: list[tuple[float, Any]], kind: str) -> list[float]:
    return [at for at, request in requests if isinstance(request, dict) and request.get("type") == kind]


def _events(result: Conformance) -> list[str]:
    return [str(line.event) for line in result.lines if hasattr(line, "event")]


async def test_a_turn_waiting_on_a_backgrounded_job_is_closed_at_the_fraction_of_its_budget(tmp_path: Path) -> None:
    result, requests = await _run(tmp_path, WAITING)
    (sent,) = _arrivals(requests, TURN)
    (closed,) = _arrivals(requests, CLOSE)
    assert closed - sent == pytest.approx(CLOSE_FRACTION * BUDGET_SECONDS, abs=CLOSE_TOLERANCE_SECONDS)
    assert "deadline_expired" not in _events(result)
    assert result.attempt.line.outcome is Outcome.COMPLETED, result.attempt.line.error


async def test_a_turn_not_waiting_on_a_job_gets_no_close_and_the_deadline_ends_it(tmp_path: Path) -> None:
    result, requests = await _run(tmp_path, STILL_REPLYING)
    assert _arrivals(requests, CLOSE) == []
    assert "deadline_expired" in _events(result)
    assert result.attempt.line.outcome is Outcome.TIMEOUT


def _waiting_harness() -> AntigravityHarness:
    harness = AntigravityHarness()
    for payload in WAITING:
        list(harness.decode(harness_line(json.dumps(payload))))
    return harness


async def test_a_turn_the_runner_stopped_gets_no_close(tmp_path: Path) -> None:
    spec = conformance_spec(AntigravityAgentConfig(type="antigravity"), workspace_cwd=str(tmp_path))
    turn, steps = adapter_turn(None, spec, stopped=lambda: True, turn_timeout_s=0.1)  # type: ignore[arg-type]
    await _waiting_harness().during(turn)
    assert steps.closes == 0


async def test_a_waiting_turn_with_no_budget_is_closed_after_the_fixed_wait(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With no budget there is no fraction to take, so the fixed wait bounds a backgrounded job."""
    monkeypatch.setattr(harness_module, "NO_BUDGET_CLOSE_SECONDS", NO_BUDGET_WAIT_SECONDS)
    spec = conformance_spec(AntigravityAgentConfig(type="antigravity"), workspace_cwd=str(tmp_path))
    turn, steps = adapter_turn(None, spec, turn_timeout_s=None)  # type: ignore[arg-type]
    during = asyncio.create_task(_waiting_harness().during(turn))
    done, _ = await asyncio.wait({during}, timeout=NO_BUDGET_WAIT_SECONDS / 2)
    assert (done, steps.closes) == (set(), 0), "closed before the fixed wait"
    await asyncio.wait_for(during, timeout=NO_BUDGET_WAIT_SECONDS * 4)
    assert steps.closes == 1


async def test_a_reply_that_finishes_after_the_bound_still_closes_the_turn(tmp_path: Path) -> None:
    spec = conformance_spec(AntigravityAgentConfig(type="antigravity"), workspace_cwd=str(tmp_path))
    turn, steps = adapter_turn(None, spec, turn_timeout_s=0.1)  # type: ignore[arg-type]
    harness = AntigravityHarness()
    for payload in STILL_REPLYING:
        list(harness.decode(harness_line(json.dumps(payload))))
    during = asyncio.create_task(harness.during(turn))
    done, _ = await asyncio.wait({during}, timeout=0.3)
    assert (done, steps.closes) == (set(), 0), "closed while the model was still replying"
    list(harness.decode(harness_line(json.dumps(WAITING[-1]))))
    await asyncio.wait_for(during, timeout=5)
    assert steps.closes == 1


async def test_a_turn_with_no_budget_not_waiting_on_a_job_gets_no_close(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(harness_module, "NO_BUDGET_CLOSE_SECONDS", 0.0)
    spec = conformance_spec(AntigravityAgentConfig(type="antigravity"), workspace_cwd=str(tmp_path))
    turn, steps = adapter_turn(None, spec, turn_timeout_s=None)  # type: ignore[arg-type]
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(AntigravityHarness().during(turn), timeout=0.3)
    assert steps.closes == 0


async def test_the_unit_case_closes_a_waiting_turn(tmp_path: Path) -> None:
    """The positive control of the two cases above: the same harness, not stopped, is closed."""
    spec = conformance_spec(AntigravityAgentConfig(type="antigravity"), workspace_cwd=str(tmp_path))
    turn, steps = adapter_turn(None, spec, turn_timeout_s=0.1)  # type: ignore[arg-type]
    await _waiting_harness().during(turn)
    assert steps.closes == 1
