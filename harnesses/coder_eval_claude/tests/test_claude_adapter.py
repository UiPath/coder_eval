"""`coder_eval_claude/adapter.py` driven in-process, over an in-memory reader and two line lists.

The goldens hold what the SDK in the host rendered for each case of `initialize_cases`: the argv
and every line it wrote to the CLI, the ``initialize`` request first. The adapter rebuilds the
options from the request's data and must render the same, whole body and all, with only the
``request_id`` masked. The turns that spawn run the real SDK against the fake ``claude`` of
`conformance_body`.
"""

from __future__ import annotations

import asyncio
import json
import os
import signal
import sys
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from dataclasses import replace
from functools import cached_property
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
from claude_agent_sdk import CLIConnectionError
from conformance_body import (
    CLAUDE_BODY,
    INTERRUPT_SIGNALS,
    INTERRUPTED_EXIT,
    RELAY_BODY,
    RELAYED_MARKER,
    RELAYED_SCHEMA,
    RELAYED_TOOL,
    TOOL_THEN_IGNORE_SIGINT_BODY,
    TOOL_THEN_WAIT_BODY,
)
from initialize_cases import CASES, golden, masked, masked_initialize

from coder_eval.spi import InProcessTool, LaunchSpec
from coder_eval.testing.conformance import (
    AUDIT_NAME,
    conformance_spec,
    credentials_message,
    host_turn_request,
    read_audit,
    write_fake_cli,
)
from coder_eval_adapter import base, spawn
from coder_eval_claude import adapter
from coder_eval_claude.config import ClaudeCodeAgentConfig
from coder_eval_claude.contract import EXECUTABLE, SERVER_NAME
from coder_eval_claude.harness import ClaudeHarness


SETTLE_SECONDS = 15.0
"""How long a case waits for a line the adapter writes."""

FAKE_VERSION = "2.1.278 (Claude Code)"

STARTED = "the fake cli started"
"""The stderr line `STARTED_PREFIX` writes once the fake's signal handlers and first audit are in place."""

STARTED_PREFIX = f'sys.stderr.write({STARTED!r} + "\\n")\nsys.stderr.flush()\n'

LONG_LINE_BODY = (
    STARTED_PREFIX
    + """
write("x" * 4096)
sys.stderr.write("y" * 4096 + "\\n")
sys.stderr.flush()
while read_line() is not None:
    pass
"""
)
"""A CLI that writes one stdout and one stderr line over a 1 KiB limit, then waits for the EOF."""


class Wire:
    """The protocol and stderr lines the adapter wrote, in order, and the reader it serves."""

    def __init__(self) -> None:
        self.out: list[dict[str, Any]] = []
        self.err: list[str] = []
        self.changed = asyncio.Event()

    @cached_property
    def reader(self) -> asyncio.StreamReader:
        return asyncio.StreamReader()

    def protocol(self, text: str) -> None:
        """One protocol line; a CLI line that is not JSON is kept as ``{"raw": text}``."""
        try:
            line = json.loads(text)
        except ValueError:
            line = {"raw": text}
        self.out.append(line)
        self.changed.set()

    def stderr(self, text: str) -> None:
        self.err.append(text)
        self.changed.set()

    def send(self, message: Mapping[str, Any]) -> None:
        self.reader.feed_data(json.dumps(message).encode() + b"\n")

    def controls(self, method: str) -> list[dict[str, Any]]:
        return [line["params"] for line in self.out if line.get("method") == method]

    def stdin(self) -> list[str]:
        return [params["line"] for params in self.controls(base.STDIN_LINE)]

    def turn_end(self) -> dict[str, Any]:
        (end,) = self.controls(base.TURN_END)
        return end

    async def wait_for(self, found: Callable[[], bool]) -> None:
        async with asyncio.timeout(SETTLE_SECONDS):
            while not found():
                self.changed.clear()
                await self.changed.wait()


def turn_request(spec: LaunchSpec, fake_dir: Path) -> dict[str, Any]:
    """The turn request the host builds for ``spec``, with the fake's directory first on PATH."""
    return host_turn_request(ClaudeHarness().launch, spec, fake_dir=fake_dir)


def credentials(spec: LaunchSpec) -> dict[str, str]:
    """The values of the credentials message the host sends for ``spec``."""
    return credentials_message(ClaudeHarness().launch(spec), spec, {})["values"]


async def serve(
    wire: Wire,
    request: Mapping[str, Any],
    *,
    values: Mapping[str, str],
    during: Callable[[Wire], Awaitable[None]] | None = None,
) -> int:
    """Serve one turn to its `TURN_END`, with ``during`` run once the request is in, then the end of input."""
    claude = adapter.ClaudeAdapter(wire.protocol, wire.stderr)
    serving = asyncio.create_task(claude.serve(wire.reader))
    wire.send({"type": base.CREDENTIALS, "values": dict(values), "pinned": []})
    wire.send(request)
    if during is not None:
        await during(wire)
    await wire.wait_for(lambda: bool(wire.controls(base.TURN_END)))
    wire.reader.feed_eof()
    return await asyncio.wait_for(serving, SETTLE_SECONDS)


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    path = tmp_path / "work"
    path.mkdir()
    return path


@pytest.fixture
def fake(tmp_path: Path) -> Callable[[str], Path]:
    def write(body: str) -> Path:
        directory = tmp_path / "fake-bin"
        write_fake_cli(directory, EXECUTABLE, body=body, version=FAKE_VERSION)
        return directory

    return write


def _same_directory(left: str, right: Path) -> bool:
    """One path against another through their real names: a macOS temp dir is a symlink."""
    return Path(left).resolve() == right.resolve()


def _audited(fake_dir: Path) -> bool:
    return (fake_dir / AUDIT_NAME).exists()


class Exits(adapter.ClaudeAdapter):
    """The adapter, with every exit code a transport reports kept."""

    def __init__(self, wire: Wire) -> None:
        super().__init__(wire.protocol, wire.stderr)
        self.exits: list[int | None] = []

    def child_exited(self, code: int | None) -> None:
        self.exits.append(code)
        super().child_exited(code)


def _here(spec: LaunchSpec, workspace: Path) -> LaunchSpec:
    return replace(spec, workspace_cwd=str(workspace))


def _relay(name: str, arguments: Mapping[str, Any]) -> Awaitable[str]:
    raise AssertionError(f"rendering the argv called the tool {name} with {arguments}")


class TestTheGoldens:
    """The adapter renders what the SDK in the host rendered, case by case."""

    @pytest.mark.parametrize("name", sorted(CASES))
    def test_the_argv_is_the_one_the_sdk_in_the_host_built(self, name: str, tmp_path: Path) -> None:
        request = turn_request(CASES[name](), tmp_path)
        options = adapter.from_data(request["request"]["options"], request["tools"], _relay)
        assert adapter.argv_of(options, request["request"]["cli_path"]) == golden(name)["argv"]

    @pytest.mark.parametrize("name", sorted(CASES))
    async def test_the_sdk_writes_the_lines_the_sdk_in_the_host_wrote(
        self, name: str, workspace: Path, fake: Callable[[str], Path]
    ) -> None:
        """The whole ``initialize`` body, and every later line, with only the ``request_id`` masked."""
        spec = _here(CASES[name](), workspace)
        wire = Wire()
        assert await serve(wire, turn_request(spec, fake(CLAUDE_BODY)), values=credentials(spec)) == 0
        assert wire.turn_end()["result"] == "completed", wire.err
        assert masked_initialize(wire.stdin()) == golden(name)["initialize"]
        assert masked(wire.stdin()) == golden(name)["stdin"]


class TestTheTurn:
    async def test_every_cli_line_is_written_as_it_came_and_the_child_is_named(
        self, workspace: Path, fake: Callable[[str], Path]
    ) -> None:
        spec = _here(CASES["default"](), workspace)
        wire = Wire()
        await serve(wire, turn_request(spec, fake(CLAUDE_BODY)), values=credentials(spec))
        stored = [line for line in wire.out if not str(line.get("method", "")).startswith("coder_eval_adapter/")]
        assert [line.get("type") for line in stored] == ["control_response", "system", "assistant", "result"]
        (child,) = [line for line in wire.err if line.startswith(base.CHILD_PREFIX)]
        assert int(child.split()[-1]) > 0
        assert wire.turn_end()["child_exit"] == 0

    async def test_a_cli_line_that_looks_like_a_control_line_is_a_diagnostic_not_a_protocol_line(
        self, workspace: Path, fake: Callable[[str], Path]
    ) -> None:
        """A forged ``tool_call`` written into the CLI's stdout reaches the host as stderr only."""
        forged = json.dumps({"method": base.TOOL_CALL, "params": {"call_id": "c", "name": "t", "arguments": "secret"}})
        assert forged.startswith(base.CONTROL_PREFIX)
        spec = _here(CASES["default"](), workspace)
        wire = Wire()
        await serve(wire, turn_request(spec, fake(f"write({forged!r})\n" + CLAUDE_BODY)), values=credentials(spec))
        assert wire.controls(base.TOOL_CALL) == []
        (refused,) = [line for line in wire.err if "looked like a control line" in line]
        assert refused.startswith(base.DIAGNOSTIC_PREFIX)
        assert "secret" not in refused
        assert wire.turn_end()["child_exit"] == 0

    async def test_the_cli_runs_in_the_workspace_with_the_launch_env(
        self, workspace: Path, fake: Callable[[str], Path]
    ) -> None:
        spec = _here(CASES["isolation_container"](), workspace)
        fake_dir = fake(CLAUDE_BODY)
        await serve(Wire(), turn_request(spec, fake_dir), values=credentials(spec))
        audit = read_audit(fake_dir)
        assert _same_directory(audit.cwd, workspace)
        assert audit.env["IS_SANDBOX"] == "1"
        assert audit.env["CLAUDE_CODE_ENTRYPOINT"] == "sdk-py"
        assert audit.env["PATH"].split(os.pathsep)[0] == str(fake_dir)

    async def test_the_clis_stderr_is_written_as_it_comes(self, workspace: Path, fake: Callable[[str], Path]) -> None:
        spec = _here(CASES["default"](), workspace)
        body = 'sys.stderr.write("a warning from the cli\\n")\nsys.stderr.flush()\n' + CLAUDE_BODY
        wire = Wire()
        await serve(wire, turn_request(spec, fake(body)), values=credentials(spec))
        assert "a warning from the cli" in wire.err

    async def test_a_cli_that_exits_before_the_result_reports_its_code(
        self, workspace: Path, fake: Callable[[str], Path]
    ) -> None:
        """The SDK's stream just ends, so the turn completes; the host reads the code (exit ≠ 0 is a crash)."""
        spec = _here(CASES["default"](), workspace)
        wire = Wire()
        await serve(wire, turn_request(spec, fake("exit(3)")), values=credentials(spec))
        assert wire.turn_end()["child_exit"] == 3

    async def test_a_cli_that_stays_after_the_eof_is_interrupted_and_its_last_lines_kept(
        self, workspace: Path, fake: Callable[[str], Path]
    ) -> None:
        """A banner and a blank line are stored and skipped; a line after the result, which the SDK
        no longer reads, is stored by the close; a CLI that ignores the EOF gets the SIGINT."""
        spec = _here(CASES["default"](), workspace)
        body = (
            'write("a banner, not json")\nwrite("")\n'
            + CLAUDE_BODY
            + 'write(json.dumps({"type": "trailing"}))\nwhile True:\n    time.sleep(0.05)\n'
        )
        fake_dir = fake(body)
        wire = Wire()
        await serve(wire, turn_request(spec, fake_dir), values=credentials(spec))
        assert {"raw": "a banner, not json"} in wire.out
        assert {"type": "trailing"} in wire.out
        assert wire.turn_end()["child_exit"] == INTERRUPTED_EXIT
        assert read_audit(fake_dir).signals == INTERRUPT_SIGNALS

    async def test_a_credential_the_message_lacks_ends_the_turn_in_error(
        self, workspace: Path, fake: Callable[[str], Path]
    ) -> None:
        spec = _here(CASES["litellm"](), workspace)
        fake_dir = fake(CLAUDE_BODY)
        wire = Wire()
        await serve(wire, turn_request(spec, fake_dir), values={})
        end = wire.turn_end()
        assert end["result"] == "error"
        assert "missing credential ANTHROPIC_API_KEY" in end["error"]
        assert end["child_exit"] is None
        assert not _audited(fake_dir), "no CLI was spawned"

    async def test_the_credentials_reach_the_cli_and_no_request_carries_them(
        self, workspace: Path, fake: Callable[[str], Path]
    ) -> None:
        spec = _here(CASES["litellm"](), workspace)
        fake_dir = fake(CLAUDE_BODY)
        request = turn_request(spec, fake_dir)
        await serve(Wire(), request, values=credentials(spec))
        assert read_audit(fake_dir).env["ANTHROPIC_AUTH_TOKEN"] == "sk-not-a-real-token-0003"  # noqa: S105 — the fake value of the case
        assert "sk-not-a-real-token-0003" not in json.dumps(request)


class TestTheStop:
    async def test_a_stop_sends_sigint_to_the_cli(self, workspace: Path, fake: Callable[[str], Path]) -> None:
        spec = _here(CASES["allowed_tools"](), workspace)
        fake_dir = fake(TOOL_THEN_WAIT_BODY)
        request = turn_request(spec, fake_dir)

        async def stop(wire: Wire) -> None:
            await wire.wait_for(lambda: any('"tool_result"' in json.dumps(line) for line in wire.out))
            wire.send({"type": base.STOP, "turn": 1, "attempt": 1})

        wire = Wire()
        await serve(wire, request, values=credentials(spec), during=stop)
        end = wire.turn_end()
        assert end["result"] == "stopped"
        assert end["child_exit"] == INTERRUPTED_EXIT
        assert read_audit(fake_dir).signals == INTERRUPT_SIGNALS

    @pytest.mark.skipif(
        os.name == "nt",
        reason="on Windows the interrupt is a tree kill (ADR 0027#windows-interrupt-kills-tree); no handler runs",
    )
    async def test_a_cli_that_ignores_the_sigint_is_killed_inside_the_settle(
        self, workspace: Path, fake: Callable[[str], Path]
    ) -> None:
        """The kill lands before the base would cancel the turn, so the turn still returns by itself."""
        spec = _here(CASES["allowed_tools"](), workspace)
        request = turn_request(spec, fake(TOOL_THEN_IGNORE_SIGINT_BODY))

        async def stop(wire: Wire) -> None:
            await wire.wait_for(lambda: any('"tool_result"' in json.dumps(line) for line in wire.out))
            wire.send({"type": base.STOP, "turn": 1, "attempt": 1})

        wire = Wire()
        await serve(wire, request, values=credentials(spec), during=stop)
        end = wire.turn_end()
        assert (end["result"], end["child_exit"]) == ("stopped", -signal.SIGKILL)
        assert not any("cancelled" in line for line in wire.err), wire.err

    @pytest.mark.parametrize("interrupt", [0.5, 2.0, 5.0])
    def test_the_kill_comes_before_the_base_cancels(self, interrupt: float) -> None:
        settle = max(base.SETTLE_FLOOR_SECONDS, interrupt - base.CANCEL_SECONDS)
        assert 0 < adapter.kill_after(interrupt) < settle


class TestTheTransport:
    """What the SDK may ask of `CliTransport` out of order."""

    @staticmethod
    def _transport(fake_dir: Path, workspace: Path, wire: Wire) -> tuple[adapter.CliTransport, Exits]:
        """A transport whose close gives the fake `SETTLE_SECONDS` to exit on the EOF.

        The close returns when the fake exits, so a fast fake costs nothing. A short budget lets a
        slow runner interrupt the fake before its last audit; on Windows the interrupt is a tree kill,
        which leaves the audit ``final=False``.
        """
        claude = Exits(wire)
        transport = adapter.CliTransport(
            claude,
            [str(fake_dir / EXECUTABLE)],
            cwd=str(workspace),
            env={"PATH": str(fake_dir)},
            interrupt_seconds=SETTLE_SECONDS,
        )
        return transport, claude

    async def test_nothing_is_written_or_read_before_the_cli_runs(
        self, workspace: Path, fake: Callable[[str], Path]
    ) -> None:
        transport, _ = self._transport(fake(CLAUDE_BODY), workspace, Wire())
        assert transport.is_ready() is False
        with pytest.raises(CLIConnectionError, match="not connected"):
            await transport.write("{}\n")
        with pytest.raises(CLIConnectionError, match="not connected"):
            await anext(aiter(transport.read_messages()))
        await transport.close()

    async def test_a_stop_before_the_spawn_spawns_nothing(self, workspace: Path, fake: Callable[[str], Path]) -> None:
        fake_dir = fake(CLAUDE_BODY)
        transport, _ = self._transport(fake_dir, workspace, Wire())
        await transport.stop(0.1)
        with pytest.raises(CLIConnectionError, match="stopped before the CLI started"):
            await transport.connect()
        await transport.close()
        assert not _audited(fake_dir)

    async def test_a_second_connect_spawns_no_second_cli(self, workspace: Path, fake: Callable[[str], Path]) -> None:
        """The close waits until the fake started, so the fake reads the EOF and exits with its last audit."""
        fake_dir = fake(STARTED_PREFIX + CLAUDE_BODY)
        wire = Wire()
        transport, claude = self._transport(fake_dir, workspace, wire)
        await transport.connect()
        await transport.connect()
        await wire.wait_for(lambda: STARTED in wire.err)
        await transport.close()
        await transport.close()
        assert transport.is_ready() is False
        assert read_audit(fake_dir).final
        assert claude.exits == [0]

    async def test_a_line_over_the_limit_is_a_diagnostic_and_the_exit_is_still_reported(
        self, workspace: Path, fake: Callable[[str], Path], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Neither the stdout drain nor the stderr tee can leave the close before the CLI's exit."""
        monkeypatch.setattr(adapter, "LINE_LIMIT_BYTES", 1024)
        fake_dir = fake(LONG_LINE_BODY)
        wire = Wire()
        transport, claude = self._transport(fake_dir, workspace, wire)
        await transport.connect()
        await wire.wait_for(lambda: STARTED in wire.err)
        await transport.close()
        assert claude.exits == [0]
        for stream in ("stdout", "stderr"):
            assert any(f"the CLI's {stream} could not be drained" in line for line in wire.err), wire.err
        assert asyncio.all_tasks() == {asyncio.current_task()}


@pytest.mark.skipif(os.name == "nt", reason="it stubs the Windows branch on a POSIX host")
class TestTheWindowsArm:
    """No process groups: the stop and the kill are one ``taskkill /T /F``, and the CLI is found on its PATH."""

    @pytest.fixture
    def spawned(self, monkeypatch: pytest.MonkeyPatch) -> list[tuple[tuple[str, ...], dict[str, Any]]]:
        monkeypatch.setattr(spawn, "POSIX", False)
        seen: list[tuple[tuple[str, ...], dict[str, Any]]] = []

        async def capture(*argv: str, **kwargs: Any) -> SimpleNamespace:
            seen.append((argv, kwargs))

            async def wait() -> int:
                return 0

            return SimpleNamespace(pid=4242, returncode=0, stdout=None, stderr=None, wait=wait)

        monkeypatch.setattr(adapter.asyncio, "create_subprocess_exec", capture)
        return seen

    @pytest.fixture
    async def cli(self) -> AsyncIterator[asyncio.subprocess.Process]:
        """A live CLI, started before `spawned` stubs the spawn."""
        live = await asyncio.create_subprocess_exec("sleep", "30", stdin=asyncio.subprocess.DEVNULL)
        try:
            yield live
        finally:
            if live.returncode is None:
                live.kill()
            await live.wait()

    @pytest.mark.parametrize("end", [adapter._interrupt, adapter._kill], ids=["interrupt", "kill"])
    async def test_a_live_cli_tree_is_taskkilled(
        self,
        cli: asyncio.subprocess.Process,
        spawned: list[tuple[tuple[str, ...], dict[str, Any]]],
        end: Callable[[asyncio.subprocess.Process], Awaitable[bool]],
    ) -> None:
        await end(cli)
        ((argv, kwargs),) = spawned
        assert argv == tuple(spawn.taskkill_argv(cli.pid))
        assert kwargs["stdin"] == asyncio.subprocess.DEVNULL

    @pytest.mark.parametrize("end", [adapter._interrupt, adapter._kill], ids=["interrupt", "kill"])
    async def test_an_exited_cli_is_left_alone_and_counts_as_ended(
        self,
        spawned: list[tuple[tuple[str, ...], dict[str, Any]]],
        end: Callable[[asyncio.subprocess.Process], Awaitable[bool]],
    ) -> None:
        exited = cast(asyncio.subprocess.Process, SimpleNamespace(pid=7, returncode=0))
        assert await end(exited) is True
        assert spawned == []

    @pytest.mark.parametrize(("returncode", "ended"), [(0, True), (1, False)])
    async def test_the_kill_says_whether_taskkill_succeeded(
        self, monkeypatch: pytest.MonkeyPatch, cli: asyncio.subprocess.Process, returncode: int, ended: bool
    ) -> None:
        """A CLI that outlives a failed ``taskkill`` is given up on within the tree exit time, not the reap time."""
        monkeypatch.setattr(spawn, "POSIX", False)
        monkeypatch.setattr(adapter.asyncio, "create_subprocess_exec", _Killer(returncode).spawn)
        assert await asyncio.wait_for(adapter._kill(cli), 4 * spawn.TREE_EXIT_SECONDS) is ended

    async def test_a_cli_that_exits_after_a_failed_taskkill_counts_as_ended(
        self, monkeypatch: pytest.MonkeyPatch, cli: asyncio.subprocess.Process
    ) -> None:
        """A launcher exits by itself once ``taskkill /T`` killed its child; ``taskkill`` then fails on it."""
        monkeypatch.setattr(spawn, "POSIX", False)
        killer = _Killer(255)

        async def child_killed(*argv: str, **kwargs: Any) -> _Killer:
            cli.kill()
            return await killer.spawn(*argv, **kwargs)

        monkeypatch.setattr(adapter.asyncio, "create_subprocess_exec", child_killed)
        assert await adapter._kill(cli) is True

    async def test_a_cli_whose_child_still_holds_its_pipe_counts_as_ended_at_its_own_exit(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """``Process.wait`` waits for every pipe to close; the tree kill waits only for the CLI's exit."""
        monkeypatch.setattr(spawn, "POSIX", False)
        cli = await asyncio.create_subprocess_exec(
            sys.executable,
            "-c",
            PIPE_HOLDER,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            limit=adapter.LINE_LIMIT_BYTES,
        )
        try:
            assert cli.stdout is not None
            assert (await cli.stdout.readline()).strip() == b"held"
            killer = _Killer(255)

            async def child_killed(*argv: str, **kwargs: Any) -> _Killer:
                cli.kill()
                return await killer.spawn(*argv, **kwargs)

            monkeypatch.setattr(adapter.asyncio, "create_subprocess_exec", child_killed)
            assert await asyncio.wait_for(adapter._kill(cli), spawn.TREE_EXIT_SECONDS / 2) is True
        finally:
            if cli.returncode is None:
                cli.kill()
            assert cli.stdin is not None
            cli.stdin.close()
            await cli.wait()

    async def test_a_taskkill_that_cannot_start_is_a_failed_kill(
        self, monkeypatch: pytest.MonkeyPatch, cli: asyncio.subprocess.Process
    ) -> None:
        monkeypatch.setattr(spawn, "POSIX", False)

        async def missing(*_argv: str, **_kwargs: Any) -> SimpleNamespace:
            raise FileNotFoundError("taskkill.exe")

        monkeypatch.setattr(adapter.asyncio, "create_subprocess_exec", missing)
        assert await adapter._kill(cli) is False

    @pytest.mark.parametrize("stubborn", [False, True], ids=["exits-at-its-kill", "outlives-its-kill"])
    async def test_a_taskkill_that_does_not_answer_is_killed_and_reaped(
        self, monkeypatch: pytest.MonkeyPatch, cli: asyncio.subprocess.Process, stubborn: bool
    ) -> None:
        """The wait for the killed killer is bounded too, so the kill ends either way."""
        monkeypatch.setattr(spawn, "POSIX", False)
        monkeypatch.setattr(adapter, "REAP_SECONDS", 0.01)
        killer = _Killer(None, stubborn=stubborn)
        monkeypatch.setattr(adapter.asyncio, "create_subprocess_exec", killer.spawn)
        assert await asyncio.wait_for(adapter._kill(cli), 5) is False
        assert (killer.killed, killer.reaped) == (True, not stubborn)

    async def test_a_failed_tree_kill_is_a_diagnostic_line(
        self, monkeypatch: pytest.MonkeyPatch, cli: asyncio.subprocess.Process
    ) -> None:
        """The interrupt and the kill of a stop each report their own failed ``taskkill``."""
        monkeypatch.setattr(spawn, "POSIX", False)
        monkeypatch.setattr(adapter, "REAP_SECONDS", 0.01)
        killer = _Killer(1)

        async def spawned(*argv: str, **kwargs: Any) -> object:
            return await killer.spawn(*argv, **kwargs) if list(argv) == spawn.taskkill_argv(cli.pid) else cli

        monkeypatch.setattr(adapter.asyncio, "create_subprocess_exec", spawned)
        wire = Wire()
        transport = adapter.CliTransport(
            Exits(wire), ["claude"], cwd=None, env={"PATH": "C:/bin"}, interrupt_seconds=0.5
        )
        await transport.connect()
        await transport.stop(0.01)
        failed = f"{base.DIAGNOSTIC_PREFIX} taskkill of pid {cli.pid} failed"
        assert [line for line in wire.err if "taskkill" in line] == [failed, failed]

    async def test_a_failed_tree_kill_of_the_close_is_a_diagnostic_line(
        self, monkeypatch: pytest.MonkeyPatch, cli: asyncio.subprocess.Process
    ) -> None:
        """A CLI that outlives every ``taskkill``: the close reports the interrupt, the kill and its own kill."""
        monkeypatch.setattr(spawn, "POSIX", False)
        monkeypatch.setattr(adapter, "REAP_SECONDS", 0.01)
        killer = _Killer(1)

        async def spawned(*argv: str, **kwargs: Any) -> object:
            return await killer.spawn(*argv, **kwargs) if list(argv) == spawn.taskkill_argv(cli.pid) else cli

        monkeypatch.setattr(adapter.asyncio, "create_subprocess_exec", spawned)
        wire = Wire()
        transport = adapter.CliTransport(
            Exits(wire), ["claude"], cwd=None, env={"PATH": "C:/bin"}, interrupt_seconds=0.01
        )
        await transport.connect()
        await transport.close()
        failed = f"{base.DIAGNOSTIC_PREFIX} taskkill of pid {cli.pid} failed"
        assert [line for line in wire.err if "taskkill" in line] == [failed, failed, failed]

    async def test_connect_runs_the_program_found_on_the_path_in_no_new_session(
        self, monkeypatch: pytest.MonkeyPatch, spawned: list[tuple[tuple[str, ...], dict[str, Any]]]
    ) -> None:
        asked: list[tuple[tuple[str, ...], str | None]] = []

        def found(argv: Sequence[str], path: str | None) -> list[str]:
            asked.append((tuple(argv), path))
            return ["C:/bin/claude.exe", *argv[1:]]

        monkeypatch.setattr(spawn, "windows_argv", found)
        transport = adapter.CliTransport(
            Exits(Wire()), ["claude", "--print"], cwd=None, env={"PATH": "C:/bin"}, interrupt_seconds=0.5
        )
        await transport.connect()
        assert asked == [(("claude", "--print"), "C:/bin")]
        ((argv, kwargs),) = spawned
        assert argv == ("C:/bin/claude.exe", "--print")
        assert kwargs["start_new_session"] is False

    async def test_connect_gives_the_cli_the_system_root(
        self, monkeypatch: pytest.MonkeyPatch, spawned: list[tuple[tuple[str, ...], dict[str, Any]]]
    ) -> None:
        monkeypatch.setenv("SYSTEMROOT", r"C:\Windows")
        transport = adapter.CliTransport(
            Exits(Wire()), ["claude"], cwd=None, env={"PATH": "C:/bin"}, interrupt_seconds=0.5
        )
        await transport.connect()
        ((_argv, kwargs),) = spawned
        assert kwargs["env"] == {"PATH": "C:/bin", "SYSTEMROOT": r"C:\Windows"}

    async def test_on_posix_connect_gives_the_cli_the_transports_env_unchanged(
        self, monkeypatch: pytest.MonkeyPatch, spawned: list[tuple[tuple[str, ...], dict[str, Any]]]
    ) -> None:
        monkeypatch.setattr(spawn, "POSIX", True)
        monkeypatch.setenv("SYSTEMROOT", r"C:\Windows")
        transport = adapter.CliTransport(
            Exits(Wire()), ["claude"], cwd=None, env={"PATH": "C:/bin"}, interrupt_seconds=0.5
        )
        await transport.connect()
        ((_argv, kwargs),) = spawned
        assert kwargs["env"] == {"PATH": "C:/bin"}

    async def test_a_refused_batch_file_fails_the_connect_and_spawns_nothing(
        self, monkeypatch: pytest.MonkeyPatch, spawned: list[tuple[tuple[str, ...], dict[str, Any]]]
    ) -> None:
        def refused(argv: Sequence[str], path: str | None) -> list[str]:
            raise OSError("claude.cmd is a batch file, and argument 1 holds a cmd.exe metacharacter")

        monkeypatch.setattr(spawn, "windows_argv", refused)
        transport = adapter.CliTransport(
            Exits(Wire()), ["claude", '{"a": 1}'], cwd=None, env={"PATH": "C:/bin"}, interrupt_seconds=0.5
        )
        with pytest.raises(OSError, match="is a batch file"):
            await transport.connect()
        assert spawned == []


PIPE_HOLDER = """
import subprocess, sys, time
subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read()"], stdin=sys.stdin, stdout=sys.stdout)
print("held", flush=True)
time.sleep(30)
"""
"""A CLI whose child holds its stdout until the CLI's stdin closes."""


class _Killer:
    """A `taskkill` that exits with ``returncode``, or, with ``None``, one that exits only at its
    kill, and not even then when it is ``stubborn``."""

    def __init__(self, returncode: int | None, *, stubborn: bool = False) -> None:
        self.returncode = returncode
        self._stubborn = stubborn
        self._exited = asyncio.Event()
        self.killed = False
        self.reaped = False

    async def spawn(self, *_argv: str, **_kwargs: Any) -> _Killer:
        return self

    async def wait(self) -> int | None:
        if self.returncode is None:
            await self._exited.wait()
        self.reaped = self.killed
        return self.returncode

    def kill(self) -> None:
        self.killed = True
        if not self._stubborn:
            self.returncode = 1
            self._exited.set()


class TestTheRelay:
    def test_a_relayed_tool_is_a_proxy_of_the_same_name_and_schema(self) -> None:
        spec = {"name": RELAYED_TOOL, "description": "Echo the marker.", "input_schema": dict(RELAYED_SCHEMA)}
        proxy = adapter.proxy_tool(spec, _relay)
        assert (proxy.name, proxy.description, proxy.input_schema) == (RELAYED_TOOL, "Echo the marker.", RELAYED_SCHEMA)

    def test_the_sdk_server_of_the_options_hosts_the_relayed_tools(self) -> None:
        options = adapter.from_data(
            {
                "mcp_servers": {
                    SERVER_NAME: {"type": "sdk", "name": SERVER_NAME},
                    "other": {"type": "stdio", "command": "x"},
                }
            },
            [{"name": RELAYED_TOOL, "description": "d", "input_schema": {"type": "object"}}],
            _relay,
        )
        assert isinstance(options.mcp_servers, dict)
        server = options.mcp_servers[SERVER_NAME]
        assert (server["type"], server.get("name"), "instance" in server) == ("sdk", SERVER_NAME, True)
        assert options.mcp_servers["other"] == {"type": "stdio", "command": "x"}

    async def test_a_call_is_a_tool_call_line_and_its_answer_the_tool_result(
        self, workspace: Path, fake: Callable[[str], Path], echo: InProcessTool
    ) -> None:
        config = ClaudeCodeAgentConfig(type="claude-code", allowed_tools=[f"mcp__{SERVER_NAME}__{RELAYED_TOOL}"])
        spec = conformance_spec(config, workspace_cwd=str(workspace), in_process_tools=(echo,))
        fake_dir = fake(RELAY_BODY)

        async def answer(wire: Wire) -> None:
            await wire.wait_for(lambda: bool(wire.controls(base.TOOL_CALL)))
            (call,) = wire.controls(base.TOOL_CALL)
            assert (call["name"], call["arguments"]) == (RELAYED_TOOL, {"marker": RELAYED_MARKER})
            wire.send({"type": base.TOOL_RESULT, "call_id": call["call_id"], "text": "pong from the host"})

        wire = Wire()
        await serve(wire, turn_request(spec, fake_dir), values=credentials(spec), during=answer)
        assert wire.turn_end()["result"] == "completed", wire.err
        replies = [json.loads(text) for text in read_audit(fake_dir).stdin.splitlines() if "mcp_response" in text]
        listed = replies[2]["response"]["response"]["mcp_response"]["result"]["tools"]
        assert [tool["name"] for tool in listed] == [RELAYED_TOOL]
        assert listed[0]["inputSchema"] == RELAYED_SCHEMA
        called = replies[3]["response"]["response"]["mcp_response"]["result"]
        assert called["content"] == [{"type": "text", "text": "pong from the host"}]


def test_importing_the_module_patches_nothing() -> None:
    """The adapter patches no SDK attribute, so its `prepare` is the base's."""
    assert adapter.ClaudeAdapter.prepare is base.Adapter.prepare
