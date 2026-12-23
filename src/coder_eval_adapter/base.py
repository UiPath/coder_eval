"""The adapter's side of the session protocol: JSON lines, standard library only.

The host writes requests on the adapter's stdin. The adapter writes its control lines and the
SDK's notifications on a private protocol descriptor, and diagnostics on stderr. The names below
are the protocol (ADR 0021#protocol-host-checks-control-lines), and the host imports them from here, so each is spelled
once. An `Adapter` gets its two writers from its caller, so importing this module changes
nothing; `run.py` binds them to the descriptors.

Rationale: the end mark goes to stderr before `turn_end` goes to the protocol, so a host that
holds both knows that the turn's stderr is complete. Swapping the two writes loses the last lines.
Both writers share one `LinePump`, so the pipes get the lines in that order
(ADR 0021#protocol-writer-never-blocks-loop).
"""

from __future__ import annotations

import asyncio
import contextlib
import importlib.metadata
import json
import os
import queue
import signal
import threading
import traceback
import uuid
from abc import ABC, abstractmethod
from collections import deque
from collections.abc import Callable, Mapping
from typing import Any, Literal

from coder_eval_adapter import spawn


NAMESPACE = "coder_eval_adapter/"
"""The protocol's own method names start so; a plugin's notification names never do."""
READY = f"{NAMESPACE}ready"
"""The adapter's first line: its ``pid``."""
INITIALIZED = f"{NAMESPACE}initialized"
"""The answer to the credentials: ``versions``, the installed version of each pinned name or ``None``."""
TURN_END = f"{NAMESPACE}turn_end"
"""The last line of a turn: turn, attempt, nonce, result, error and ``child_exit``."""
TOOL_CALL = f"{NAMESPACE}tool_call"
"""A relayed tool call: ``call_id``, ``name`` and ``arguments``; the host answers with `TOOL_RESULT`."""
STDIN_LINE = f"{NAMESPACE}stdin"
"""A line the SDK wrote to its binary, in ``line``; the host stores it as a ``stdin`` line."""
CONTROL_PREFIX = f'{{"method": "{NAMESPACE}'
"""How every line `Adapter.control` writes starts: the host consumes a line that starts so as a control line.

A plugin's own notification names (``coder_eval/...``) are outside this namespace, so the host stores them."""
_SEPARATORS = (", ", ": ")

DIAGNOSTIC_PREFIX = "coder-eval-adapter:"
"""The start of every stderr line the adapter itself writes."""
END_MARK_PREFIX = f"{DIAGNOSTIC_PREFIX} end"
"""Followed by the nonce: the stderr line written before each `TURN_END`."""
CHILD_PREFIX = f"{DIAGNOSTIC_PREFIX} child"
"""Followed by the pid of a vendor binary that the adapter spawned itself."""

CREDENTIALS = "credentials"
TURN = "turn"
STOP = "stop"
CLOSE = "close"
TOOL_RESULT = "tool_result"
SHUTDOWN = "shutdown"

type TurnResult = Literal["completed", "stopped", "error", "stuck"]
CLEAN_RESULTS: frozenset[TurnResult] = frozenset({"completed", "stopped"})
"""The results after which the adapter is still fit to serve the next turn."""

REQUEST_LIMIT_BYTES = 64 * 1024 * 1024
"""The longest request line; a longer one is a protocol error."""
PUMP_CHUNK_BYTES = 64 * 1024
"""How much of the requests pipe one read of the reader thread takes."""
SETTLE_FLOOR_SECONDS = 0.5
"""The least time a turn gets to return after the stop, before it is cancelled."""
CANCEL_SECONDS = 1.0
"""How long a cancelled turn gets to end before it is reported stuck."""

EXIT_FAILED = 1
EXIT_PROTOCOL = 2
EXIT_STUCK = 3

FLUSH_LIMIT_SECONDS = 10.0
"""How long the process waits, before it exits, for the queued lines to be written."""

type Writer = Callable[[str], None]


class ProtocolError(Exception):
    """A request that the protocol does not allow, such as a second turn during a turn; the adapter
    exits `EXIT_PROTOCOL`."""


class MissingCredentialError(Exception):
    """A turn names a credential that the credentials message did not carry."""

    def __init__(self, name: str) -> None:
        super().__init__(f"missing credential {name}")


class LinePump:
    """Whole lines to their descriptors in call order, written by one thread, so a caller never
    blocks on a pipe; an unencodable character becomes ``?``.

    After a write fails, the thread ends and every later line is dropped. The host has gone then,
    and the end of stdin ends the adapter.
    """

    def __init__(self) -> None:
        self._lines: queue.SimpleQueue[tuple[int, bytes] | None] = queue.SimpleQueue()
        self._thread = threading.Thread(target=self._drain, name="coder-eval-adapter-lines", daemon=True)
        self._thread.start()

    def writer(self, fd: int) -> Writer:
        """A writer of ``fd`` that queues each line and returns."""

        def write(text: str) -> None:
            self._lines.put((fd, (text.rstrip("\r\n") + "\n").encode("utf-8", "replace")))

        return write

    def flush(self, timeout: float = FLUSH_LIMIT_SECONDS) -> None:
        """Write the queued lines and end the thread, waiting ``timeout`` seconds at most; a later line is dropped."""
        self._lines.put(None)
        self._thread.join(timeout)

    def _drain(self) -> None:
        while (item := self._lines.get()) is not None:
            fd, data = item
            view = memoryview(data)
            try:
                while view:
                    view = view[os.write(fd, view) :]
            except OSError:
                return


class TeeDeque(deque[str]):
    """A copy of an SDK's stderr deque, with its bound, that also writes each appended line to stderr."""

    def __init__(self, inner: deque[str], stderr: Writer) -> None:
        super().__init__(inner, inner.maxlen)
        self._stderr = stderr

    def append(self, line: str) -> None:
        super().append(line)
        self._stderr(str(line))


def _checked(value: object, name: str, what: str, kinds: type | tuple[type, ...]) -> Any:
    if isinstance(value, bool) or not isinstance(value, kinds):
        raise ProtocolError(f"the turn request has no {what} {name!r}")
    return value


def _texts(message: Mapping[str, Any], name: str) -> tuple[str, ...]:
    items = _checked(message.get(name, []), name, "list", list)
    return tuple(_checked(item, name, "list", str) for item in items)


def _text_mapping(message: Mapping[str, Any], name: str) -> dict[str, str]:
    items = _checked(message.get(name, {}), name, "mapping", dict)
    return {_checked(key, name, "mapping", str): _checked(value, name, "mapping", str) for key, value in items.items()}


class Turn:
    """One checked turn request, with the host's two latches, `stop` and `close`.

    ``data`` is the plugin's own ``request`` mapping, ``methods`` the notification names that its
    contract spells, and ``tools`` the relayed tool specs.

    Raises:
        ProtocolError: a field is missing or has the wrong shape.
    """

    def __init__(self, message: Mapping[str, Any]) -> None:
        self.turn: int = _checked(message.get("turn"), "turn", "number", int)
        self.attempt: int = _checked(message.get("attempt"), "attempt", "number", int)
        self.nonce: str = _checked(message.get("nonce"), "nonce", "text", str)
        self.prompt: str = _checked(message.get("prompt"), "prompt", "text", str)
        self.interrupt_seconds = float(
            _checked(message.get("interrupt_seconds"), "interrupt_seconds", "number", (int, float))
        )
        budget = message.get("turn_timeout_s")
        self.turn_timeout_s = (
            None if budget is None else float(_checked(budget, "turn_timeout_s", "number", (int, float)))
        )
        self.path_prepend = _texts(message, "path_prepend")
        self.withheld = _texts(message, "withheld")
        self.credential_env = _texts(message, "credential_env")
        self.launch_env = _text_mapping(message, "launch_env")
        self.methods = _text_mapping(message, "methods")
        self.data: dict[str, Any] = dict(_checked(message.get("request", {}), "request", "mapping", dict))
        tools = _checked(message.get("tools", []), "tools", "list", list)
        self.tools: tuple[dict[str, Any], ...] = tuple(_checked(tool, "tools", "list", dict) for tool in tools)
        self.stop = asyncio.Event()
        self.close = asyncio.Event()

    @property
    def stopped(self) -> bool:
        return self.stop.is_set()


def merged_env(turn: Turn, credentials: Mapping[str, str]) -> dict[str, str]:
    """The binary's environment: this process's, the launch overlay, each named credential, the PATH
    prepend, and each withheld name blanked last.

    Raises:
        MissingCredentialError: the turn names a credential that ``credentials`` lacks.
    """
    env = {**os.environ, **turn.launch_env}
    for name in turn.credential_env:
        if name not in credentials:
            raise MissingCredentialError(name)
        env[name] = credentials[name]
    if turn.path_prepend:
        tail = env.get("PATH")
        env["PATH"] = os.pathsep.join([*turn.path_prepend, tail] if tail else turn.path_prepend)
    env.update(dict.fromkeys(turn.withheld, ""))
    return env


def _installed(distribution: str) -> str | None:
    try:
        return importlib.metadata.version(distribution)
    except importlib.metadata.PackageNotFoundError:
        return None


class Adapter(ABC):
    """One adapter process: it serves the protocol from a line source until shutdown.

    ``protocol`` and ``stderr`` each take one line of text. A plugin defines `run_turn`, may
    override `prepare` (its SDK patches, applied before ``ready``), and reaches its binary through
    `merged_env`, `child_spawned`, `child_exited` and `call_tool`.
    """

    def __init__(self, protocol: Writer, stderr: Writer) -> None:
        self._protocol = protocol
        self._stderr = stderr
        self._credentials: dict[str, str] = {}
        self._current: Turn | None = None
        self._child_exit: int | None = None
        self._signal: str | None = None
        self._tool_waits: dict[str, asyncio.Future[str]] = {}
        self._queue: asyncio.Queue[Turn | str | ProtocolError] = asyncio.Queue()

    @property
    def credentials(self) -> Mapping[str, str]:
        return self._credentials

    def prepare(self) -> None:
        """Apply the SDK's patches; `serve` calls it first. The base patches nothing."""
        return

    @abstractmethod
    async def run_turn(self, turn: Turn) -> None:
        """Run one turn's SDK call and return when it ended; the host's stop sets ``turn.stop``."""

    def emit_line(self, text: str) -> None:
        self._protocol(text)

    def notify(self, payload: Mapping[str, Any]) -> None:
        self._protocol(json.dumps(payload))

    def control(self, method: str, **params: Any) -> None:
        self._protocol(json.dumps({"method": method, "params": params}, separators=_SEPARATORS))

    def err(self, text: str) -> None:
        self._stderr(text)

    def diag(self, text: str) -> None:
        self.err(f"{DIAGNOSTIC_PREFIX} {text}")

    def child_spawned(self, pid: int) -> None:
        self.err(f"{CHILD_PREFIX} {pid}")

    def child_exited(self, code: int | None) -> None:
        """Record the vendor binary's exit code for this turn's `TURN_END`."""
        self._child_exit = code

    async def call_tool(self, name: str, arguments: Mapping[str, Any]) -> str:
        """Relay one tool call to the host and return the text of its result."""
        call_id = uuid.uuid4().hex
        waiting: asyncio.Future[str] = asyncio.get_running_loop().create_future()
        self._tool_waits[call_id] = waiting
        try:
            self.control(TOOL_CALL, call_id=call_id, name=name, arguments=dict(arguments))
            return await waiting
        finally:
            self._tool_waits.pop(call_id, None)

    def on_signal(self, signum: int) -> None:
        """SIGINT or SIGTERM: during a turn it stops the turn, which then ends in `error`; between
        turns it is ignored. The host stops a turn with a `STOP` line only.
        """
        name = signal.Signals(signum).name
        turn = self._current
        if turn is None:
            self.diag(f"{name} between turns; ignored")
            return
        self.diag(f"{name} during the turn; the turn stops")
        self._signal = name
        turn.stop.set()

    async def serve(self, reader: asyncio.StreamReader) -> int:
        """Serve the requests of ``reader`` until shutdown or the end of input; return the exit code."""
        self.prepare()
        self.control(READY, pid=os.getpid())
        try:
            first = await self._request(reader)
            if first is None:
                self.diag("shutdown (stdin closed)")
                return 0
            self._initialize(first)
        except ProtocolError as error:
            return self._protocol_error(error)
        reading = asyncio.create_task(self._read(reader))
        try:
            return await self._loop()
        finally:
            reading.cancel()
            await asyncio.gather(reading, return_exceptions=True)

    def _initialize(self, first: dict[str, Any]) -> None:
        if first.get("type") != CREDENTIALS:
            raise ProtocolError("the first request is not the credentials")
        values = first.get("values", {})
        if not isinstance(values, dict) or not all(
            isinstance(k, str) and isinstance(v, str) for k, v in values.items()
        ):
            raise ProtocolError("the credentials are not names and texts")
        pinned = first.get("pinned", [])
        if not isinstance(pinned, list) or not all(isinstance(name, str) for name in pinned):
            raise ProtocolError("the pinned names are not a list of texts")
        self._credentials = dict(values)
        self.control(INITIALIZED, versions={name: _installed(name) for name in pinned})

    async def _request(self, reader: asyncio.StreamReader) -> dict[str, Any] | None:
        try:
            raw = await reader.readline()
        except ValueError as error:
            raise ProtocolError(f"a request line over the limit ({error})") from error
        if not raw:
            return None
        try:
            request = json.loads(raw)
        except ValueError as error:
            raise ProtocolError("a request line that is not JSON") from error
        if not isinstance(request, dict):
            raise ProtocolError("a request line that is not a JSON object")
        return request

    async def _read(self, reader: asyncio.StreamReader) -> None:
        """Route each request until the end of input or a protocol error; either stops the turn in flight."""
        ending: str | ProtocolError
        while True:
            try:
                request = await self._request(reader)
                if request is None:
                    ending = "stdin closed"
                    break
                self._route(request)
            except ProtocolError as error:
                ending = error
                break
            except Exception as error:  # noqa: BLE001 — a request that breaks its handler is a protocol error
                ending = ProtocolError(f"a request that could not be read: {error!r}")
                break
        if self._current is not None:
            self._current.stop.set()
        self._queue.put_nowait(ending)

    def _route(self, request: dict[str, Any]) -> None:
        kind = request.get("type")
        if kind in (STOP, CLOSE):
            self._latch(str(kind), request)
        elif kind == TOOL_RESULT:
            self._tool_result(request)
        elif kind == TURN:
            if self._current is not None:
                raise ProtocolError("a turn request during a turn")
            self._current = Turn(request)
            self._queue.put_nowait(self._current)
        elif kind == SHUTDOWN:
            self._queue.put_nowait("asked")
        else:
            raise ProtocolError(f"an unknown request {kind!r}")

    def _latch(self, kind: str, request: dict[str, Any]) -> None:
        turn = self._current
        if turn is None or (request.get("turn"), request.get("attempt")) != (turn.turn, turn.attempt):
            self.diag(f"{kind} for no turn in flight; ignored")
            return
        (turn.stop if kind == STOP else turn.close).set()
        self.diag(f"{kind} set")

    def _tool_result(self, request: dict[str, Any]) -> None:
        text = request.get("text")
        if not isinstance(text, str):
            raise ProtocolError("a tool result with no text")
        waiting = self._tool_waits.get(str(request.get("call_id")))
        if waiting is None or waiting.done():
            self.diag("tool_result for no call in flight; ignored")
            return
        waiting.set_result(text)

    async def _loop(self) -> int:
        while True:
            item = await self._queue.get()
            if isinstance(item, ProtocolError):
                return self._protocol_error(item)
            if isinstance(item, Turn):
                if not await self._turn(item):
                    self.diag("the turn did not end; exiting")
                    return EXIT_STUCK
                continue
            self.diag(f"shutdown ({item})")
            return 0

    def _protocol_error(self, error: ProtocolError) -> int:
        self.diag(f"protocol error: {error}; exiting")
        return EXIT_PROTOCOL

    async def _turn(self, turn: Turn) -> bool:
        """Run one turn to its `TURN_END`; ``False`` when it is stuck after the cancel."""
        self._child_exit = None
        body = asyncio.create_task(self.run_turn(turn))
        stopping = asyncio.create_task(turn.stop.wait())
        try:
            await asyncio.wait({body, stopping}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            stopping.cancel()
        if not body.done():
            await asyncio.wait({body}, timeout=max(SETTLE_FLOOR_SECONDS, turn.interrupt_seconds - CANCEL_SECONDS))
        if not body.done():
            self.diag("the turn did not return after the stop; cancelled")
            body.cancel()
            await asyncio.wait({body}, timeout=CANCEL_SECONDS)
        self._current = None
        result, error = self._result(body, turn)
        self._signal = None
        self._end(turn, result, error)
        return result != "stuck"

    def _result(self, body: asyncio.Task[None], turn: Turn) -> tuple[TurnResult, str | None]:
        if not body.done():
            return "stuck", "the turn did not end after the cancel"
        if self._signal is not None:
            return "error", f"the adapter got {self._signal} during the turn"
        if body.cancelled():
            return ("stopped", None) if turn.stopped else ("error", "the turn was cancelled")
        raised = body.exception()
        if raised is None:
            return ("stopped" if turn.stopped else "completed"), None
        if turn.stopped:
            self.diag(f"the turn raised after the stop: {raised!r}")
            return "stopped", None
        return "error", f"the turn raised {type(raised).__name__}: {raised}"

    def _end(self, turn: Turn, result: TurnResult, error: str | None) -> None:
        self.err(f"{END_MARK_PREFIX} {turn.nonce}")
        self.control(
            TURN_END,
            turn=turn.turn,
            attempt=turn.attempt,
            nonce=turn.nonce,
            result=result,
            error=error,
            child_exit=self._child_exit,
        )
        self._child_exit = None


async def _serve_fd(adapter: Adapter, fd: int) -> int:
    loop = asyncio.get_running_loop()
    for signum in (signal.SIGINT, signal.SIGTERM):
        if spawn.POSIX:
            loop.add_signal_handler(signum, adapter.on_signal, signum)
        else:
            signal.signal(signum, lambda received, _frame: loop.call_soon_threadsafe(adapter.on_signal, received))
    reader = asyncio.StreamReader(limit=REQUEST_LIMIT_BYTES)

    def pump() -> None:
        try:
            while chunk := os.read(fd, PUMP_CHUNK_BYTES):
                loop.call_soon_threadsafe(reader.feed_data, chunk)
            loop.call_soon_threadsafe(reader.feed_eof)
        except OSError as error:
            with contextlib.suppress(RuntimeError):
                loop.call_soon_threadsafe(reader.set_exception, error)
        except RuntimeError:
            return
        finally:
            with contextlib.suppress(OSError):
                os.close(fd)

    threading.Thread(target=pump, name="coder-eval-adapter-requests", daemon=True).start()
    return await adapter.serve(reader)


def run(adapter: Adapter, requests_fd: int = 0) -> int:
    """Serve the pipe ``requests_fd`` on a new event loop and return the exit code.

    SIGINT and SIGTERM go to `Adapter.on_signal`; on Windows through `signal.signal`, because the
    Proactor loop has no ``add_signal_handler``. A thread reads ``requests_fd`` and feeds the loop
    on every host, because the Proactor loop cannot read an inherited pipe by its descriptor; it
    closes the descriptor at the end of input. An adapter that fails writes one diagnostic and
    its traceback, and returns `EXIT_FAILED`. A stuck turn leaves its task pending, so the loop is
    closed only when no task is; either way the caller flushes the queued lines, for at most
    `FLUSH_LIMIT_SECONDS`, and exits.
    """
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(_serve_fd(adapter, requests_fd))
    except Exception as error:  # noqa: BLE001 — the host reads it on stderr, and the process exits next
        adapter.diag(f"the adapter failed: {error!r}")
        adapter.err("".join(traceback.format_exception(error)))
        return EXIT_FAILED
    finally:
        if not asyncio.all_tasks(loop):
            loop.close()
