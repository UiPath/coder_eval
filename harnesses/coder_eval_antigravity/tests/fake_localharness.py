"""An out-of-process `localharness`: the binary's side of the wire, for the adapter in its own process.

The adapter's SDK spawns the script `write_fake_localharness` writes, as it spawns the real binary,
and the script runs `main`. It reads the length-prefixed `InputConfig` on stdin, serves a websocket
on loopback, writes the `OutputConfig` (port and key) length-prefixed on stdout, and answers the
`InitializeConversationEvent` the way the binary does: it creates or resumes the conversation, and
refuses a RESUME of one never saved, a CREATE_ONLY of one already saved, and a websocket opened
with another key. Each prompt runs the named body factory of `antigravity_fake_harness`. It exits
when its socket closes, as the binary does: a fake that kept running would make every turn wait
out the SDK's process-wait bound. What it saw goes to `AUDIT_NAME` beside it.
"""

from __future__ import annotations

import asyncio
import json
import os
import struct
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import antigravity_fake_harness as bodies
import websockets
from antigravity_fake_harness import HARNESS_KEY, MISSING, ScriptedHarness
from google.antigravity.proto import localharness_pb2 as wire_pb
from google.protobuf import json_format
from websockets.asyncio.server import ServerConnection, serve

from coder_eval.testing.conformance import write_program


AUDIT_NAME = "fake-localharness-audit.json"
"""What the fake writes beside itself; never the kit's own ``audit.json``."""

SCRIPT_NAME = "localharness"
"""The program name `write_fake_localharness` writes, which the launch names as the binary."""

BAD_KEY_CODE = 4001
"""The close code a websocket opened with another key gets."""

_LAUNCHER = """import json, sys
sys.path.insert(0, {tests!r})
import fake_localharness
fake_localharness.main(json.loads({options!r}))
"""


def write_fake_localharness(
    directory: Path,
    body: str = "reply",
    args: dict[str, Any] | None = None,
    *,
    note: str | None = None,
    resume_usage: dict[str, int] | None = None,
    answered_key: str = HARNESS_KEY,
) -> Path:
    """Write the fake binary through `write_program` and return its path: ``directory/localharness``,
    ``localharness.exe`` on Windows.

    ``body`` names a body factory of `antigravity_fake_harness`, called with ``args``. ``note`` is
    one line the binary writes on its stderr as it starts. ``resume_usage`` is the cumulative usage
    it answers a RESUME with. ``answered_key`` is the key its `OutputConfig` names; any other
    than `HARNESS_KEY` makes it refuse the websocket the SDK opens with it.
    """
    directory.mkdir(parents=True, exist_ok=True)
    options = {
        "audit": str(directory / AUDIT_NAME),
        "body": body,
        "args": args or {},
        "note": note,
        "resume_usage": resume_usage,
        "answered_key": answered_key,
    }
    source = _LAUNCHER.format(tests=str(Path(__file__).parent), options=json.dumps(options))
    return write_program(directory, SCRIPT_NAME, source)


@dataclass(frozen=True, slots=True)
class FakeAudit:
    """What the fake binary saw: its own process, the SDK's input, and every event on its socket."""

    argv: list[str]
    cwd: str
    env: dict[str, str]
    input_config: wire_pb.InputConfig
    headers: dict[str, str]
    init: wire_pb.HarnessConfig | None
    inputs: list[wire_pb.InputEvent] = field(default_factory=list)

    @property
    def prompts(self) -> list[str]:
        return ["".join(part.text for part in event.user_input.parts) for event in self._of("user_input")]

    @property
    def halts(self) -> int:
        return len(self._of("halt_request"))

    def _of(self, kind: str) -> list[wire_pb.InputEvent]:
        return [event for event in self.inputs if event.WhichOneof("event") == kind]


def read_fake_audit(directory: Path) -> FakeAudit:
    """The audit the fake binary in ``directory`` wrote.

    Raises:
        FileNotFoundError: the binary never ran.
    """
    seen = json.loads((directory / AUDIT_NAME).read_text(encoding="utf-8"))
    init = seen["init"]
    return FakeAudit(
        argv=list(seen["argv"]),
        cwd=str(seen["cwd"]),
        env=dict(seen["env"]),
        input_config=json_format.ParseDict(seen["input_config"], wire_pb.InputConfig()),
        headers=dict(seen["headers"]),
        init=None if init is None else json_format.ParseDict(init, wire_pb.HarnessConfig()),
        inputs=[json_format.ParseDict(event, wire_pb.InputEvent()) for event in seen["inputs"]],
    )


class _Socket(ScriptedHarness):
    def __init__(self, connection: ServerConnection, cascade: str, running: dict[str, int]) -> None:
        super().__init__()
        self._connection = connection
        self.cascade = cascade
        self._running = running

    async def put_event(self, event: wire_pb.OutputEvent) -> None:
        await self._connection.send(json_format.MessageToJson(event))

    async def hang_up(self) -> None:
        await self._connection.close()


class _Binary:
    """One run of the fake: what it was told, what it saw, and when its socket closed."""

    def __init__(self, options: dict[str, Any]) -> None:
        self._audit = Path(options["audit"])
        self._body = getattr(bodies, options["body"])(**options["args"])
        self._resume_usage: dict[str, int] = dict(options["resume_usage"] or {})
        self._answered_key = str(options["answered_key"])
        self._saw: dict[str, Any] = {
            "argv": sys.argv,
            "cwd": str(Path.cwd()),
            "env": dict(os.environ),
            "input_config": {},
            "headers": {},
            "init": None,
            "inputs": [],
        }
        self.closed = asyncio.Event()

    def record(self, **seen: Any) -> None:
        self._saw |= seen
        written = self._audit.with_suffix(".tmp")
        written.write_text(json.dumps(self._saw), encoding="utf-8")
        written.replace(self._audit)

    async def serve(self, connection: ServerConnection) -> None:
        try:
            headers = {name.lower(): value for name, value in connection.request.headers.raw_items()}
            self.record(headers=headers)
            if headers.get("x-goog-api-key") != HARNESS_KEY:
                await connection.close(code=BAD_KEY_CODE, reason="the harness refused the key")
                return
            config = json_format.Parse(await connection.recv(), wire_pb.InitializeConversationEvent()).config
            self.record(init=json_format.MessageToDict(config))
            if (refusal := self._refusal(config)) is not None:
                _say(refusal)
                await connection.close()
                return
            await self._converse(connection, config)
        finally:
            self.closed.set()

    def _refusal(self, config: wire_pb.HarnessConfig) -> str | None:
        """Why the binary refuses this conversation, or ``None``; a conversation it opens with a mode is saved."""
        storage = self._saw["input_config"].get("storageDirectory")
        saved = Path(storage) / f"{config.cascade_id}.db" if storage else None
        mode = config.session_continuation_mode
        if mode == wire_pb.HarnessConfig.RESUME and (saved is None or not saved.exists()):
            return f"conversation {config.cascade_id} {MISSING}"
        if mode == wire_pb.HarnessConfig.CREATE_ONLY and saved is not None and saved.exists():
            return f"conversation {config.cascade_id} already exists"
        if mode != wire_pb.HarnessConfig.SESSION_CONTINUATION_MODE_UNSPECIFIED and saved is not None:
            saved.parent.mkdir(parents=True, exist_ok=True)
            saved.touch()
        return None

    async def _converse(self, connection: ServerConnection, config: wire_pb.HarnessConfig) -> None:
        resumed = config.session_continuation_mode == wire_pb.HarnessConfig.RESUME
        running = dict(self._resume_usage) if resumed else {}
        response = wire_pb.InitializeConversationResponse(cascade_id=config.cascade_id)
        if running:
            response.cumulative_usage.CopyFrom(wire_pb.UsageMetadata(**running))
        await connection.send(json_format.MessageToJson(wire_pb.OutputEvent(initialize_conversation_response=response)))
        socket = _Socket(connection, config.cascade_id, running)
        turns: list[asyncio.Task[None]] = []
        try:
            async for message in connection:
                event = json_format.Parse(message, wire_pb.InputEvent())
                self.record(inputs=[*self._saw["inputs"], json_format.MessageToDict(event)])
                match event.WhichOneof("event"):
                    case "user_input":
                        prompt = "".join(part.text for part in event.user_input.parts)
                        turns.append(asyncio.create_task(self._body(socket, prompt)))
                    case "halt_request":
                        socket.halt()
                    case _:
                        pass
        except websockets.ConnectionClosed:
            pass
        finally:
            for turn in turns:
                turn.cancel()
            await asyncio.gather(*turns, return_exceptions=True)

    async def run(self, note: str | None) -> None:
        if note is not None:
            _say(note)
        (length,) = struct.unpack("<I", sys.stdin.buffer.read(4))
        received = wire_pb.InputConfig()
        received.ParseFromString(sys.stdin.buffer.read(length))
        self.record(input_config=json_format.MessageToDict(received))
        async with serve(self.serve, "127.0.0.1", 0) as server:
            port = next(iter(server.sockets)).getsockname()[1]
            answer = wire_pb.OutputConfig(port=port, api_key=self._answered_key).SerializeToString()
            sys.stdout.buffer.write(struct.pack("<I", len(answer)) + answer)
            sys.stdout.buffer.flush()
            await self.closed.wait()


def _say(text: str) -> None:
    """One line on the binary's stderr, which the SDK tees or quotes."""
    sys.stderr.write(f"{text}\n")
    sys.stderr.flush()


def main(options: dict[str, Any]) -> None:
    """Run the fake binary until the SDK's socket closes."""
    asyncio.run(_Binary(options).run(options["note"]))
