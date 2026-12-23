"""The Antigravity adapter: the google-antigravity agent in the replicate's adapter process (ADR 0021).

It imports the standard library, `google.antigravity` and `coder_eval_adapter` only (R16), and
reads every value from the turn request that `coder_eval_antigravity.launch.build_launch` writes.
Each turn builds the `LocalAgentConfig` from the request's ``config`` and the credential it names,
starts the SDK's agent on the binary the request names, and notifies the session line, every step
after the usage reading the SDK held when it queued the step, and the idle line. The host's stop
sends the vendor's cancel; the host's close, or a cancel, closes the client before the stream is
cancelled. `prepare` bounds the SDK's post-halt process wait and tees the binary's stderr as the SDK
drains it; a turn returns once that drain reached the end of the stderr, so the end mark comes after
the last stderr line.

Rationale: docs/adr/0018-the-other-harnesses.md#antigravity-runs-local-harness,
docs/adr/0018-the-other-harnesses.md#antigravity-usage-paired-at-queue and
docs/adr/0018-the-other-harnesses.md#antigravity-turn-waits-stderr-drain
"""

# pyright: reportMissingTypeStubs=false
# The pinned google-antigravity ships no py.typed; pyright reads its annotations from the source.

from __future__ import annotations

import asyncio
import contextlib
import sys
import threading
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from typing import Any

from google.antigravity import (
    Agent,
    GeminiAPIEndpoint,
    GeminiModelOptions,
    LocalAgentConfig,
    ThinkingLevel,
)
from google.antigravity.connections.local import event_processor, local_connection
from google.antigravity.conversation.conversation import Conversation
from google.antigravity.hooks import policy
from google.antigravity.types import AntigravityExecutionError, SessionContinuationMode

from coder_eval_adapter import base


HARNESS_PATH_ENV = "ANTIGRAVITY_HARNESS_PATH"
"""The variable the SDK reads its binary's path from, in the env the adapter hands it."""

PROCESS_WAIT = "_PROCESS_WAIT_TIMEOUT_SECONDS"
"""The SDK's module-level bound on the `process.wait()` its `disconnect` runs, read at call time."""

PROCESS_WAIT_SECONDS = 10.0
"""How long the SDK may block its loop waiting for the halted binary to exit.

The SDK ships 180 s, and its wait is synchronous on the loop thread, so a binary that ignores the
halt would hold the adapter's turn past every budget. Ten seconds is five hundred times the
longest exit measured on the real binary (4-19 ms over eight runs and four halt paths), and past
it the SDK escalates to terminate and then kill. The global is per process, and the process is
this replicate's adapter."""

STDERR_DRAIN_SECONDS = 2.0
"""How long a closed turn waits for the SDK's drain thread to reach the end of the binary's stderr.

The SDK's `disconnect` waits at most one second for that thread."""

SESSION_METHOD = "session"
USAGE_METHOD = "usage"
STEP_METHOD = "step"
IDLE_METHOD = "idle"
"""The ``methods`` keys that name what each notification is stored under."""

_SDK_STDERR_READER = local_connection.LocalConnection._start_stderr_reader  # pyright: ignore[reportPrivateUsage]  # noqa: SLF001 — the pinned SDK drains its child's stderr here
"""The SDK's own reader, which `prepare` wraps; read at import, never replaced there."""

POLICIES: Mapping[str, Callable[[str], policy.Policy]] = {
    "allow_all": lambda _tool: policy.allow_all(),
    "deny_all": lambda _tool: policy.deny_all(),
    "allow": lambda tool: policy.allow(tool),
    "deny": lambda tool: policy.deny(tool),
}
"""How each step of the request's policy plan is built."""


def policies(plan: Sequence[Sequence[str]]) -> list[policy.Policy]:
    """The SDK's policies for ``[kind, tool]`` pairs, in order."""
    return [POLICIES[kind](tool) for kind, tool in plan]


def local_config(data: Mapping[str, Any], key: str | None, env: Mapping[str, str]) -> LocalAgentConfig:
    """What the SDK connects with, from the request's config, the key, and the binary's environment.

    ``vertex`` is pinned off, because the SDK's own constructor would otherwise switch to Vertex
    AI on a variable nothing here set. The SDK also hands ``env`` to the binary's own commands.
    """
    built = LocalAgentConfig(
        model=data["model"],
        api_key=key,
        vertex=False,
        workspaces=list(data["workspaces"]),
        policies=policies(data["policies"]),
        system_instructions=data["system_instructions"],
        skills_paths=list(data["skills_paths"]),
        env=dict(env),
        conversation_id=data["conversation_id"],
        session_continuation_mode=(
            SessionContinuationMode.RESUME if data["resume"] else SessionContinuationMode.CREATE_ONLY
        ),
        save_dir=data["save_dir"],
        app_data_dir=data["app_data_dir"],
    )
    apply_thinking_level(built, data["thinking_level"])
    return built


def apply_thinking_level(config: LocalAgentConfig, level: str) -> None:
    """Set the reasoning effort on every resolved Gemini endpoint.

    The SDK builds its model list in a model validator, so the option can only be set on the
    resolved targets once the config exists.
    """
    for target in config.models or []:
        if isinstance(target.endpoint, GeminiAPIEndpoint):
            target.endpoint.options = GeminiModelOptions(thinking_level=ThinkingLevel(level))


def teed_reader(
    stderr: base.Writer, drains: list[threading.Event]
) -> Callable[[local_connection.LocalConnection, Any], None]:
    """The SDK's stderr reader over a `base.TeeDeque`, so each stderr line of the binary is written as it comes.

    Each drain it starts appends an event to ``drains``, set when that drain's stream ends.
    """

    def reader(connection: local_connection.LocalConnection, stream: Any) -> None:
        connection._stderr_lines = base.TeeDeque(connection._stderr_lines, stderr)  # pyright: ignore[reportPrivateUsage]  # noqa: SLF001 — the deque the pinned SDK quotes its errors from
        drained = threading.Event()
        drains.append(drained)
        _SDK_STDERR_READER(connection, _until_the_end(stream, drained))

    return reader


def _until_the_end(stream: Iterable[bytes], drained: threading.Event) -> Iterator[bytes]:
    """The lines of ``stream``; ``drained`` is set when they end, however they end."""
    try:
        yield from stream
    finally:
        drained.set()


class UsageReadings:
    """The conversation's cumulative usage, notified under ``method`` whenever it moved.

    One holder per turn keeps the last reading it notified, so the first reading, the reading queued
    with each step and the final reading share one dedup.
    """

    def __init__(self, notify: Callable[[Mapping[str, Any]], None], conversation: Conversation, method: str) -> None:
        self._notify, self._conversation, self._method = notify, conversation, method
        self._last: dict[str, Any] | None = None
        self._queued: dict[int, tuple[event_processor.LocalConnectionStep, dict[str, Any]]] = {}

    def watch(self) -> None:
        """Keep, for each step the SDK queues from now on, the cumulative usage its reader task held then.

        The binary sends each usage update between two step updates: after the updates that bring the
        generation, and before the next update, which can be the same step still ``ACTIVE``. Each queued
        step is held until `store` takes its reading, so its ``id`` names it alone.
        """
        processor = self._conversation._connection._processor  # pyright: ignore[reportPrivateUsage, reportAttributeAccessIssue]  # noqa: SLF001 — the pinned SDK queues each step here, in wire order with its usage updates
        queue: asyncio.Queue[Any] = processor.step_queue
        put = queue.put

        async def put_with_reading(item: Any) -> None:
            if isinstance(item, event_processor.LocalConnectionStep):
                self._queued[id(item)] = (item, processor.cumulative_usage.model_dump(mode="json"))
            await put(item)

        queue.put = put_with_reading

    def store(self, step: object | None = None) -> None:
        """The reading the SDK held when it queued ``step``, or the reading now for no step or a step it did not see."""
        queued = self._queued.pop(id(step), None) if step is not None else None
        reading = queued[1] if queued else self._conversation.total_usage.model_dump(mode="json")
        if reading != self._last:
            self._notify({"method": self._method, "params": reading})
            self._last = reading


class AntigravityAdapter(base.Adapter):
    """One SDK agent per turn, on the binary the turn request names."""

    def __init__(self, protocol: base.Writer, stderr: base.Writer) -> None:
        super().__init__(protocol, stderr)
        self._drains: list[threading.Event] = []

    def prepare(self) -> None:
        setattr(local_connection, PROCESS_WAIT, PROCESS_WAIT_SECONDS)
        local_connection.LocalConnection._start_stderr_reader = teed_reader(self.err, self._drains)  # pyright: ignore[reportPrivateUsage, reportAttributeAccessIssue]  # noqa: SLF001 — see teed_reader

    async def run_turn(self, turn: base.Turn) -> None:
        """Connect, notify the session and the baseline reading, and, unless the host stopped the turn, run it."""
        data = turn.data
        env = {**base.merged_env(turn, self.credentials), HARNESS_PATH_ENV: data["binary"]}
        config = local_config(data["config"], self.credentials.get(data["key_credential"]), env)
        async with contextlib.AsyncExitStack() as client:
            client.push_async_callback(self._stderr_drained)
            agent = await client.enter_async_context(Agent(config))
            session = {"conversation_id": data["config"]["conversation_id"]}
            self.notify({"method": turn.methods[SESSION_METHOD], "params": session})
            readings = UsageReadings(self.notify, agent.conversation, turn.methods[USAGE_METHOD])
            readings.store()
            readings.watch()
            if turn.stopped:
                return
            await agent.conversation.send(turn.prompt)
            await self.store_the_turn(turn, client, agent.conversation, readings)

    async def store_the_turn(
        self, turn: base.Turn, client: contextlib.AsyncExitStack, conversation: Conversation, readings: UsageReadings
    ) -> None:
        """The whole turn, then the final reading however it ended, then the idle line.

        The idle line is notified only when nothing asked for a stop, and then only when the stream
        ended by itself on an idle conversation, or when the host closed it.
        """
        try:
            ended = await self.stream(turn, client, conversation, readings)
        finally:
            self._store_the_last_reading(readings)
        if not ended:
            self.diag("the host closed the turn, which waits on a backgrounded job")
        if (conversation.is_idle or not ended) and not turn.stopped:
            self.notify({"method": turn.methods[IDLE_METHOD], "params": {}})

    async def stream(
        self, turn: base.Turn, client: contextlib.AsyncExitStack, conversation: Conversation, readings: UsageReadings
    ) -> bool:
        """The step stream beside the host's stop and close; ``True`` when it ended by itself.

        What the stream raised is raised. The host's close, or a cancel, closes the client FIRST,
        then cancels and awaits the stream; a second cancel during the close still does both.
        """
        streaming = asyncio.create_task(self._pump(turn, conversation, readings))
        stopping = asyncio.create_task(self._cancel_on_stop(turn, conversation))
        closing = asyncio.create_task(turn.close.wait())
        try:
            done, _ = await asyncio.wait({streaming, closing}, return_when=asyncio.FIRST_COMPLETED)
            if streaming in done:
                streaming.result()
                return True
            return False
        finally:
            stopping.cancel()
            closing.cancel()
            try:
                if not streaming.done():
                    await client.aclose()
            finally:
                streaming.cancel()
                await asyncio.gather(stopping, closing, streaming, return_exceptions=True)

    async def _pump(self, turn: base.Turn, conversation: Conversation, readings: UsageReadings) -> None:
        """Every step, each notified before anything decodes it, after the reading the SDK held when it queued the step.

        After the host's stop the SDK ends the stream by raising: its own cancel arrives as an
        execution error or as a cancellation, and either is the stopped turn's expected end. A
        cancel the SDK raises that nobody asked for is a failure, never a quiet return.
        """
        try:
            async for step in conversation.receive_steps():
                readings.store(step)
                self.notify({"method": turn.methods[STEP_METHOD], "params": step.model_dump(mode="json")})
        except AntigravityExecutionError:
            if not turn.stopped:
                raise
        except asyncio.CancelledError as cancelled:
            current = asyncio.current_task()
            if current is not None and current.cancelling():
                raise
            if not turn.stopped:
                raise RuntimeError("the antigravity SDK cancelled the turn itself") from cancelled

    async def _stderr_drained(self) -> None:
        """Wait at most `STDERR_DRAIN_SECONDS` for each drain to reach the end of its stderr; the client is closed."""
        while self._drains:
            await asyncio.to_thread(self._drains.pop().wait, STDERR_DRAIN_SECONDS)

    async def _cancel_on_stop(self, turn: base.Turn, conversation: Conversation) -> None:
        await turn.stop.wait()
        try:
            await conversation.cancel()
        except Exception as error:  # noqa: BLE001 — the host's interrupt budget ends a turn whose stop did not land
            self.diag(f"the vendor cancel did not land: {error!r}")

    def _store_the_last_reading(self, readings: UsageReadings) -> None:
        """The final reading; a failure to store it never hides the failure already ending the turn."""
        ending = sys.exception()
        try:
            readings.store()
        except Exception as error:
            if ending is None:
                raise
            self.diag(f"the final usage reading was not stored; the turn's own failure is kept: {error!r}")


ADAPTER = AntigravityAdapter
