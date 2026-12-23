"""`TurnRunner`: the kernel owns the turn, whatever harness produces it (arch#turnrunner-kernel-owns-turn).

One implementation for every harness. It probes the version, opens the stream, builds the
reducer and the monitor on one latched clock, runs each attempt, retries a crash that made no
tool call, and ingests the CLI recorder's log at the end of every attempt. It owns the replicate's
`Follower`, so what a followed file held is not stored again in a later attempt or turn. For an
`AdapterHarness` it owns the replicate's `AdapterSession`, which `close` ends. It writes
through a `StreamSink`, so it names no file (R02), and it never raises for a turn.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import logging
import random
from collections.abc import Callable, Sequence
from datetime import datetime

from coder_eval.env.protocol import Environment
from coder_eval.env.recorder import RecorderLog
from coder_eval.harness.attempt import AttemptResult, RunnerBudgets, TurnAttempt
from coder_eval.harness.base import AdapterHarness, Harness
from coder_eval.harness.follow import Follower
from coder_eval.harness.launch import LaunchSpec
from coder_eval.harness.lines import LatchedClock, LineWriter, StreamSink
from coder_eval.harness.protocol import HarnessVersionError, installed_version
from coder_eval.harness.session import AdapterSession
from coder_eval.kernel.errors import truncate_crash_message
from coder_eval.kernel.monitor import TurnMonitor
from coder_eval.kernel.ports import LiveVerdict
from coder_eval.kernel.reducer import ClosedAttempt, Sink, TurnReducer
from coder_eval.kernel.retry import decide_retry
from coder_eval.kernel.stored_line import json_object
from coder_eval.schema.inputs.harness_contract import HarnessContract
from coder_eval.schema.inputs.limits import DEFAULT_STOP_EARLY_GATE_THRESHOLD, RunLimits
from coder_eval.schema.records.atif import Trajectory
from coder_eval.schema.records.common import (
    UNMEASURED_TEXT,
    AgentErrorCategory,
    Cost,
    ErrorCategory,
    Outcome,
    naive_utc,
    seconds,
)
from coder_eval.schema.records.extension import HarnessRef, Requested, UserStepExtension
from coder_eval.schema.records.stream import AttemptStarted, ProcessExited, StreamOpened


logger = logging.getLogger(__name__)

__all__ = ["AttemptResult", "LatchedClock", "LineWriter", "RunnerBudgets", "StreamSink", "TurnRunner"]

RECORDED_AT_KEY = "recorded_at"
"""Where a recorder entry carries the shim's own clock, which `t` cannot replace (arch#stream-jsonl)."""


class TurnRunner:
    """One replicate's turns. The harness decodes; everything stateful belongs here."""

    def __init__(
        self,
        harness: Harness,
        env: Environment,
        *,
        requested: Requested,
        contract: HarnessContract,
        limits: RunLimits | None,
        armed: Sequence[LiveVerdict],
        stream: StreamSink,
        budgets: RunnerBudgets,
        sinks: Sequence[Sink] = (),
        recorder: RecorderLog | None = None,
        path_prepend: Sequence[str] = (),
        jitter: Callable[[], float] = random.random,  # noqa: S311 — retry jitter is scheduling, not a secret
        gate_threshold: float = DEFAULT_STOP_EARLY_GATE_THRESHOLD,
        retries: bool = True,
        trust_reported_cost: bool = True,
        task_timeout_s: float | None = None,
    ) -> None:
        """``contract`` is the resolved one: in a run, the one the plan recorded
        (ADR 0003#contract-resolved-at-plan). The fold, the watchdog and the stream header read it,
        never the harness class. ``trust_reported_cost`` is ``False`` on a gateway route, whose own
        reported cost is a list-rate guess: the reducer then drops it, a turn never prices ``native``,
        and a ``max_usd`` cap needs the rate card as it does for a harness that reports none.
        ``task_timeout_s`` bounds every attempt from the first `run_turn` on; the build before it
        is outside the deadline. A task deadline ends a turn the way a turn deadline
        does: by the runner's own kill, recorded as ``timeout``."""
        self._harness = harness
        self._trust_reported_cost = trust_reported_cost
        self._task_timeout_s = task_timeout_s
        self._task_deadline: float | None = None
        self._env = env
        self._requested = requested
        self._contract = contract
        self._limits = limits
        self._armed = armed
        self._budgets = budgets
        self._sinks = sinks
        self._recorder = recorder
        self._path_prepend = tuple(path_prepend)
        self._jitter = jitter
        self._gate_threshold = gate_threshold
        self._retries = retries
        self._writer = LineWriter(stream)
        self._follower = Follower(env, self._writer)
        self._session = (
            AdapterSession(env, pinned=harness.pinned, idle=self._writer.outside_line)
            if isinstance(harness, AdapterHarness)
            else None
        )
        self._reducer: TurnReducer | None = None
        self._monitor: TurnMonitor | None = None
        self._version: str | None = None
        self._turns = 0

    async def open(self) -> str | None:
        """Probe the harness, write the header, and build the fold this replicate runs on.

        The version found is recorded either way: the header is written before the range is
        checked, so a refusal still leaves the evidence behind.

        Raises:
            HarnessVersionError: the probed version falls outside the contract's range, the
                contract names a range and the probe read no version, or the SDK whose messages
                the stream stores is not installed.
            RuntimeError: the stream is already open, and a second fold would discard the first.
        """
        if self._reducer is not None:
            raise RuntimeError("open() runs once per replicate: a second call would discard the fold it built")
        self._harness.prepare_decoding(self._requested)
        contract = self._contract
        package, sdk_version = _sdk_header(self._harness, contract)
        self._version = await self._harness.probe(self._env, path_prepend=self._path_prepend)
        self._writer.emit(
            StreamOpened,
            raw_kind=contract.raw_kind,
            harness_kind=self._harness.kind,
            harness_version=self._version,
            sdk_package=package,
            sdk_version=sdk_version,
        )
        self._reducer = TurnReducer(
            harness=HarnessRef(kind=self._harness.kind, version=self._version, contract=contract),
            requested=self._requested,
            basis=contract.timing_basis,
            granularity=contract.usage_granularity,
            clock=self._writer.latch,
            empty_turn_exempt=contract.empty_turn_exempt,
            sinks=self._sinks,
            trust_reported_cost=self._trust_reported_cost,
        )
        self._monitor = TurnMonitor(
            limits=self._limits,
            armed=self._armed,
            reducer=self._reducer,
            reports_cost=contract.reports_cost and self._trust_reported_cost,
            clock=self._writer.latch,
            gate_threshold=self._gate_threshold,
        )
        window = contract.version_range
        if window is None:
            return self._version
        written_against = f"the range this decoder was written against ({window})"
        if self._version is None:
            raise HarnessVersionError(
                f"harness {self._harness.kind!r} did not report its version, so {written_against} cannot be "
                + "checked: the CLI or SDK is missing from this environment, its version command failed, "
                + "or it timed out"
            )
        if not window.contains(self._version):
            raise HarnessVersionError(
                f"harness {self._harness.kind!r} reports version {self._version!r}, which is outside {written_against}"
            )
        return self._version

    async def run_turn(self, spec: LaunchSpec, *, user: UserStepExtension | None = None) -> AttemptResult:
        """Run one turn, retrying a crash the retry table admits. It never raises for a turn.

        ``retries=False`` runs exactly one attempt, whatever the table would allow. The limits'
        ``max_turn_retries`` lowers the table's count. ``user`` is what a dialog driver knows
        about the utterance that opened this turn; the reducer stamps
        the attempt number onto it, so every retry files it again. A backoff that is
        not shorter than what the task deadline leaves is never slept: the crash is final.
        Each crashed attempt logs one WARNING that names its kind, its error and what happens next;
        a turn that did not crash logs one INFO line with its tokens, cost and reply.
        """
        if self._task_deadline is None and self._task_timeout_s is not None:
            self._task_deadline = asyncio.get_running_loop().time() + self._task_timeout_s
        turn = self._turns + 1
        retries_made = 0
        reason: str | None = None
        delay: float | None = None
        while True:
            number = retries_made + 1
            attempt = await self._attempt(turn, number, spec, reason=reason, delay=delay, user=user)
            if attempt.line.outcome is not Outcome.CRASHED:
                if attempt.closed is not None:
                    _log_turn(turn, attempt.closed, self.session)
                self._turns = turn
                return attempt
            kind = attempt.error_kind or ErrorCategory.AGENT_CRASH
            if not self._retries:
                _log_crash(turn, number, kind, attempt, "final: this turn runs once")
                self._turns = turn
                return attempt
            decision = decide_retry(
                kind,
                tool_calls=attempt.line.tool_calls or 0,
                retries_made=retries_made,
                jitter_fraction=self._jitter(),
                cap=self._limits.max_turn_retries if self._limits is not None else None,
            )
            if not decision.retry or decision.delay_s is None:
                _log_crash(turn, number, kind, attempt, f"final: {decision.reason}")
                self._turns = turn
                return attempt
            if (left := self._task_time_left()) is not None and decision.delay_s >= left:
                verdict = f"final: the backoff of {decision.delay_s:.1f}s crosses the task deadline"
                _log_crash(turn, number, kind, attempt, verdict)
                self._turns = turn
                return attempt
            verdict = f"{decision.reason}; the next attempt starts in {decision.delay_s:.1f}s"
            _log_crash(turn, number, kind, attempt, verdict)
            await asyncio.sleep(decision.delay_s)
            reason, delay = decision.reason, decision.delay_s
            retries_made += 1

    async def single(self, spec: LaunchSpec) -> tuple[AttemptResult, Trajectory]:
        """Open, run the one turn ``spec`` launches, and return it with the trajectory the turn folded.

        It never raises for a turn, and it closes the runner however it ends.

        Raises:
            HarnessVersionError: from `open()`.
            RuntimeError: the runner was already opened.
        """
        try:
            await self.open()
            attempt = await self.run_turn(spec)
        finally:
            await self.close()
        return attempt, self.reducer.snapshot()

    async def close(self) -> None:
        """End the replicate's adapter, and write its ``process_exited`` at turn 0. Idempotent.

        A no-op for a harness that runs no adapter, and for one whose adapter never started.
        """
        if self._session is None:
            return
        ended = await self._session.close()
        if ended is not None:
            self._writer.close_attempt()
            self._writer.emit(ProcessExited, exit_code=ended.exit_code, deliberate=ended.deliberate)

    @property
    def reducer(self) -> TurnReducer:
        """The fold this replicate's trajectory is built by.

        Raises:
            RuntimeError: `open()` has not run, so there is no fold yet.
        """
        if self._reducer is None:
            raise RuntimeError("open() builds the reducer: it needs the probed version and the contract")
        return self._reducer

    @property
    def monitor(self) -> TurnMonitor:
        """The caps and budgets this replicate runs under.

        Raises:
            RuntimeError: `open()` has not run, so there is no monitor yet.
        """
        if self._monitor is None:
            raise RuntimeError("open() builds the monitor: it needs the contract and the reducer")
        return self._monitor

    @property
    def kind(self) -> str:
        """Which harness this runner drives."""
        return self._harness.kind

    @property
    def contract(self) -> HarnessContract:
        """The contract this replicate runs under: the resolved one, in a run the plan's copy."""
        return self._contract

    @property
    def session(self) -> str | None:
        """The harness's own conversation id, as the last `SessionId` fact named it."""
        return self._reducer.session_id if self._reducer is not None else None

    @property
    def turns(self) -> int:
        """Turns this runner has finished."""
        return self._turns

    @property
    def version(self) -> str | None:
        """The harness version the probe found, or ``None`` when there was nothing to probe."""
        return self._version

    async def _attempt(
        self,
        turn: int,
        number: int,
        spec: LaunchSpec,
        *,
        reason: str | None,
        delay: float | None,
        user: UserStepExtension | None = None,
    ) -> AttemptResult:
        self._writer.open_attempt(turn, number)
        self._writer.emit(AttemptStarted, reason=reason, delay_s=delay)
        self.reducer.begin_turn(turn, number, spec.prompt, user=user)
        self.monitor.begin_attempt()
        attempt = TurnAttempt(
            self._harness,
            self._env,
            reducer=self.reducer,
            monitor=self.monitor,
            writer=self._writer,
            follower=self._follower,
            budgets_now=self._budgets_now,
            stall_seconds=self._contract.stall_seconds,
            session=self._session,
            task_time_left=self._task_time_left,
        )
        tag = spec.cost_tag
        spec = dataclasses.replace(
            spec, attempt=number, cost_tag=dataclasses.replace(tag, turn=turn, attempt=number) if tag else None
        )
        try:
            result = await attempt.run(spec)
        finally:
            self.monitor.end_attempt()
            await self._ingest_recorder()
        self._writer.close_attempt()
        return result

    def _task_time_left(self) -> float | None:
        """Seconds until the task deadline, never below 0, or ``None`` with no task deadline."""
        if self._task_deadline is None:
            return None
        return max(0.0, self._task_deadline - asyncio.get_running_loop().time())

    def _budgets_now(self) -> RunnerBudgets:
        """This attempt's budgets: the turn deadline, cut to what the task deadline leaves."""
        left = self._task_time_left()
        if left is None:
            return self._budgets
        turn = self._budgets.turn_timeout_s
        return dataclasses.replace(self._budgets, turn_timeout_s=left if turn is None else min(turn, left))

    async def _ingest_recorder(self) -> None:
        """Append what the CLI recorder shim logged during this attempt, as `recorder` lines.

        `RecorderLog` writes the markers of a failed read and of its recovery among them."""
        if self._recorder is None:
            return
        for text in await self._recorder.new_lines():
            self._writer.harness_line("recorder", text, recorded_at=_recorded_at(text))


def _sdk_header(harness: Harness, contract: HarnessContract) -> tuple[str | None, str | None]:
    """The package and version an ``sdk_message`` header names, resolved before the header.

    This one refusal precedes the line it would have been recorded on: `StreamOpened` refuses an
    ``sdk_message`` header that names no version, so there is no header to keep the evidence in
    and the missing package is the whole story.

    Raises:
        HarnessVersionError: the contract names a package this environment has not installed.
    """
    package = contract.sdk_package
    if package is None:
        return None, None
    version = installed_version(package)
    if version is None:
        raise HarnessVersionError(
            f"harness {harness.kind!r} records {package!r} messages and that distribution is not "
            + "installed, so the stream header cannot name the version a replay needs"
        )
    return package, version


def _recorded_at(text: str) -> datetime | None:
    """The shim's own stamp on one recorder entry, or ``None`` when the line does not carry one.

    Naive UTC, like every other stamp a record carries. The shim writes ``…Z`` and
    `datetime.fromisoformat` reads that as AWARE, so a line kept as parsed carried two stamps
    `timing.elapsed_ms` refuses to compare.
    """
    entry = json_object(text)
    if entry is None:
        return None
    with contextlib.suppress(ValueError, TypeError, KeyError, OverflowError):
        return naive_utc(datetime.fromisoformat(str(entry[RECORDED_AT_KEY])))
    return None


def _log_crash(turn: int, number: int, kind: AgentErrorCategory, attempt: AttemptResult, verdict: str) -> None:
    message = truncate_crash_message(attempt.line.error or "no error text")
    request_id = attempt.closed.error_request_id if attempt.closed is not None else None
    request = f" (request {request_id})" if request_id else ""
    logger.warning("turn %d attempt %d crashed (%s): %s%s; %s", turn, number, kind.value, message, request, verdict)


def _log_turn(turn: int, closed: ClosedAttempt, session: str | None) -> None:
    """The turn's outcome, time, tokens, cost, reply length and session."""
    entry = closed.entry
    usage = entry.usage
    took = f"{took_s:.1f}s" if (took_s := seconds(entry.duration_ms)) is not None else f"{UNMEASURED_TEXT} time"
    logger.info(
        "turn %d ended %s in %s: %s in / %s out tokens, %s, reply %d chars, session %s",
        turn,
        entry.outcome.value.lower(),
        took,
        _count(usage.prompt_total()),
        _count(usage.output),
        _cost(entry.cost),
        len(entry.final_reply or ""),
        session[:8] if session else "none",
    )


def _count(value: int | None) -> str:
    return f"{value:,}" if value is not None else UNMEASURED_TEXT


def _cost(cost: Cost | None) -> str:
    if cost is None or cost.usd is None:
        return UNMEASURED_TEXT
    return f"${cost.usd:.4f}" if cost.complete else f"≥${cost.usd:.4f}"
