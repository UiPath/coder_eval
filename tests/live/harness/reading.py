"""What a live scenario reads off a finished session, in terms no kind owns.

A live case asserts three kinds of thing: what the runner wrote (`runner_lines`,
`assert_the_process_was_reaped`, `assert_the_adapter_turn_was_stopped`, and the vendor CLIs an
adapter named, `child_pids`), what the fold recorded
(`main_thread_steps`, `calls_of`, `resolved_main_thread_calls`) and what the turn produced
(`agent_output`). None of it reads a vendor's line shape, so every kind's suite asks the same
questions of its own session.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from coder_eval.harness.attempt import AttemptResult
from coder_eval.harness.session import STOP_SIGNAL
from coder_eval.kernel.timing import elapsed_ms
from coder_eval.schema.records import views
from coder_eval.schema.records.atif import Step
from coder_eval.schema.records.extension import ObservationExtension, agent_extension, extension_of
from coder_eval.schema.records.stream import HarnessLine, RunnerLine
from coder_eval_adapter.base import CHILD_PREFIX
from tests.live.harness.conftest import LiveSession


@dataclass(frozen=True)
class Call:
    """One tool call of the turn, with the status the harness answered it with.

    ``status`` is ``None`` where no observation names the call — the turn ended before it
    resolved, which is a different thing from a call that failed.
    """

    name: str
    arguments: Mapping[str, Any]
    status: str | None


def runner_lines(session: LiveSession, event: str) -> list[RunnerLine]:
    """Every runner event of one name, as the objects rather than the names `events()` gives."""
    return [line for line in session.lines if not isinstance(line, HarnessLine) and line.event == event]


def child_pids(session: LiveSession) -> list[int]:
    """The pid of each vendor CLI an adapter spawned, in order, read off its stored stderr lines."""
    return [
        int(line.line.split()[-1])
        for line in session.lines
        if isinstance(line, HarnessLine) and line.src == "stderr" and line.line.startswith(CHILD_PREFIX)
    ]


def main_thread_steps(session: LiveSession) -> list[Step]:
    return [
        step
        for step in views.agent_steps(session.trajectory)
        if (extension := agent_extension(step)) is not None and extension.thread_id is None
    ]


def nested_steps(session: LiveSession) -> list[Step]:
    return [
        step
        for step in views.agent_steps(session.trajectory)
        if (extension := agent_extension(step)) is not None and extension.thread_id is not None
    ]


def resolved_main_thread_calls(session: LiveSession) -> int:
    """Main-thread tool results the fold recorded, which is what the cap counts."""
    total = 0
    for step in main_thread_steps(session):
        if step.observation is None:
            continue
        for result in step.observation.results:
            extension = extension_of(result.extra, ObservationExtension)
            if extension is not None and extension.status != "unknown":
                total += 1
    return total


def calls_of(session: LiveSession) -> list[Call]:
    """Every tool call of the turn, on every thread, with the status the harness answered."""
    found: list[Call] = []
    for step in views.agent_steps(session.trajectory):
        for call in step.tool_calls or []:
            found.append(Call(call.function_name, call.arguments or {}, _status_of(step, call.tool_call_id)))
    return found


def _status_of(step: Step, call_id: str) -> str | None:
    if step.observation is None:
        return None
    for result in step.observation.results:
        if result.source_call_id != call_id:
            continue
        extension = extension_of(result.extra, ObservationExtension)
        return None if extension is None else extension.status
    return None


def assert_the_process_was_reaped(session: LiveSession, *, orphans: int | None = 0) -> None:
    """What a kill really leaves behind, per driver.

    `env.sweep()` reports 0 on both, but it means two different things: under docker it is a
    container-wide sweep, while `LocalEnvironment.sweep` only SIGKILLs a handle it still holds
    unreaped, so after a completed reap it can report nothing else. The reap's own
    collected exit code is what proves the local process ended.

    ``orphans`` is how many processes that container-wide sweep may still find. Zero is the
    claim that the CLI took its own children with it; ``None`` asks only that the sweep was
    measured, and it is a DOCKER relaxation: only there does the sweep look past the handle
    the reap already collected, so a local run keeps the zero (arch#opencode-and-pi).
    """
    reaped = runner_lines(session, "reap_done")
    exited = runner_lines(session, "process_exited")
    assert reaped, "the kill path wrote no reap_done"
    assert getattr(reaped[-1], "exit_code", None) is not None, "the reap collected no status"
    swept = getattr(reaped[-1], "swept_pids", None)
    assert swept is not None, "the reap counted no sweep"
    assert orphans is None or swept == orphans
    assert exited, "the turn wrote no process_exited"
    assert getattr(exited[-1], "exit_code", None) is not None


RETIRED = "SIGKILL"
"""What `reap_done` carries when the stop retired the adapter."""


def assert_the_adapter_turn_was_stopped(session: LiveSession, *, orphans: int | None = 0) -> None:
    """What the stop of a turn on the adapter arm leaves on the stream.

    The runner sent a ``stop`` line, then kept the adapter after a sweep that spared it, or retired
    it with ``SIGKILL``. Each adapter start is one ``process_spawned`` the runner owns, with its pid
    in the environment, and each is paired with a ``process_exited`` once the runner closed.
    ``orphans`` is as in `assert_the_process_was_reaped`. Call it after the session.
    """
    interrupted = runner_lines(session, "interrupt_sent")
    reaped = runner_lines(session, "reap_done")
    spawned = runner_lines(session, "process_spawned")
    exited = runner_lines(session, "process_exited")
    assert interrupted, "the kill path wrote no interrupt_sent"
    assert getattr(interrupted[-1], "signal", None) == STOP_SIGNAL, interrupted[-1]
    assert reaped, "the kill path wrote no reap_done"
    assert getattr(reaped[-1], "signal", None) in (STOP_SIGNAL, RETIRED), reaped[-1]
    swept = getattr(reaped[-1], "swept_pids", None)
    assert swept is not None, "the reap counted no sweep"
    assert orphans is None or swept == orphans, f"the sweep found {swept} survivor(s), not {orphans}"
    assert spawned, "the turn wrote no process_spawned"
    assert [getattr(line, "owner", None) for line in spawned] == ["runner"] * len(spawned), spawned
    assert all(isinstance(getattr(line, "pid", None), int) for line in spawned), spawned
    assert len(exited) == len(spawned), "every adapter start is paired with a process_exited"


def agent_output(attempted: AttemptResult) -> str:
    return (attempted.closed.entry.agent_output if attempted.closed is not None else "") or ""


def turn_seconds(session: LiveSession) -> float:
    return elapsed_ms(session.lines[0].t, session.lines[-1].t) / 1000


def seconds_between(session: LiveSession, first: str, last: str) -> float:
    """Wall seconds from the first ``first`` runner event to the last ``last`` one.

    What a kill costs, read off the two lines that bracket it. A count of calls cannot tell a
    kill that fired from one that never did; the interval between the request and the end of the
    turn can.
    """
    opened = runner_lines(session, first)
    closed = runner_lines(session, last)
    assert opened, f"the runner wrote no {first}"
    assert closed, f"the runner wrote no {last}"
    return elapsed_ms(opened[0].t, closed[-1].t) / 1000


KILL_SLACK_SECONDS = 15
"""The interrupt budget, the reap budget and the environment's own teardown, rounded up."""


def timeline(session: LiveSession) -> str:
    """The runner's events, one per line, each at its seconds from the session's first line."""
    origin = session.lines[0].t
    return "\n".join(
        f"{elapsed_ms(origin, line.t) / 1000:7.2f}s {line.event}"
        for line in session.lines
        if not isinstance(line, HarnessLine)
    )


def assert_the_kill_ended_the_turn(session: LiveSession, after: str) -> None:
    """The turn ended within the kill slack of the runner event ``after`` that asked for the kill.

    The failure message carries the timeline, because a live job keeps no run directory.
    """
    killed = seconds_between(session, after, "attempt_ended")
    assert killed <= KILL_SLACK_SECONDS, f"the kill took {killed:.1f}s after {after}\n{timeline(session)}"
