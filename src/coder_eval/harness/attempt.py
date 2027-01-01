"""One attempt at one turn: spawn, tee, decode, deadline, stall, stop, reap, finalize
(arch#turnrunner-kernel-owns-turn).

Every line the runner writes goes through :class:`LineWriter`, which reads the attempt's clock
once, latches it, and only then lets the reducer or the monitor run — so a replay of
``stream.jsonl`` reproduces the stored trajectory to the microsecond. A turn never raises: a
crash, a timeout and a stop are each an :class:`AttemptResult`, and the deadline is a flag plus the
wall clock rather than an exception the design relies on.

Rationale: docs/adr/0007-the-turn-process-lifecycle.md#cli-arm-kills-group
Rationale: docs/adr/0007-the-turn-process-lifecycle.md#clean-exit-before-turn
"""

from __future__ import annotations

import asyncio
import contextlib
import errno
import functools
import logging
from collections import Counter, deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any, NamedTuple, get_args

from coder_eval.env.protocol import (
    DEVNULL,
    PIPE,
    BuildError,
    EnvError,
    Environment,
    Process,
    interrupt_then_reap,
    stage_config_files,
)
from coder_eval.harness.base import AdapterHarness, CliHarness, Harness
from coder_eval.harness.follow import Follower
from coder_eval.harness.kill import (
    DRAIN_SECONDS,
    SIGINT_NAME,
    STDERR_TAIL_LINES,
    kill_path_sweep,
    reap_signal,
    settle,
    settle_all,
    until_abandoned,
)
from coder_eval.harness.launch import AdapterLaunch, CliLaunch, Launch, LaunchSpec, credentials_line, overlay
from coder_eval.harness.lines import LineWriter
from coder_eval.harness.session import AdapterCloser, AdapterSession, AdapterStartError, AdapterTurn
from coder_eval.kernel.attempt_state import TRUNCATED_STREAM_REASON
from coder_eval.kernel.cancel import finished
from coder_eval.kernel.errors import format_timeout_reason, truncate_crash_message
from coder_eval.kernel.facts import (
    Fact,
    GenerationEnded,
    GenerationStarted,
    HarnessError,
    ProviderRetried,
    ToolEnded,
    ToolStarted,
    TurnDecoder,
)
from coder_eval.kernel.monitor import TurnMonitor
from coder_eval.kernel.reducer import ClosedAttempt, TurnReducer
from coder_eval.schema.records.common import (
    AgentErrorCategory,
    AttemptOutcome,
    BudgetOutcome,
    ErrorCategory,
    FailureBoundary,
    Outcome,
    StopOutcome,
)
from coder_eval.schema.records.stream import (
    AttemptEnded,
    BudgetLatched,
    DeadlineExpired,
    EarlyStopFired,
    HarnessSource,
    InterruptSent,
    ProcessExited,
    ProcessSpawned,
    ReapDone,
    StallDetected,
    StopRequested,
)


logger = logging.getLogger(__name__)

UNENFORCEABLE_COST_REASON = "max_usd is set and a turn could not be priced"
"""Why an attempt is crashed with ``AGENT_CONFIG_ERROR`` when the cost cap cannot be honoured."""

_BUDGET_STOPS: frozenset[Outcome] = frozenset(get_args(BudgetOutcome))

_HOST_RESOURCE_ERRNOS = frozenset({errno.EMFILE, errno.ENFILE, errno.ENOMEM, errno.EAGAIN, errno.ENOSPC})
"""The host faults that are the sandbox's when they stop the agent's start; any other errno keeps its kind's."""


def _environment_boundary(exc: Exception, *, started: bool) -> FailureBoundary | None:
    """Whose fault a drive that failed on the environment was (a `BuildError` names its own), else ``None``."""
    if isinstance(exc, BuildError):
        return exc.boundary
    if isinstance(exc, EnvError):
        return FailureBoundary.SANDBOX
    if isinstance(exc, OSError) and exc.errno in _HOST_RESOURCE_ERRNOS and not started:
        return FailureBoundary.SANDBOX
    return None


@dataclass(frozen=True, slots=True)
class RunnerBudgets:
    """The three wall-clock budgets one attempt runs under. ``None`` is no deadline at all."""

    turn_timeout_s: float | None = None
    interrupt_seconds: float = 5.0
    reap_seconds: float = 5.0


class AttemptResult(NamedTuple):
    """What one attempt produced: the line the runner wrote, the attempt the reducer closed, the
    kind it failed with (the decoder's, else the runner's own), and the boundary the runner read
    with its own kind (``None``: the kind's).

    ``closed`` is ``None`` only when ``end_turn`` raised, which is a crash."""

    line: AttemptEnded
    closed: ClosedAttempt | None
    error_kind: AgentErrorCategory | None
    error_boundary: FailureBoundary | None = None


@dataclass(frozen=True, slots=True)
class _Arm:
    """The launch an arm drives, and the drive bound to it: chosen before anything is uploaded."""

    launch: CliLaunch | AdapterLaunch
    drive: Callable[[], Awaitable[None]]


class TurnAttempt:
    """One try at one turn, and the `KillHooks` the adapter's closer calls back into.

    Owned by `TurnRunner`: it opens the turn on the reducer and this closes it, once, whatever
    ended the attempt. A stop the monitor latches on the fact that ALSO ended the turn leaves the
    attempt ``COMPLETED``: nothing was still running for that stop to end. A budget stop is the
    exception: the turn went over its budget, so the attempt ends with that budget's outcome on any
    line.
    """

    def __init__(
        self,
        harness: Harness,
        env: Environment,
        *,
        reducer: TurnReducer,
        monitor: TurnMonitor,
        writer: LineWriter,
        follower: Follower,
        budgets_now: Callable[[], RunnerBudgets],
        stall_seconds: int | None = None,
        session: AdapterSession | None = None,
        task_time_left: Callable[[], float | None] = lambda: None,
    ) -> None:
        """``task_time_left`` is what the task deadline leaves (``None``: none); it bounds the adapter's start."""
        self._harness = harness
        self._env = env
        self._reducer = reducer
        self._monitor = monitor
        self._writer = writer
        self._follower = follower
        self._budgets_now = budgets_now
        self._budgets: RunnerBudgets | None = None
        self._stall_seconds = stall_seconds
        self._session = session
        self._task_time_left = task_time_left
        self._launch: Launch = None
        self._proc: Process | None = None
        self._adapter: AdapterCloser | None = None
        self._tasks: list[asyncio.Task[None]] = []
        self._kill_task: asyncio.Task[None] | None = None
        self._killing = asyncio.Event()
        self._activity = asyncio.Event()
        self._stderr_tail: deque[str] = deque(maxlen=STDERR_TAIL_LINES)
        self._runner_kind: AgentErrorCategory | None = None
        self._runner_error: str | None = None
        self._runner_boundary: FailureBoundary | None = None
        self._decoding = True
        self._open_generations: set[str | None] = set()
        self._opened_a_generation = False
        self._followed: Counter[str] = Counter()
        self._tools_running = 0
        self._exit_code: int | None = None
        self.timed_out = False
        self.stalled = False
        self.deliberate = False
        self.stopped_the_turn = False
        self.latched_stop: StopOutcome | None = None

    async def run(self, spec: LaunchSpec) -> AttemptResult:
        """Run the attempt to its end and close the turn. It never raises for a turn.

        The shutdown (the kill, the adapter's settle, the reap) runs under `finished`, so a cancel
        waits for it and a second Ctrl-C does not cut it short.
        """
        launch = self._build(spec)
        try:
            if self._runner_kind is None:
                await self._drive(spec, launch)
        finally:
            await finished(self._shutdown())
        return self._finalize()

    def line(self, src: HarnessSource, text: str, *, stream: str | None = None) -> None:
        """Store one raw line, then decode it. Synchronous: a fact folds on the latched stamp.

        ``stream`` names the followed file of a ``follow`` line, and is ``None`` for every other ``src``.
        """
        line = self._writer.harness_line(src, text, stream=stream)
        if src == "stderr":
            self._stderr_tail.append(text)
        if not self._decoding:
            return
        try:
            for fact in self._harness.decode(line):
                self._reducer.apply(fact)
                self._monitor.observe(fact)
                self._note(fact)
                if isinstance(fact, HarnessError) and fact.end_attempt:
                    self._request_kill()
        except Exception as exc:
            logger.exception("decoding a harness line failed; the attempt is crashed and the child is killed")
            self._decoding = False
            self._fail(ErrorCategory.AGENT_CRASH, f"the turn could not be folded: {exc}")
            self._request_kill()
            return
        self._activity.set()
        self._poll_stop()

    def spawned(self, pid: int | None) -> None:
        """One process started, which the runner reaps."""
        self._writer.emit(ProcessSpawned, pid=pid, owner="runner")

    def interrupt_sent(self, signal: str) -> None:
        self._writer.emit(InterruptSent, signal=signal)

    def reap_done(self, signal: str, exit_code: int | None, swept_pids: int) -> None:
        self.deliberate = True
        self._writer.emit(ReapDone, signal=signal, exit_code=exit_code, swept_pids=swept_pids)

    def exited(self, exit_code: int | None, *, deliberate: bool) -> None:
        self._writer.emit(ProcessExited, exit_code=exit_code, deliberate=deliberate)

    @property
    def budgets(self) -> RunnerBudgets:
        """What this attempt runs under, read once just before its watchers start.

        Raises:
            RuntimeError: nothing read them yet.
        """
        if self._budgets is None:
            raise RuntimeError("the budgets are read just before the watchers start")
        return self._budgets

    def _build(self, spec: LaunchSpec) -> Launch:
        try:
            self._launch = self._harness.launch(spec)
        except Exception as exc:
            logger.exception("the harness could not build its launch")
            self._fail(ErrorCategory.AGENT_CONFIG_ERROR, f"the harness could not build its launch: {exc}")
            self._launch = None
        return self._launch

    async def _drive(self, spec: LaunchSpec, launch: Launch) -> None:
        if launch is None and isinstance(self._harness, CliHarness):
            return
        try:
            arm = self._arm(spec, launch)
            adapter = arm.launch if isinstance(arm.launch, AdapterLaunch) else None
            if adapter is not None and not await self._open_adapter(spec, adapter):
                return
            self._budgets = self._budgets_now()
            if adapter is not None and (self._adapter is None or self._budgets.turn_timeout_s == 0):
                self.timed_out = True
                self._writer.emit(DeadlineExpired, budget_s=0.0, scope="task")
                return
            # Armed before the upload and the stdin write: a child that fills its stdout pipe before
            # it drains a large stdin payload blocks both sides, and the deadline is what ends that.
            self._start_watchers()
            await stage_config_files(self._env, arm.launch.config_files)
            await arm.drive()
        except Exception as exc:
            started = self._proc is not None or (self._adapter is not None and self._adapter.sent)
            logger.exception("the harness could not be %s", "driven" if started else "started")
            kind = ErrorCategory.AGENT_CRASH if started else ErrorCategory.AGENT_CONFIG_ERROR
            message = f"the harness could not be {'driven' if started else 'started'}: {exc}"
            self._fail(kind, message, boundary=_environment_boundary(exc, started=started))

    def _arm(self, spec: LaunchSpec, launch: Launch) -> _Arm:
        """The arm that drives ``launch``, chosen by the launch AND the harness's base.

        Raises:
            TypeError: the launch is not the type its harness's base drives.
        """
        harness = self._harness
        if isinstance(launch, CliLaunch) and isinstance(harness, CliHarness):
            return _Arm(launch, functools.partial(self._drive_cli, spec, launch))
        if isinstance(launch, AdapterLaunch) and isinstance(harness, AdapterHarness):
            return _Arm(launch, functools.partial(self._drive_adapter, spec, launch, harness))
        raise TypeError(f"harness {harness.kind!r} returned {type(launch).__name__}, which its base class cannot drive")

    async def _drive_cli(self, spec: LaunchSpec, launch: CliLaunch) -> None:
        """Spawn the child and read it to its end.

        A kill that came before the spawn skips it; one that came during it found no child, so the
        child goes straight to the shutdown's reap. Only this spawn gets the agent's model credential.
        """
        if self._killing.is_set():
            return
        proc = await self._env.exec_stream(
            list(launch.argv),
            cwd=spec.workspace_cwd,
            env=overlay(spec, {**launch.env, **spec.credentials}),
            path_prepend=list(spec.path_prepend),
            stdin=PIPE if launch.stdin is not None or launch.credentials is not None else DEVNULL,
            as_agent=True,
        )
        self._proc = proc
        self.spawned(proc.inner_pid)
        if self._killing.is_set():
            return
        if launch.follow:
            self._tasks.append(asyncio.create_task(self._follower.poll(launch.follow, self._follow_sink)))
        await _write_stdin(proc, launch, self._writer)
        await self._read_to_the_end(proc)

    async def _read_to_the_end(self, proc: Process) -> None:
        """The leader to its exit, its group killed then, and both pipes drained for a bound.

        Abandoned if the kill did not land.
        """
        drains = {
            asyncio.create_task(self._drain(proc.stdout, "stdout")),
            asyncio.create_task(self._drain(proc.stderr, "stderr")),
        }
        ending = asyncio.ensure_future(self._leader_then_pipes(proc, drains))
        try:
            await until_abandoned(ending, killing=self._killing, kill=self._kill)
        finally:
            self._exit_code = proc.returncode
            for drain in drains:
                drain.cancel()
            await asyncio.wait(drains)
            for drain in drains:
                if not drain.cancelled():
                    drain.exception()  # retrieved, never raised

    def _follow_sink(self, stream: str, text: str) -> None:
        self._followed[stream] += 1
        self.line("follow", text, stream=stream)

    async def _read_followed_once(self) -> None:
        """The final read of the followed files, after the reap, of a child that was spawned. It never raises.

        Then, when the attempt opened a generation and the runner neither killed its child (a deadline, a
        stall, a stop, a decode failure or ``end_attempt``) nor reaped it after a cancel from outside,
        each followed stream that stored no line in this attempt gets one `FollowedFileSilent`.
        """
        launch = self._launch
        if not isinstance(launch, CliLaunch) or not launch.follow or self._proc is None:
            return
        try:
            await self._follower.read(launch.follow, self._follow_sink, final=True)
            if self._opened_a_generation and not self._killing.is_set() and not self.deliberate:
                streams = dict.fromkeys(entry.stream for entry in launch.follow)
                self._follower.report_silent(stream for stream in streams if not self._followed[stream])
        except Exception:
            logger.exception("the final read of the followed files failed; the turn still finalizes")

    async def _leader_then_pipes(self, proc: Process, drains: set[asyncio.Task[None]]) -> None:
        """A drain that fails before the leader exits ends the read at once, as it always did.

        Once the leader is seen to exit, its group is killed before a drain's error is raised."""
        leader = asyncio.ensure_future(proc.exited())
        try:
            waiting: set[asyncio.Future[Any]] = {leader, *drains}
            while not leader.done():
                done, waiting = await asyncio.wait(waiting, return_when=asyncio.FIRST_COMPLETED)
                if not leader.done():
                    for drain in done:
                        drain.result()
        finally:
            leader.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await leader
        await self._env.kill(proc)
        done, left = await asyncio.wait(drains, timeout=DRAIN_SECONDS, return_when=asyncio.FIRST_EXCEPTION)
        for drain in done:
            drain.result()
        if left:
            logger.warning("a pipe stayed open %.1fs after the leader exited; the rest is not read", DRAIN_SECONDS)

    async def _open_adapter(self, spec: LaunchSpec, launch: AdapterLaunch) -> bool:
        """The replicate's adapter, started outside the turn budget; ``False`` when none could be.

        ``True`` with no adapter when the task deadline came during the start.
        """
        if self._session is None:
            raise TypeError(f"harness {self._harness.kind!r} needs the adapter session its runner owns")
        try:
            process = await self._session.ensure(launch, spec, self, time_left=self._task_time_left)
        except AdapterStartError as exc:
            self._fail(exc.kind, f"the adapter did not start: {exc}")
            return False
        if process is not None:
            self._adapter = AdapterCloser(self._session, process, env=self._env, hooks=self)
        return True

    async def _drive_adapter(
        self, spec: LaunchSpec, launch: AdapterLaunch, harness: AdapterHarness[TurnDecoder]
    ) -> None:
        """Send the turn, run `during` beside it, and keep or retire the adapter by how it ended."""
        closer = self._adapter
        if closer is None or self._killing.is_set():
            return
        budgets = self.budgets
        turn = await closer.start(
            launch,
            spec,
            turn=self._writer.turn,
            attempt=self._writer.attempt,
            turn_timeout_s=budgets.turn_timeout_s,
            interrupt_seconds=budgets.interrupt_seconds,
            reap_seconds=budgets.reap_seconds,
            stopped=self._killing.is_set,
        )
        during = asyncio.create_task(self._on_host("during", harness.during, turn))
        try:
            await until_abandoned(asyncio.ensure_future(closer.wait()), killing=self._killing, kill=self._kill)
        finally:
            during.cancel()
            await settle(during)
            closer.finish()
        if self._killing.is_set():
            await self._kill()
        failure = closer.failure(stopping=self._killing.is_set())
        if failure is None and (end := closer.end) is not None:
            self._exit_code = end.child_exit if end.child_exit is not None else 0
            if self._runner_kind is None:
                after = asyncio.ensure_future(self._on_host("after", harness.after, turn))
                await until_abandoned(after, killing=self._killing, kill=self._kill)
            return
        if failure is not None:
            self._fail(ErrorCategory.AGENT_CRASH, failure)
        await closer.retire()

    async def _on_host(self, step: str, run: Callable[[AdapterTurn], Awaitable[None]], turn: AdapterTurn) -> None:
        try:
            await run(turn)
        except Exception as exc:
            logger.exception("the harness's %s step failed on the host; the turn is stopped", step)
            self._fail(ErrorCategory.AGENT_CRASH, f"the harness's {step} step failed on the host: {exc}")
            self._request_kill()

    async def _drain(self, reader: asyncio.StreamReader, src: HarnessSource) -> None:
        try:
            async for raw in reader:
                self.line(src, raw.decode(errors="replace").rstrip("\r\n"))
        except (ValueError, asyncio.LimitOverrunError) as exc:
            logger.warning("the harness wrote a %s line past the buffer limit: %s", src, exc)
            self._fail(ErrorCategory.AGENT_CRASH, f"the harness wrote a {src} line past the buffer limit: {exc}")
            self._request_kill()

    def _start_watchers(self) -> None:
        """The deadline and the stall watchdog, each started only when a budget asks for one."""
        if (budget_s := self.budgets.turn_timeout_s) is not None:
            self._tasks.append(asyncio.create_task(self._watch_deadline(budget_s)))
        if self._stall_seconds is not None:
            self._tasks.append(asyncio.create_task(self._watch_stall(self._stall_seconds)))

    async def _watch_deadline(self, budget_s: float) -> None:
        """Time the attempt out, unless a kill already runs: that kill keeps the outcome that asked for it."""
        await asyncio.sleep(budget_s)
        if self._killing.is_set():
            return
        self.timed_out = True
        self._writer.emit(DeadlineExpired, budget_s=budget_s, scope="turn")
        await self._kill()

    async def _watch_stall(self, stall_seconds: int) -> None:
        """Fire once the stream has been quiet while a generation is open and no tool is running.

        Every decoded line re-arms it; a long `sleep` inside a tool is the tool's business."""
        while True:
            self._activity.clear()
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._activity.wait(), stall_seconds)
                continue
            if self._open_generations and self._tools_running == 0:
                self.stalled = True
                self._writer.emit(StallDetected, stall_seconds=stall_seconds)
                await self._kill()
                return

    def _poll_stop(self) -> None:
        """Kill on a latched stop, or at once on a cost cap nobody can honour, which latches none."""
        if self.latched_stop is not None:
            return
        if self._monitor.unenforceable:
            if not self._killing.is_set():
                self._monitor.keep_unenforceable()
                self._request_kill()
            return
        stop = self._monitor.should_stop()
        if stop is None:
            return
        self._latch(stop)
        self._request_kill()

    def _latch(self, stop: StopOutcome, *, at: datetime | None = None) -> None:
        """Latch ``stop`` and write its lines, each stamped ``at`` when it is given."""
        self.latched_stop = stop
        self.stopped_the_turn = stop in _BUDGET_STOPS or not self._reducer.turn_ended
        self._writer.emit(StopRequested, at=at, outcome=stop)
        breach = self._monitor.breach
        if stop in _BUDGET_STOPS and breach is not None:
            self._writer.emit(BudgetLatched, at=at, budget=breach.budget, actual=breach.actual, limit=breach.limit)
        info = self._monitor.info
        if stop is Outcome.STOPPED_EARLY and info is not None:
            self._writer.emit(EarlyStopFired, at=at, info=info)

    def _request_kill(self) -> asyncio.Task[None]:
        """Ask for the kill from synchronous code. At most one kill runs per attempt."""
        self._killing.set()
        if self._kill_task is None:
            self._kill_task = asyncio.create_task(self._kill_once())
        return self._kill_task

    async def _kill(self) -> None:
        with contextlib.suppress(asyncio.CancelledError):
            await asyncio.shield(self._request_kill())

    async def _kill_once(self) -> None:
        """The one kill. It never raises: what it could not do, the shutdown tries again."""
        try:
            if self._adapter is not None:
                await self._adapter.close()
            else:
                await self._reap()
        except Exception:
            logger.exception("the kill path failed; the turn still finalizes and the shutdown reaps again")

    async def _reap(self) -> None:
        """Signal the child, reap it, sweep what it left, and write the two lines that say so."""
        proc = self._proc
        if proc is None or not await self._env.is_alive(proc):
            return
        self.interrupt_sent(SIGINT_NAME)
        budgets = self.budgets
        exit_code = await interrupt_then_reap(
            self._env, proc, interrupt_seconds=budgets.interrupt_seconds, reap_seconds=budgets.reap_seconds
        )
        self.reap_done(reap_signal(exit_code), exit_code, await kill_path_sweep(self._env))

    async def _shutdown(self) -> None:
        """Cancel every watcher, await the kill and the adapter's settle, and leave no child behind.

        After one cancel from outside, `until_abandoned` re-raises without awaiting the drive, so
        the kill may still signal the child. The reap waits for that kill, so no child is signalled
        twice. A kill that a line read during the settle requested is awaited too. After the reap,
        the followed files are read one last time, and a kill that a line of that read requested is
        awaited. It never raises.
        """
        await settle_all(self._tasks)
        if self._kill_task is not None:
            await settle(self._kill_task)
        if self._adapter is not None:
            try:
                await self._adapter.settle()
            except Exception:
                logger.exception("the adapter's retire failed; the environment's stop still ends it")
        if self._kill_task is not None:
            await settle(self._kill_task)
        try:
            await self._reap()
        except Exception:
            logger.exception("the last-resort reap failed; the turn still finalizes")
        if self._proc is not None and self._exit_code is None:
            self._exit_code = self._proc.returncode
        await self._read_followed_once()
        if self._kill_task is not None:
            await settle(self._kill_task)

    def _note(self, fact: Fact) -> None:
        """What the runner itself reads off a fact: the stall arming, whether a generation opened, and the
        WARNING for a request the harness retries. The turn end, the session and the error are the reducer's."""
        match fact:
            case GenerationStarted(thread=thread):
                self._open_generations.add(thread)
                self._opened_a_generation = True
            case GenerationEnded(thread=thread):
                self._open_generations.discard(thread)
            case ToolStarted():
                self._tools_running += 1
            case ToolEnded():
                self._tools_running = max(self._tools_running - 1, 0)
            case ProviderRetried(retry=retry):
                status = f", HTTP {retry.http_status}" if retry.http_status is not None else ""
                logger.warning(
                    "the provider failed a request (%s%s) and the harness retries it: %s",
                    retry.code or retry.kind.value,
                    status,
                    truncate_crash_message(retry.message),
                )
            case _:
                return

    def _fail(self, kind: AgentErrorCategory, message: str, *, boundary: FailureBoundary | None = None) -> None:
        """Record the runner's own reading of a failure. The first one recorded stands."""
        if self._runner_kind is None:
            self._runner_kind, self._runner_error, self._runner_boundary = kind, message, boundary

    def _verdict(self) -> tuple[AttemptOutcome, str | None]:
        """How this attempt ended, by the finalize table."""
        if self._monitor.unenforceable:
            self._fail(ErrorCategory.AGENT_CONFIG_ERROR, UNENFORCEABLE_COST_REASON)
            return Outcome.CRASHED, UNENFORCEABLE_COST_REASON
        if self.timed_out:
            return Outcome.TIMEOUT, format_timeout_reason(self.budgets.turn_timeout_s or 0.0)
        if self.latched_stop is not None and self.stopped_the_turn:
            return self.latched_stop, None
        if self.stalled:
            self._fail(ErrorCategory.AGENT_CRASH, _stall_reason(self._stall_seconds))
            return Outcome.CRASHED, _stall_reason(self._stall_seconds)
        if (decoded := self._reducer.harness_error) is not None:
            return Outcome.CRASHED, decoded.message
        if self._runner_kind is not None:
            return Outcome.CRASHED, self._runner_error
        if self._reducer.turn_ended or self._launch is None or self._exit_code == 0:
            return Outcome.COMPLETED, None
        reason = _exit_reason(self._exit_code, self._stderr_tail)
        self._fail(ErrorCategory.AGENT_CRASH, reason)
        return Outcome.CRASHED, reason

    def _finalize(self) -> AttemptResult:
        """Close the attempt: the terminal facts first, then the verdict they may have changed.

        `finish` is told what the stream alone implies, which a replay recomputes the same way; a
        budget that the terminal facts cross then ends the attempt (ADR 0007#budget-stop-ends-attempt).
        The verdict is then re-derived, because a terminal decode that failed is a
        failed turn and the reducer has to close on that rather than on what came before it. Only
        that second verdict reads a clean exit before the turn end as a crash: the
        harnesses that report the end from `finish` have not reported it at the first.
        """
        adapter = self._adapter
        if adapter is not None and adapter.ended:
            self.exited(adapter.exit_code, deliberate=self.deliberate)
        elif adapter is None and self._proc is not None:
            self.exited(self._exit_code, deliberate=self.deliberate)
        now = self._writer.stamp()
        read_from_the_stream, _ = self._verdict()
        told = self._apply_finish(read_from_the_stream)
        late = self._latch_a_closing_budget(now)
        outcome, error = self._verdict()
        if outcome is Outcome.COMPLETED and _truncated(self._reducer, self._launch, self._exit_code):
            self._fail(ErrorCategory.AGENT_CRASH, TRUNCATED_STREAM_REASON)
            outcome, error = Outcome.CRASHED, TRUNCATED_STREAM_REASON
        tool_calls = self._reducer.tool_calls
        decoded = self._reducer.harness_error
        closed: ClosedAttempt | None = None
        try:
            closed = self._reducer.end_turn(
                outcome, error=error, hit_tool_call_cap=self.latched_stop is Outcome.TOOL_CALL_CAP
            )
        except Exception as exc:
            logger.exception("the reducer refused the turn; the attempt is recorded as crashed")
            refusal = f"the reducer refused the turn: {exc}"
            self._fail(ErrorCategory.AGENT_CRASH, refusal)
            outcome, error = Outcome.CRASHED, refusal
        else:
            outcome, error = closed.entry.outcome, closed.error
        ended = AttemptEnded(
            t=now,
            turn=self._writer.turn,
            attempt=self._writer.attempt,
            outcome=outcome,
            tool_calls=tool_calls,
            error=error,
            finish_outcome=told if late else None,
        )
        self._writer.write(ended)
        return AttemptResult(ended, closed, *self._error(decoded))

    def _error(self, decoded: HarnessError | None) -> tuple[AgentErrorCategory | None, FailureBoundary | None]:
        """The category this attempt failed with, and the boundary that goes with it (``None``: the
        category's): ``AGENT_CONFIG_ERROR`` for a cost cap nobody can honour, else a decoder's own
        reading over the runner's. Only the runner's own kind carries the runner's boundary.

        ``decoded`` is read before ``end_turn``: the reducer forgets the open attempt's error at the close.
        """
        if self._monitor.unenforceable:
            return ErrorCategory.AGENT_CONFIG_ERROR, None
        if decoded is not None:
            return decoded.kind, None
        return self._runner_kind, self._runner_boundary

    def _apply_finish(self, outcome: AttemptOutcome) -> AttemptOutcome | None:
        """Fold the facts only the end of the turn carries, on the ``attempt_ended`` stamp; return the
        outcome `finish` was told, also when it raised part-way (``None``: none was told).

        `finish` is told the outcome the reducer would close this turn with, which a replay
        recomputes the same way, so a decoder that branches on it reads one outcome. A budget that
        these facts cross changes the outcome after `finish` (``finish_outcome`` keeps the told one),
        and a truncated turn is live ``COMPLETED``, replay ``CRASHED``: it arises only when `finish`
        emitted no `TurnEnded`, so its other output must not read the outcome.
        """
        told: AttemptOutcome | None = None
        try:
            told = self._reducer.closing_outcome(outcome)
            for fact in self._harness.finish(told):
                self._reducer.apply_closing(fact)
                self._monitor.observe(fact)
                self._note(fact)
        except Exception as exc:
            logger.exception("the harness could not close the turn")
            self._fail(ErrorCategory.AGENT_CRASH, f"the harness could not close the turn: {exc}")
        return told

    def _latch_a_closing_budget(self, now: datetime) -> bool:
        """Latch, with no kill, a budget that the terminal facts crossed, stamped ``now``. ``False``
        when it latched nothing: a stop latched before, or the deadline or an unenforceable cap decides."""
        stop = self._monitor.should_stop()
        decided = self.latched_stop is not None or self.timed_out or self._monitor.unenforceable
        if decided or stop is None or stop not in _BUDGET_STOPS:
            return False
        self._latch(stop, at=now)
        return True


def _truncated(reducer: TurnReducer, launch: Launch, exit_code: int | None) -> bool:
    """The child exited 0 after it wrote something, and neither `decode` nor `finish` ended the turn.

    Read after the terminal facts are folded, although `closing_outcome` describes the read
    before them: the question here is whether the attempt wrote anything, `finish` included.
    An attempt that wrote nothing is the empty-turn rule's.
    """
    return (
        not reducer.turn_ended
        and launch is not None
        and exit_code == 0
        and reducer.closing_outcome(Outcome.COMPLETED) is Outcome.COMPLETED
    )


async def _write_stdin(proc: Process, launch: CliLaunch, writer: LineWriter) -> None:
    """Send the launch's credentials line, never teed, then its prompt, teeing each line first and
    decoding none of it: the bytes are the runner's own, and a decoder that read them would count
    its own prompt (arch#rule-raw-stream-truth)."""
    if proc.stdin is None:
        return
    if launch.credentials is not None:
        proc.stdin.write(credentials_line(launch.credentials))
    payload = launch.stdin or b""
    for text in payload.decode(errors="replace").splitlines():
        if text:
            writer.harness_line("stdin", text)
    proc.stdin.write(payload)
    await proc.stdin.drain()
    proc.stdin.close()


def _stall_reason(stall_seconds: int | None) -> str:
    return f"no output for {stall_seconds}s while a generation was open"


def _exit_reason(exit_code: int | None, stderr_tail: deque[str]) -> str:
    tail = "\n".join(stderr_tail)
    ended = f"exited {exit_code} before the turn ended"
    return f"{ended}\n{tail}" if tail else ended
