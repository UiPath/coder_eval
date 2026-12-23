"""`coder_eval_antigravity/adapter.py` driven in-process, over an in-memory reader and two line lists.

What the conformance suite cannot reach through a whole turn lives here: the config the adapter
builds from the request's data, field by field against a recorded golden; the stored
turn over a `Conversation` spec'd to the installed class (the usage dedup, the idle line, the
host's close, the stop, and every way the stream ends); and whole turns against
`antigravity_fake_harness`, where the SDK's own connection code runs in this process: the
handshake stop, the process-wait bound, the stderr tee, and a stop the vendor ignores.
"""

from __future__ import annotations

import asyncio
import contextlib
import itertools
import json
import os
import subprocess
import sys
import traceback
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from dataclasses import replace
from functools import cached_property
from pathlib import Path
from types import SimpleNamespace
from typing import Any, get_args
from unittest.mock import create_autospec

import google.antigravity
import pytest
from antigravity_fake_harness import (
    BINARY_TIMEOUT_SECONDS,
    LATE_STDERR_SECONDS,
    Body,
    Wire,
    install,
    reply,
    tool_then_wait,
    waits_on_a_backgrounded_job,
)
from antigravity_steps import KEY, call, explicit_settings, step, usage
from google.antigravity import GeminiAPIEndpoint, models
from google.antigravity import ThinkingLevel as SdkThinkingLevel
from google.antigravity.connections.local import local_connection, local_connection_config
from google.antigravity.connections.local.event_processor import LocalConnectionStep, LocalHarnessEventProcessor
from google.antigravity.conversation.conversation import Conversation as SdkConversation
from google.antigravity.hooks import policy
from google.antigravity.proto import localharness_pb2 as wire_pb
from google.antigravity.types import (
    AntigravityCancelledError,
    AntigravityExecutionError,
    BuiltinTools,
    UsageMetadata,
)

from coder_eval.spi import Fact, GenerationEnded, LaunchSpec, ToolEnded, TurnEnded
from coder_eval.testing import harness_line
from coder_eval.testing.conformance import conformance_spec, credentials_message, host_turn_request, write_fake_cli
from coder_eval_adapter import base
from coder_eval_antigravity import adapter
from coder_eval_antigravity.adapter import (
    HARNESS_PATH_ENV,
    PROCESS_WAIT,
    PROCESS_WAIT_SECONDS,
    AntigravityAdapter,
    UsageReadings,
    local_config,
)
from coder_eval_antigravity.config import AntigravityAgentConfig, ThinkingLevel
from coder_eval_antigravity.contract import (
    ALWAYS_ALLOWED_TOOLS,
    DEFAULT_MODEL,
    IDLE_NOTIFICATION,
    NATIVE_TO_CANONICAL,
    SESSIONS_SUBDIR,
    SUBAGENT_CALLS,
    USAGE_NOTIFICATION,
)
from coder_eval_antigravity.decode import AntigravityDecoder
from coder_eval_antigravity.launch import Conversation, build_launch, config_data


SDK_ROOT = str(Path(google.antigravity.__file__).parent)
"""Where the vendor client's own code lives: a thread whose stack reaches it is the SDK's."""

SETTLE_SECONDS = 5.0
"""How long a case waits for a state it polls: a line the adapter writes, the SDK's threads to end."""

SDK_PROCESS_WAIT_DEFAULT = float(getattr(local_connection, PROCESS_WAIT))
"""What the INSTALLED google-antigravity ships as its post-halt `process.wait` bound, read at import."""

HELD_STDERR_SECONDS = 3.0
"""How long a held stderr keeps the SDK's drain from its first read, counted from connect.

Past the SDK's one-second join of that drain plus the patched `STDERR_DRAIN_SECONDS`, for a fake
turn under about 1.9 s before disconnect."""

CONFIG_GOLDEN = Path(__file__).with_name("agent_config_golden.json")
"""A recording of each field of the `LocalAgentConfig` each case below builds, as its ``repr``."""

AGENT_HOME = str(Path("/home/agent").absolute())
"""``/home/agent`` on POSIX; on Windows it gets this drive, as the SDK takes only an absolute app data directory."""

GOLDEN_CONVERSATION = "coder-eval-" + "a" * 32
GOLDEN_ENV = {
    "HOME": AGENT_HOME,
    "PATH": "/fake-bin:/usr/bin",
    "ANTIGRAVITY_HARNESS_PATH": "/opt/antigravity/bin/localharness",
}
GOLDEN_CASES: dict[str, tuple[dict[str, Any], dict[str, Any], bool]] = {
    "defaults": ({}, {}, False),
    "every-field": (
        {
            "model": "gemini-3.5-flash-lite",
            "system_prompt": "be terse",
            "thinking_level": "low",
            "allowed_tools": ["Bash", "Read"],
            "disallowed_tools": ["Bash"],
            "permission_mode": "plan",
        },
        {"skill_roots": ("/scratch/plugins/skills", "/src/bare")},
        True,
    ),
    "the-model-setting-and-a-denylist": (
        {"disallowed_tools": ["Bash"], "thinking_level": "high"},
        {"harness_settings": explicit_settings(gemini_api_key=KEY, antigravity_model="gemini-3.6-flash")},
        False,
    ),
    "an-allowlist-of-no-native-tool": (
        {"allowed_tools": ["Skill"], "thinking_level": "minimal"},
        {"home": "/root"},
        False,
    ),
}
"""The config fields, the spec fields and whether the conversation resumes, of each recorded case."""

STORE_SPEC = conformance_spec(
    AntigravityAgentConfig(type="antigravity"),
    workspace_cwd="/work",
    home=AGENT_HOME,
    harness_settings=explicit_settings(gemini_api_key=KEY),
)
"""The spec of a turn that only stores a stream: `store_the_turn` reads only its methods."""


@pytest.fixture(autouse=True)
def sdk_patches() -> Iterator[None]:
    """Whatever `prepare` did to the SDK is undone after every case, as a new process would hold it."""
    wait = getattr(local_connection, PROCESS_WAIT)
    reader = local_connection.LocalConnection._start_stderr_reader  # pyright: ignore[reportPrivateUsage]
    yield
    setattr(local_connection, PROCESS_WAIT, wait)
    local_connection.LocalConnection._start_stderr_reader = reader  # pyright: ignore[reportPrivateUsage, reportAttributeAccessIssue]


def turn_request(spec: LaunchSpec, *, fake_dir: Path | None = None, interrupt_seconds: float = 2.0) -> dict[str, Any]:
    """The turn request the host builds for ``spec``, with ``fake_dir`` first on PATH."""
    return host_turn_request(build_launch, spec, fake_dir=fake_dir, interrupt_seconds=interrupt_seconds)


class Lines:
    """The protocol and stderr lines the adapter wrote, decoded as the host decodes them.

    ``stop_when`` and ``close_when`` play the host: each sets its latch of ``turn`` once the facts
    so far satisfy it. The SDK's stderr tee calls `stderr` from its own thread, so `stderr` wakes the
    waiter through the waiter's loop.
    """

    def __init__(
        self,
        *,
        stop_when: Callable[[list[Fact]], bool] | None = None,
        close_when: Callable[[list[Fact]], bool] | None = None,
    ) -> None:
        self.out: list[dict[str, Any]] = []
        self.err: list[str] = []
        self.facts: list[Fact] = []
        self.decoder = AntigravityDecoder()
        self.turn: base.Turn | None = None
        self._stop_when, self._close_when = stop_when, close_when
        self.changed = asyncio.Event()
        self._loop: asyncio.AbstractEventLoop | None = None

    @cached_property
    def reader(self) -> asyncio.StreamReader:
        """Built on first use, inside the case's loop."""
        return asyncio.StreamReader()

    def protocol(self, text: str) -> None:
        payload = json.loads(text)
        self.out.append(payload)
        if not str(payload.get("method")).startswith("coder_eval_adapter/"):
            self.facts += self.decoder.decode(harness_line(text))
        if self.turn is not None and self._stop_when is not None and self._stop_when(self.facts):
            self.turn.stop.set()
        if self.turn is not None and self._close_when is not None and self._close_when(self.facts):
            self.turn.close.set()
        self.changed.set()

    def stderr(self, text: str) -> None:
        self.err.append(text)
        if self._loop is not None:
            self._loop.call_soon_threadsafe(self.changed.set)

    def send(self, message: dict[str, Any]) -> None:
        self.reader.feed_data(json.dumps(message).encode() + b"\n")

    @property
    def methods(self) -> list[str]:
        return [str(line.get("method")) for line in self.out]

    def turn_ends(self) -> list[dict[str, Any]]:
        return [line["params"] for line in self.out if line.get("method") == base.TURN_END]

    async def wait_for(self, found: Callable[[], bool]) -> None:
        self._loop = asyncio.get_running_loop()
        async with asyncio.timeout(SETTLE_SECONDS):
            while not found():
                self.changed.clear()
                await self.changed.wait()


def _billed(total: UsageMetadata, report: dict[str, Any]) -> UsageMetadata:
    """The conversation's running total once the SDK has billed ``report`` on top of it."""
    return UsageMetadata(**{key: (getattr(total, key) or 0) + count for key, count in report.items()})


class _Processor:
    """The SDK's event processor as `UsageReadings.watch` reads it: the step queue, and the usage it holds now."""

    def __init__(self, conversation: Any) -> None:
        self.step_queue: asyncio.Queue[LocalConnectionStep] = asyncio.Queue()
        self._conversation = conversation
        conversation._connection = SimpleNamespace(_processor=self)

    @property
    def cumulative_usage(self) -> UsageMetadata:
        return self._conversation.total_usage


def _conversation(
    *batches: list[dict[str, Any]],
    then: BaseException | None = None,
    idle: bool = True,
    billed_last: dict[str, Any] | None = None,
) -> Any:
    """A `Conversation` spec'd to the SDK's own class, each ``receive_steps()`` one batch of real steps.

    A `usage` report in a batch is what the SDK billed for the step before it. As on the wire, it
    lands after the SDK queued that step and before the step is yielded, so ``total_usage`` is
    already ahead of the step the adapter reads. ``billed_last`` moves it once the last batch's
    steps are spent, before its end. Once the batches run out a drain is empty; ``then`` is what the LAST
    batch's drain raises after its steps, and ``idle`` is what the conversation says of itself.
    """
    conversation = create_autospec(SdkConversation, instance=True)
    conversation.is_idle = idle
    conversation.total_usage = UsageMetadata()
    processor = _Processor(conversation)
    remaining = list(batches)

    async def receive_steps() -> AsyncIterator[LocalConnectionStep]:
        batch = remaining.pop(0) if remaining else []
        for index, payload in enumerate(batch):
            if "prompt_token_count" in payload:
                continue
            await processor.step_queue.put(LocalConnectionStep.model_validate(payload))
            for report in itertools.takewhile(lambda item: "prompt_token_count" in item, batch[index + 1 :]):
                conversation.total_usage = _billed(conversation.total_usage, report)
            yield await processor.step_queue.get()
        if billed_last is not None and not remaining:
            conversation.total_usage = _billed(conversation.total_usage, billed_last)
        if then is not None and not remaining:
            raise then

    conversation.receive_steps.side_effect = receive_steps
    return conversation


def _waiting(*steps: dict[str, Any], order: list[str]) -> Any:
    """A `Conversation` that yields ``steps`` and then waits, never idle, as the SDK does while the
    binary reports ``STATE_WAITING_FOR_TASKS``; its stream notes in ``order`` when it is cancelled.
    The vendor's cancel ends the stream, as the SDK's does."""
    conversation = create_autospec(SdkConversation, instance=True)
    conversation.is_idle = False
    conversation.total_usage = UsageMetadata()
    _Processor(conversation)
    cancelled = asyncio.Event()

    async def receive_steps() -> AsyncIterator[LocalConnectionStep]:
        for payload in steps:
            yield LocalConnectionStep.model_validate(payload)
        try:
            await cancelled.wait()
        finally:
            order.append("stream cancelled")

    async def cancel() -> None:
        cancelled.set()

    conversation.receive_steps.side_effect = receive_steps
    conversation.cancel.side_effect = cancel
    return conversation


async def _store(conversation: Any, *, lines: Lines | None = None, order: list[str] | None = None) -> Lines:
    """One `store_the_turn` over ``conversation``, after the opening reading `run_turn` notifies.

    ``order`` notes when the client is closed.
    """
    lines = lines or Lines()
    agent = AntigravityAdapter(lines.protocol, lines.stderr)
    turn = base.Turn(turn_request(STORE_SPEC))
    lines.turn = turn
    async with contextlib.AsyncExitStack() as client:
        if order is not None:
            client.callback(order.append, "client closed")
        readings = UsageReadings(agent.notify, conversation, USAGE_NOTIFICATION)
        readings.store()
        readings.watch()
        await agent.store_the_turn(turn, client, conversation, readings)
    return lines


def _bash(cid: str | None, command: str, **result: Any) -> dict[str, Any]:
    return call("run_command", cid, {"command_line": command, **result})


def _active(cid: str | None, command: str) -> dict[str, Any]:
    return step("TOOL_CALL", "ACTIVE", target="TARGET_ENVIRONMENT", tool_calls=[_bash(cid, command)])


def _done(cid: str | None, command: str, **result: Any) -> dict[str, Any]:
    return step(
        "TOOL_CALL", "DONE", target="TARGET_ENVIRONMENT", tool_calls=[_bash(cid, command, exit_code=0, **result)]
    )


def _reply(text: str) -> dict[str, Any]:
    return step("TEXT_RESPONSE", "DONE", content=text, content_delta=text)


def _ended(lines: Lines) -> dict[str, str]:
    return {fact.call_id: fact.status for fact in lines.facts if isinstance(fact, ToolEnded)}


def _steps_seen(count: int) -> Callable[[list[Fact]], bool]:
    seen = [0]

    def enough(_facts: list[Fact]) -> bool:
        seen[0] += 1
        return seen[0] > count

    return enough


class TestTheConfig:
    @pytest.mark.skipif(os.name == "nt", reason="the golden records POSIX paths, and the SDK checks os.path.isabs")
    @pytest.mark.parametrize("case", sorted(GOLDEN_CASES))
    def test_the_config_from_the_request_is_the_recorded_one(self, case: str) -> None:
        """Field by field, each value's ``repr``: the policies, the endpoints' key and thinking level included."""
        fields, spec_fields, resume = GOLDEN_CASES[case]
        spec = conformance_spec(
            AntigravityAgentConfig(type="antigravity", **fields),
            workspace_cwd="/workspace/antigravity",
            **({"home": AGENT_HOME, "harness_settings": explicit_settings(gemini_api_key=KEY)} | spec_fields),
        )
        conversation = Conversation(GOLDEN_CONVERSATION, spec.under_home(SESSIONS_SUBDIR), resume)
        sent = json.loads(json.dumps(config_data(spec, conversation)))
        built = local_config(sent, KEY, GOLDEN_ENV)
        golden = json.loads(CONFIG_GOLDEN.read_text(encoding="utf-8"))[case]
        assert {field: repr(getattr(built, field)) for field in golden} == golden

    def test_each_policy_step_is_the_sdks_own_policy(self) -> None:
        plan = [
            ["allow_all", "*"],
            ["deny_all", "*"],
            ["allow", "view_file"],
            ["deny", "run_command"],
            ["deny", "invoke_subagent"],
        ]
        assert adapter.policies(plan) == [
            policy.allow_all(),
            policy.deny_all(),
            policy.allow("view_file"),
            policy.deny("run_command"),
            policy.deny("invoke_subagent"),
        ]

    def test_every_sdk_builtin_has_a_canonical_name_or_is_always_allowed(self) -> None:
        """A builtin the SDK adds or renames would decode under its native name and escape a restriction,
        so it fails here, not in a live run (ADR 0018#antigravity-restriction-denies-subagent)."""
        assert {tool.value for tool in BuiltinTools} <= set(NATIVE_TO_CANONICAL) | ALWAYS_ALLOWED_TOOLS

    def test_each_subagent_call_is_the_wire_name_its_deny_names(self) -> None:
        """A static policy rule reaches the binary as the tool name itself, so a subagent call whose wire
        field differs would be denied under a name the binary never sees
        (ADR 0018#antigravity-restriction-denies-subagent)."""
        wire = local_connection_config.BUILTIN_TOOL_PROTO_FIELDS
        sent = {name: wire.get(BuiltinTools(name)) for name in SUBAGENT_CALLS}
        assert sent == {name: name for name in SUBAGENT_CALLS}

    def test_the_thinking_levels_are_the_sdks(self) -> None:
        """A level the Literal admits and the SDK cannot build would fail the turn, not `plan`."""
        assert set(get_args(ThinkingLevel.__value__)) == {level.value for level in SdkThinkingLevel}

    def test_the_default_model_is_the_sdks(self) -> None:
        assert DEFAULT_MODEL == models.DEFAULT_MODEL

    def test_the_thinking_level_is_set_on_every_resolved_endpoint(self) -> None:
        """The SDK validates its model list in a model validator, so the level goes on after construction."""
        data = config_data(
            replace(STORE_SPEC, config=AntigravityAgentConfig(type="antigravity", thinking_level="low")),
            Conversation(GOLDEN_CONVERSATION, "/s", False),
        )
        endpoints = [target.endpoint for target in local_config(data, KEY, {}).models or []]
        assert endpoints, "the SDK resolved no model at all"
        assert all(
            isinstance(found, GeminiAPIEndpoint)
            and found.options is not None
            and found.options.thinking_level is SdkThinkingLevel.LOW
            for found in endpoints
        )

    def test_a_host_vertex_switch_never_reaches_the_config(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """The SDK's constructor reads ``GOOGLE_GENAI_USE_VERTEXAI`` unless told; the adapter tells it."""
        monkeypatch.setenv("GOOGLE_GENAI_USE_VERTEXAI", "true")
        config = local_config(config_data(STORE_SPEC, Conversation(GOLDEN_CONVERSATION, "/s", False)), KEY, {})
        assert config.vertex is False
        assert all(isinstance(target.endpoint, GeminiAPIEndpoint) for target in config.models or [])

    def test_the_harness_path_variable_is_the_sdk_s(self) -> None:
        """The adapter names the binary in this variable, so an SDK rename fails here, not in a live run."""
        assert HARNESS_PATH_ENV == local_connection._HARNESS_PATH_ENV_VAR  # pyright: ignore[reportPrivateUsage]

    def test_installed_sdk_still_exposes_the_env_seam(self) -> None:
        """An omitted ``env`` stays ``None``: the connection reads ``is not None`` to build a merged env."""
        assert "env" in local_connection_config.LocalAgentConfig.model_fields
        config = local_connection_config.LocalAgentConfig(env={"PATH": "/sandbox/mocks:/usr/bin"})
        assert config.env == {"PATH": "/sandbox/mocks:/usr/bin"}
        assert local_connection_config.LocalAgentConfig().env is None


class TestTheImport:
    def test_importing_the_module_patches_nothing(self) -> None:
        """In a fresh interpreter, so no other case's `prepare` can stand in for the import."""
        probe = (
            "from google.antigravity.connections.local import local_connection as c\n"
            "before = (c._PROCESS_WAIT_TIMEOUT_SECONDS, c.LocalConnection._start_stderr_reader)\n"
            "import coder_eval_antigravity.adapter\n"
            "assert (c._PROCESS_WAIT_TIMEOUT_SECONDS, c.LocalConnection._start_stderr_reader) == before\n"
        )
        done = subprocess.run(
            [sys.executable, "-c", probe],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=60,
            check=False,
        )
        assert done.returncode == 0, done.stderr

    def test_prepare_bounds_the_wait_and_tees_the_reader(self) -> None:
        AntigravityAdapter(Lines().protocol, Lines().stderr).prepare()
        assert getattr(local_connection, PROCESS_WAIT) == PROCESS_WAIT_SECONDS
        assert local_connection.LocalConnection._start_stderr_reader is not adapter._SDK_STDERR_READER  # pyright: ignore[reportPrivateUsage]

    def test_the_bound_is_under_the_sdk_default_it_replaces(self) -> None:
        """A bound at or above the SDK's own default would leave the freeze this exists to stop."""
        assert PROCESS_WAIT_SECONDS < SDK_PROCESS_WAIT_DEFAULT


class TestTheStoredTurn:
    async def test_a_turn_that_closes_its_calls_is_drained_once_and_ends_idle(self) -> None:
        conversation = _conversation([_done("t1", "echo hi", combined_output="hi"), _reply("done")])
        lines = await _store(conversation)
        assert conversation.receive_steps.call_count == 1
        assert lines.methods[-1] == IDLE_NOTIFICATION

    async def test_a_tool_stuck_waiting_for_user_is_not_waited_out(self) -> None:
        """A headless run never answers the question, so a call WAITING_FOR_USER ends nothing."""
        asking = step(
            "TOOL_CALL",
            "WAITING_FOR_USER",
            target="TARGET_ENVIRONMENT",
            tool_calls=[call("ask_question", "t1", {"question": "which region?"})],
        )
        conversation = _conversation([asking, _reply("waiting on you")])
        lines = await _store(conversation)
        assert conversation.receive_steps.call_count == 1
        assert _ended(lines) == {}

    @pytest.mark.parametrize("cid", ["bg1", None], ids=["with-id", "id-less"])
    async def test_a_job_that_ends_inside_the_turn_completes_in_one_drain(self, cid: str | None) -> None:
        """The binary wakes the conversation itself when the job ends; the fallback id is stable."""
        conversation = _conversation(
            [
                _active(cid, "sleep 12 && echo done"),
                _reply("I've started this in the background."),
                _done(cid, "sleep 12 && echo done", combined_output="done"),
                _reply("All finished."),
            ]
        )
        lines = await _store(conversation)
        assert conversation.receive_steps.call_count == 1
        assert _ended(lines) == {cid or "run_command_0_0": "success"}
        assert lines.methods[-1] == IDLE_NOTIFICATION

    async def test_an_idle_conversation_with_a_call_still_active_ends_at_once(self) -> None:
        conversation = _conversation([_active("bg1", "sleep 999"), _reply("started")])
        lines = await _store(conversation)
        assert conversation.receive_steps.call_count == 1
        assert _ended(lines) == {}
        assert lines.methods[-1] == IDLE_NOTIFICATION

    async def test_the_hosts_close_closes_the_client_first_and_marks_the_turn_idle(self) -> None:
        order: list[str] = []
        conversation = _waiting(_active("bg1", "sleep 617"), _reply("started"), order=order)
        lines = await _store(conversation, lines=Lines(close_when=_steps_seen(2)), order=order)
        assert order == ["client closed", "stream cancelled"]
        assert lines.methods == [USAGE_NOTIFICATION, "step", "step", IDLE_NOTIFICATION]
        assert conversation.cancel.await_count == 0, "nobody asked for a stop"

    async def test_with_no_close_the_stream_is_not_bounded_and_a_cancel_closes_the_client_first(self) -> None:
        order: list[str] = []
        lines = Lines()
        store = asyncio.create_task(
            _store(_waiting(_active("bg1", "sleep 617"), order=order), lines=lines, order=order)
        )
        done, _ = await asyncio.wait([store], timeout=0.3)
        assert not done, "the stream ended with nothing to end it"
        store.cancel()
        await asyncio.wait([store], timeout=SETTLE_SECONDS)
        assert store.cancelled()
        assert order == ["client closed", "stream cancelled"]
        assert IDLE_NOTIFICATION not in lines.methods

    @pytest.mark.parametrize("close", [False, True], ids=["stop", "stop-then-close"])
    async def test_a_stopped_turn_sends_one_cancel_and_is_not_marked_idle(self, close: bool) -> None:
        order: list[str] = []
        conversation = _waiting(_active("bg1", "sleep 617"), _reply("started"), order=order)
        lines = Lines(stop_when=bool, close_when=_steps_seen(2) if close else None)
        await _store(conversation, lines=lines, order=order)
        assert conversation.cancel.await_count == 1
        assert IDLE_NOTIFICATION not in lines.methods


class TestHowTheStreamEnds:
    async def test_an_exception_after_a_requested_stop_ends_the_turn(self) -> None:
        """After the vendor's cancel the SDK ends the stream by raising; that is the stopped turn's end."""
        conversation = _conversation([_reply("partial")], then=AntigravityExecutionError("Turn cancelled"))
        lines = await _store(conversation, lines=Lines(stop_when=bool))
        assert conversation.cancel.await_count == 1
        assert IDLE_NOTIFICATION not in lines.methods

    async def test_the_sdk_s_own_cancel_after_the_stop_is_the_stopped_turn_s_end(self) -> None:
        conversation = _conversation([_reply("partial")], then=AntigravityCancelledError())
        lines = await _store(conversation, lines=Lines(stop_when=bool))
        assert IDLE_NOTIFICATION not in lines.methods

    async def test_an_execution_error_nobody_asked_for_is_raised(self) -> None:
        conversation = _conversation([_reply("partial")], then=AntigravityExecutionError("stream died"))
        with pytest.raises(AntigravityExecutionError, match="stream died"):
            await _store(conversation)

    async def test_a_cancel_the_sdk_raised_itself_is_a_failure(self) -> None:
        conversation = _conversation([], then=asyncio.CancelledError())
        with pytest.raises(RuntimeError, match="cancelled the turn itself"):
            await _store(conversation)

    async def test_a_runtime_error_after_a_step_is_raised_and_not_drained_again(self) -> None:
        conversation = _conversation([_reply("done")], then=RuntimeError("reducer bug"))
        with pytest.raises(RuntimeError, match="reducer bug"):
            await _store(conversation)
        assert conversation.receive_steps.call_count == 1

    async def test_a_cancel_that_fails_is_a_diagnostic_and_the_turn_still_ends(self) -> None:
        """Best effort and once: a cancel that raised is not sent again."""
        conversation = _conversation([_reply("partial")], then=AntigravityExecutionError("Turn cancelled"))
        conversation.cancel.side_effect = RuntimeError("the socket is gone")
        lines = await _store(conversation, lines=Lines(stop_when=bool))
        assert any("did not land" in text for text in lines.err)
        assert conversation.cancel.await_count == 1

    async def test_a_stream_that_ended_on_a_running_conversation_notifies_no_idle_line(self) -> None:
        """The SDK also ends its stream quietly when the socket closes mid-turn; that turn did not end."""
        lines = await _store(_conversation([_reply("partial")], idle=False))
        assert lines.methods == [USAGE_NOTIFICATION, "step"]
        assert not any(isinstance(fact, TurnEnded) for fact in lines.facts)

    async def test_a_second_cancel_during_the_close_still_ends_the_stream(self) -> None:
        parked, unwound, closing = asyncio.Event(), asyncio.Event(), asyncio.Event()
        conversation = create_autospec(SdkConversation, instance=True)

        async def receive_steps() -> AsyncIterator[LocalConnectionStep]:
            try:
                parked.set()
                await asyncio.Event().wait()
                yield LocalConnectionStep.model_validate(_reply("never"))
            finally:
                unwound.set()

        async def a_close_that_does_not_finish() -> None:
            closing.set()
            await asyncio.Event().wait()

        conversation.receive_steps.side_effect = receive_steps
        conversation.total_usage = UsageMetadata()
        lines = Lines()
        agent = AntigravityAdapter(lines.protocol, lines.stderr)
        turn = base.Turn(turn_request(STORE_SPEC))
        client = contextlib.AsyncExitStack()
        client.push_async_callback(a_close_that_does_not_finish)
        readings = UsageReadings(agent.notify, conversation, USAGE_NOTIFICATION)
        store = asyncio.create_task(agent.store_the_turn(turn, client, conversation, readings))
        await asyncio.wait_for(parked.wait(), SETTLE_SECONDS)
        store.cancel()
        await asyncio.wait_for(closing.wait(), SETTLE_SECONDS)
        store.cancel()
        await asyncio.wait([store], timeout=SETTLE_SECONDS)
        assert store.cancelled()
        assert unwound.is_set(), "the second cancel skipped the stream's own cancel, so its task outlived the turn"


class TestTheUsageReadings:
    async def test_a_reading_is_notified_only_when_it_moved(self) -> None:
        conversation = _conversation([_active("t1", "ls"), _done("t1", "ls"), usage(100, 0, 10, 0), _reply("done")])
        lines = await _store(conversation)
        assert lines.methods == [USAGE_NOTIFICATION, "step", "step", USAGE_NOTIFICATION, "step", IDLE_NOTIFICATION]

    async def test_a_stopped_turn_still_notifies_its_final_reading(self) -> None:
        conversation = _conversation(
            [_reply("partial")], then=AntigravityExecutionError("Turn cancelled"), billed_last=usage(40, 0, 4, 0)
        )
        lines = await _store(conversation, lines=Lines(stop_when=bool))
        assert lines.methods == [USAGE_NOTIFICATION, "step", USAGE_NOTIFICATION]
        billed = [fact.usage_delta.uncached_input for fact in lines.facts if isinstance(fact, GenerationEnded)]
        assert billed == [40], "the reply's generation is cut by the reading the stop left"

    async def test_a_stream_that_raised_still_notifies_its_final_reading(self) -> None:
        lines = Lines()
        conversation = _conversation([_reply("done")], then=RuntimeError("reducer bug"), billed_last=usage(40, 0, 4, 0))
        with pytest.raises(RuntimeError, match="reducer bug"):
            await _store(conversation, lines=lines)
        assert lines.methods[-1] == USAGE_NOTIFICATION

    async def test_a_final_reading_that_fails_keeps_the_stream_s_own_failure(self) -> None:
        conversation = _conversation([_reply("done")], then=RuntimeError("reducer bug"), billed_last=usage(40, 0, 4, 0))
        lines = Lines()
        failing = False
        protocol = lines.protocol

        def protocol_then_fail(text: str) -> None:
            if failing:
                raise OSError("the protocol pipe is gone")
            protocol(text)

        lines.protocol = protocol_then_fail  # type: ignore[method-assign]
        conversation.receive_steps.side_effect, drain = None, conversation.receive_steps.side_effect

        async def drain_then_break() -> AsyncIterator[LocalConnectionStep]:
            nonlocal failing
            try:
                async for found in drain():
                    yield found
            finally:
                failing = True

        conversation.receive_steps.side_effect = drain_then_break
        with pytest.raises(RuntimeError, match="reducer bug"):
            await _store(conversation, lines=lines)
        assert any("the final usage reading was not stored" in text for text in lines.err)


def _sdk_threads() -> dict[int, str]:
    """Every live thread whose stack reaches the vendor SDK, and the innermost SDK function it is in."""
    found: dict[int, str] = {}
    for ident, frame in sys._current_frames().items():
        for inner, _ in traceback.walk_stack(frame):
            if inner.f_code.co_filename.startswith(SDK_ROOT):
                found[ident] = inner.f_code.co_name
                break
    return found


@pytest.fixture
async def sdk_threads_left() -> Callable[[], Awaitable[dict[int, str]]]:
    """What a case awaits after its turn: the SDK threads that appeared since it began, still alive."""
    before = set(_sdk_threads())
    loop = asyncio.get_running_loop()

    async def left() -> dict[int, str]:
        deadline = loop.time() + SETTLE_SECONDS
        while True:
            found = {ident: where for ident, where in _sdk_threads().items() if ident not in before}
            if not found or loop.time() >= deadline:
                return found
            await asyncio.sleep(0.05)

    return left


class Turned:
    """One whole turn served in-process against `antigravity_fake_harness`: its lines and the fake's wire."""

    def __init__(self, lines: Lines, wire: Wire, binary: Path) -> None:
        self.lines, self.wire, self.binary = lines, wire, binary

    @property
    def end(self) -> dict[str, Any]:
        (found,) = self.lines.turn_ends()
        return found


async def _serve(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    body: Body,
    *,
    binary_body: str = "pass",
    during: Callable[[Lines], Awaitable[None]] | None = None,
    while_connecting: Callable[[Lines], Awaitable[None]] | None = None,
    interrupt_seconds: float = 2.0,
    stderr_pause: float = 0.0,
) -> Turned:
    """Serve one turn to its `TURN_END`, then the end of input.

    ``during`` runs once the request is in; ``while_connecting`` runs inside the SDK's websocket
    connect, before the handshake ends.
    """
    fake = tmp_path / "fake-bin"
    binary = write_fake_cli(fake, "localharness", body=binary_body, version="not-asked")
    wire = install(monkeypatch, binary=binary, body=body, stderr_pause=stderr_pause)
    lines = Lines()
    if while_connecting is not None:
        connect = local_connection.websockets.connect

        async def hooked(url: str, **options: Any) -> Any:
            await while_connecting(lines)
            return await connect(url, **options)

        monkeypatch.setattr(local_connection.websockets, "connect", hooked)
    spec = conformance_spec(
        AntigravityAgentConfig(type="antigravity"),
        workspace_cwd=str(tmp_path),
        home=str(tmp_path / "home"),
        harness_settings=explicit_settings(gemini_api_key=KEY),
    )
    request = turn_request(spec, fake_dir=fake, interrupt_seconds=interrupt_seconds)
    agent = AntigravityAdapter(lines.protocol, lines.stderr)
    serving = asyncio.create_task(agent.serve(lines.reader))
    lines.send(credentials_message(build_launch(spec), spec, {}))
    lines.send(request)
    if during is not None:
        await during(lines)
    await lines.wait_for(lambda: bool(lines.turn_ends()))
    lines.reader.feed_eof()
    assert await asyncio.wait_for(serving, BINARY_TIMEOUT_SECONDS) == 0
    return Turned(lines, wire, binary)


def _stop(lines: Lines) -> None:
    lines.send({"type": base.STOP, "turn": 1, "attempt": 1})


def _stop_after(steps: int) -> Callable[[Lines], Awaitable[None]]:
    async def stop(lines: Lines) -> None:
        await lines.wait_for(lambda: lines.methods.count("step") >= steps)
        _stop(lines)

    return stop


class TestATurn:
    """A whole turn, the SDK's own connection code running in this process against the fake binary."""

    async def test_it_notifies_the_session_the_baseline_every_step_and_the_idle_line(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        turned = await _serve(tmp_path, monkeypatch, reply())
        methods = [method for method in turned.lines.methods if not method.startswith("coder_eval_adapter/")]
        assert methods[:2] == ["coder_eval/session", USAGE_NOTIFICATION]
        assert methods[-1] == IDLE_NOTIFICATION
        assert turned.end["result"] == "completed"
        assert turned.wire.prompts == ["do the task"]

    async def test_the_binary_is_named_in_the_sdks_env_and_the_key_in_none(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        turned = await _serve(tmp_path, monkeypatch, reply())
        assert turned.wire.popen_argv == [str(turned.binary)]
        assert turned.wire.popen_env is not None
        assert turned.wire.popen_env[HARNESS_PATH_ENV] == str(turned.binary)
        assert turned.wire.popen_env["CI"] == "1", "the launch's overlay reaches the binary"
        assert KEY not in turned.wire.popen_env.values()
        assert turned.wire.init is not None
        assert {model.gemini_api_endpoint.api_key for model in turned.wire.init.models} == {KEY}

    async def test_prepare_bounds_the_process_wait_before_the_client_starts(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The fake reads the global at the spawn, inside `Agent.__aenter__`."""
        setattr(local_connection, PROCESS_WAIT, SDK_PROCESS_WAIT_DEFAULT)
        turned = await _serve(tmp_path, monkeypatch, reply())
        assert turned.wire.popen_process_wait == PROCESS_WAIT_SECONDS

    @pytest.mark.parametrize("stderr_pause", [0.0, LATE_STDERR_SECONDS], ids=["prompt-drain", "late-drain"])
    async def test_the_binarys_stderr_is_teed_before_the_end_mark(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stderr_pause: float
    ) -> None:
        """The SDK drains the stderr on a thread that its disconnect waits for at most one second."""
        turned = await _serve(
            tmp_path,
            monkeypatch,
            reply(),
            binary_body="sys.stderr.write('a note on stderr\\n')",
            stderr_pause=stderr_pause,
        )
        err = turned.lines.err
        assert "a note on stderr" in err
        assert err.index("a note on stderr") < err.index(f"{base.END_MARK_PREFIX} nonce-1")

    async def test_a_stderr_that_does_not_end_holds_the_turn_only_for_the_bound(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(adapter, "STDERR_DRAIN_SECONDS", 0.05)
        turned = await _serve(
            tmp_path,
            monkeypatch,
            reply(),
            binary_body="sys.stderr.write('a note on stderr\\n')",
            stderr_pause=HELD_STDERR_SECONDS,
        )
        assert turned.end["result"] == "completed"
        err = turned.lines.err
        await turned.lines.wait_for(lambda: "a note on stderr" in err)
        assert err.index("a note on stderr") > err.index(f"{base.END_MARK_PREFIX} nonce-1")

    async def test_the_hosts_stop_sends_the_vendors_cancel_once(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        turned = await _serve(tmp_path, monkeypatch, tool_then_wait(), during=_stop_after(3))
        assert turned.wire.halts == 1
        assert turned.end["result"] == "stopped"
        assert IDLE_NOTIFICATION not in turned.lines.methods

    async def test_the_hosts_close_closes_the_client_and_marks_the_turn_idle(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        async def close_after_the_reply(lines: Lines) -> None:
            await lines.wait_for(lambda: lines.methods.count("step") >= 3)
            lines.send({"type": base.CLOSE, "turn": 1, "attempt": 1})

        turned = await _serve(tmp_path, monkeypatch, waits_on_a_backgrounded_job(), during=close_after_the_reply)
        assert turned.end["result"] == "completed"
        assert turned.wire.halts == 0
        assert turned.wire.process.wait.called, "the client was closed, so its process was reaped"
        notified = [method for method in turned.lines.methods if not method.startswith("coder_eval_adapter/")]
        assert notified[-1] == IDLE_NOTIFICATION

    async def test_a_stop_during_the_handshake_sends_no_prompt(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        async def stopped(lines: Lines) -> None:
            _stop(lines)
            await lines.wait_for(lambda: any("stop set" in text for text in lines.err))

        turned = await _serve(tmp_path, monkeypatch, reply(), while_connecting=stopped)
        assert turned.wire.prompts == []
        notified = [method for method in turned.lines.methods if not method.startswith("coder_eval_adapter/")]
        assert notified == ["coder_eval/session", USAGE_NOTIFICATION]
        assert turned.wire.process.wait.called, "the client the handshake opened was still closed"
        assert turned.end["result"] == "stopped"

    @pytest.mark.parametrize(
        "body",
        [tool_then_wait(honour_the_halt=False), waits_on_a_backgrounded_job()],
        ids=["ignores-the-halt", "waits-on-a-job"],
    )
    async def test_a_turn_the_adapter_cancels_closes_the_client_and_strands_no_sdk_thread(
        self,
        body: Body,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        sdk_threads_left: Callable[[], Awaitable[dict[int, str]]],
    ) -> None:
        """The vendor carries on after the cancel; the base's cancel then ends the turn, client first."""
        turned = await _serve(tmp_path, monkeypatch, body, during=_stop_after(2), interrupt_seconds=1.0)
        assert turned.end["result"] == "stopped"
        assert turned.wire.process.wait.called, "the client was never closed, so its process was never reaped"
        assert turned.wire.process.stdin.closed
        assert IDLE_NOTIFICATION not in turned.lines.methods, "a stream the close ended was stored as an idle turn"
        assert await sdk_threads_left() == {}

    async def test_a_binary_that_never_answers_ends_the_turn_with_its_stderr(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        turned = await _serve(
            tmp_path, monkeypatch, reply(), binary_body="sys.stderr.write('no handshake\\n'); exit(3)"
        )
        assert turned.wire.binary_exit == 3
        assert turned.end["result"] == "error"
        assert "no handshake" in (turned.end["error"] or "")


class TestThePinnedSdkState:
    async def test_waiting_for_tasks_is_not_idle(self) -> None:
        """The host's close exists because the pinned SDK does not report this state idle (arch#antigravity).
        An SDK that starts to report it idle ends the stream by itself, and this case says so."""

        async def send(_event: wire_pb.InputEvent) -> None:
            return None

        processor = LocalHarnessEventProcessor(send_input_event_fn=send)
        processor.reset_for_turn()
        for state in ("STATE_RUNNING", "STATE_WAITING_FOR_TASKS"):
            update = wire_pb.TrajectoryStateUpdate(state=getattr(wire_pb.TrajectoryStateUpdate, state))
            await processor.process_event(wire_pb.OutputEvent(trajectory_state_update=update))
        assert processor.is_idle.is_set() is False
        assert processor.step_queue.empty()
        idle = wire_pb.TrajectoryStateUpdate(state=wire_pb.TrajectoryStateUpdate.STATE_FULLY_IDLE)
        await processor.process_event(wire_pb.OutputEvent(trajectory_state_update=idle))
        assert processor.is_idle.is_set() is True
