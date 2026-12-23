"""The session arm: the replicate's adapter, one attempt's turn on it, and the stop (arch#turnrunner-kernel-owns-turn).

`AdapterSession` is the replicate's adapter: started lazily by an attempt that finds none fit,
outside its turn budget, shut down by the runner. `AdapterCloser` is one attempt's request, stop
and retire; `AdapterTurn` is what a harness's `during` and `after` get.

Rationale: docs/adr/0021-the-session-adapter.md#stop-line-failure-retires
Rationale: docs/adr/0010-the-environments.md#one-spared-process-named
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import uuid
from collections.abc import Awaitable, Callable, Mapping
from pathlib import Path
from typing import Any, Protocol

from coder_eval.env.protocol import PIPE, EnvError, Environment
from coder_eval.harness.adapter_process import (
    AdapterError,
    AdapterProcess,
    Ended,
    LineSink,
    TurnEnd,
    request_line,
)
from coder_eval.harness.kill import SIGKILL_NAME, KillHooks, kill_path_sweep
from coder_eval.harness.launch import AdapterLaunch, LaunchSpec, credentials_payload, overlay
from coder_eval.kernel.cancel import finished
from coder_eval.schema.inputs.credentials import is_credential_name
from coder_eval.schema.records.common import AgentErrorCategory, ErrorCategory
from coder_eval_adapter.base import CLOSE, INITIALIZED, STOP, TURN


logger = logging.getLogger(__name__)

START_LIMIT_SECONDS = 60.0
"""How long one adapter start may take, from the process that the environment returned to its
``initialized`` line. The environment's start of that process has the environment's own bound
(ADR 0010#exec-pid-from-wrapper-line)."""

SHUTDOWN_SECONDS = 5.0
"""How long `AdapterSession.close` waits for the exit after ``shutdown``, and again after the kill."""

START_TRIES = 2
"""A failed start is tried once more; after that the replicate's failure is latched
(ADR 0021#stop-line-failure-retires)."""

STOP_SIGNAL = "stop"
"""What `interrupt_sent` and a kept adapter's `reap_done` carry: a ``stop`` line, never a POSIX signal."""


class AdapterStartError(AdapterError):
    """No adapter could be started; ``kind`` is the category every attempt that needs one fails with."""

    def __init__(self, message: str, kind: AgentErrorCategory = ErrorCategory.AGENT_CRASH) -> None:
        super().__init__(message)
        self.kind: AgentErrorCategory = kind


class AdapterHooks(KillHooks, Protocol):
    """What the session tells the attempt it serves, beside the kill lines."""

    def exited(self, exit_code: int | None, *, deliberate: bool) -> None:
        """An adapter whose start this record names has ended."""
        ...


def credential_values(launch: AdapterLaunch, spec: LaunchSpec) -> dict[str, str]:
    """What the credentials message carries: each credential-named overlay entry the attempt does
    not withhold, the agent's model credential (`LaunchSpec.credentials`) and the values only the
    adapter uses."""
    values = {
        name: value for name, value in launch.env.items() if is_credential_name(name) and name not in spec.withheld
    }
    return {**values, **spec.credentials, **launch.credentials}


def credentials_message(launch: AdapterLaunch, spec: LaunchSpec, pinned: Mapping[str, str]) -> dict[str, Any]:
    """The first request: the `credential_values` and the pinned distribution names."""
    return {**credentials_payload(credential_values(launch, spec)), "pinned": list(pinned)}


def _changed_names(sent: Mapping[str, str], values: Mapping[str, str]) -> list[str]:
    """The credential names whose value differs between ``sent`` and ``values``, an added or removed one included."""
    return sorted(name for name in sent.keys() | values.keys() if sent.get(name) != values.get(name))


def turn_request(
    launch: AdapterLaunch,
    spec: LaunchSpec,
    *,
    turn: int,
    attempt: int,
    nonce: str,
    turn_timeout_s: float | None,
    interrupt_seconds: float,
) -> dict[str, Any]:
    """One turn's request. It names each credential of the overlay and the agent's model credential,
    and carries none of their values."""
    credential = {name for name in launch.env if is_credential_name(name)} | set(spec.credentials)
    return {
        "type": TURN,
        "turn": turn,
        "attempt": attempt,
        "nonce": nonce,
        "turn_timeout_s": turn_timeout_s,
        "interrupt_seconds": interrupt_seconds,
        "prompt": spec.prompt,
        "path_prepend": list(spec.path_prepend),
        "withheld": list(spec.withheld),
        "launch_env": {name: value for name, value in launch.env.items() if name not in credential},
        "credential_env": sorted(credential - set(spec.withheld)),
        "tools": [
            {"name": tool.spec.name, "description": tool.spec.description, "input_schema": dict(tool.spec.input_schema)}
            for tool in spec.in_process_tools
        ],
        "methods": dict(launch.methods),
        "request": dict(launch.request),
    }


def pinned_problem(versions: Mapping[str, Any], pinned: Mapping[str, str]) -> str | None:
    """Why the adapter's distributions refuse the session, or ``None`` when each is at its pin."""
    for name, pin in pinned.items():
        found = versions.get(name)
        if found != pin:
            installed = "is not installed" if found is None else f"is {found}"
            return f"the adapter's {name} {installed}, and this harness is pinned to {pin}"
    return None


class AdapterSession:
    """The replicate's adapter: started by an attempt that finds none fit, closed by the runner.

    A retire starts nothing, so no start runs while a grade between turns sweeps the environment.
    A failed start is tried once more (`START_TRIES`); after that, or at once for a pinned
    distribution that differs, the failure is latched and every later `ensure` raises it. The live
    adapter is the environment's spared process. An attempt whose `credential_values` differ from
    the ones the live adapter got retires it, because the adapter reads them only at its start. The
    sent values stay in memory only, and the log names only the credentials that changed.
    """

    def __init__(self, env: Environment, *, pinned: Mapping[str, str], idle: LineSink) -> None:
        self._env = env
        self._pinned = pinned
        self._idle = idle
        self._live: AdapterProcess | None = None
        self._latched: AdapterStartError | None = None
        self._sent: Mapping[str, str] = {}
        self._closed = False

    async def ensure(
        self, launch: AdapterLaunch, spec: LaunchSpec, hooks: AdapterHooks, *, time_left: Callable[[], float | None]
    ) -> AdapterProcess | None:
        """The adapter for this attempt, started when none is fit or its credentials differ, and
        named by ``hooks.spawned`` once.

        A start waits at most ``time_left()``, the task time left (``None`` is no deadline); ``None``
        when that ran out first, which cancels the start and latches nothing.

        Raises:
            AdapterStartError: no adapter could be started, now or earlier in the replicate.
        """
        if self._latched is not None:
            raise self._latched
        stale = self._live
        if stale is not None and not stale.fit:
            await self._replaced(stale, hooks)
        elif stale is not None and (changed := _changed_names(self._sent, credential_values(launch, spec))):
            logger.info("the credentials %s changed; the adapter is retired and another starts", ", ".join(changed))
            await self._replaced(stale, hooks)
        process = self._live or await self._started(launch, spec, time_left())
        if process is None:
            return None
        if not process.announced:
            process.announced = True
            hooks.spawned(process.pid)
        return process

    async def retire(self, process: AdapterProcess, *, reap_seconds: float = SHUTDOWN_SECONDS) -> Ended:
        """Kill ``process``'s group and sweep the environment; the next `ensure` starts another.

        Idempotent per process.
        """
        if process.retiring is None:
            process.retiring = asyncio.ensure_future(self._retire(process, reap_seconds))
        return await asyncio.shield(process.retiring)

    async def close(self) -> Ended | None:
        """Shut the adapter down: ``shutdown``, then the kill past `SHUTDOWN_SECONDS`. Idempotent.

        ``None`` when no adapter that a ``process_spawned`` named was left to end.
        """
        if self._closed:
            return None
        self._closed = True
        process, self._live = self._live, None
        if process is None:
            return None
        alive = process.alive
        if alive:
            await process.shutdown(SHUTDOWN_SECONDS)
        self._env.spare(None)
        if not process.announced or process.reported:
            return None
        process.reported = True
        return Ended(process.exit_code, deliberate=alive)

    async def _replaced(self, stale: AdapterProcess, hooks: AdapterHooks) -> None:
        """Retire ``stale``, and tell ``hooks`` it ended when a start this record names was not reported yet."""
        ended = await self.retire(stale)
        if stale.announced and not stale.reported:
            stale.reported = True
            hooks.exited(ended.exit_code, deliberate=ended.deliberate)

    async def _started(self, launch: AdapterLaunch, spec: LaunchSpec, left: float | None) -> AdapterProcess | None:
        """A new start, for at most ``left``; ``None`` when that ran out, which cancels the start and kills it."""
        if left is not None and left <= 0:
            return None
        try:
            return await asyncio.wait_for(self._start(launch, spec), left)
        except TimeoutError:
            logger.warning("the task deadline came during the adapter's start; the start is cancelled")
            return None

    async def _retire(self, process: AdapterProcess, reap_seconds: float) -> Ended:
        killed = process.alive
        await process.kill(reap_seconds)
        if self._live is process:
            self._live = None
            self._env.spare(None)
        swept = await kill_path_sweep(self._env)
        return Ended(process.exit_code, deliberate=killed, swept=swept)

    async def _start(self, launch: AdapterLaunch, spec: LaunchSpec) -> AdapterProcess:
        why = "the adapter was not started"
        for tried in range(1, START_TRIES + 1):
            try:
                process = await self._start_once(launch, spec)
            except AdapterStartError as refused:
                self._latched = refused
                raise
            except (AdapterError, EnvError, OSError, ValueError) as error:
                why = str(error)
            else:
                self._live = process
                return process
            logger.warning("the adapter did not start (try %d of %d): %s", tried, START_TRIES, why)
        self._latched = AdapterStartError(why)
        raise self._latched

    async def _start_once(self, launch: AdapterLaunch, spec: LaunchSpec) -> AdapterProcess:
        """Spawn, wait for ``ready``, send the credentials, check ``initialized``, spare it.

        The three steps after the spawn run within `START_LIMIT_SECONDS`; the spawn is not in that limit.
        """
        runtime = self._env.adapter_runtime
        proc = await self._env.exec_stream(
            [runtime.python, "-I", runtime.launcher, runtime.module, "--kit", runtime.site_packages],
            cwd=spec.workspace_cwd,
            env=overlay(spec, {}),
            stdin=PIPE,
            as_agent=True,
        )
        process = AdapterProcess(self._env, proc, self._idle)
        try:
            try:
                versions = await asyncio.wait_for(self._initialized(process, launch, spec), START_LIMIT_SECONDS)
            except TimeoutError:
                raise AdapterError(f"no {INITIALIZED} line within {START_LIMIT_SECONDS:.0f}s") from None
            if (problem := pinned_problem(versions, self._pinned)) is not None:
                raise AdapterStartError(problem, ErrorCategory.AGENT_CONFIG_ERROR)
            self._sent = credential_values(launch, spec)
            self._env.spare(proc)
        except BaseException:
            await finished(process.kill(SHUTDOWN_SECONDS))
            raise
        return process

    async def _initialized(self, process: AdapterProcess, launch: AdapterLaunch, spec: LaunchSpec) -> Mapping[str, Any]:
        """Wait for ``ready``, send the credentials, and return the versions of ``initialized``."""
        await self._awaited(process.ready, process, before_ready=True)
        await process.send(credentials_message(launch, spec, self._pinned))
        return await self._awaited(process.initialized, process, before_ready=False)

    async def _awaited(
        self, line: asyncio.Future[Mapping[str, Any]], process: AdapterProcess, *, before_ready: bool
    ) -> Mapping[str, Any]:
        """One start line, or an error that says why it did not come and, before ``ready``, where the files are."""
        try:
            return await line
        except AdapterError as error:
            hint = self._unread_hint(process) if before_ready else ""
            raise AdapterError(f"{error}{hint}") from error

    def _unread_hint(self, process: AdapterProcess) -> str:
        files = self._env.spec.adapter
        if process.alive or files is None or self._env.capabilities.isolation != "container":
            return ""
        shared = ", ".join(str(Path(path).absolute()) for path in (files.package_dir, files.module_file))
        return f"\n(can the docker daemon read {shared}? the adapter runs those host files)"


class AdapterCloser:
    """One attempt's turn on the adapter: its request, its end, and the attempt's stop and retire.

    `close` is the attempt's kill: the ``stop`` line and a clean ``turn_end``, both within
    ``interrupt_seconds``, keep the adapter (a sweep that spares it, then ``reap_done`` with the
    vendor child's exit code); otherwise `retire`. ``ended`` says the adapter ended in this attempt.
    """

    def __init__(
        self, session: AdapterSession, process: AdapterProcess, *, env: Environment, hooks: AdapterHooks
    ) -> None:
        self._session = session
        self._process = process
        self._env = env
        self._hooks = hooks
        self._sent: asyncio.Future[TurnEnd] | None = None
        self._ids = (0, 0)
        self._interrupt_seconds = 0.0
        self._reap_seconds = 0.0
        self._closed = False
        self._retired: asyncio.Future[None] | None = None
        self.ended = False
        self.exit_code: int | None = None

    @property
    def sent(self) -> bool:
        """Whether the turn request was handed to the adapter."""
        return self._sent is not None

    @property
    def end(self) -> TurnEnd | None:
        """The turn's checked ``turn_end``, once it came with its end mark."""
        sent = self._sent
        if sent is None or not sent.done() or sent.cancelled() or sent.exception() is not None:
            return None
        return sent.result()

    async def start(
        self,
        launch: AdapterLaunch,
        spec: LaunchSpec,
        *,
        turn: int,
        attempt: int,
        turn_timeout_s: float | None,
        interrupt_seconds: float,
        reap_seconds: float,
        stopped: Callable[[], bool],
    ) -> AdapterTurn:
        """Send the turn request, and return what `during` and `after` get.

        Raises:
            AdapterError: the adapter could not read the request.
            TypeError, ValueError: the request cannot be serialised; nothing was sent.
        """
        nonce = uuid.uuid4().hex
        request = request_line(
            turn_request(
                launch,
                spec,
                turn=turn,
                attempt=attempt,
                nonce=nonce,
                turn_timeout_s=turn_timeout_s,
                interrupt_seconds=interrupt_seconds,
            )
        )
        self._ids = (turn, attempt)
        self._interrupt_seconds, self._reap_seconds = interrupt_seconds, reap_seconds
        sink = self._hooks.line
        self._sent = self._process.begin(
            turn=turn, attempt=attempt, nonce=nonce, sink=sink, tools=spec.in_process_tools
        )
        await self._process.send(request)
        return AdapterTurn(
            environment=self._env,
            spec=spec,
            turn_timeout_s=turn_timeout_s,
            stopped=stopped,
            line=sink,
            close=self.send_close,
        )

    async def wait(self) -> None:
        """Until the turn ended, or failed. It never raises, and a cancel leaves the turn in flight."""
        if self._sent is not None:
            await asyncio.wait({self._sent})

    def finish(self) -> None:
        """Later lines are stored at turn 0."""
        if self._sent is not None:
            self._process.finish(self._sent)

    def failure(self, *, stopping: bool) -> str | None:
        """Why the turn fails the attempt: ``None`` for a clean ``turn_end``, or for a kill that got none."""
        end = self.end
        if end is not None:
            return None if end.clean else (end.error or f"the turn ended {end.result} in the adapter")
        sent = self._sent
        if stopping or sent is None:
            return None
        if sent.done() and not sent.cancelled() and (error := sent.exception()) is not None:
            return str(error)
        return "the adapter did not end the turn"

    async def send_close(self) -> None:
        """Ask the adapter to close the turn's client: the harness's own decision, not the runner's stop."""
        if self._sent is None or self._sent.done():
            return
        turn, attempt = self._ids
        try:
            await self._process.send({"type": CLOSE, "turn": turn, "attempt": attempt})
        except AdapterError:
            logger.debug("the adapter ended before the close of turn %d", turn)

    async def close(self) -> None:
        """The attempt's kill: the ``stop`` line, then keep the adapter or retire it. A no-op once the turn ended."""
        sent = self._sent
        if self._closed or sent is None or sent.done():
            return
        self._closed = True
        self._hooks.interrupt_sent(STOP_SIGNAL)
        turn, attempt = self._ids
        with contextlib.suppress(TimeoutError):
            async with asyncio.timeout(self._interrupt_seconds):
                try:
                    await self._process.send({"type": STOP, "turn": turn, "attempt": attempt})
                except AdapterError:
                    logger.debug("the adapter ended before the stop of turn %d", turn)
                await asyncio.wait({sent})
        end = self.end
        if end is not None and end.clean and self._process.fit:
            self._hooks.reap_done(STOP_SIGNAL, end.child_exit, await kill_path_sweep(self._env))
            return
        await self.retire()

    async def retire(self) -> None:
        """Retire the adapter: its group killed and the environment swept. Idempotent."""
        if self._retired is None:
            self._retired = asyncio.ensure_future(self._retire_once())
        await asyncio.shield(self._retired)

    async def settle(self) -> None:
        """Retire an adapter whose turn is still in flight, which a drive cancelled from outside leaves."""
        if self._sent is not None and not self._sent.done():
            await self.retire()
        self.finish()

    async def _retire_once(self) -> None:
        ended = await self._session.retire(self._process, reap_seconds=self._reap_seconds)
        self.exit_code = ended.exit_code
        if not self._process.reported:
            self._process.reported = True
            self.ended = True
        if ended.deliberate:
            self._hooks.reap_done(SIGKILL_NAME, ended.exit_code, ended.swept)


class AdapterTurn:
    """What `AdapterHarness.during` and `after` get: the turn's environment, spec and budget, and two acts.

    `notify` stores one notification as a ``stdout`` line through ``line`` and decodes it, as the
    adapter's own do; `close` asks the adapter to close the turn's vendor client. ``stopped`` says
    the runner asked for the turn to end.
    """

    def __init__(
        self,
        *,
        environment: Environment,
        spec: LaunchSpec,
        turn_timeout_s: float | None,
        stopped: Callable[[], bool],
        line: LineSink,
        close: Callable[[], Awaitable[None]],
    ) -> None:
        self.environment = environment
        self.spec = spec
        self.turn_timeout_s = turn_timeout_s
        self._stopped = stopped
        self._line = line
        self._close = close

    @property
    def stopped(self) -> bool:
        return self._stopped()

    def notify(self, payload: Mapping[str, Any]) -> None:
        self._line("stdout", json.dumps(payload))

    async def close(self) -> None:
        await self._close()
