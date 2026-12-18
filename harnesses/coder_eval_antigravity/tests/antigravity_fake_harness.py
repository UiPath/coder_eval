"""The Go harness's side of the wire, scripted, under the real SDK's own connection code, in this process.

For the adapter driven in-process; `fake_localharness` runs the same bodies in a process of
their own. Two seams stand in for the binary, installed on the SDK's module only: ``Popen``
really runs the named file, then answers with a `subprocess.Popen`-spec'd mock whose stderr is a
real pipe, and ``websockets.connect`` answers with `FakeHarnessSocket`, the SDK's own
`TestWebSocket` taught the harness's half of the conversation (the wire of 0.1.18 to 0.1.24).

It is no more permissive than the binary: a file that fails leaves the handshake unanswered, an
`InputConfig` that does not parse is refused, a websocket opened with another key is refused, and a
RESUME of a conversation never saved, or a CREATE_ONLY of one already saved, is refused.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import struct
import subprocess
import time
from collections.abc import Awaitable, Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, create_autospec

import pytest
import websockets
from google.antigravity.connections.local import local_connection
from google.antigravity.connections.local.test_utils import TestWebSocket
from google.antigravity.proto import localharness_pb2 as wire_pb
from google.protobuf import json_format

from coder_eval_antigravity.adapter import PROCESS_WAIT


type Body = Callable[[ScriptedHarness, str], Awaitable[None]]
"""One scripted turn: what the harness sends once the SDK has sent it a prompt."""

HARNESS_KEY = "fake-harness-websocket-key"
"""What the fake answers in its `OutputConfig`, and the only key its websocket admits."""

HARNESS_PORT = 38_555
"""The port the fake names. Nothing listens there: `connect` is the fake's own."""

BINARY_TIMEOUT_SECONDS = 30.0
"""How long the fake binary may take to run to its end."""

MISSING = "not found (cannot resume)"
"""The binary's own refusal of a RESUME of a conversation it never saved."""

LATE_USAGE_SECONDS = 0.3
"""How long `late_usage` holds each usage update, so the adapter has read the step before it lands."""

LATE_STDERR_SECONDS = 2.5
"""How long a late stderr holds the SDK's drain before its first read, as a slow thread start would.

The pause starts at connect. For a fake turn under 1.5 s before disconnect it ends past the SDK's
one-second join of that drain and inside that join plus `STDERR_DRAIN_SECONDS`, so only the
adapter's own wait tees the line before the end mark."""


@dataclass
class Wire:
    """Everything the fake harness saw and did, for a case to assert against."""

    popen_argv: list[str] = field(default_factory=list)
    popen_env: dict[str, str] | None = None
    popen_process_wait: float | None = None
    """The SDK's own `process.wait` bound as it stood at the spawn, so a case can say the plugin
    cut it down BEFORE the client started rather than at some point during the turn."""
    binary_exit: int | None = None
    input_config: wire_pb.InputConfig | None = None
    headers: dict[str, str] = field(default_factory=dict)
    init: wire_pb.HarnessConfig | None = None
    inputs: list[wire_pb.InputEvent] = field(default_factory=list)
    resume_usage: dict[str, int] | None = None
    """What the binary answers a RESUME with as the saved conversation's cumulative usage."""
    process: Any = None
    socket: FakeHarnessSocket | None = None
    say: Callable[[str], None] = lambda _text: None
    """Write one line on the binary's stderr, which the SDK quotes when the binary refuses to start."""

    @property
    def prompts(self) -> list[str]:
        return [_text(event.user_input) for event in self.inputs if event.WhichOneof("event") == "user_input"]

    @property
    def halts(self) -> int:
        return sum(1 for event in self.inputs if event.WhichOneof("event") == "halt_request")


class ScriptedHarness:
    """The harness's half of one conversation, as a body drives it, over `put_event`."""

    def __init__(self) -> None:
        self.cascade = ""
        self._running: dict[str, int] = {}
        self._halted = asyncio.Event()

    async def put_event(self, event: wire_pb.OutputEvent) -> None:
        raise NotImplementedError

    async def hang_up(self) -> None:
        """Close the socket the way the binary closes it cleanly: the SDK's reader ends with no error."""
        raise NotImplementedError

    async def state(self, state: str, *, error: str = "") -> None:
        """One trajectory state change of the main conversation: running, idle, or cancelled."""
        update = wire_pb.TrajectoryStateUpdate(
            trajectory_id=self.cascade, state=getattr(wire_pb.TrajectoryStateUpdate, state)
        )
        if error:
            update.error = error
        await self.put_event(wire_pb.OutputEvent(trajectory_state_update=update))

    async def step(
        self,
        index: int,
        state: str,
        *,
        source: str = "SOURCE_MODEL",
        target: str = "TARGET_USER",
        usage: dict[str, int] | None = None,
        **action: Any,
    ) -> None:
        """One step update, then, when it billed ``usage``, the conversation's new running total."""
        update = wire_pb.StepUpdate(
            trajectory_id=self.cascade,
            step_index=index,
            state=getattr(wire_pb.StepUpdate, state),
            source=getattr(wire_pb.StepUpdate, source),
            target=getattr(wire_pb.StepUpdate, target),
            **action,
        )
        await self.put_event(wire_pb.OutputEvent(step_update=update))
        if usage is not None:
            await self.bill(usage)

    async def bill(self, usage: dict[str, int]) -> None:
        """The conversation's new running total, after a generation that billed ``usage``."""
        self._running = {key: self._running.get(key, 0) + count for key, count in usage.items()}
        total = wire_pb.UsageMetadata(**self._running)
        await self.put_event(wire_pb.OutputEvent(usage_update=wire_pb.UsageUpdate(total=total)))

    def halt(self) -> None:
        """The SDK sent its cancel."""
        self._halted.set()

    async def halted(self) -> None:
        """Until the SDK has sent its cancel."""
        await self._halted.wait()


class FakeHarnessSocket(TestWebSocket, ScriptedHarness):
    """The SDK's own test websocket, answering the init event and scripting each turn it is sent."""

    def __init__(self, wire: Wire, body: Body) -> None:
        TestWebSocket.__init__(self)
        ScriptedHarness.__init__(self)
        self.wire = wire
        self._body = body
        self._reply: str | None = None
        self._refusal: str | None = None
        self._turns: list[asyncio.Task[None]] = []

    async def send(self, message: str) -> None:
        await super().send(message)
        if self.wire.init is None:
            self._initialize(message)
            return
        event = json_format.Parse(message, wire_pb.InputEvent())
        self.wire.inputs.append(event)
        match event.WhichOneof("event"):
            case "user_input":
                self._turns.append(asyncio.create_task(self._body(self, _text(event.user_input))))
            case "halt_request":
                self.halt()
            case _:
                return

    async def recv(self) -> str:
        if self._refusal is not None:
            raise ConnectionError(self._refusal)
        assert self._reply is not None, "recv() before the init event"
        return self._reply

    async def close(self) -> None:
        for turn in self._turns:
            turn.cancel()
        await super().close()

    def _initialize(self, message: str) -> None:
        """Accept the conversation the way the binary does: create it, resume it, or refuse."""
        config = json_format.Parse(message, wire_pb.InitializeConversationEvent()).config
        self.wire.init = config
        self.cascade = config.cascade_id
        storage = Path(self.wire.input_config.storage_directory) if self.wire.input_config else None
        saved = storage / f"{config.cascade_id}.db" if storage is not None else None
        mode = config.session_continuation_mode
        if mode == wire_pb.HarnessConfig.RESUME and (saved is None or not saved.exists()):
            self._refuse(f"conversation {config.cascade_id} {MISSING}")
            return
        if mode == wire_pb.HarnessConfig.CREATE_ONLY and saved is not None and saved.exists():
            self._refuse(f"conversation {config.cascade_id} already exists")
            return
        if mode != wire_pb.HarnessConfig.SESSION_CONTINUATION_MODE_UNSPECIFIED and saved is not None:
            saved.parent.mkdir(parents=True, exist_ok=True)
            saved.touch()
        response = wire_pb.InitializeConversationResponse(cascade_id=config.cascade_id)
        if mode == wire_pb.HarnessConfig.RESUME and self.wire.resume_usage is not None:
            self._running = dict(self.wire.resume_usage)
            response.cumulative_usage.CopyFrom(wire_pb.UsageMetadata(**self._running))
        self._reply = json_format.MessageToJson(wire_pb.OutputEvent(initialize_conversation_response=response))

    def _refuse(self, reason: str) -> None:
        self._refusal = reason
        self.wire.say(reason)

    async def hang_up(self) -> None:
        await TestWebSocket.close(self)


def usage(prompt: int, candidates: int, thoughts: int = 0, cached: int = 0) -> dict[str, int]:
    """One usage report with every count spelled, as the binary sends it."""
    return {
        "prompt_token_count": prompt,
        "cached_content_token_count": cached,
        "candidates_token_count": candidates,
        "thoughts_token_count": thoughts,
        "total_token_count": prompt + candidates + thoughts,
    }


def reply(text: str = "All done.") -> Body:
    """A turn that answers with ``text`` and goes idle."""

    async def body(harness: ScriptedHarness, _prompt: str) -> None:
        await harness.state("STATE_RUNNING")
        await harness.step(1, "STATE_ACTIVE", text_delta=text)
        await harness.step(1, "STATE_DONE", text=text, usage=usage(100, 20))
        await harness.state("STATE_FULLY_IDLE")

    return body


def tool_then_reply() -> Body:
    """A command that finishes, then a reply billed once, then idle: one usage rise, wherever the SDK reads it."""

    async def body(harness: ScriptedHarness, _prompt: str) -> None:
        await harness.state("STATE_RUNNING")
        running = wire_pb.ActionRunCommand(command_line="ls")
        await harness.step(1, "STATE_ACTIVE", target="TARGET_ENVIRONMENT", run_command=running)
        done = wire_pb.ActionRunCommand(command_line="ls", exit_code=0, combined_output="a.txt")
        await harness.step(1, "STATE_DONE", target="TARGET_ENVIRONMENT", run_command=done)
        await harness.step(2, "STATE_DONE", text="All done.", text_delta="All done.", usage=usage(100, 20))
        await harness.state("STATE_FULLY_IDLE")

    return body


def tool_then_wait(*, honour_the_halt: bool = True) -> Body:
    """A command that finishes, which trips a one-call cap, and then silence until the SDK cancels.

    ``honour_the_halt=False`` is a vendor that acknowledges nothing: the runner's interrupt budget
    runs out and its cancel reaches the turn where it is parked.
    """

    async def body(harness: ScriptedHarness, _prompt: str) -> None:
        await harness.state("STATE_RUNNING")
        await harness.step(
            1, "STATE_ACTIVE", target="TARGET_ENVIRONMENT", run_command=wire_pb.ActionRunCommand(command_line="ls")
        )
        await harness.step(
            1,
            "STATE_ACTIVE",
            target="TARGET_ENVIRONMENT",
            run_command=wire_pb.ActionRunCommand(command_line="ls"),
            usage=usage(50, 5),
        )
        done = wire_pb.ActionRunCommand(command_line="ls", exit_code=0, combined_output="a.txt")
        await harness.step(1, "STATE_DONE", target="TARGET_ENVIRONMENT", run_command=done)
        await harness.halted()
        if honour_the_halt:
            await harness.state("STATE_CANCELLED")
            return
        await asyncio.Event().wait()

    return body


def backgrounded() -> Body:
    """A command the model backgrounds: the call stays ACTIVE, the reply lands, the conversation idles."""

    async def body(harness: ScriptedHarness, _prompt: str) -> None:
        await harness.state("STATE_RUNNING")
        running = wire_pb.ActionRunCommand(command_line="sleep 120 &")
        await harness.step(1, "STATE_ACTIVE", target="TARGET_ENVIRONMENT", run_command=running, usage=usage(50, 5))
        await harness.step(2, "STATE_DONE", text="started it", text_delta="started it", usage=usage(60, 3))
        await harness.state("STATE_FULLY_IDLE")

    return body


def waits_on_a_backgrounded_job() -> Body:
    """What the binary does while a job the model backgrounded runs: the call stays ACTIVE, the
    reply lands, the call's step is sent again, and the trajectory waits for tasks, which the SDK
    does not report as idle."""

    async def body(harness: ScriptedHarness, _prompt: str) -> None:
        await harness.state("STATE_RUNNING")
        running = wire_pb.ActionRunCommand(command_line="sleep 617")
        await harness.step(1, "STATE_ACTIVE", target="TARGET_ENVIRONMENT", run_command=running, usage=usage(50, 5))
        await harness.step(2, "STATE_DONE", text="started", text_delta="started", usage=usage(60, 3))
        await harness.step(1, "STATE_ACTIVE", target="TARGET_ENVIRONMENT", run_command=running)
        await harness.state("STATE_WAITING_FOR_TASKS")
        await asyncio.Event().wait()

    return body


def still_replying() -> Body:
    """A model still writing its reply over a call still ACTIVE, and then silence: not a turn that waits on a job."""

    async def body(harness: ScriptedHarness, _prompt: str) -> None:
        await harness.state("STATE_RUNNING")
        running = wire_pb.ActionRunCommand(command_line="sleep 617")
        await harness.step(1, "STATE_ACTIVE", target="TARGET_ENVIRONMENT", run_command=running, usage=usage(50, 5))
        await harness.step(2, "STATE_ACTIVE", text_delta="star")
        await asyncio.Event().wait()

    return body


def hangs_up_mid_turn() -> Body:
    """A binary that closes its socket in the middle of a turn, with the conversation still running."""

    async def body(harness: ScriptedHarness, _prompt: str) -> None:
        await harness.state("STATE_RUNNING")
        await harness.step(1, "STATE_ACTIVE", text_delta="half an ans")
        await harness.hang_up()

    return body


def crash_after_reply() -> Body:
    """Two billed generations, then an idle state that carries the harness's own fatal error."""

    async def body(harness: ScriptedHarness, _prompt: str) -> None:
        await harness.state("STATE_RUNNING")
        await harness.step(1, "STATE_DONE", thinking="plan", usage=usage(10, 1, 1))
        await harness.step(2, "STATE_DONE", text="partial answer", text_delta="partial answer", usage=usage(10, 2))
        await harness.state("STATE_FULLY_IDLE", error="stream died")

    return body


def late_usage() -> Body:
    """Two billed generations, each usage update sent only after the SDK has handed on its step."""

    async def body(harness: ScriptedHarness, _prompt: str) -> None:
        await harness.state("STATE_RUNNING")
        await harness.step(1, "STATE_DONE", thinking="plan")
        await asyncio.sleep(LATE_USAGE_SECONDS)
        await harness.bill(usage(10, 1))
        await harness.step(2, "STATE_DONE", text="All done.", text_delta="All done.")
        await asyncio.sleep(LATE_USAGE_SECONDS)
        await harness.bill(usage(20, 2))
        await harness.state("STATE_FULLY_IDLE")

    return body


def generations(count: int, *, until_halted: bool = False) -> Body:
    """``count`` billed thinking generations, one after another, then idle.

    ``until_halted=True`` waits for the SDK's cancel instead of going idle, so a stop that has to
    cross a process boundary still finds the turn running.
    """

    async def body(harness: ScriptedHarness, _prompt: str) -> None:
        await harness.state("STATE_RUNNING")
        for index in range(count):
            await harness.step(index + 1, "STATE_DONE", thinking=f"thought {index}", usage=usage(100, 10))
        if until_halted:
            await harness.halted()
            await harness.state("STATE_CANCELLED")
            return
        await harness.state("STATE_FULLY_IDLE")

    return body


def policy_rules(init: wire_pb.HarnessConfig) -> list[tuple[str, str]]:
    """The static rules the SDK handed the binary, as ``(tool, decision)``, in the order it sent them."""
    return [(rule.tool, wire_pb.PolicyDecision.Name(rule.decision)) for rule in init.policy_config.rules]


def _text(user_input: wire_pb.UserInput) -> str:
    """The prompt the SDK sent, which 0.1.18 to 0.1.24 wrap in a ``UserInput`` of text parts."""
    return "".join(part.text for part in user_input.parts)


class _Stdin:
    """The binary's stdin: what the SDK wrote, parsed the way the binary parses it."""

    def __init__(self, wire: Wire) -> None:
        self.wire = wire
        self.written = b""
        self.closed = False

    def write(self, data: bytes) -> int:
        self.written += data
        if len(self.written) >= 4:
            (length,) = struct.unpack("<I", self.written[:4])
            if len(self.written) >= 4 + length:
                parsed = wire_pb.InputConfig()
                with contextlib.suppress(Exception):
                    parsed.ParseFromString(self.written[4 : 4 + length])
                    self.wire.input_config = parsed
        return len(data)

    def flush(self) -> None: ...

    def close(self) -> None:
        self.closed = True


class _Stdout:
    """The binary's stdout: the length-prefixed `OutputConfig`, only once it has read its own input.

    A binary that could not start, or could not parse its input, answers nothing and exits, so
    its stderr ends too: the SDK then reads that stderr to its end to say why.
    """

    def __init__(self, wire: Wire, *, spawned: bool, exit_now: Callable[[], object]) -> None:
        self.wire = wire
        self.spawned = spawned
        self._exit_now = exit_now
        self._served: bytes | None = None

    def read(self, size: int = -1) -> bytes:
        if self._served is None:
            answer = wire_pb.OutputConfig(port=HARNESS_PORT, api_key=HARNESS_KEY).SerializeToString()
            ready = self.spawned and self.wire.input_config is not None
            self._served = struct.pack("<I", len(answer)) + answer if ready else b""
            if not ready:
                self._exit_now()
        taken, self._served = (self._served, b"") if size < 0 else (self._served[:size], self._served[size:])
        return taken

    def close(self) -> None: ...


def _late(stream: Any, pause: float) -> Iterator[bytes]:
    time.sleep(pause)
    yield from stream


def _process(wire: Wire, *, spawned: bool, stderr: bytes, stderr_pause: float) -> MagicMock:
    """A `subprocess.Popen` stand-in whose stderr pipe stays open until the SDK reaps it.

    The SDK drains that pipe on a thread of its own, so a turn that never closed its client leaves
    the thread alive, exactly as the real binary would. What the named file printed to stderr is
    what the pipe holds.
    """
    process = create_autospec(subprocess.Popen, instance=True)
    read_end, write_end = os.pipe()
    os.write(write_end, stderr)
    held = [write_end]

    def exit_now(*_args: Any, **_kwargs: Any) -> int:
        while held:
            os.close(held.pop())
        return 0

    def say(text: str) -> None:
        if held:
            os.write(held[0], f"{text}\n".encode())

    process.stdin = _Stdin(wire)
    process.stdout = _Stdout(wire, spawned=spawned, exit_now=exit_now)
    stream = os.fdopen(read_end, "rb")
    process.stderr = _late(stream, stderr_pause) if stderr_pause else stream
    process.wait.side_effect = exit_now
    process.kill.side_effect = exit_now
    process.terminate.side_effect = exit_now
    process.pid = os.getpid()
    wire.say = say
    return process


def install(
    monkeypatch: pytest.MonkeyPatch,
    *,
    binary: Path,
    body: Body,
    resume_usage: dict[str, int] | None = None,
    stderr_pause: float = 0.0,
) -> Wire:
    """Put the fake harness side under the SDK, and ``binary`` where the launch resolves the real one.

    The named file runs to its end inside ``Popen``, on the event loop. The SDK calls ``Popen`` and
    then reads the handshake with blocking calls, so the real binary blocks the loop there too. The
    SDK's drain of the binary's stderr starts its first read ``stderr_pause`` seconds late.
    """
    wire = Wire(resume_usage=resume_usage)

    def popen(args: list[str], **options: Any) -> MagicMock:
        env = options.get("env")
        wire.popen_argv, wire.popen_env = list(args), dict(env) if env is not None else None
        wire.popen_process_wait = float(getattr(local_connection, PROCESS_WAIT))
        done = subprocess.run(
            list(args),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            env=env,
            timeout=BINARY_TIMEOUT_SECONDS,
            check=False,
        )
        wire.binary_exit = done.returncode
        wire.process = _process(wire, spawned=done.returncode == 0, stderr=done.stderr, stderr_pause=stderr_pause)
        return wire.process

    async def connect(url: str, *, additional_headers: dict[str, str], **_options: Any) -> FakeHarnessSocket:
        wire.headers = dict(additional_headers)
        if url != f"ws://localhost:{HARNESS_PORT}/" or additional_headers.get("x-goog-api-key") != HARNESS_KEY:
            raise OSError(f"the harness refused a websocket to {url}")
        wire.socket = FakeHarnessSocket(wire, body)
        return wire.socket

    fake_subprocess = SimpleNamespace(Popen=popen, PIPE=subprocess.PIPE, TimeoutExpired=subprocess.TimeoutExpired)
    fake_websockets = SimpleNamespace(
        connect=connect, ConnectionClosed=websockets.ConnectionClosed, WebSocketException=websockets.WebSocketException
    )
    monkeypatch.setattr(local_connection, "subprocess", fake_subprocess)
    monkeypatch.setattr(local_connection, "websockets", fake_websockets)
    monkeypatch.setattr("coder_eval_antigravity.launch.packaged_binary", lambda: str(binary))
    return wire
