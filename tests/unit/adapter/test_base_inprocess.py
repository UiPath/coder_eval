"""`coder_eval_adapter.base` driven in-process: an `Adapter` served over an in-memory reader.

The protocol and stderr writers are one list, so the order of the end mark and `turn_end` is
exact here; `test_base.py` runs the same cases through the launcher in a child process.
"""

from __future__ import annotations

import asyncio
import contextlib
import importlib.metadata
import json
import os
import signal
import threading
import time
from collections import deque
from collections.abc import Awaitable, Callable
from typing import Any

import pytest

from coder_eval_adapter import base


class Wire:
    """The protocol and stderr lines an adapter wrote, in the order it wrote them."""

    def __init__(self) -> None:
        self.events: list[tuple[str, str]] = []
        self.tool_called = asyncio.Event()
        self.turn_ended = asyncio.Event()

    def protocol(self, text: str) -> None:
        self.events.append(("out", text))
        method = json.loads(text).get("method")
        if method == base.TOOL_CALL:
            self.tool_called.set()
        if method == base.TURN_END:
            self.turn_ended.set()

    def stderr(self, text: str) -> None:
        self.events.append(("err", text))

    @property
    def out(self) -> list[dict[str, Any]]:
        return [json.loads(text) for source, text in self.events if source == "out"]

    @property
    def err(self) -> list[str]:
        return [text for source, text in self.events if source == "err"]

    def params(self, method: str) -> list[dict[str, Any]]:
        return [line["params"] for line in self.out if line.get("method") == method]


type Body = Callable[[Scripted, base.Turn], Awaitable[None]]


async def _complete(adapter: Scripted, turn: base.Turn) -> None:
    adapter.notify({"method": "x", "params": {"prompt": turn.prompt}})


class Scripted(base.Adapter):
    def __init__(self, wire: Wire, body: Body = _complete) -> None:
        super().__init__(wire.protocol, wire.stderr)
        self.body = body
        self.started = asyncio.Event()
        self.prepared_before_ready: bool | None = None
        self.wire = wire

    def prepare(self) -> None:
        self.prepared_before_ready = not self.wire.params(base.READY)

    async def run_turn(self, turn: base.Turn) -> None:
        self.started.set()
        await self.body(self, turn)


def credentials(values: dict[str, str] | None = None, pinned: list[str] | None = None) -> dict[str, Any]:
    return {"type": base.CREDENTIALS, "values": values or {}, "pinned": pinned or []}


def turn_request(turn: int = 1, attempt: int = 1, **fields: Any) -> dict[str, Any]:
    return {
        "type": base.TURN,
        "turn": turn,
        "attempt": attempt,
        "nonce": f"nonce-{turn}-{attempt}",
        "turn_timeout_s": 10.0,
        "interrupt_seconds": 0.1,
        "prompt": "do it",
        **fields,
    }


def feed(reader: asyncio.StreamReader, *lines: dict[str, Any] | str) -> None:
    for line in lines:
        reader.feed_data((line if isinstance(line, str) else json.dumps(line)).encode() + b"\n")


async def served(adapter: Scripted, *lines: dict[str, Any] | str, limit: int = base.REQUEST_LIMIT_BYTES) -> int:
    """Serve ``lines`` as a host sends them: a line after a turn request waits for its `TURN_END`."""
    reader = asyncio.StreamReader(limit=limit)
    serving = asyncio.create_task(adapter.serve(reader))
    for line in lines:
        adapter.wire.turn_ended.clear()
        feed(reader, line)
        if isinstance(line, dict) and line.get("type") == base.TURN:
            ended = asyncio.create_task(adapter.wire.turn_ended.wait())
            await asyncio.wait({serving, ended}, timeout=5, return_when=asyncio.FIRST_COMPLETED)
            ended.cancel()
    reader.feed_eof()
    return await asyncio.wait_for(serving, 5)


@pytest.fixture(autouse=True)
def _quick_settle(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(base, "SETTLE_FLOOR_SECONDS", 0.05)
    monkeypatch.setattr(base, "CANCEL_SECONDS", 0.1)


async def test_ready_then_the_credentials_then_initialized_with_the_pinned_versions() -> None:
    wire = Wire()
    adapter = Scripted(wire)
    code = await served(adapter, credentials({"K": "v"}, ["pytest", "no-such-distribution-x"]))
    assert code == 0
    assert wire.params(base.READY) == [{"pid": os.getpid()}]
    versions = {"pytest": importlib.metadata.version("pytest"), "no-such-distribution-x": None}
    assert wire.params(base.INITIALIZED) == [{"versions": versions}]
    assert adapter.prepared_before_ready is True
    assert adapter.credentials == {"K": "v"}
    assert wire.err[-1] == f"{base.DIAGNOSTIC_PREFIX} shutdown (stdin closed)"


async def test_a_turn_writes_its_lines_then_the_end_mark_then_turn_end() -> None:
    wire = Wire()
    assert await served(Scripted(wire), credentials(), turn_request(), {"type": base.SHUTDOWN}) == 0
    after_init = wire.events[2:]
    assert after_init[0] == ("out", json.dumps({"method": "x", "params": {"prompt": "do it"}}))
    assert after_init[1] == ("err", f"{base.END_MARK_PREFIX} nonce-1-1")
    end = json.loads(after_init[2][1])
    assert end == {
        "method": base.TURN_END,
        "params": {
            "turn": 1,
            "attempt": 1,
            "nonce": "nonce-1-1",
            "result": "completed",
            "error": None,
            "child_exit": None,
        },
    }
    assert wire.err[-1] == f"{base.DIAGNOSTIC_PREFIX} shutdown (asked)"


async def test_two_turns_are_served_by_one_adapter() -> None:
    wire = Wire()
    assert await served(Scripted(wire), credentials(), turn_request(1), turn_request(2)) == 0
    assert [end["turn"] for end in wire.params(base.TURN_END)] == [1, 2]


async def _wait_for_stop(adapter: Scripted, turn: base.Turn) -> None:
    await turn.stop.wait()


async def _started(adapter: Scripted) -> tuple[asyncio.StreamReader, asyncio.Task[int]]:
    reader = asyncio.StreamReader()
    feed(reader, credentials(), turn_request())
    serving = asyncio.create_task(adapter.serve(reader))
    await asyncio.wait_for(adapter.started.wait(), 5)
    return reader, serving


async def _interactive(adapter: Scripted, *after_start: dict[str, Any] | str) -> int:
    """Feed ``after_start`` while the turn runs, and close the input once the turn ended."""
    reader, serving = await _started(adapter)
    feed(reader, *after_start)
    ended = asyncio.create_task(adapter.wire.turn_ended.wait())
    await asyncio.wait({serving, ended}, timeout=5, return_when=asyncio.FIRST_COMPLETED)
    ended.cancel()
    reader.feed_eof()
    return await asyncio.wait_for(serving, 5)


async def test_a_stop_during_a_turn_ends_it_stopped() -> None:
    wire = Wire()
    assert await _interactive(Scripted(wire, _wait_for_stop), {"type": base.STOP, "turn": 1, "attempt": 1}) == 0
    assert wire.params(base.TURN_END)[0]["result"] == "stopped"
    assert f"{base.DIAGNOSTIC_PREFIX} stop set" in wire.err


async def test_a_close_sets_the_close_latch_only() -> None:
    async def wait_close(adapter: Scripted, turn: base.Turn) -> None:
        await turn.close.wait()
        assert not turn.stopped

    wire = Wire()
    assert await _interactive(Scripted(wire, wait_close), {"type": base.CLOSE, "turn": 1, "attempt": 1}) == 0
    assert wire.params(base.TURN_END)[0]["result"] == "completed"


@pytest.mark.parametrize(
    "stop",
    [{"type": base.STOP, "turn": 2, "attempt": 1}, {"type": base.CLOSE, "turn": 1, "attempt": 2}],
    ids=["another-turn", "another-attempt"],
)
async def test_a_stop_or_close_for_another_request_is_ignored(stop: dict[str, Any]) -> None:
    async def finish_soon(adapter: Scripted, turn: base.Turn) -> None:
        await asyncio.sleep(0.2)

    wire = Wire()
    assert await _interactive(Scripted(wire, finish_soon), stop) == 0
    assert wire.params(base.TURN_END)[0]["result"] == "completed"
    assert f"{base.DIAGNOSTIC_PREFIX} {stop['type']} for no turn in flight; ignored" in wire.err


async def test_a_stop_between_turns_is_ignored() -> None:
    wire = Wire()
    code = await served(Scripted(wire), credentials(), {"type": base.STOP, "turn": 1, "attempt": 1}, turn_request())
    assert code == 0
    assert wire.params(base.TURN_END)[0]["result"] == "completed"


async def test_a_body_that_raises_ends_the_turn_in_error() -> None:
    async def raises(adapter: Scripted, turn: base.Turn) -> None:
        raise RuntimeError("boom")

    wire = Wire()
    assert await served(Scripted(wire, raises), credentials(), turn_request()) == 0
    end = wire.params(base.TURN_END)[0]
    assert (end["result"], end["error"]) == ("error", "the turn raised RuntimeError: boom")


async def test_a_body_that_raises_after_the_stop_ends_stopped() -> None:
    async def raises_on_stop(adapter: Scripted, turn: base.Turn) -> None:
        await turn.stop.wait()
        raise RuntimeError("torn down")

    wire = Wire()
    assert await _interactive(Scripted(wire, raises_on_stop), {"type": base.STOP, "turn": 1, "attempt": 1}) == 0
    assert wire.params(base.TURN_END)[0]["result"] == "stopped"
    assert any("the turn raised after the stop: RuntimeError('torn down')" in line for line in wire.err)


async def test_a_body_that_cancels_itself_ends_in_error() -> None:
    async def cancels(adapter: Scripted, turn: base.Turn) -> None:
        raise asyncio.CancelledError

    wire = Wire()
    assert await served(Scripted(wire, cancels), credentials(), turn_request()) == 0
    end = wire.params(base.TURN_END)[0]
    assert (end["result"], end["error"]) == ("error", "the turn was cancelled")


async def test_a_body_that_ignores_the_stop_is_cancelled_and_ends_stopped() -> None:
    async def ignores_the_stop(adapter: Scripted, turn: base.Turn) -> None:
        await asyncio.sleep(60)

    wire = Wire()
    assert await _interactive(Scripted(wire, ignores_the_stop), {"type": base.STOP, "turn": 1, "attempt": 1}) == 0
    assert wire.params(base.TURN_END)[0]["result"] == "stopped"
    assert f"{base.DIAGNOSTIC_PREFIX} the turn did not return after the stop; cancelled" in wire.err


async def test_a_body_that_survives_the_cancel_is_stuck_and_the_adapter_exits_3() -> None:
    release = asyncio.Event()

    async def survives(adapter: Scripted, turn: base.Turn) -> None:
        while not release.is_set():
            try:
                await release.wait()
            except asyncio.CancelledError:
                continue

    wire = Wire()
    try:
        code = await _interactive(Scripted(wire, survives), {"type": base.STOP, "turn": 1, "attempt": 1})
    finally:
        release.set()
    assert code == base.EXIT_STUCK
    end = wire.params(base.TURN_END)[0]
    assert (end["result"], end["error"]) == ("stuck", "the turn did not end after the cancel")
    assert wire.err[-2] == f"{base.END_MARK_PREFIX} nonce-1-1"


@pytest.mark.parametrize(
    ("line", "why"),
    [
        (turn_request(2), "a turn request during a turn"),
        ({"type": "dance"}, "an unknown request 'dance'"),
        (credentials(), "an unknown request 'credentials'"),
        ("{not json", "a request line that is not JSON"),
    ],
    ids=["second-turn", "unknown-type", "second-credentials", "malformed"],
)
async def test_a_protocol_error_during_a_turn_stops_it_and_exits_2(line: dict[str, Any] | str, why: str) -> None:
    wire = Wire()
    assert await _interactive(Scripted(wire, _wait_for_stop), line) == base.EXIT_PROTOCOL
    assert wire.params(base.TURN_END)[0]["result"] == "stopped"
    assert wire.err[-1] == f"{base.DIAGNOSTIC_PREFIX} protocol error: {why}; exiting"


async def test_a_request_whose_handling_raises_stops_the_turn_and_exits_2() -> None:
    class Unwritable(Wire):
        def stderr(self, text: str) -> None:
            if text.endswith("ignored"):
                raise BrokenPipeError("stderr is gone")
            super().stderr(text)

    wire = Unwritable()
    stop = {"type": base.STOP, "turn": 2, "attempt": 1}
    assert await _interactive(Scripted(wire, _wait_for_stop), stop) == base.EXIT_PROTOCOL
    assert wire.params(base.TURN_END)[0]["result"] == "stopped"
    why = "a request that could not be read: BrokenPipeError('stderr is gone')"
    assert wire.err[-1] == f"{base.DIAGNOSTIC_PREFIX} protocol error: {why}; exiting"


async def test_stdin_closed_during_a_turn_stops_it_and_then_shuts_down() -> None:
    wire = Wire()
    reader, serving = await _started(Scripted(wire, _wait_for_stop))
    reader.feed_eof()
    assert await asyncio.wait_for(serving, 5) == 0
    assert wire.params(base.TURN_END)[0]["result"] == "stopped"
    assert wire.err[-1] == f"{base.DIAGNOSTIC_PREFIX} shutdown (stdin closed)"


@pytest.mark.parametrize(
    ("lines", "why"),
    [
        ([turn_request()], "the first request is not the credentials"),
        (["{not json"], "a request line that is not JSON"),
        ([credentials(), "{not json"], "a request line that is not JSON"),
        ([credentials(), "[1, 2]"], "a request line that is not a JSON object"),
        ([credentials(), {"type": "dance"}], "an unknown request 'dance'"),
        ([credentials(), credentials()], "an unknown request 'credentials'"),
        ([{"type": base.CREDENTIALS, "values": {"K": 1}, "pinned": []}], "the credentials are not names and texts"),
        ([{"type": base.CREDENTIALS, "values": {}, "pinned": "pytest"}], "the pinned names are not a list of texts"),
        ([credentials(), {**turn_request(), "nonce": 7}], "the turn request has no text 'nonce'"),
        ([credentials(), {**turn_request(), "turn": True}], "the turn request has no number 'turn'"),
        ([credentials(), {**turn_request(), "request": []}], "the turn request has no mapping 'request'"),
        ([credentials(), {**turn_request(), "withheld": "K"}], "the turn request has no list 'withheld'"),
        (
            [credentials(), {**turn_request(), "interrupt_seconds": 10**400}],
            "a request that could not be read: OverflowError('int too large to convert to float')",
        ),
        ([credentials(), {"type": base.TOOL_RESULT, "call_id": "c", "text": 3}], "a tool result with no text"),
    ],
    ids=[
        "not-credentials-first",
        "malformed-first",
        "malformed-later",
        "not-an-object",
        "unknown-type",
        "second-credentials",
        "bad-credential-values",
        "bad-pinned",
        "bad-nonce",
        "a-bool-turn",
        "bad-request-data",
        "bad-withheld",
        "a-number-too-large",
        "bad-tool-result",
    ],
)
async def test_a_protocol_error_exits_2(lines: list[dict[str, Any] | str], why: str) -> None:
    wire = Wire()
    assert await served(Scripted(wire), *lines) == base.EXIT_PROTOCOL
    assert wire.err[-1] == f"{base.DIAGNOSTIC_PREFIX} protocol error: {why}; exiting"
    assert not wire.params(base.TURN_END)


async def test_a_request_line_over_the_limit_exits_2() -> None:
    wire = Wire()
    code = await served(Scripted(wire), credentials(), json.dumps({"type": base.SHUTDOWN, "pad": "x" * 200}), limit=64)
    assert code == base.EXIT_PROTOCOL
    assert wire.err[-1].startswith(f"{base.DIAGNOSTIC_PREFIX} protocol error: a request line over the limit")


async def test_stdin_closed_before_the_credentials_shuts_down() -> None:
    wire = Wire()
    assert await served(Scripted(wire)) == 0
    assert not wire.params(base.INITIALIZED)


async def test_the_base_prepare_patches_nothing() -> None:
    class Plain(base.Adapter):
        async def run_turn(self, turn: base.Turn) -> None:
            return None

    wire = Wire()
    plain = Plain(wire.protocol, wire.stderr)
    reader = asyncio.StreamReader()
    feed(reader, credentials())
    reader.feed_eof()
    assert await plain.serve(reader) == 0
    assert wire.params(base.INITIALIZED) == [{"versions": {}}]


async def test_a_prepare_that_raises_escapes_serve_before_ready() -> None:
    class Failing(Scripted):
        def prepare(self) -> None:
            raise RuntimeError("no patch")

    wire = Wire()
    with pytest.raises(RuntimeError, match="no patch"):
        await served(Failing(wire), credentials())
    assert not wire.events


async def test_a_signal_between_turns_is_ignored_and_during_a_turn_ends_it_in_error() -> None:
    async def signalled(adapter: Scripted, turn: base.Turn) -> None:
        if turn.turn == 1:
            adapter.on_signal(signal.SIGTERM)
            await turn.stop.wait()

    wire = Wire()
    adapter = Scripted(wire, signalled)
    adapter.on_signal(signal.SIGINT)
    assert await served(adapter, credentials(), turn_request(1), turn_request(2)) == 0
    assert f"{base.DIAGNOSTIC_PREFIX} SIGINT between turns; ignored" in wire.err
    assert f"{base.DIAGNOSTIC_PREFIX} SIGTERM during the turn; the turn stops" in wire.err
    first, second = wire.params(base.TURN_END)
    assert (first["result"], first["error"]) == ("error", "the adapter got SIGTERM during the turn")
    assert (second["result"], second["error"]) == ("completed", None)


async def test_a_tool_call_goes_to_the_host_and_its_result_comes_back() -> None:
    answers: list[str] = []

    async def calls(adapter: Scripted, turn: base.Turn) -> None:
        answers.append(await adapter.call_tool("verdict", {"pass": True}))

    wire = Wire()
    reader = asyncio.StreamReader()
    feed(reader, credentials(), turn_request())
    serving = asyncio.create_task(Scripted(wire, calls).serve(reader))
    await asyncio.wait_for(wire.tool_called.wait(), 5)
    call = wire.params(base.TOOL_CALL)[0]
    assert (call["name"], call["arguments"]) == ("verdict", {"pass": True})
    feed(reader, {"type": base.TOOL_RESULT, "call_id": "unknown", "text": "x"})
    feed(reader, {"type": base.TOOL_RESULT, "call_id": call["call_id"], "text": "ok"})
    reader.feed_eof()
    assert await asyncio.wait_for(serving, 5) == 0
    assert answers == ["ok"]
    assert f"{base.DIAGNOSTIC_PREFIX} tool_result for no call in flight; ignored" in wire.err


async def test_the_child_is_named_on_stderr_and_its_exit_ends_up_on_that_turn_only() -> None:
    async def spawns(adapter: Scripted, turn: base.Turn) -> None:
        if turn.turn == 1:
            adapter.child_spawned(4242)
            adapter.child_exited(3)

    wire = Wire()
    assert await served(Scripted(wire, spawns), credentials(), turn_request(1), turn_request(2)) == 0
    assert f"{base.CHILD_PREFIX} 4242" in wire.err
    assert [end["child_exit"] for end in wire.params(base.TURN_END)] == [3, None]


async def test_a_raw_line_is_written_as_is() -> None:
    async def raw(adapter: Scripted, turn: base.Turn) -> None:
        adapter.emit_line('{"type":"assistant"}')
        adapter.err("vendor stderr")

    wire = Wire()
    assert await served(Scripted(wire, raw), credentials(), turn_request()) == 0
    assert ("out", '{"type":"assistant"}') in wire.events
    assert ("err", "vendor stderr") in wire.events


@pytest.mark.parametrize("method", [base.READY, base.INITIALIZED, base.TURN_END, base.TOOL_CALL, base.STDIN_LINE])
def test_every_control_line_starts_with_the_prefix_the_host_sniffs(method: str) -> None:
    wire = Wire()
    Scripted(wire).control(method, text='a "quoted" value', nested={"k": [1, 2]})
    ((_, line),) = wire.events
    assert line.startswith(base.CONTROL_PREFIX)
    assert json.loads(line) == {"method": method, "params": {"text": 'a "quoted" value', "nested": {"k": [1, 2]}}}


def test_a_turn_exposes_the_request_fields() -> None:
    turn = base.Turn(
        turn_request(
            3,
            2,
            turn_timeout_s=None,
            path_prepend=["/p"],
            withheld=["W"],
            launch_env={"A": "1"},
            credential_env=["K"],
            tools=[{"name": "t"}],
            methods={"session": "x/session"},
            request={"codex_home": "/h"},
        )
    )
    assert (turn.turn, turn.attempt, turn.nonce, turn.prompt) == (3, 2, "nonce-3-2", "do it")
    assert (turn.turn_timeout_s, turn.interrupt_seconds) == (None, 0.1)
    assert (turn.path_prepend, turn.withheld, turn.credential_env) == (("/p",), ("W",), ("K",))
    assert (turn.launch_env, turn.methods, turn.data) == ({"A": "1"}, {"session": "x/session"}, {"codex_home": "/h"})
    assert turn.tools == ({"name": "t"},)
    assert not turn.stopped


def test_a_minimal_turn_defaults_every_optional_field_to_empty() -> None:
    turn = base.Turn(turn_request())
    assert (turn.path_prepend, turn.withheld, turn.credential_env, turn.tools) == ((), (), (), ())
    assert (turn.launch_env, turn.methods, turn.data) == ({}, {}, {})


def test_merged_env_fills_the_credentials_and_blanks_the_withheld_last(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PATH", "/bin")
    monkeypatch.setenv("KEPT", "1")
    turn = base.Turn(
        turn_request(
            launch_env={"A": "1", "W": "launch"},
            credential_env=["K", "W"],
            path_prepend=["/first", "/second"],
            withheld=["W"],
        )
    )
    env = base.merged_env(turn, {"K": "secret", "W": "credential"})
    assert (env["A"], env["K"], env["W"], env["KEPT"]) == ("1", "secret", "", "1")
    assert env["PATH"] == os.pathsep.join(["/first", "/second", "/bin"])


def test_merged_env_with_no_path_takes_the_prepend_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PATH")
    assert base.merged_env(base.Turn(turn_request(path_prepend=["/only"])), {})["PATH"] == "/only"


def test_merged_env_with_no_prepend_keeps_the_path(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PATH", "/bin")
    assert base.merged_env(base.Turn(turn_request()), {})["PATH"] == "/bin"


def test_merged_env_refuses_a_credential_it_was_not_given() -> None:
    with pytest.raises(base.MissingCredentialError, match="missing credential K"):
        base.merged_env(base.Turn(turn_request(credential_env=["K"])), {})


def test_a_tee_deque_writes_each_line_to_stderr_and_keeps_the_sdk_bound() -> None:
    written: list[str] = []
    tee = base.TeeDeque(deque(["old"], maxlen=2), written.append)
    tee.append("one")
    tee.append("two")
    assert (list(tee), tee.maxlen, written) == (["one", "two"], 2, ["one", "two"])


def test_a_line_pump_writes_whole_lines() -> None:
    read_end, write_end = os.pipe()
    try:
        pump = base.LinePump()
        write = pump.writer(write_end)
        write("one\n")
        write("two\r\n")
        write("bad \udc80")
        pump.flush()
        os.close(write_end)
        with os.fdopen(read_end, "rb") as reader:
            assert reader.read() == b"one\ntwo\nbad ?\n"
    finally:
        for fd in (read_end, write_end):
            with contextlib.suppress(OSError):
                os.close(fd)


def test_a_write_returns_while_the_reader_stalls_and_every_line_arrives_in_order() -> None:
    lines = [f"{i:05d} {'x' * 1017}" for i in range(10_000)]
    read_end, write_end = os.pipe()
    received: list[bytes] = []

    def read_all() -> None:
        while chunk := os.read(read_end, 64 * 1024):
            received.append(chunk)

    pump = base.LinePump()
    write = pump.writer(write_end)
    writing = threading.Thread(target=lambda: [write(line) for line in lines], daemon=True)
    reading = threading.Thread(target=read_all, daemon=True)
    try:
        writing.start()
        writing.join(1.0)
        returned = not writing.is_alive()
        reading.start()
        writing.join(5)
        pump.flush()
        os.close(write_end)
        reading.join(5)
    finally:
        for fd in (read_end, write_end):
            with contextlib.suppress(OSError):
                os.close(fd)
    assert returned
    assert b"".join(received) == b"".join(f"{line}\n".encode() for line in lines)


def test_one_pump_writes_both_descriptors_in_call_order(monkeypatch: pytest.MonkeyPatch) -> None:
    """The first descriptor's writes are slow, so a drain per descriptor would write the second's first."""
    real_write = os.write
    first_read, first_write = os.pipe()
    second_read, second_write = os.pipe()
    written: list[tuple[int, bytes]] = []

    def recording(fd: int, data: bytes) -> int:
        if fd == first_write:
            time.sleep(0.01)
        count = real_write(fd, data)
        if fd in (first_write, second_write):
            written.append((fd, bytes(data[:count])))
        return count

    monkeypatch.setattr(base.os, "write", recording)
    calls = [(fd, f"{name}{i}") for i in range(5) for fd, name in ((first_write, "a"), (second_write, "b"))]
    try:
        pump = base.LinePump()
        writers = {first_write: pump.writer(first_write), second_write: pump.writer(second_write)}
        for fd, text in calls:
            writers[fd](text)
        pump.flush()
        os.close(first_write)
        os.close(second_write)
        with os.fdopen(first_read, "rb") as first, os.fdopen(second_read, "rb") as second:
            assert (first.read(), second.read()) == (b"a0\na1\na2\na3\na4\n", b"b0\nb1\nb2\nb3\nb4\n")
    finally:
        for fd in (first_read, first_write, second_read, second_write):
            with contextlib.suppress(OSError):
                os.close(fd)
    assert written == [(fd, f"{text}\n".encode()) for fd, text in calls]


def test_a_closed_read_end_ends_the_drain_and_the_flush_returns_at_once() -> None:
    read_end, write_end = os.pipe()
    os.close(read_end)
    try:
        pump = base.LinePump()
        write = pump.writer(write_end)
        write("to a host that has gone")
        started = time.monotonic()
        pump.flush()
        assert time.monotonic() - started < 1.0
        write("dropped")
    finally:
        os.close(write_end)


def test_a_flush_gives_up_after_its_timeout_when_the_host_does_not_read() -> None:
    read_end, write_end = os.pipe()
    pump = base.LinePump()
    write = pump.writer(write_end)
    filling = threading.Thread(target=lambda: [write("x" * 1023) for _ in range(1024)], daemon=True)
    try:
        filling.start()
        filling.join(1.0)
        started = time.monotonic()
        pump.flush(timeout=0.1)
        assert time.monotonic() - started < 1.0
    finally:
        os.close(read_end)
        pump.flush()
        filling.join(1.0)
        os.close(write_end)


def _run_over_a_pipe(adapter: base.Adapter, *lines: dict[str, Any]) -> int:
    """Run ``adapter`` on a pipe that holds ``lines`` and stays open, as a host's stdin does."""
    read_end, write_end = os.pipe()
    try:
        os.write(write_end, b"".join(json.dumps(line).encode() + b"\n" for line in lines))
        return base.run(adapter, read_end)
    finally:
        os.close(write_end)


def test_run_serves_the_descriptor_until_shutdown() -> None:
    wire = Wire()
    assert _run_over_a_pipe(Scripted(wire), credentials(), turn_request(), {"type": base.SHUTDOWN}) == 0
    assert wire.params(base.TURN_END)[0]["result"] == "completed"


def test_run_reports_an_adapter_that_fails_and_exits_1() -> None:
    class Failing(Scripted):
        def prepare(self) -> None:
            raise RuntimeError("no patch")

    wire = Wire()
    assert _run_over_a_pipe(Failing(wire), credentials()) == base.EXIT_FAILED
    assert wire.err[0] == f"{base.DIAGNOSTIC_PREFIX} the adapter failed: RuntimeError('no patch')"
    assert "Traceback" in wire.err[1]


def test_run_on_a_host_without_loop_signal_handlers_serves(monkeypatch: pytest.MonkeyPatch) -> None:
    """The Windows arm: the handlers go through `signal.signal`, and a SIGINT still stops the turn.

    The loop refuses `add_signal_handler`, as the Proactor loop does, so only that arm can pass.
    """

    def refused(*_args: object) -> None:
        raise NotImplementedError

    monkeypatch.setattr(base.spawn, "POSIX", False)
    monkeypatch.setattr(asyncio.SelectorEventLoop, "add_signal_handler", refused)
    saved = {signum: signal.getsignal(signum) for signum in (signal.SIGINT, signal.SIGTERM)}
    during: list[object] = []

    async def interrupted(adapter: Scripted, turn: base.Turn) -> None:
        during.append(signal.getsignal(signal.SIGINT))
        signal.raise_signal(signal.SIGINT)
        await turn.stop.wait()

    wire = Wire()
    lines = (credentials(), turn_request(), {"type": base.SHUTDOWN})
    try:
        assert _run_over_a_pipe(Scripted(wire, interrupted), *lines) == 0
    finally:
        for signum, handler in saved.items():
            signal.signal(signum, handler)
    assert during != [saved[signal.SIGINT]]
    assert wire.params(base.TURN_END)[0]["error"] == "the adapter got SIGINT during the turn"


def test_run_reads_a_request_split_across_two_writes() -> None:
    data = b"".join(
        json.dumps(line).encode() + b"\n" for line in (credentials(), turn_request(), {"type": base.SHUTDOWN})
    )
    half = len(data) // 2
    read_end, write_end = os.pipe()
    rest = threading.Timer(0.1, os.write, (write_end, data[half:]))
    try:
        os.write(write_end, data[:half])
        rest.start()
        wire = Wire()
        assert base.run(Scripted(wire), read_end) == 0
    finally:
        rest.join()
        os.close(write_end)
    assert wire.params(base.TURN_END)[0]["result"] == "completed"


def test_the_pump_closes_the_request_descriptor_at_eof() -> None:
    read_end, write_end = os.pipe()
    try:
        os.write(
            write_end, b"".join(json.dumps(line).encode() + b"\n" for line in (credentials(), {"type": base.SHUTDOWN}))
        )
        assert base.run(Scripted(Wire()), read_end) == 0
    finally:
        os.close(write_end)
    for pump in [thread for thread in threading.enumerate() if thread.name == "coder-eval-adapter-requests"]:
        pump.join(1)
    with pytest.raises(OSError, match=r"Bad file descriptor|The handle is invalid"):
        os.fstat(read_end)


def test_a_requests_pipe_that_fails_to_read_fails_the_run(monkeypatch: pytest.MonkeyPatch) -> None:
    """The read error reaches `serve`, as the old pipe transport sent it; the adapter does not hang."""

    def broken(fd: int, size: int) -> bytes:
        raise OSError(5, "Input/output error")

    monkeypatch.setattr(base.os, "read", broken)
    wire = Wire()
    assert _run_over_a_pipe(Scripted(wire), credentials()) == base.EXIT_FAILED
    assert wire.err[0] == f"{base.DIAGNOSTIC_PREFIX} the adapter failed: OSError(5, 'Input/output error')"
