"""One adapter process: its pipes, its control lines and the turn in flight (arch#turnrunner-kernel-owns-turn).

`AdapterProcess` reads the adapter's stdout and stderr, checks every control line against the
turn in flight, relays tool calls, and ends a turn only when both its ``turn_end`` and its stderr
end mark came. It stores every other line through the sink of the turn in flight, or the
turn-0 sink outside one. The protocol's names come from `coder_eval_adapter.base`.

Rationale: docs/adr/0021-the-session-adapter.md#protocol-host-checks-control-lines
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from collections import deque
from collections.abc import Callable, Coroutine, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, get_args

from coder_eval.env.protocol import EnvError, Environment, Process
from coder_eval.harness.kill import DRAIN_SECONDS, STDERR_TAIL_LINES
from coder_eval.harness.protocol import InProcessTool
from coder_eval.kernel.errors import cut_head
from coder_eval.kernel.stored_line import json_object
from coder_eval.schema.records.stream import HarnessSource
from coder_eval_adapter.base import (
    CLEAN_RESULTS,
    CONTROL_PREFIX,
    END_MARK_PREFIX,
    INITIALIZED,
    READY,
    SHUTDOWN,
    STDIN_LINE,
    TOOL_CALL,
    TOOL_RESULT,
    TURN_END,
    TurnResult,
)


logger = logging.getLogger(__name__)

END_MARK_SECONDS = 2.0
"""How long a ``turn_end`` waits for the stderr end mark of its turn."""

CONTROL_TEXT_CHARS = 200
"""How much of a malformed control line its protocol error quotes."""

_RESULTS: Mapping[object, TurnResult] = {result: result for result in get_args(TurnResult.__value__)}

type LineSink = Callable[[HarnessSource, str], None]
"""Where one raw adapter line is stored: the attempt's `line` in a turn, the runner's turn-0 sink outside one."""


class AdapterError(Exception):
    """The adapter broke the protocol, or ended, so it cannot serve the turn."""


@dataclass(frozen=True, slots=True)
class TurnEnd:
    """A checked ``turn_end``: the result, its error, and the exit code of a vendor child the adapter reaped.

    After a clean one, ``child_exit`` is the attempt's exit code, so a binary that exited 1 crashes
    the attempt."""

    result: TurnResult
    error: str | None
    child_exit: int | None

    @property
    def clean(self) -> bool:
        return self.result in CLEAN_RESULTS


@dataclass(frozen=True, slots=True)
class Ended:
    """How an adapter ended: its exit code, whether the runner ended it, and what the sweep after it killed."""

    exit_code: int | None
    deliberate: bool
    swept: int = 0


@dataclass(slots=True)
class _InFlight:
    turn: int
    attempt: int
    nonce: str
    sink: LineSink
    tools: Mapping[str, InProcessTool]
    ended: asyncio.Future[TurnEnd]
    end: TurnEnd | None = None
    marked: bool = False
    waiting: asyncio.Task[None] | None = None
    relays: set[asyncio.Task[None]] = field(default_factory=set)


def _future() -> asyncio.Future[Any]:
    """A future whose failure counts as seen, so one nobody awaits any more logs nothing at collection."""
    future: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
    future.add_done_callback(retrieved)
    return future


def retrieved(future: asyncio.Future[Any]) -> None:
    """Mark a done future's failure as seen, so asyncio logs nothing for it."""
    if not future.cancelled():
        future.exception()


class AdapterProcess:
    """One adapter process: its pipes, its start lines, and the turn in flight.

    A malformed control line, an unknown control method, a ``turn_end`` for another request, a line
    past the buffer limit or a missing end mark breaks it, which fails whatever waits on it. At its
    exit it kills its group, drains its pipes for `DRAIN_SECONDS` and fails what still waits.
    """

    def __init__(self, env: Environment, proc: Process, idle: LineSink) -> None:
        self.proc = proc
        self.ready: asyncio.Future[Mapping[str, Any]] = _future()
        self.initialized: asyncio.Future[Mapping[str, Any]] = _future()
        self.exited: asyncio.Future[int | None] = _future()
        self.broken: str | None = None
        self.announced = False
        self.reported = False
        self.retiring: asyncio.Future[Ended] | None = None
        self.stderr_tail: deque[str] = deque(maxlen=STDERR_TAIL_LINES)
        self._env = env
        self._idle = idle
        self._turn: _InFlight | None = None
        self._writing = asyncio.Lock()
        self._tasks: set[asyncio.Task[None]] = set()
        self._handlers: Mapping[str, Callable[[Mapping[str, Any]], None]] = {
            READY: self._on_ready,
            INITIALIZED: self._on_initialized,
            STDIN_LINE: self._on_stdin,
            TOOL_CALL: self._on_tool_call,
            TURN_END: self._on_turn_end,
        }
        self._pumps = (
            asyncio.create_task(self._pump(proc.stdout, "stdout")),
            asyncio.create_task(self._pump(proc.stderr, "stderr")),
        )
        self._watch = asyncio.create_task(self._watch_exit())

    @property
    def pid(self) -> int | None:
        """The pid inside the environment."""
        return self.proc.inner_pid

    @property
    def alive(self) -> bool:
        return not self.exited.done()

    @property
    def fit(self) -> bool:
        """Whether it may serve a turn: alive, and the protocol unbroken."""
        return self.broken is None and self.alive

    @property
    def exit_code(self) -> int | None:
        return self.exited.result() if self.exited.done() else None

    def exit_text(self) -> str:
        """What its exit says, with the last stderr lines."""
        tail = "\n".join(self.stderr_tail)
        ended = f"the adapter exited {self.exit_code}"
        return f"{ended}\n{tail}" if tail else ended

    async def send(self, message: Mapping[str, Any] | bytes) -> None:
        """Write one request line: a message, or the bytes `request_line` made of one.

        Raises:
            AdapterError: the adapter has exited, or its stdin is closed.
            TypeError, ValueError: the message cannot be serialised (`request_line`).
        """
        data = message if isinstance(message, bytes) else request_line(message)
        stdin = self.proc.stdin
        if stdin is None or not self.alive:
            raise AdapterError("the adapter has exited, so it reads no request")
        async with self._writing:
            try:
                stdin.write(data)
                await stdin.drain()
            except OSError as error:
                raise AdapterError(f"the adapter's stdin is closed: {error}") from error

    def begin(
        self, *, turn: int, attempt: int, nonce: str, sink: LineSink, tools: Sequence[InProcessTool]
    ) -> asyncio.Future[TurnEnd]:
        """Route the adapter's lines to ``sink`` and expect this request's ``turn_end``."""
        ended: asyncio.Future[TurnEnd] = _future()
        self._turn = _InFlight(turn, attempt, nonce, sink, {tool.spec.name: tool for tool in tools}, ended)
        if not self.fit:
            ended.set_exception(AdapterError(self.broken or self.exit_text()))
        return ended

    def finish(self, ended: asyncio.Future[TurnEnd]) -> None:
        """The turn of ``ended`` is over: a later line is stored at turn 0, and its tool handlers are cancelled."""
        turn = self._turn
        if turn is None or turn.ended is not ended:
            return
        self._turn = None
        if turn.waiting is not None:
            turn.waiting.cancel()
        for relay in turn.relays:
            relay.cancel()

    async def kill(self, wait_s: float) -> None:
        """Kill its group, and wait up to ``wait_s`` for the exit."""
        if not self.alive:
            return
        try:
            await self._env.kill(self.proc)
        except EnvError:
            logger.warning("the adapter's group could not be signalled; the sweep and the stop end it")
        await asyncio.wait({self.exited}, timeout=wait_s)

    async def shutdown(self, wait_s: float) -> None:
        """Ask it to exit, and kill its group when it has not within ``wait_s``, the write included."""
        with contextlib.suppress(TimeoutError):
            async with asyncio.timeout(wait_s):
                try:
                    await self.send({"type": SHUTDOWN})
                except AdapterError:
                    logger.debug("the adapter took no shutdown line; it is killed")
                await asyncio.wait({self.exited})
        await self.kill(wait_s)

    async def _pump(self, reader: asyncio.StreamReader, src: HarnessSource) -> None:
        try:
            async for raw in reader:
                self._take(src, raw.decode(errors="replace").rstrip("\r\n"))
        except (ValueError, asyncio.LimitOverrunError) as error:
            self._break(f"the adapter wrote a {src} line past the buffer limit: {error}")
        except Exception as error:
            logger.exception("storing an adapter %s line failed", src)
            self._break(f"the adapter's {src} could not be stored: {error}")

    def _take(self, src: HarnessSource, text: str) -> None:
        if src == "stdout" and text.startswith(CONTROL_PREFIX):
            self._control(text)
            return
        turn = self._turn
        (turn.sink if turn is not None else self._idle)(src, text)
        if src != "stderr":
            return
        self.stderr_tail.append(text)
        if turn is not None and text == f"{END_MARK_PREFIX} {turn.nonce}":
            turn.marked = True
            self._settle(turn)

    def _control(self, text: str) -> None:
        payload = json_object(text)
        method = payload.get("method") if payload is not None else None
        params = payload.get("params") if payload is not None else None
        handler = self._handlers.get(method) if isinstance(method, str) else None
        if handler is None or not isinstance(params, dict):
            self._break(f"a malformed control line: {cut_head(text, CONTROL_TEXT_CHARS) or text[:CONTROL_TEXT_CHARS]}")
            return
        try:
            handler(params)
        except AdapterError as error:
            self._break(str(error))

    def _on_ready(self, params: Mapping[str, Any]) -> None:
        _resolve(self.ready, params, READY)

    def _on_initialized(self, params: Mapping[str, Any]) -> None:
        versions = params.get("versions")
        if not isinstance(versions, dict):
            raise AdapterError(f"a {INITIALIZED} line with no versions")
        _resolve(self.initialized, versions, INITIALIZED)

    def _on_stdin(self, params: Mapping[str, Any]) -> None:
        line = params.get("line")
        if not isinstance(line, str):
            raise AdapterError(f"a {STDIN_LINE} line with no text")
        turn = self._turn
        (turn.sink if turn is not None else self._idle)("stdin", line)

    def _on_tool_call(self, params: Mapping[str, Any]) -> None:
        call_id, name, arguments = params.get("call_id"), params.get("name"), params.get("arguments")
        if not (isinstance(call_id, str) and isinstance(name, str) and isinstance(arguments, dict)):
            raise AdapterError(f"a {TOOL_CALL} line with no call_id, name or arguments")
        turn = self._turn
        relay = self._spawn(self._relay(call_id, name, turn.tools.get(name) if turn is not None else None, arguments))
        if turn is not None:
            turn.relays.add(relay)
            relay.add_done_callback(turn.relays.discard)

    def _on_turn_end(self, params: Mapping[str, Any]) -> None:
        turn = self._turn
        if turn is None or turn.end is not None:
            raise AdapterError(f"a {TURN_END} line with no turn in flight")
        named = (params.get("turn"), params.get("attempt"), params.get("nonce"))
        if named != (turn.turn, turn.attempt, turn.nonce):
            raise AdapterError(f"a {TURN_END} line for turn {named[0]} attempt {named[1]}, not the request in flight")
        result, error, child = _RESULTS.get(params.get("result")), params.get("error"), params.get("child_exit")
        if result is None or not isinstance(error, str | None) or not _exit_code(child):
            raise AdapterError(f"a malformed {TURN_END} line: {params}")
        turn.end = TurnEnd(result, error, child)
        self._settle(turn)

    def _settle(self, turn: _InFlight) -> None:
        """End the turn once both its ``turn_end`` and its end mark came; wait a bound for the mark."""
        if turn.end is None or turn.ended.done():
            return
        if turn.marked:
            turn.ended.set_result(turn.end)
        elif turn.waiting is None:
            turn.waiting = self._spawn(self._await_the_mark(turn))

    async def _await_the_mark(self, turn: _InFlight) -> None:
        await asyncio.sleep(END_MARK_SECONDS)
        if not turn.ended.done():
            self._break(f"the stderr end mark did not come within {END_MARK_SECONDS:.0f}s of {TURN_END}")

    async def _relay(self, call_id: str, name: str, tool: InProcessTool | None, arguments: Mapping[str, Any]) -> None:
        if tool is None:
            text = f"no tool {name}"
        else:
            try:
                text = await tool.handler(arguments)
            except Exception as error:
                logger.exception("the in-process tool %s failed; the agent reads the failure", name)
                text = f"the tool failed: {error}"
        try:
            await self.send({"type": TOOL_RESULT, "call_id": call_id, "text": text})
        except AdapterError:
            logger.debug("the adapter ended before the result of tool %s", name)

    def _break(self, why: str) -> None:
        if self.broken is None:
            self.broken = why
            logger.warning("the adapter broke the protocol (%s); it is retired", why)
        self._fail_pending(AdapterError(why))

    def _fail_pending(self, error: AdapterError) -> None:
        pending = [self.ready, self.initialized, *([self._turn.ended] if self._turn is not None else [])]
        for future in pending:
            if not future.done():
                future.set_exception(error)

    async def _watch_exit(self) -> None:
        """At the exit: kill the group, drain the pipes for a bound, then fail what still waits."""
        code = await self.proc.exited()
        try:
            await self._env.kill(self.proc)
        except EnvError:
            logger.warning("the group of the exited adapter could not be signalled; the sweep ends it")
        await asyncio.wait(self._pumps, timeout=DRAIN_SECONDS)
        for task in (*self._pumps, *self._tasks):
            task.cancel()
        self.exited.set_result(code)
        self._fail_pending(AdapterError(self.exit_text()))

    def _spawn(self, work: Coroutine[Any, Any, None]) -> asyncio.Task[None]:
        task = asyncio.create_task(work)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task


def request_line(message: Mapping[str, Any]) -> bytes:
    """One request as the line the adapter reads.

    Raises:
        TypeError: a value is not JSON serializable.
        ValueError: the message refers to itself.
    """
    return (json.dumps(message) + "\n").encode()


def _resolve(future: asyncio.Future[Mapping[str, Any]], value: Mapping[str, Any], method: str) -> None:
    if future.done():
        raise AdapterError(f"a second {method} line")
    future.set_result(value)


def _exit_code(value: object) -> bool:
    return value is None or (isinstance(value, int) and not isinstance(value, bool))
