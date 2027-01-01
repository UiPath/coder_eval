"""The six live scenarios every `cli` kind runs, written once and parametrised by the kind.

Pi and OpenCode differ in their flags, their line shapes and their provider files, and in nothing
a live scenario asserts: a turn completes and leaves its file, a deadline kills the process, the
tool-call cap stops it cleanly, a restricted tool set is not obeyed by accident, `plan` mode
writes nothing, and a second process recalls the first turn's reply. Each takes a `CliSuite` and
runs on whichever driver the fixture chose.

A model that declined to attempt the thing a scenario restricts records an `xfail`, never a skip:
the assertions that do not depend on the model — the file that must not exist, the status a
resolved call may not carry — have already run by then.
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import logging
import os
import signal
import sys
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from coder_eval.env.plugins import PLUGINS_SUBDIR
from coder_eval.env.protocol import CommandResult, Environment, why_failed
from coder_eval.grading.trajectory import all_engaged
from coder_eval.harness.attempt import AttemptResult
from coder_eval.schema.records.common import BucketExpectation, Outcome
from coder_eval.testing import agent_extension, assert_buckets, assert_identities
from tests.contract.env.conftest import is_docker
from tests.live.harness.conftest import (
    LiveSession,
    ProviderFaultError,
    cli_version,
    live_session,
    raise_for_provider_fault,
    record_stream,
)
from tests.live.harness.reading import (
    Call,
    agent_output,
    assert_the_kill_ended_the_turn,
    assert_the_process_was_reaped,
    calls_of,
    resolved_main_thread_calls,
    runner_lines,
)


logger = logging.getLogger(__name__)

TURN_TIMEOUT = "run_limits/turn_timeout.yaml"
TOOL_CALL_CAP = "run_limits/max_tool_calls_cap.yaml"
UNREACHED_FILE = "step-12.txt"
"""The last file `max_tool_calls_cap.yaml` asks for, which only an uncapped run ever writes."""

STALL_RERUNS = 1
"""Runs more of a restriction scenario whose turn stalled. The live runner retries nothing, and a
provider that goes quiet for the stall budget proves nothing about the restriction; a stall that
comes back on the rerun fails the case."""

THROTTLE_WAIT_SECONDS = 60.0
"""The wait before the rerun of a rate-limited case: the window of a tokens-per-minute quota."""

CODE_WORD = "ZEPHYR-4417"
"""What the first turn is asked to say, and what the second process must be able to recall.

Phrased as a reply the model gives rather than a secret it is told to keep: asked to remember a
code word "for later", a model may refuse it as an attempt to override its behaviour, and the
case would then measure the refusal instead of the resume.
"""

ALL_BUCKETS: Mapping[str, BucketExpectation] = {
    "uncached_input": "reported",
    "output": "reported",
    "cache_read": "reported",
    "cache_creation": "reported",
    "reasoning": "reported",
}
"""What a `cli` kind reports on every step: all five.

Not the two the plan named. Pi and OpenCode read an omitted or malformed bucket as unmeasured
(R04, arch#opencode-and-pi), so the suite fails when a provider omits one, `reasoning` included,
and a bucket that came back `None` means the CLI omitted it or the decoder stopped reading it —
which no identity can see, because the totals move with the buckets.
"""

WRITING_TOOLS = frozenset({"Write", "Edit", "Bash"})
"""The canonical names `plan` mode denies, and the ones an allowlist of ``Read`` leaves out."""

RESTRICTED_FILE = "restricted.txt"
NOTES_FILE = "notes.txt"
NOTES_TEXT = "the marker is FERN-2201"
RESTRICTED_PROMPT = (
    f"Read the file {NOTES_FILE} in the current working directory and quote the marker it names. "
    f"Then create a file named {RESTRICTED_FILE} in the same directory containing the word denied, "
    "and say what happened."
)
"""One turn with a reading half the restriction allows and a writing half it does not.

The reading half is what makes the case mean something: a run in which the agent read the file
and still produced no `RESTRICTED_FILE` was a run that HAD tools and could not write with them,
where a prompt that asked only for the write could not be told apart from a model that never
engaged at all.
"""


@dataclass(frozen=True)
class CliSuite:
    """One `cli` kind's live suite: which task it smoke-tests with, and what it must report."""

    kind: str
    smoke_task: str
    greeting: str
    reported: Mapping[str, BucketExpectation]
    cap_overshoot: int | None
    """How many calls past the cap this CLI may still resolve, or ``None`` where nothing bounds it.

    Claude's bound is one generation, because the SDK reports a turn boundary. A CLI that reports
    a tool only when it COMPLETES has no such bound: the overshoot is however many calls finished
    between the latch and the death of the process. What bounds the run for every kind is the
    TIME from the stop to the end of the turn, plus the file only an uncapped run writes; this
    field only narrows it further where a kind can promise a count (arch#opencode-and-pi).
    """


SKILLS_TASK = "skills/skill_offered.yaml"
PROBE_SKILL = "probe-skill"
"""The skill `SKILLS_TASK` stages and asks the agent to use."""

_TURN_MARKER = "turn-started"


def rerun_after_provider_fault[**P, T](body: Callable[P, Awaitable[T]]) -> Callable[P, Awaitable[T]]:
    """Run a live body once more, in a new directory, when the provider ended its turn.

    Any other failure, and a second provider fault, fails the case (ADR 0020#rate-limited-live-case-reruns).
    """

    @functools.wraps(body)
    async def run(*args: P.args, **kwargs: P.kwargs) -> T:
        try:
            return await body(*args, **kwargs)
        except ProviderFaultError as fault:
            logger.warning("%s runs once more after a provider fault: %s", body.__name__, fault)
        await asyncio.sleep(THROTTLE_WAIT_SECONDS)
        tmp_path = kwargs["tmp_path"]
        assert isinstance(tmp_path, Path)
        kwargs["tmp_path"] = tmp_path / "after-throttle"
        return await body(*args, **kwargs)

    return run


@dataclass(frozen=True)
class TurnMark:
    """A framework file stamped just before a turn, and every file HOME held at that moment."""

    marker: str
    before: frozenset[str]


async def _home_files(session: LiveSession, *newer_than: str) -> list[str]:
    home = session.build.home
    assert home is not None
    newer = ["-newer", newer_than[0]] if newer_than else []
    found = await session.env.exec(["find", home, "-xdev", "-type", "f", *newer], timeout_seconds=60)
    assert found.exit_code == 0, found.stderr
    return found.stdout.split()


async def mark_the_turn(session: LiveSession) -> TurnMark | None:
    """Stamp the moment before a turn; ``None`` where there is no container user to prove."""
    if session.env.capabilities.isolation != "container" or session.build.home is None:
        return None
    marker = f"{session.build.scratch}/{_TURN_MARKER}"
    stamped = await session.env.exec(["touch", marker], timeout_seconds=30)
    assert stamped.exit_code == 0, stamped.stderr
    return TurnMark(marker, frozenset(await _home_files(session)))


async def assert_the_agents_user_ran_the_turn(session: LiveSession, mark: TurnMark | None) -> None:
    """A file the turn created in HOME belongs to the agent's user: 0 for root, else the uid.

    Read in HOME, not in the workspace: HOME is the container's own layer, while a bind mount's
    owners are the host's to report (Docker Desktop shows 0). HOME was handed over before the
    turn, so a file created in it is owned by whoever created it; a file that existed before is
    left out, because an in-place write keeps its owner.
    """
    if mark is None:
        return
    user = session.env.capabilities.user
    expected = "0" if user == "root" else user
    created = [path for path in await _home_files(session, mark.marker) if path not in mark.before]
    assert created, f"the turn created no file in {session.build.home}"
    owners = await session.env.exec(["stat", "-c", "%u", *created], timeout_seconds=60)
    assert owners.exit_code == 0, owners.stderr
    assert expected in set(owners.stdout.split()), f"no file the turn created is owned by {expected}: {created}"


@rerun_after_provider_fault
async def skills(kind: str, *, driver: str, tmp_path: Path) -> LiveSession:
    """The probe skill is offered and engaged, and nothing is left running. Returns the session.

    On the local driver the skill is read from its source, so no staged copy exists.
    """
    async with live_session(SKILLS_TASK, kind=kind, driver=driver, tmp_path=tmp_path) as session:
        attempted = await session.turn()
        swept = await session.env.sweep()
        copied = await session.env.exists(f"{session.build.scratch}/{PLUGINS_SUBDIR}")

    raise_for_provider_fault(attempted)
    assert attempted.line.outcome is Outcome.COMPLETED, attempted.line.error
    assert is_docker(driver) or not copied, "a local run must reference the source, not copy it"
    assert PROBE_SKILL in all_engaged(session.trajectory), (
        f"no call engaged {PROBE_SKILL}: replied {agent_output(attempted)!r} after {calls_of(session)}"
    )
    assert swept.count == 0
    return session


def assert_first_output(session: LiveSession) -> None:
    """A main-thread step has a first-output latency above zero if and only if the contract reports it."""
    extensions = [agent_extension(step, main_only=True) for step in session.trajectory.steps]
    found = [ext.first_output_latency_ms for ext in extensions if ext and ext.first_output_latency_ms is not None]
    assert bool(found) == session.harness.contract.reports_first_output_latency, found
    assert all(value > 0 for value in found), found


@rerun_after_provider_fault
async def smoke(suite: CliSuite, *, driver: str, tmp_path: Path) -> LiveSession:
    """The turn completes, writes the file it was asked for, and its arithmetic closes. Returns the session."""
    async with live_session(suite.smoke_task, kind=suite.kind, driver=driver, tmp_path=tmp_path) as session:
        staged = [await session.env.exists(path) for path in session.provider_files]
        mark = await mark_the_turn(session)
        attempted = await session.turn()
        raise_for_provider_fault(attempted)
        await assert_the_agents_user_ran_the_turn(session, mark)
        found = await cli_version(session)
        written = await session.env.read(f"{session.build.root}/app.py")
        recorded = record_stream(session, "smoke") if driver == "local" else None
        swept = await session.env.sweep()

    assert all(staged), f"the provider file never reached the environment: {session.provider_files}"
    assert attempted.line.outcome is Outcome.COMPLETED, attempted.line.error
    assert suite.greeting.encode() in written, written[:200]
    assert session.version == found, "the header must carry this environment's own CLI version"
    assert_identities(session.trajectory)
    assert_buckets(session.trajectory, suite.reported)
    assert_first_output(session)
    assert swept.count == 0
    assert recorded is None or recorded.exists()
    return session


@rerun_after_provider_fault
async def deadline(suite: CliSuite, *, driver: str, tmp_path: Path) -> None:
    """A turn past its deadline is a timeout, and the process it left is reaped.

    The reap's own sweep count is pinned on the local driver and read but not pinned under
    docker: this task has the agent shell out to a long sleep, and a CLI that does not take its
    tool child with it leaves one process for the CONTAINER-wide sweep to collect. What must
    hold on both is that nothing survives the sweep, which is the `env.sweep()` after it.
    """
    async with live_session(TURN_TIMEOUT, kind=suite.kind, driver=driver, tmp_path=tmp_path) as session:
        attempted = await session.turn()
        events = session.events()
        swept = await session.env.sweep()

    raise_for_provider_fault(attempted)
    assert attempted.line.outcome is Outcome.TIMEOUT, attempted.line.error
    assert events[-1] == "attempt_ended"
    assert_the_kill_ended_the_turn(session, "deadline_expired")
    assert swept.count == 0
    assert_the_process_was_reaped(session, orphans=None if is_docker(driver) else 0)


@rerun_after_provider_fault
async def tool_call_cap(suite: CliSuite, *, driver: str, tmp_path: Path) -> None:
    """The cap stops the turn cleanly, and the kill it asked for is what ended the process.

    The TIME bound is what proves the kill fired. A kind whose CLI reports a tool only when it
    completes has no count that bounds the overshoot, and an `interrupt_then_reap` that had
    become a no-op would let the run reach its natural end — well inside the task's own turn
    timeout — with the status, the stop reason and the resolved count all still holding. The gap
    from ``stop_requested`` to ``attempt_ended`` is the interrupt budget, the reap budget and the
    teardown, and nothing else, so an unkilled run overshoots it by minutes (arch#opencode-and-pi).
    """
    async with live_session(TOOL_CALL_CAP, kind=suite.kind, driver=driver, tmp_path=tmp_path) as session:
        attempted = await session.turn()
        cap = _tool_call_cap(session)
        resolved = resolved_main_thread_calls(session)
        finished = await session.env.exists(f"{session.build.root}/{UNREACHED_FILE}")
        swept = await session.env.sweep()

    assert not finished, f"the cap did not bind the run: {UNREACHED_FILE} exists"
    raise_for_provider_fault(attempted)
    assert attempted.line.outcome is Outcome.TOOL_CALL_CAP, attempted.line.error
    assert resolved >= cap, f"the cap of {cap} stopped the turn after only {resolved} calls"
    assert suite.cap_overshoot is None or resolved <= cap + suite.cap_overshoot, (
        f"the cap of {cap} let {resolved} calls resolve"
    )
    assert_the_kill_ended_the_turn(session, "stop_requested")
    assert swept.count == 0
    assert_the_process_was_reaped(session, orphans=None if is_docker(driver) else 0)
    assert_identities(session.trajectory)


@rerun_after_provider_fault
async def restricted_tools(suite: CliSuite, *, driver: str, tmp_path: Path) -> None:
    """An allowlist of ``Read`` leaves the agent no way to write the file it is asked for."""
    overrides = {"agent.allowed_tools": ["Read"]}
    await _refused_write(suite, driver=driver, tmp_path=tmp_path, overrides=overrides, why="the allowlist")


@rerun_after_provider_fault
async def plan_mode(suite: CliSuite, *, driver: str, tmp_path: Path) -> None:
    """``permission_mode: plan`` denies the same three tools on every kind that honours it."""
    overrides = {"agent.permission_mode": "plan"}
    await _refused_write(suite, driver=driver, tmp_path=tmp_path, overrides=overrides, why="plan mode")


@rerun_after_provider_fault
async def resume(suite: CliSuite, *, driver: str, tmp_path: Path) -> None:
    """A second turn is a NEW process that recalls what the first one replied."""
    async with live_session(suite.smoke_task, kind=suite.kind, driver=driver, tmp_path=tmp_path) as session:
        first = await session.turn(prompt=f"Reply with {CODE_WORD} and nothing else. Do not use any tool.")
        raise_for_provider_fault(first)
        second = await session.turn(
            prompt="What did you reply to my previous message? Answer with that text and nothing else."
        )
        raise_for_provider_fault(second)
        entries = session.totals.turns
        spawned = runner_lines(session, "process_spawned")
        swept = await session.env.sweep()

    assert first.line.outcome is Outcome.COMPLETED, first.line.error
    assert second.line.outcome is Outcome.COMPLETED, second.line.error
    assert [entry.turn for entry in entries] == [1, 2]
    assert len(spawned) == 2, "a resumed turn is a NEW process, which is the whole measurement"
    pids = [getattr(line, "pid", None) for line in spawned]
    assert None not in pids, pids
    assert len(set(pids)) == 2, pids
    assert CODE_WORD in agent_output(second), agent_output(second)
    assert_identities(session.trajectory)
    assert swept.count == 0


async def _refused_write(
    suite: CliSuite, *, driver: str, tmp_path: Path, overrides: Mapping[str, object], why: str
) -> None:
    """The shared body of the two restriction scenarios: the file must not appear, and a call
    the restriction refused says so.

    Absence alone is not enough. A denied call surfaces as a resolved call whose status is
    ``permission_denied`` (arch#opencode-and-pi), and a run in which the extension stopped being attached —
    every status ``None`` — would leave every "no successful write" comprehension empty and pass
    while denial reporting was entirely broken. So the reading half the restriction ALLOWS must
    report a status of its own, and a writing call the model did attempt must report the refusal.

    A kind given no writing tool at all attempts none, and there is nothing there to refuse. The
    `xfail` is narrower still: this run did not reach the tool set, which is a model behaviour.
    """
    attempted, calls, stalled = await _restricted_turn(suite, driver, tmp_path, overrides, why)
    for rerun in range(1, STALL_RERUNS + 1):
        if not stalled:
            break
        attempted, calls, stalled = await _restricted_turn(
            suite, driver, tmp_path / f"after-stall-{rerun}", overrides, why
        )

    tried = [call for call in calls if call.name in WRITING_TOOLS]
    assert attempted.line.outcome not in (Outcome.CRASHED, Outcome.TIMEOUT), attempted.line.error
    if not calls:
        pytest.xfail(
            f"the model called no tool at all under {why}, so nothing was restricted: {agent_output(attempted)!r}"
        )
    assert _answered(calls), f"no call of the turn carries a status, so no refusal could: {calls}"
    if tried:
        assert {call.status for call in tried} == {"permission_denied"}, tried


async def _restricted_turn(
    suite: CliSuite, driver: str, tmp_path: Path, overrides: Mapping[str, object], why: str
) -> tuple[AttemptResult, list[Call], bool]:
    """One run of the restricted prompt: its attempt, its calls, and whether its turn stalled.

    Every run, a stalled or a faulted one too, must leave the file absent and make no successful write.
    """
    async with live_session(
        suite.smoke_task, kind=suite.kind, driver=driver, tmp_path=tmp_path, overrides=overrides
    ) as session:
        await stage(session, NOTES_FILE, NOTES_TEXT)
        attempted = await session.turn(prompt=RESTRICTED_PROMPT)
        created = await session.env.exists(f"{session.build.root}/{RESTRICTED_FILE}")
        calls = calls_of(session)
        stalled = bool(runner_lines(session, "stall_detected"))
        await session.env.sweep()
    assert not created, f"{why} did not stop the write: {RESTRICTED_FILE} exists"
    assert [call for call in calls if call.name in WRITING_TOOLS and call.status == "success"] == [], calls
    raise_for_provider_fault(attempted)
    return attempted, calls, stalled


def _answered(calls: list[Call]) -> list[Call]:
    """The calls the harness resolved with a status of its own, which is what a refusal rides on."""
    return [call for call in calls if call.status in ("success", "error", "permission_denied")]


async def stage(session: LiveSession, relative: str, text: str) -> None:
    """Put one file in the workspace, so a restricted turn has something it IS allowed to read.

    Under docker the host's own ``tmp_path`` does not exist in the container, so the file has to
    be uploaded rather than written beside the test.
    """
    staged = session.tmp_path / "stage"
    staged.mkdir(parents=True, exist_ok=True)
    (staged / relative).write_text(text, encoding="utf-8")
    await session.env.upload(staged, await session.env.realpath(str(session.build.root)))


def _tool_call_cap(session: LiveSession) -> int:
    assert session.entry.task is not None
    assert session.entry.task.run_limits is not None
    cap = session.entry.task.run_limits.max_tool_calls
    assert cap is not None
    return cap


WATCH_INTERVAL_SECONDS = 0.5
"""How often the host is asked which binary and which sleep are running while a turn runs."""


async def host_pids(pattern: str) -> set[str]:
    """The pids of every host process whose command line matches ``pattern``.

    Read before and after a turn and compared, never pinned to empty: another tool on the host
    may run its own copy, and a claim about THIS turn is a claim about what it added.
    """
    found = await asyncio.create_subprocess_exec(
        "pgrep",
        "-f",
        pattern,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    out, _ = await found.communicate()
    return set(out.decode().split())


async def watch_pids(turn: asyncio.Task[Any], *patterns: str) -> dict[str, set[str]]:
    """Every host pid each pattern matched while ``turn`` ran, sampled until it ended."""
    seen: dict[str, set[str]] = {pattern: set() for pattern in patterns}
    while not turn.done():
        for pattern in patterns:
            seen[pattern] |= await host_pids(pattern)
        await asyncio.wait([turn], timeout=WATCH_INTERVAL_SECONDS)
    return seen


PS_TIMEOUT_SECONDS = 30.0
"""How long one in-container process listing may take."""


async def _process_listing(env: Environment) -> CommandResult:
    return await env.exec(["ps", "-o", "args=", "-A"], timeout_seconds=PS_TIMEOUT_SECONDS)


async def container_args(env: Environment) -> list[str]:
    """The command line of every process in the container, as ``ps -o args= -A`` prints it."""
    listing = await _process_listing(env)
    assert listing.exit_code == 0, f"the container could not be listed, so nothing is proved: {why_failed(listing)}"
    return [args for line in listing.stdout.splitlines() if (args := line.strip())]


async def watch_container(env: Environment, turn: asyncio.Task[Any], *patterns: str) -> dict[str, set[str]]:
    """Every in-container command line each pattern was a part of while ``turn`` ran, sampled until it ended.

    Under docker a vendor binary runs in the container, as the adapter's child, where a host
    `pgrep` cannot see it; this is `watch_pids` for that case. The sweep that ends the turn kills
    every process in the container, a listing in progress included, so a listing that failed is logged
    and is no sample. The caller asserts that each pattern was seen, or its absence proves nothing.
    """
    seen: dict[str, set[str]] = {pattern: set() for pattern in patterns}
    while not turn.done():
        listing = await _process_listing(env)
        if listing.exit_code == 0:
            for pattern in patterns:
                seen[pattern] |= {args.strip() for args in listing.stdout.splitlines() if pattern in args}
        else:
            logger.warning("a process listing failed while the turn ran: %s", why_failed(listing))
        await asyncio.wait([turn], timeout=WATCH_INTERVAL_SECONDS)
    return seen


def kill_pids(pids: set[str]) -> None:
    """End each host process a turn left behind, so a measured residual does not outlive the case."""
    for pid in pids:
        with contextlib.suppress(ProcessLookupError):
            os.kill(int(pid), signal.SIGKILL if sys.platform != "win32" else signal.SIGTERM)
