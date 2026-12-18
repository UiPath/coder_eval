"""The protocol through the real launcher: ``python -I run.py <fake adapter>`` in a child, over real pipes.

Each case writes its fake with `coder_eval.testing.write_fake_adapter`, and kills the child in a
``finally``. The in-process twin of each case, which coverage measures, is in
`test_base_inprocess.py`.
"""

from __future__ import annotations

import importlib.metadata
import json
import os
import queue
import signal
import subprocess
import sys
import sysconfig
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import IO, Any

import pytest

import coder_eval_adapter
from coder_eval.testing import FAKE_REQUESTS_NAME, read_fake_requests, write_fake_adapter
from coder_eval_adapter import base


pytestmark = pytest.mark.skipif(os.name != "posix", reason="the launcher moves POSIX descriptors")

LAUNCHER = Path(coder_eval_adapter.__file__).parent / "run.py"
WAIT_SECONDS = 15.0


class Child:
    """One launcher process: its protocol lines in a queue, its stderr lines in a list."""

    def __init__(
        self, adapter_file: Path, *, merged: bool = False, argv: list[str] | None = None, kit: str | None = None
    ) -> None:
        command = argv or [str(adapter_file), "--kit", kit or sysconfig.get_paths()["purelib"]]
        self.proc = subprocess.Popen(
            [sys.executable, "-I", str(LAUNCHER), *command],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT if merged else subprocess.PIPE,
            cwd=adapter_file.parent,
        )
        self.lines: queue.Queue[str | None] = queue.Queue()
        self.stderr: list[str] = []
        self._stderr_grew = threading.Condition()
        assert self.proc.stdout is not None
        self._pumps = [threading.Thread(target=self._pump_stdout, args=(self.proc.stdout,), daemon=True)]
        if self.proc.stderr is not None:
            self._pumps.append(threading.Thread(target=self._pump_stderr, args=(self.proc.stderr,), daemon=True))
        for pump in self._pumps:
            pump.start()

    def _pump_stdout(self, stream: IO[bytes]) -> None:
        for raw in stream:
            self.lines.put(raw.decode().rstrip("\n"))
        self.lines.put(None)

    def _pump_stderr(self, stream: IO[bytes]) -> None:
        for raw in stream:
            with self._stderr_grew:
                self.stderr.append(raw.decode().rstrip("\n"))
                self._stderr_grew.notify_all()

    def expect_stderr(self, text: str) -> None:
        with self._stderr_grew:
            assert self._stderr_grew.wait_for(lambda: text in self.stderr, timeout=WAIT_SECONDS), self.stderr

    def send(self, request: dict[str, Any] | str) -> None:
        assert self.proc.stdin is not None
        self.proc.stdin.write((request if isinstance(request, str) else json.dumps(request)).encode() + b"\n")
        self.proc.stdin.flush()

    def close_stdin(self) -> None:
        assert self.proc.stdin is not None
        self.proc.stdin.close()

    def line(self) -> str | None:
        return self.lines.get(timeout=WAIT_SECONDS)

    def control(self, method: str) -> dict[str, Any]:
        """The params of the next protocol line with ``method``; every line before it must be JSON."""
        while (text := self.line()) is not None:
            payload = json.loads(text)
            if payload.get("method") == method:
                return payload["params"]
        raise AssertionError(f"the child ended before a {method} line; stderr: {self.stderr}")

    def wait(self) -> int:
        code = self.proc.wait(timeout=WAIT_SECONDS)
        for pump in self._pumps:
            pump.join(timeout=WAIT_SECONDS)
        return code

    def remaining(self) -> list[str]:
        """Every protocol line left after the child exited."""
        self.wait()
        found: list[str] = []
        while (text := self.lines.get(timeout=WAIT_SECONDS)) is not None:
            found.append(text)
        return found


@contextmanager
def child(
    tmp_path: Path, body: str = "pass", *, prepare: str = "", merged: bool = False, kit: str | None = None
) -> Iterator[Child]:
    running = Child(write_fake_adapter(tmp_path, body, prepare=prepare), merged=merged, kit=kit)
    try:
        yield running
    finally:
        if running.proc.poll() is None:
            running.proc.kill()
        running.wait()
        for stream in (running.proc.stdin, running.proc.stdout, running.proc.stderr):
            if stream is not None:
                stream.close()


def credentials(values: dict[str, str] | None = None, pinned: list[str] | None = None) -> dict[str, Any]:
    return {"type": base.CREDENTIALS, "values": values or {}, "pinned": pinned or []}


def turn_request(turn: int = 1, **fields: Any) -> dict[str, Any]:
    return {
        "type": base.TURN,
        "turn": turn,
        "attempt": 1,
        "nonce": f"nonce-{turn}",
        "turn_timeout_s": 30.0,
        "interrupt_seconds": 1.5,
        "prompt": "do it",
        **fields,
    }


def recorded_types(tmp_path: Path) -> list[str]:
    return [
        request["type"] if isinstance(request, dict) else request
        for _, request in read_fake_requests(tmp_path / FAKE_REQUESTS_NAME)
    ]


def started(running: Child) -> None:
    running.send(credentials())
    running.control(base.INITIALIZED)
    running.send(turn_request())
    running.control("started")


def test_ready_then_the_credentials_then_initialized_and_a_shutdown_exits_0(tmp_path: Path) -> None:
    with child(tmp_path) as running:
        ready = running.control(base.READY)
        assert ready == {"pid": running.proc.pid}
        running.send(credentials(pinned=["pytest", "no-such-distribution-x"]))
        versions = running.control(base.INITIALIZED)["versions"]
        assert versions == {"pytest": importlib.metadata.version("pytest"), "no-such-distribution-x": None}
        running.send({"type": base.SHUTDOWN})
        assert running.wait() == 0
    assert recorded_types(tmp_path) == [base.CREDENTIALS, base.SHUTDOWN]


def test_the_end_mark_comes_before_turn_end(tmp_path: Path) -> None:
    with child(tmp_path, 'emit({"method": "x", "params": {}})', merged=True) as running:
        running.send(credentials())
        running.send(turn_request())
        running.send({"type": base.SHUTDOWN})
        lines = running.remaining()
    end_mark = lines.index(f"{base.END_MARK_PREFIX} nonce-1")
    turn_end = next(i for i, text in enumerate(lines) if base.TURN_END in text)
    notification = lines.index(json.dumps({"method": "x", "params": {}}))
    assert notification < end_mark < turn_end
    assert json.loads(lines[turn_end])["params"]["result"] == "completed"


def test_a_burst_arrives_whole_then_the_end_mark_then_turn_end_before_the_exit(tmp_path: Path) -> None:
    body = 'for i in range(5000):\n    emit({"method": "n", "params": {"i": i}})'
    with child(tmp_path, body, merged=True) as running:
        running.send(credentials())
        running.send(turn_request())
        running.send({"type": base.SHUTDOWN})
        lines = running.remaining()
        assert running.proc.returncode == 0
    burst = [json.dumps({"method": "n", "params": {"i": i}}) for i in range(5000)]
    end_mark = lines.index(f"{base.END_MARK_PREFIX} nonce-1")
    assert lines[end_mark - len(burst) : end_mark] == burst
    assert json.loads(lines[end_mark + 1])["method"] == base.TURN_END
    assert lines[-1] == f"{base.DIAGNOSTIC_PREFIX} shutdown (asked)"


def test_a_stop_during_a_turn_ends_it_stopped(tmp_path: Path) -> None:
    body = 'emit({"method": "started", "params": {}})\nawait wait_stop()'
    with child(tmp_path, body) as running:
        started(running)
        running.send({"type": base.STOP, "turn": 1, "attempt": 1})
        assert running.control(base.TURN_END)["result"] == "stopped"


def test_a_body_that_raises_ends_the_turn_in_error(tmp_path: Path) -> None:
    with child(tmp_path, 'raise RuntimeError("boom")') as running:
        running.send(credentials())
        running.send(turn_request())
        end = running.control(base.TURN_END)
        assert (end["result"], end["error"]) == ("error", "the turn raised RuntimeError: boom")


def test_a_second_turn_during_a_turn_exits_2(tmp_path: Path) -> None:
    body = 'emit({"method": "started", "params": {}})\nawait wait_stop()'
    with child(tmp_path, body) as running:
        started(running)
        running.send(turn_request(2))
        assert running.wait() == base.EXIT_PROTOCOL
        assert f"{base.DIAGNOSTIC_PREFIX} protocol error: a turn request during a turn; exiting" in running.stderr


@pytest.mark.parametrize(
    "first",
    [json.dumps(turn_request()), "{not json"],
    ids=["not-the-credentials", "malformed"],
)
def test_a_bad_first_request_exits_2(tmp_path: Path, first: str) -> None:
    with child(tmp_path) as running:
        running.send(first)
        assert running.wait() == base.EXIT_PROTOCOL


def test_a_malformed_line_after_the_credentials_exits_2_and_is_recorded_as_its_text(tmp_path: Path) -> None:
    with child(tmp_path) as running:
        running.send(credentials())
        running.send("{not json")
        assert running.wait() == base.EXIT_PROTOCOL
    assert recorded_types(tmp_path) == [base.CREDENTIALS, "{not json"]


def test_a_turn_request_that_breaks_its_parse_exits_2(tmp_path: Path) -> None:
    with child(tmp_path) as running:
        running.send(credentials())
        running.send(turn_request(interrupt_seconds=10**400))
        assert running.wait() == base.EXIT_PROTOCOL
        why = "a request that could not be read: OverflowError('int too large to convert to float')"
        assert f"{base.DIAGNOSTIC_PREFIX} protocol error: {why}; exiting" in running.stderr


def test_an_unknown_request_during_a_turn_stops_it_and_exits_2(tmp_path: Path) -> None:
    body = 'emit({"method": "started", "params": {}})\nawait wait_stop()'
    with child(tmp_path, body) as running:
        started(running)
        running.send({"type": "dance"})
        assert running.control(base.TURN_END)["result"] == "stopped"
        assert running.wait() == base.EXIT_PROTOCOL


def test_stdin_closed_during_a_turn_stops_it_and_exits_0(tmp_path: Path) -> None:
    body = 'emit({"method": "started", "params": {}})\nawait wait_stop()'
    with child(tmp_path, body) as running:
        started(running)
        running.close_stdin()
        assert running.control(base.TURN_END)["result"] == "stopped"
        assert running.wait() == 0


def test_stdin_closed_shuts_down_and_exits_0(tmp_path: Path) -> None:
    with child(tmp_path) as running:
        running.send(credentials())
        running.close_stdin()
        assert running.wait() == 0
        assert f"{base.DIAGNOSTIC_PREFIX} shutdown (stdin closed)" in running.stderr


def test_a_request_line_over_64_mib_exits_2(tmp_path: Path) -> None:
    with child(tmp_path) as running:
        running.send(credentials())
        running.control(base.INITIALIZED)
        assert running.proc.stdin is not None
        stdin = running.proc.stdin

        def flood() -> None:
            try:
                stdin.write(b"x" * (base.REQUEST_LIMIT_BYTES + 1024))
                stdin.flush()
            except BrokenPipeError:
                pass

        writer = threading.Thread(target=flood, daemon=True)
        writer.start()
        assert running.wait() == base.EXIT_PROTOCOL
        writer.join(timeout=WAIT_SECONDS)
        assert any("a request line over the limit" in line for line in running.stderr)


def test_a_print_in_the_body_lands_on_stderr_and_the_protocol_stays_json(tmp_path: Path) -> None:
    body = (
        'print_stdout("by fd")\n'
        'print("by print", flush=True)\n'
        "import sys\n"
        'sys.__stdout__.write("by dunder\\n")\n'
        "sys.__stdout__.flush()"
    )
    with child(tmp_path, body) as running:
        running.send(credentials())
        running.send(turn_request())
        running.send({"type": base.SHUTDOWN})
        protocol = running.remaining()
    assert all(isinstance(json.loads(text), dict) for text in protocol)
    assert {"by fd", "by print", "by dunder"} <= set(running.stderr)


def test_a_credential_is_filled_in_the_binary_env_only_and_a_withheld_name_is_blanked_last(tmp_path: Path) -> None:
    body = (
        "env = base.merged_env(turn, adapter.credentials)\n"
        'emit({"method": "env", "params": {"K": env["K"], "W": env["W"], "own": os.environ.get("K")}})'
    )
    with child(tmp_path, body) as running:
        running.send(credentials({"K": "secret", "W": "credential"}))
        running.send(turn_request(credential_env=["K", "W"], withheld=["W"], launch_env={"W": "launch"}))
        assert running.control("env") == {"K": "secret", "W": "", "own": None}


def test_a_signal_between_turns_is_ignored_and_during_a_turn_ends_it_in_error(tmp_path: Path) -> None:
    body = 'emit({"method": "started", "params": {}})\nawait wait_stop()'
    with child(tmp_path, body) as running:
        running.send(credentials())
        running.control(base.INITIALIZED)
        running.proc.send_signal(signal.SIGINT)
        running.expect_stderr(f"{base.DIAGNOSTIC_PREFIX} SIGINT between turns; ignored")
        running.send(turn_request())
        running.control("started")
        running.proc.send_signal(signal.SIGTERM)
        end = running.control(base.TURN_END)
        assert (end["result"], end["error"]) == ("error", "the adapter got SIGTERM during the turn")
        running.send({"type": base.SHUTDOWN})
        assert running.wait() == 0
        assert f"{base.DIAGNOSTIC_PREFIX} SIGTERM during the turn; the turn stops" in running.stderr


def test_a_turn_that_survives_the_cancel_is_stuck_and_exits_3(tmp_path: Path) -> None:
    body = (
        'emit({"method": "started", "params": {}})\n'
        "while True:\n"
        "    try:\n"
        "        await sleep(60)\n"
        "    except asyncio.CancelledError:\n"
        "        pass"
    )
    with child(tmp_path, body) as running:
        started(running)
        running.send({"type": base.STOP, "turn": 1, "attempt": 1})
        assert running.control(base.TURN_END)["result"] == "stuck"
        assert running.wait() == base.EXIT_STUCK


def test_an_exit_in_the_body_ends_the_process_with_its_code_and_no_turn_end(tmp_path: Path) -> None:
    with child(tmp_path, "exit(9)") as running:
        running.send(credentials())
        running.send(turn_request())
        protocol = running.remaining()
        assert running.proc.returncode == 9
    assert not [text for text in protocol if base.TURN_END in text]


def test_a_sys_exit_in_the_body_writes_the_queued_lines_before_the_process_ends_with_its_code(tmp_path: Path) -> None:
    body = (
        "import sys\n"
        "for i in range(2000):\n"
        '    emit({"method": "n", "params": {"i": i}})\n'
        'adapter.diag("before the exit")\n'
        "sys.exit(7)"
    )
    with child(tmp_path, body, merged=True) as running:
        running.send(credentials())
        running.send(turn_request())
        lines = running.remaining()
        assert running.proc.returncode == 7
    burst = [json.dumps({"method": "n", "params": {"i": i}}) for i in range(2000)]
    diag = lines.index(f"{base.DIAGNOSTIC_PREFIX} before the exit")
    assert lines[diag - len(burst) : diag] == burst


def test_the_requests_are_recorded_with_their_arrival_in_order(tmp_path: Path) -> None:
    body = 'emit({"method": "started", "params": {}})\nawait wait_close()'
    with child(tmp_path, body) as running:
        started(running)
        running.send({"type": base.CLOSE, "turn": 1, "attempt": 1})
        assert running.control(base.TURN_END)["result"] == "completed"
        running.send({"type": base.SHUTDOWN})
        assert running.wait() == 0
    recorded = read_fake_requests(tmp_path / FAKE_REQUESTS_NAME)
    assert recorded_types(tmp_path) == [base.CREDENTIALS, base.TURN, base.CLOSE, base.SHUTDOWN]
    assert [t for t, _ in recorded] == sorted(t for t, _ in recorded)


def test_a_prepare_runs_before_ready(tmp_path: Path) -> None:
    with child(tmp_path, prepare="exit(7)") as running:
        assert running.remaining() == []
        assert running.proc.returncode == 7


def test_the_launcher_refuses_a_bad_argv(tmp_path: Path) -> None:
    running = Child(write_fake_adapter(tmp_path, "pass"), argv=["only-one-argument"])
    try:
        assert running.wait() == 1
        assert "usage: python -I run.py <adapter file> --kit <site-packages>" in running.stderr
    finally:
        for stream in (running.proc.stdin, running.proc.stdout, running.proc.stderr):
            if stream is not None:
                stream.close()


def test_a_kit_module_named_like_the_stdlib_does_not_shadow_it(tmp_path: Path) -> None:
    kit = tmp_path / "kit"
    kit.mkdir()
    (kit / "json.py").write_text('raise ImportError("the kit shadowed the stdlib")\n', encoding="utf-8")
    with child(tmp_path / "adapter", kit=str(kit)) as running:
        running.send(credentials())
        assert running.control(base.INITIALIZED) == {"versions": {}}
        running.send({"type": base.SHUTDOWN})
        assert running.wait() == 0


def test_the_record_of_a_custom_requests_file_is_read_from_that_file(tmp_path: Path) -> None:
    record = tmp_path / "elsewhere.jsonl"
    running = Child(write_fake_adapter(tmp_path, "pass", requests_file=str(record)))
    try:
        running.send({"type": base.SHUTDOWN})
        assert running.wait() == base.EXIT_PROTOCOL
    finally:
        for stream in (running.proc.stdin, running.proc.stdout, running.proc.stderr):
            if stream is not None:
                stream.close()
    assert [request for _, request in read_fake_requests(record)] == [{"type": base.SHUTDOWN}]
    assert read_fake_requests(tmp_path / FAKE_REQUESTS_NAME) == []


def test_no_requests_were_read_by_an_adapter_that_never_ran(tmp_path: Path) -> None:
    assert read_fake_requests(tmp_path / FAKE_REQUESTS_NAME) == []
