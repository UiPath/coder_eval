"""The Claude Code adapter: the claude-agent-sdk client in the replicate's adapter process (ADR 0021).

It imports the standard library, `claude_agent_sdk` and `coder_eval_adapter` only (R16), and reads
every value from the turn request that `coder_eval_claude.harness.ClaudeHarness.launch` writes.
Each turn rebuilds `ClaudeAgentOptions` from the request's ``options`` (an ``sdk`` MCP server is
the proxy over the relayed tools), renders the argv with the SDK's own command builder, spawns
the CLI in its own process group and runs `ClaudeSDKClient` over `CliTransport`, which writes each
CLI stdout line as it came (one that starts as a control line is a diagnostic instead), each line
the SDK writes to the CLI as a `base.STDIN_LINE` control line, and the CLI's stderr. The host's
stop is an interrupt of the CLI's group (SIGINT), then a kill (SIGKILL) inside the time the base
gives the turn. On Windows the stop and the kill are one tree kill
(ADR 0027#windows-interrupt-kills-tree), and a failed one is a diagnostic line. Nothing is patched.
On Windows the argv carries JSON, which holds ``"``, so npm's ``claude.cmd`` is refused
(ADR 0027#windows-program-found-on), as the SDK itself refuses it; a ``claude.exe`` runs, the SDK
wheel's ``_bundled/claude.exe`` or the native installer's.

Rationale: docs/adr/0017-the-claude-code-harness.md#sdk-runs-replicate-s
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import signal
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from typing import Any

from claude_agent_sdk import (
    ClaudeAgentOptions,
    ClaudeSDKClient,
    CLIConnectionError,
    McpSdkServerConfig,
    SdkMcpTool,
    Transport,
    create_sdk_mcp_server,
    tool,
)
from claude_agent_sdk._internal.transport.subprocess_cli import SubprocessCLITransport

from coder_eval_adapter import base, spawn
from coder_eval_adapter.spawn import LINE_LIMIT_BYTES


SERVER_VERSION = "1.0.0"
"""The version the proxy MCP server reports."""

REAP_SECONDS = 2.0
"""How long a killed CLI, and a killed Windows ``taskkill``, get to be reaped; and how long a
``taskkill`` of the CLI's tree may take."""

DRAIN_SECONDS = 2.0
"""How long the CLI's pipes may drain after its exit."""

EXIT_POLL_SECONDS = 0.05
"""How often `_exited` looks at the CLI's exit code."""

FORGED_ECHO_CHARS = 48
"""How much of a CLI stdout line that starts with `base.CONTROL_PREFIX` its diagnostic quotes."""

type Relay = Callable[[str, Mapping[str, Any]], Awaitable[str]]
"""How a proxy tool reaches the host: the tool's name and arguments in, the text of its result out."""


def proxy_tool(spec: Mapping[str, Any], relay: Relay) -> SdkMcpTool[Any]:
    """One relayed tool as the SDK's tool, with the spec's name, description and schema."""
    name = str(spec["name"])

    @tool(name, str(spec["description"]), dict(spec["input_schema"]))
    async def relayed(arguments: dict[str, Any]) -> dict[str, Any]:
        return {"content": [{"type": "text", "text": await relay(name, arguments)}]}

    return relayed


def proxy_server(name: str, tools: Sequence[Mapping[str, Any]], relay: Relay) -> McpSdkServerConfig:
    """The SDK MCP server ``name`` over the relayed ``tools``."""
    return create_sdk_mcp_server(name, SERVER_VERSION, [proxy_tool(spec, relay) for spec in tools])


def from_data(data: Mapping[str, Any], tools: Sequence[Mapping[str, Any]], relay: Relay) -> ClaudeAgentOptions:
    """The SDK's options from the request's JSON values; each ``{"type": "sdk", "name": n}`` server
    becomes the proxy server ``n`` over ``tools``."""
    fields = dict(data)
    servers = fields.get("mcp_servers")
    if isinstance(servers, dict):
        fields["mcp_servers"] = {
            key: proxy_server(str(config["name"]), tools, relay) if config.get("type") == "sdk" else config
            for key, config in servers.items()
        }
    return ClaudeAgentOptions(**fields)


def argv_of(options: ClaudeAgentOptions, cli_path: str) -> list[str]:
    """The argv the SDK would spawn ``cli_path`` with, read from its own command builder.

    The SDK owns every flag spelling, so asking it keeps the CLI the adapter spawns identical to
    the one the SDK would have; the host's ``initialized`` check refuses another SDK release.
    """
    built = SubprocessCLITransport(prompt="", options=options)
    built._cli_path = cli_path  # pyright: ignore[reportPrivateUsage]  # noqa: SLF001 — the pinned SDK's own command builder
    return built._build_command()  # pyright: ignore[reportPrivateUsage]  # noqa: SLF001 — see above


def kill_after(interrupt_seconds: float) -> float:
    """How long the CLI gets after the stop's interrupt before its group is killed.

    Half of what the base gives the turn to return after the stop, so a CLI that ignores the
    interrupt still ends, and the turn returns, before the base cancels it.
    """
    return max(base.SETTLE_FLOOR_SECONDS, interrupt_seconds - base.CANCEL_SECONDS) / 2


class CliTransport(Transport):
    """The SDK's six transport methods over the CLI, a child of the adapter in its own process group on POSIX.

    Each stdout line is written to the host before it is parsed, each line the SDK writes is a
    `base.STDIN_LINE` control line before it reaches the CLI, and stderr is written as it comes.
    `close` is idempotent and every wait in it is bounded; after a `stop`, nothing is spawned.
    """

    def __init__(
        self,
        adapter: base.Adapter,
        argv: Sequence[str],
        *,
        cwd: str | None,
        env: Mapping[str, str],
        interrupt_seconds: float,
    ) -> None:
        self._adapter = adapter
        self._argv = tuple(argv)
        self._cwd = cwd
        self._env = dict(env)
        self._interrupt_seconds = interrupt_seconds
        self._proc: asyncio.subprocess.Process | None = None
        self._stdout: asyncio.StreamReader | None = None
        self._ready = False
        self._stopped = False
        self._spawning = asyncio.Lock()
        self._writing = asyncio.Lock()
        self._reading = asyncio.Lock()
        self._stderr: asyncio.Task[None] | None = None
        self._closing: asyncio.Task[None] | None = None
        self.ended = asyncio.Event()
        """Set once the CLI's stdout ended: the CLI has exited, or is about to."""

    async def connect(self) -> None:
        """Spawn the CLI; a second call is a no-op.

        Raises:
            CLIConnectionError: the turn was stopped or the transport closed, so nothing is spawned.
        """
        async with self._spawning:
            if self._proc is not None:
                return
            if self._stopped or self._closing is not None:
                raise CLIConnectionError("the turn was stopped before the CLI started, so it spawns none")
            argv = self._argv if spawn.POSIX else spawn.windows_argv(self._argv, self._env.get("PATH"))
            proc = await asyncio.create_subprocess_exec(
                *argv,
                cwd=self._cwd,
                env=self._env if spawn.POSIX else spawn.windows_environ(self._env),
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                start_new_session=spawn.POSIX,
                limit=LINE_LIMIT_BYTES,
            )
            self._proc, self._stdout = proc, proc.stdout
            self._adapter.child_spawned(proc.pid)
            if proc.stderr is not None:
                self._stderr = asyncio.create_task(self._tee_stderr(proc.stderr))
            self._ready = True

    def is_ready(self) -> bool:
        return self._ready

    async def write(self, data: str) -> None:
        """Send one SDK message, each non-empty line of it written to the host first.

        Raises:
            CLIConnectionError: there is no CLI to write to.
        """
        async with self._writing:
            proc = self._proc
            if not self._ready or proc is None or proc.stdin is None:
                raise CLIConnectionError("the transport is not connected, so there is nothing to write to")
            for text in data.splitlines():
                if text:
                    self._adapter.control(base.STDIN_LINE, line=text)
            proc.stdin.write(data.encode())
            await proc.stdin.drain()

    def read_messages(self) -> AsyncIterator[dict[str, Any]]:
        """The CLI's stream-json objects, each line written to the host before it is parsed.

        A line that is not a JSON object is still written, and skipped.
        """
        return self._read()

    async def end_input(self) -> None:
        """Close the CLI's stdin so it sees EOF. Safe at any time."""
        proc = self._proc
        if proc is not None and proc.stdin is not None:
            with contextlib.suppress(OSError, RuntimeError):
                proc.stdin.close()

    async def close(self) -> None:
        """End the CLI: stdin closed, then an interrupt, then a kill; idempotent and bounded.

        The CLI first gets the interrupt budget to exit on the EOF by itself, as the SDK's own
        transport allows it, so it can save its session before it exits. On POSIX the interrupt is a
        SIGINT and the kill a SIGKILL to its group; on Windows each is a tree kill.

        The close runs in a task of its own, so a cancel of the caller leaves it running.
        """
        self._ready = False
        if self._closing is None:
            self._closing = asyncio.ensure_future(self._close_once())
        await asyncio.shield(self._closing)

    async def stop(self, wait_s: float) -> None:
        """The host's stop: no CLI spawns from now on; the running one is interrupted, then killed past ``wait_s``."""
        self._stopped = True
        async with self._spawning:
            proc = self._proc
        if proc is not None:
            await self._end(proc, wait_s)

    async def _read(self) -> AsyncIterator[dict[str, Any]]:
        reader = self._stdout
        if reader is None:
            raise CLIConnectionError("the transport is not connected, so there is nothing to read from")
        while raw := await self._next_line(reader):
            payload = self._written(raw)
            if payload is not None:
                yield payload
        self.ended.set()

    def _written(self, raw: bytes) -> dict[str, Any] | None:
        text = raw.decode(errors="replace").strip()
        if not text:
            return None
        if text.startswith(base.CONTROL_PREFIX):
            self._adapter.diag(
                f"a CLI stdout line looked like a control line and was not written: {text[:FORGED_ECHO_CHARS]!r}"
            )
            return None
        self._adapter.emit_line(text)
        try:
            payload = json.loads(text)
        except ValueError:
            return None
        return payload if isinstance(payload, dict) else None

    async def _next_line(self, reader: asyncio.StreamReader) -> bytes:
        """One stdout line, or ``b""`` at EOF; the SDK's read and the close's drain take turns."""
        async with self._reading:
            return await reader.readline()

    async def _tee_stderr(self, reader: asyncio.StreamReader) -> None:
        async for raw in reader:
            text = raw.decode(errors="replace").rstrip()
            if text:
                self._adapter.err(text)

    async def _end(self, proc: asyncio.subprocess.Process, wait_s: float) -> None:
        """Interrupt the CLI's group, and kill it when the CLI has not exited within ``wait_s``."""
        if proc.returncode is not None:
            return
        self._report(proc, await _interrupt(proc))
        if not await _exited(proc, wait_s):
            self._report(proc, await _kill(proc))
            await _exited(proc, REAP_SECONDS)

    def _report(self, proc: asyncio.subprocess.Process, ended: bool) -> None:
        """A diagnostic line when the tree kill of ``proc`` failed: the CLI may still run,
        because no interpreter-exit net holds it."""
        if not ended:
            self._adapter.diag(f"taskkill of pid {proc.pid} failed")

    async def _close_once(self) -> None:
        """End the CLI; on every path the stderr tee is ended and the CLI's exit reported."""
        async with self._spawning:
            proc = self._proc
        if proc is None:
            return
        try:
            await self.end_input()
            if not await _exited(proc, self._interrupt_seconds):
                await self._end(proc, self._interrupt_seconds)
            self._report(proc, await _kill(proc))
            if self._stdout is not None:
                await self._drained("stdout", self._drain_stdout(self._stdout))
            if self._stderr is not None:
                await self._drained("stderr", asyncio.shield(self._stderr))
        finally:
            if self._stderr is not None:
                self._stderr.cancel()
                await asyncio.gather(self._stderr, return_exceptions=True)
            self._adapter.child_exited(proc.returncode)

    async def _drained(self, stream: str, draining: Awaitable[None]) -> None:
        """Wait at most `DRAIN_SECONDS` for one pipe; a pipe that fails is a diagnostic, not the close's error."""
        try:
            await asyncio.wait_for(draining, DRAIN_SECONDS)
        except TimeoutError:
            return
        except (ValueError, OSError) as exc:
            self._adapter.diag(f"the CLI's {stream} could not be drained: {exc}")

    async def _drain_stdout(self, reader: asyncio.StreamReader) -> None:
        """Write whatever the CLI left on stdout after the SDK stopped reading."""
        while raw := await self._next_line(reader):
            self._written(raw)


async def _interrupt(proc: asyncio.subprocess.Process) -> bool:
    """SIGINT to the CLI's group; on Windows, which has no group signal, the tree is killed.

    ``False`` only when that tree kill failed.
    """
    if spawn.POSIX:
        _signal_posix(proc, signal.SIGINT)
        return True
    return await _kill_tree(proc)


async def _kill(proc: asyncio.subprocess.Process) -> bool:
    """SIGKILL to the CLI's group; on Windows ``taskkill /T /F`` of the live tree.

    ``False`` only when that tree kill failed.
    """
    if spawn.POSIX:
        _signal_posix(proc, signal.SIGKILL)  # pyright: ignore[reportAttributeAccessIssue] — `POSIX` guards it
        return True
    return await _kill_tree(proc)


def _signal_posix(proc: asyncio.subprocess.Process, signum: signal.Signals) -> None:
    """Signal the CLI's process group: the CLI and every tool it started. A group that is gone is no error."""
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(proc.pid, signum)  # pyright: ignore[reportAttributeAccessIssue] — only `spawn.POSIX` arms call it


async def _kill_tree(proc: asyncio.subprocess.Process) -> bool:
    """``taskkill /T /F`` the CLI's tree while it lives, waiting at most `REAP_SECONDS`. It never raises.

    ``True`` when the CLI had already exited, ``taskkill`` exited 0, or the CLI exited within
    `spawn.TREE_EXIT_SECONDS` after a ``taskkill`` that exited non-zero: a launcher exits by itself
    once its child is killed. A ``taskkill`` that does not answer is killed and waited for at most
    `REAP_SECONDS` again.
    """
    if proc.returncode is not None:
        return True
    try:
        killer = await asyncio.create_subprocess_exec(
            *spawn.taskkill_argv(proc.pid),
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
    except OSError:
        return False
    try:
        await asyncio.wait_for(killer.wait(), REAP_SECONDS)
    except TimeoutError:
        with contextlib.suppress(OSError):
            killer.kill()
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(killer.wait(), REAP_SECONDS)
        return False
    return killer.returncode == 0 or await _exited(proc, spawn.TREE_EXIT_SECONDS)


async def _exited(proc: asyncio.subprocess.Process, wait_s: float) -> bool:
    """``True`` when the CLI itself exits within ``wait_s``, even while a child of it still holds its pipes."""
    waiter = asyncio.ensure_future(proc.wait())
    try:
        async with asyncio.timeout(wait_s):
            while proc.returncode is None and not waiter.done():
                await asyncio.wait({waiter}, timeout=EXIT_POLL_SECONDS)
    except TimeoutError:
        return False
    finally:
        waiter.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await waiter
    return True


async def converse(client: ClaudeSDKClient, prompt: str) -> None:
    """One SDK call: connect, send the prompt, read to the turn's result, disconnect."""
    async with client:
        await client.query(prompt)
        async for _ in client.receive_response():
            pass


class ClaudeAdapter(base.Adapter):
    """One SDK client and one CLI per turn, both ended before the turn's `TURN_END`."""

    async def run_turn(self, turn: base.Turn) -> None:
        data = turn.data
        options = from_data(data["options"], turn.tools, self.call_tool)
        transport = CliTransport(
            self,
            argv_of(options, data["cli_path"]),
            cwd=None if options.cwd is None else str(options.cwd),
            env=base.merged_env(turn, self.credentials),
            interrupt_seconds=turn.interrupt_seconds,
        )
        conversing = asyncio.create_task(converse(ClaudeSDKClient(options=options, transport=transport), turn.prompt))
        stopping = asyncio.create_task(self._interrupt_on_stop(turn, transport))
        try:
            await self.until_the_cli_ends(conversing, transport)
        finally:
            stopping.cancel()
            conversing.cancel()
            await transport.close()
            await asyncio.gather(stopping, conversing, return_exceptions=True)

    async def until_the_cli_ends(self, conversing: asyncio.Task[None], transport: CliTransport) -> None:
        """Wait for the SDK's call, and at most `DRAIN_SECONDS` once the CLI's stdout ended; raise what the call raised.

        A CLI that exits before it answers a control request (``initialize``) leaves the SDK
        waiting for the answer; past the drain the call is cancelled, and the turn ends with the
        CLI's exit code for the host to read.
        """
        ended = asyncio.create_task(transport.ended.wait())
        try:
            await asyncio.wait({conversing, ended}, return_when=asyncio.FIRST_COMPLETED)
            if not conversing.done():
                await asyncio.wait({conversing}, timeout=DRAIN_SECONDS)
        finally:
            ended.cancel()
        if conversing.done():
            conversing.result()
        else:
            self.diag("the CLI ended and the SDK's call did not; the call is cancelled")

    async def _interrupt_on_stop(self, turn: base.Turn, transport: CliTransport) -> None:
        await turn.stop.wait()
        self.diag("the stop: an interrupt of the CLI's group")
        await transport.stop(kill_after(turn.interrupt_seconds))


ADAPTER = ClaudeAdapter
