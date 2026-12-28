"""The session arm against the scripted adapter: one process per replicate, kept by a stop, retired by a failure.

Every case runs the real launcher, `coder_eval_adapter/run.py`, under this interpreter on the
local driver, with a fake adapter file whose turn is a body. So these cases are about the
runner's side of the protocol (ADR 0021): the lines it stores, the requests it sends, when it keeps
the adapter and when it starts another.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from collections.abc import AsyncIterator, Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

import pytest

from coder_eval.env.local import LocalEnvironment
from coder_eval.env.protocol import AdapterFiles, EnvError, Environment, Process
from coder_eval.harness import session
from coder_eval.harness.adapter_process import AdapterProcess
from coder_eval.harness.attempt import UNENFORCEABLE_COST_REASON, AttemptResult, RunnerBudgets, TurnAttempt
from coder_eval.harness.base import Harness
from coder_eval.harness.follow import Follower
from coder_eval.harness.lines import LineWriter
from coder_eval.harness.protocol import InProcessTool
from coder_eval.harness.runner import TurnRunner
from coder_eval.harness.session import STOP_SIGNAL
from coder_eval.kernel.llm.transport import ToolSpec
from coder_eval.kernel.retry import RetryDecision
from coder_eval.schema.inputs.limits import RunLimits
from coder_eval.schema.records.common import AgentErrorCategory, ErrorCategory, Outcome
from coder_eval.schema.records.extension import Requested
from coder_eval.schema.records.stream import (
    DeadlineExpired,
    HarnessLine,
    InterruptSent,
    ProcessExited,
    ProcessSpawned,
    ReapDone,
    RunnerLine,
)
from coder_eval.testing import FAKE_REQUESTS_NAME, read_fake_requests
from coder_eval.testing.conformance import ContainerShapedEnvironment, conformance_spec
from tests.unit.harness.conftest import CountingFollower, env_spec, runner_events
from tests.unit.harness.fake_adapter_harness import (
    CLEAN,
    PACKAGE_DIR,
    AbsentPinHarness,
    FakeAdapterHarness,
    PinnedAdapterHarness,
    adapter_files,
)
from tests.unit.harness.fake_harness import WINDOWS_START_SECONDS, FakeAgentConfig


BUDGETS = RunnerBudgets(turn_timeout_s=10.0, interrupt_seconds=0.5, reap_seconds=0.5)

SLOW_START_SECONDS = 5.0 + WINDOWS_START_SECONDS
"""How long a slow ``prepare`` sleeps: a start that waits for it outlasts every at-once bound."""

TURN_END_TWICE = """
for _ in range(2):
    adapter.control(
        base.TURN_END, turn=turn.turn, attempt=turn.attempt, nonce=turn.nonce, result="completed", error=None,
        child_exit=None,
    )
await sleep(30)
"""
"""A second ``turn_end`` for the request in flight, before its end mark."""

DIES_AFTER_TURN_ONE = (
    """
if turn.turn == 1:
    asyncio.get_running_loop().call_later(0.2, os._exit, 5)
"""
    + CLEAN
)
"""Turn 1 completes, then the adapter dies between turns."""

DEADLINE = RunnerBudgets(turn_timeout_s=1.0, interrupt_seconds=0.5, reap_seconds=0.5)

BLOCKED_ON_TURN_ONE = (
    'if turn.turn == 1:\n    emit({"method": "note", "params": {"pid": os.getpid()}})\n    time.sleep(30)\n' + CLEAN
)
"""Turn 1 blocks the adapter's own loop past every budget; a later turn is clean."""

STOPPED_ON_TURN_ONE = (
    'if turn.turn == 1:\n    emit({"method": "note", "params": {"pid": os.getpid()}})\n    await wait_stop()\n' + CLEAN
)
"""Turn 1 waits for the host's stop; a later turn is clean."""

LATE_LINE = """
if turn.turn == 1:
    loop = asyncio.get_running_loop()

    def write_when_released():
        if os.path.exists({release!r}):
            adapter.notify({{"method": "tool_start", "params": {{"id": "late"}}}})
        else:
            loop.call_later(0.02, write_when_released)

    write_when_released()
"""
"""A notification the adapter writes once the ``release`` file exists, which a case makes after the turn."""

CREDENTIAL_NOTE = """
env = base.merged_env(turn, adapter.credentials)
emit({"method": "note", "params": {
    "overlay": env.get("FAKE_API_KEY") == "s3cr3t-value",
    "adapter_only": "FAKE_ADAPTER_TOKEN" in env,
    "held": adapter.credentials.get("FAKE_ADAPTER_TOKEN") == "adapter-only",
}})
"""
"""What the binary's environment and the adapter's own credentials hold, as booleans only."""

MODEL_KEY_NOTE = """
env = base.merged_env(turn, adapter.credentials)
emit({"method": "note", "params": {"model_key": env.get("FAKE_MODEL_KEY") == "m0del-key-value"}})
"""
"""Whether the binary's environment holds the spec's model credential, as a boolean only."""

WAITS_FOR_THE_CLOSE = """
emit({"method": "turn_started", "params": {"id": "t1"}})
await wait_close()
emit({"method": "turn_end", "params": {}})
"""

UNPRICED_GENERATIONS = """
emit({"method": "turn_started", "params": {"id": "t1"}})
for index in range(6):
    emit({"method": "gen_start", "params": {}})
    emit({"method": "gen_end", "params": {"id": f"m{index}", "usage": {"uncached_input": 100000, "output": 50000}}})
    await sleep(1.0)
emit({"method": "turn_end", "params": {}})
"""
"""Six generations nothing can price, one second apart: a kill at the first leaves five unrun."""

THREE_TOOL_CALLS = """
texts = [await call_tool("echo", {"x": 1}), await call_tool("broken", {}), await call_tool("missing", {})]
emit({"method": "note", "params": {"texts": texts, "tools": [tool["name"] for tool in turn.tools]}})
"""


@dataclass
class Run:
    """One replicate on the session arm: its runner, its stored lines, its environment and the fake's record."""

    runner: TurnRunner
    lines: list[HarnessLine | RunnerLine]
    env: Environment
    record: Path

    async def turn(self, prompt: str = "go", **fields: Any) -> AttemptResult:
        spec = conformance_spec(FakeAgentConfig(), workspace_cwd=str(self.env.workspace_root), prompt=prompt, **fields)
        return await self.runner.run_turn(spec)

    def requests(self) -> list[dict[str, Any]]:
        return [request for _, request in read_fake_requests(self.record) if isinstance(request, dict)]

    def of(self, event: type[RunnerLine]) -> list[Any]:
        return [line for line in self.lines if isinstance(line, event)]

    def notes(self) -> list[dict[str, Any]]:
        found = []
        for line in self.lines:
            if isinstance(line, HarnessLine) and line.src == "stdout" and line.line.startswith("{"):
                message = json.loads(line.line)
                if message.get("method") == "note":
                    found.append({"turn": line.turn, **message["params"]})
        return found

    def pids(self) -> list[int]:
        return [note["pid"] for note in self.notes() if "pid" in note]


@contextlib.asynccontextmanager
async def replicate(
    tmp_path: Path,
    body: str,
    *,
    prepare: str = "",
    harness: Harness | None = None,
    budgets: RunnerBudgets = BUDGETS,
    limits: RunLimits | None = None,
    retries: bool = False,
    task_timeout_s: float | None = None,
    adapter: AdapterFiles | None = None,
    driver: type[LocalEnvironment] = LocalEnvironment,
) -> AsyncIterator[Run]:
    """A started environment over a fake adapter, and an opened runner; closed and stopped however the case ends."""
    files = adapter if adapter is not None else adapter_files(tmp_path / "fake", body, prepare=prepare)
    environment = driver(replace(env_spec(tmp_path), adapter=files))
    await environment.start()
    lines: list[HarnessLine | RunnerLine] = []
    driven = harness or FakeAdapterHarness()
    runner = TurnRunner(
        driven,
        environment,
        requested=Requested(model="fake/model"),
        contract=type(driven).contract,
        limits=limits,
        armed=(),
        stream=lines.append,
        budgets=budgets,
        retries=retries,
        task_timeout_s=task_timeout_s,
    )
    try:
        await runner.open()
        yield Run(runner, lines, environment, files.module_file.parent / FAKE_REQUESTS_NAME)
    finally:
        await runner.close()
        await environment.stop()


def spawns(monkeypatch: pytest.MonkeyPatch) -> list[Process]:
    """Every process the local driver spawns, in order."""
    seen: list[Process] = []
    real = LocalEnvironment.exec_stream

    async def recorded(self: LocalEnvironment, cmd: Any, **kwargs: Any) -> Process:
        proc = await real(self, cmd, **kwargs)
        seen.append(proc)
        return proc

    monkeypatch.setattr(LocalEnvironment, "exec_stream", recorded)
    return seen


def instant_retries(monkeypatch: pytest.MonkeyPatch, *, limit: int) -> None:
    def scripted(
        kind: AgentErrorCategory,
        *,
        tool_calls: int,
        retries_made: int,
        jitter_fraction: float,
        cap: int | None = None,
    ) -> RetryDecision:
        if retries_made >= limit:
            return RetryDecision(retry=False, delay_s=None, reason="final here")
        return RetryDecision(retry=True, delay_s=0.0, reason=f"retry {retries_made + 1}")

    monkeypatch.setattr("coder_eval.harness.runner.decide_retry", scripted)


def stored(run: Run, src: str) -> list[HarnessLine]:
    return [line for line in run.lines if isinstance(line, HarnessLine) and line.src == src]


class TestACleanTurn:
    async def test_it_completes_and_stores_the_notifications_and_the_stderr(self, tmp_path: Path) -> None:
        async with replicate(tmp_path, CLEAN) as run:
            attempted = await run.turn()
            assert attempted.line.outcome is Outcome.COMPLETED
            assert run.runner.session == "s-1"
            assert "the adapter's stderr" in [line.line for line in stored(run, "stderr")]
            methods = [json.loads(line.line)["method"] for line in stored(run, "stdout")]
            assert methods == ["session", "turn_started", "gen_start", "gen_end", "note", "turn_end"]
            assert all(line.turn == 1 for line in stored(run, "stdout"))
        assert runner_events(run.lines) == [
            "stream_opened",
            "attempt_started",
            "process_spawned",
            "attempt_ended",
            "process_exited",
        ]
        (spawned,) = run.of(ProcessSpawned)
        assert (spawned.owner, spawned.turn) == ("runner", 1)
        (exited,) = run.of(ProcessExited)
        assert (exited.turn, exited.attempt, exited.exit_code, exited.deliberate) == (0, 0, 0, True)

    async def test_the_request_carries_the_turn_and_the_launch_data(self, tmp_path: Path) -> None:
        async with replicate(tmp_path, CLEAN) as run:
            await run.turn(prompt="the prompt", path_prepend=("/opt/bin",), withheld=("OTHER_TOKEN",))
            first, request = run.requests()
        assert first["type"] == "credentials"
        assert request["type"] == "turn"
        assert (request["turn"], request["attempt"], request["prompt"]) == (1, 1, "the prompt")
        assert (request["turn_timeout_s"], request["interrupt_seconds"]) == (10.0, 0.5)
        assert (request["path_prepend"], request["withheld"]) == (["/opt/bin"], ["OTHER_TOKEN"])
        assert request["methods"] == {"note": "note"}
        assert request["request"] == {"label": "fake", "attempt": 1}

    async def test_a_print_to_fd_1_reaches_stderr_and_damages_nothing(self, tmp_path: Path) -> None:
        body = 'print_stdout("a library printed this")\nprint("and this")\n' + CLEAN
        async with replicate(tmp_path, body) as run:
            attempted = await run.turn()
            assert attempted.line.outcome is Outcome.COMPLETED
            texts = [line.line for line in stored(run, "stderr")]
            assert "a library printed this" in texts
            assert "and this" in texts
            assert all(line.line.startswith("{") for line in stored(run, "stdout"))

    async def test_a_plugins_coder_eval_notification_is_stored_as_it_was_written(self, tmp_path: Path) -> None:
        """A plugin's own ``coder_eval/`` method is outside the protocol's namespace, so it is a notification."""
        line = '{"method": "coder_eval/thread_opened", "params": {"model": "m"}}'
        async with replicate(tmp_path, f"emit_line({line!r})\n" + CLEAN) as run:
            attempted = await run.turn()
        assert attempted.line.outcome is Outcome.COMPLETED
        assert line in [stdout.line for stdout in stored(run, "stdout")]

    async def test_a_line_between_turns_is_stored_at_turn_0_and_not_decoded(self, tmp_path: Path) -> None:
        release = tmp_path / "release"
        async with replicate(tmp_path, LATE_LINE.format(release=str(release)) + CLEAN) as run:
            await run.turn()
            release.touch()
            async with asyncio.timeout(10):
                while not any('"late"' in line.line for line in stored(run, "stdout")):  # noqa: ASYNC110 — no event to wait on
                    await asyncio.sleep(0.02)
            second = await run.turn()
        late = [line for line in stored(run, "stdout") if '"late"' in line.line]
        assert [(line.turn, line.attempt) for line in late] == [(0, 0)]
        assert second.line.tool_calls == 0


class TestOneAdapterPerReplicate:
    async def test_three_turns_through_a_sweep_use_one_adapter(self, tmp_path: Path) -> None:
        async with replicate(tmp_path, CLEAN) as run:
            for _ in range(3):
                attempted = await run.turn()
                assert attempted.line.outcome is Outcome.COMPLETED
                assert (await run.env.sweep()).count == 0
            assert len(set(run.pids())) == 1
        assert len(run.of(ProcessSpawned)) == 1
        assert len(run.of(ProcessExited)) == 1

    async def test_a_stop_keeps_the_adapter(self, tmp_path: Path) -> None:
        harness = FakeAdapterHarness()
        async with replicate(tmp_path, STOPPED_ON_TURN_ONE, budgets=DEADLINE, harness=harness) as run:
            stopped = await run.turn()
            assert stopped.line.outcome is Outcome.TIMEOUT
            assert [step for step, _, _ in harness.steps] == ["during", "after"]
            assert (await run.turn()).line.outcome is Outcome.COMPLETED
            assert len(set(run.pids())) == 1
        (interrupt,) = run.of(InterruptSent)
        (reaped,) = run.of(ReapDone)
        assert (interrupt.signal, reaped.signal, reaped.exit_code, reaped.swept_pids) == (
            STOP_SIGNAL,
            STOP_SIGNAL,
            None,
            0,
        )
        assert [line.turn for line in run.of(ProcessExited)] == [0]
        stops = [request for request in run.requests() if request["type"] == "stop"]
        assert stops == [{"type": "stop", "turn": 1, "attempt": 1}]

    async def test_a_stop_past_the_interrupt_budget_retires_it(self, tmp_path: Path) -> None:
        async with replicate(tmp_path, BLOCKED_ON_TURN_ONE, budgets=DEADLINE) as run:
            stopped = await run.turn()
            assert stopped.line.outcome is Outcome.TIMEOUT
            second = await run.turn()
            assert second.line.outcome is Outcome.COMPLETED
        (reaped,) = run.of(ReapDone)
        assert reaped.signal == "SIGKILL"
        exits = run.of(ProcessExited)
        assert [(line.turn, line.deliberate) for line in exits] == [(1, True), (0, True)]
        assert [line.turn for line in run.of(ProcessSpawned)] == [1, 2]
        assert run.of(ProcessSpawned)[0].pid != run.of(ProcessSpawned)[1].pid

    async def test_a_crash_mid_turn_is_crashed_and_the_next_turn_gets_a_new_adapter(self, tmp_path: Path) -> None:
        body = 'if turn.turn == 1:\n    emit({"method": "turn_started", "params": {"id": "t1"}})\n    exit(9)\n' + CLEAN
        async with replicate(tmp_path, body) as run:
            crashed = await run.turn()
            assert crashed.line.outcome is Outcome.CRASHED
            assert crashed.error_kind is ErrorCategory.AGENT_CRASH
            assert "exited 9" in (crashed.line.error or "")
            assert (await run.turn()).line.outcome is Outcome.COMPLETED
        assert run.of(ReapDone) == []
        exits = run.of(ProcessExited)
        assert [(line.turn, line.exit_code, line.deliberate) for line in exits] == [(1, 9, False), (0, 0, True)]
        assert len(run.of(ProcessSpawned)) == 2

    async def test_a_retire_starts_nothing_so_a_sweep_and_a_kill_before_the_next_turn_spare_it(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A dialog grades between turns: its sweep and the hand-over's kill find no adapter mid-start."""
        seen = spawns(monkeypatch)
        marker = tmp_path / "started-once"
        prepare = f"if os.path.exists({str(marker)!r}):\n    time.sleep(0.5)\nopen({str(marker)!r}, 'w').close()"
        body = "if turn.turn == 1:\n    exit(9)\n" + CLEAN
        async with replicate(tmp_path, body, prepare=prepare) as run:
            assert (await run.turn()).line.outcome is Outcome.CRASHED
            await run.env.sweep()
            await asyncio.sleep(0.2)
            await run.env.sweep()
            assert len(seen) == 1
            assert (await run.turn()).line.outcome is Outcome.COMPLETED
        assert len(seen) == 2
        assert [line.turn for line in run.of(ProcessSpawned)] == [1, 2]


class TestAProtocolErrorRetiresTheAdapter:
    @pytest.mark.parametrize(
        ("body", "named"),
        [
            (
                'emit_line(\'{"method": "coder_eval_adapter/turn_end", "params": "x"}\')\nawait sleep(30)',
                "malformed control",
            ),
            (
                'emit_line(\'{"method": "coder_eval_adapter/unknown", "params": {}}\')\nawait sleep(30)',
                "malformed control",
            ),
            ('emit_line(\'{"method": "coder_eval_adapter/turn_end", oops\')\nawait sleep(30)', "malformed control"),
            (
                'adapter.control(base.TURN_END, turn=turn.turn, attempt=turn.attempt, nonce="another",'
                ' result="completed", error=None, child_exit=None)\nawait sleep(30)',
                "not the request in flight",
            ),
            (
                "adapter.control(base.TURN_END, turn=turn.turn, attempt=turn.attempt, nonce=turn.nonce,"
                ' result="completed", error=None, child_exit=None)\nawait sleep(30)',
                "end mark did not come",
            ),
            (TURN_END_TWICE, "with no turn in flight"),
            ('adapter.control(base.INITIALIZED, versions="x")\nawait sleep(30)', "with no versions"),
            ("adapter.control(base.READY, pid=1)\nawait sleep(30)", "a second coder_eval_adapter/ready line"),
            ("adapter.control(base.STDIN_LINE, line=3)\nawait sleep(30)", "with no text"),
            ('adapter.control(base.TOOL_CALL, call_id=1, name="x", arguments={})\nawait sleep(30)', "no call_id"),
            (
                "adapter.control(base.TURN_END, turn=turn.turn, attempt=turn.attempt, nonce=turn.nonce,"
                ' result="weird", error=None, child_exit=None)\nawait sleep(30)',
                "malformed coder_eval_adapter/turn_end",
            ),
        ],
        ids=[
            "params-not-an-object",
            "unknown-method",
            "not-json",
            "mismatched-turn-end",
            "missing-end-mark",
            "second-turn-end",
            "initialized-without-versions",
            "second-ready",
            "stdin-without-text",
            "tool-call-without-call-id",
            "unknown-result",
        ],
    )
    async def test_it_crashes_the_turn_at_once_and_retires(self, tmp_path: Path, body: str, named: str) -> None:
        async with replicate(tmp_path, body) as run:
            loop = asyncio.get_running_loop()
            started = loop.time()
            crashed = await run.turn()
            assert loop.time() - started < 6 + WINDOWS_START_SECONDS
            assert crashed.line.outcome is Outcome.CRASHED
            assert named in (crashed.line.error or "")
        (reaped,) = run.of(ReapDone)
        assert reaped.signal == "SIGKILL"
        assert [line.turn for line in run.of(ProcessExited)] == [1]

    async def test_a_line_past_the_buffer_limit_retires_at_once(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr("coder_eval.env.host.LINE_LIMIT_BYTES", 4096)
        async with replicate(tmp_path, 'emit_line("x" * 20000)\nawait sleep(30)') as run:
            crashed = await run.turn()
        assert crashed.line.outcome is Outcome.CRASHED
        assert "past the buffer limit" in (crashed.line.error or "")

    async def test_an_error_result_crashes_the_turn_and_retires(self, tmp_path: Path) -> None:
        async with replicate(tmp_path, 'raise RuntimeError("the vendor broke")') as run:
            crashed = await run.turn()
        assert crashed.line.outcome is Outcome.CRASHED
        assert "the vendor broke" in (crashed.line.error or "")
        assert [line.signal for line in run.of(ReapDone)] == ["SIGKILL"]


class TestTheStart:
    async def test_two_failed_starts_latch_and_later_attempts_spawn_nothing(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        seen = spawns(monkeypatch)
        instant_retries(monkeypatch, limit=2)
        async with replicate(tmp_path, CLEAN, prepare="exit(7)", retries=True) as run:
            crashed = await run.turn()
            assert crashed.line.outcome is Outcome.CRASHED
            assert crashed.line.attempt == 3
            assert (crashed.line.error or "").startswith("the adapter did not start: the adapter exited 7")
            assert crashed.error_kind is ErrorCategory.AGENT_CRASH
            assert len(seen) == 2
            latched = await run.turn()
            assert (latched.line.outcome, latched.error_kind) == (Outcome.CRASHED, ErrorCategory.AGENT_CRASH)
            assert len(seen) == 2
        assert run.of(ProcessSpawned) == []
        assert run.requests() == []

    async def test_a_refused_spare_is_a_failed_start(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        seen = spawns(monkeypatch)

        def refuse(self: LocalEnvironment, proc: Process | None) -> None:
            if proc is not None:
                raise EnvError("cannot spare this one")

        monkeypatch.setattr(LocalEnvironment, "spare", refuse)
        async with replicate(tmp_path, CLEAN) as run:
            crashed = await run.turn()
        assert "cannot spare this one" in (crashed.line.error or "")
        assert len(seen) == 2
        assert all(proc.returncode is not None for proc in seen)

    async def test_the_ready_wait_is_outside_the_turn_budget(self, tmp_path: Path) -> None:
        harness = FakeAdapterHarness()
        budgets = RunnerBudgets(turn_timeout_s=0.5, interrupt_seconds=0.5, reap_seconds=0.5)
        async with replicate(tmp_path, CLEAN, prepare="time.sleep(1)", budgets=budgets, harness=harness) as run:
            attempted = await run.turn()
        assert attempted.line.outcome is Outcome.COMPLETED
        assert harness.budgets == [0.5]

    async def test_no_task_time_left_for_a_live_adapter_is_a_timeout_and_no_request(self, tmp_path: Path) -> None:
        budgets = replace(BUDGETS, turn_timeout_s=None)
        async with replicate(tmp_path, STOPPED_ON_TURN_ONE, budgets=budgets, task_timeout_s=1.0) as run:
            assert (await run.turn()).line.outcome is Outcome.TIMEOUT
            timed_out = await run.turn()
            assert [request["type"] for request in run.requests()] == ["credentials", "turn", "stop"]
        assert timed_out.line.outcome is Outcome.TIMEOUT
        assert len(run.of(ProcessSpawned)) == 1
        expired = run.of(DeadlineExpired)[-1]
        assert (expired.turn, expired.budget_s, expired.scope) == (2, 0.0, "task")
        assert len(run.of(InterruptSent)) == 1

    async def test_a_start_past_the_task_time_is_a_timeout_that_latches_nothing(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        seen = spawns(monkeypatch)
        async with replicate(tmp_path, CLEAN, prepare=f"time.sleep({SLOW_START_SECONDS})", task_timeout_s=0.5) as run:
            loop = asyncio.get_running_loop()
            started = loop.time()
            timed_out = await run.turn()
            assert loop.time() - started < 3 + WINDOWS_START_SECONDS
            assert all(proc.returncode is not None for proc in seen)
            again = await run.turn()
            assert run.requests() == []
        assert (timed_out.line.outcome, timed_out.error_kind) == (Outcome.TIMEOUT, None)
        assert (again.line.outcome, again.error_kind) == (Outcome.TIMEOUT, None)
        assert [(line.budget_s, line.scope) for line in run.of(DeadlineExpired)] == [(0.0, "task"), (0.0, "task")]
        assert run.of(ProcessSpawned) == []
        assert len(seen) == 1

    async def test_a_replacement_start_past_the_task_time_is_a_timeout(self, tmp_path: Path) -> None:
        marker = tmp_path / "started-once"
        prepare = (
            f"if os.path.exists({str(marker)!r}):\n    time.sleep({SLOW_START_SECONDS})\n"
            f"open({str(marker)!r}, 'w').close()"
        )
        body = "if turn.turn == 1:\n    exit(9)\n" + CLEAN
        async with replicate(tmp_path, body, prepare=prepare, task_timeout_s=2.0) as run:
            assert (await run.turn()).line.outcome is Outcome.CRASHED
            loop = asyncio.get_running_loop()
            started = loop.time()
            timed_out = await run.turn()
            assert loop.time() - started < 3 + WINDOWS_START_SECONDS
        assert (timed_out.line.outcome, timed_out.error_kind) == (Outcome.TIMEOUT, None)
        assert [(line.turn, line.scope) for line in run.of(DeadlineExpired)] == [(2, "task")]

    @pytest.mark.parametrize("harness", [PinnedAdapterHarness, AbsentPinHarness], ids=["mismatch", "absent"])
    async def test_a_pinned_version_that_differs_is_a_config_error_with_one_spawn(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, harness: type[FakeAdapterHarness]
    ) -> None:
        seen = spawns(monkeypatch)
        async with replicate(tmp_path, CLEAN, harness=harness()) as run:
            refused = await run.turn()
            assert (await run.turn()).line.outcome is Outcome.CRASHED
        assert refused.line.outcome is Outcome.CRASHED
        assert refused.error_kind is ErrorCategory.AGENT_CONFIG_ERROR
        assert "pinned to" in (refused.line.error or "")
        assert len(seen) == 1
        (credentials,) = run.requests()
        assert credentials["pinned"] == list(harness.pinned)

    async def test_an_environment_without_adapter_files_cannot_start_one(self, tmp_path: Path) -> None:
        environment = LocalEnvironment(env_spec(tmp_path))
        await environment.start()
        try:
            runner = TurnRunner(
                FakeAdapterHarness(), environment, requested=Requested(), contract=FakeAdapterHarness.contract,
                limits=None, armed=(),
                stream=lambda line: None, budgets=BUDGETS, retries=False,
            )  # fmt: skip
            attempted, _ = await runner.single(
                conformance_spec(FakeAgentConfig(), workspace_cwd=str(environment.workspace_root))
            )
        finally:
            await environment.stop()
        assert attempted.error_kind is ErrorCategory.AGENT_CRASH
        assert "the adapter did not start" in (attempted.line.error or "")
        assert "no adapter files" in (attempted.line.error or "")

    async def test_an_unreadable_adapter_file_names_the_host_path(self, tmp_path: Path) -> None:
        missing = AdapterFiles(PACKAGE_DIR, tmp_path / "nowhere" / "adapter.py")
        async with replicate(tmp_path, CLEAN, adapter=missing, driver=ContainerShapedEnvironment) as run:
            crashed = await run.turn()
        error = crashed.line.error or ""
        assert "No such file or directory" in error
        assert "can the docker daemon read" in error
        assert str(missing.module_file) in error

    async def test_a_cancel_during_the_start_leaves_no_adapter(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        seen = spawns(monkeypatch)
        async with replicate(tmp_path, CLEAN, prepare="time.sleep(5)") as run:
            turn = asyncio.ensure_future(run.turn())
            await asyncio.sleep(0.5)
            turn.cancel()
            with pytest.raises(asyncio.CancelledError):
                await turn
            (proc,) = seen
            assert proc.returncode is not None

    async def test_a_second_cancel_during_the_kill_of_a_start_waits_for_the_kill(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        seen = spawns(monkeypatch)
        killing = asyncio.Event()
        killed: list[bool] = []
        real = AdapterProcess.kill

        async def slow_kill(self: AdapterProcess, wait_s: float) -> None:
            killing.set()
            await asyncio.sleep(0.3)
            await real(self, wait_s)
            killed.append(True)

        monkeypatch.setattr(AdapterProcess, "kill", slow_kill)
        async with replicate(tmp_path, CLEAN, prepare="time.sleep(5)") as run:
            turn = asyncio.ensure_future(run.turn())
            await asyncio.sleep(0.5)
            turn.cancel()
            await killing.wait()
            turn.cancel()
            with pytest.raises(asyncio.CancelledError):
                await turn
            assert killed == [True]
            (proc,) = seen
            assert proc.returncode is not None
            await run.runner.close()
            current = asyncio.current_task()
            assert [task for task in asyncio.all_tasks() if task is not current and not task.done()] == []


class TestTheCredentials:
    async def test_no_credential_value_is_stored_and_the_binary_gets_the_overlay_one(self, tmp_path: Path) -> None:
        harness = FakeAdapterHarness(
            env={"FAKE_API_KEY": "s3cr3t-value", "PLAIN": "1"}, credentials={"FAKE_ADAPTER_TOKEN": "adapter-only"}
        )
        async with replicate(tmp_path, CREDENTIAL_NOTE + CLEAN, harness=harness) as run:
            assert (await run.turn()).line.outcome is Outcome.COMPLETED
            credentials, request = run.requests()
        (note,) = [note for note in run.notes() if "overlay" in note]
        assert (note["overlay"], note["adapter_only"], note["held"]) == (True, False, True)
        everything = "\n".join(line.model_dump_json() for line in run.lines)
        assert "s3cr3t-value" not in everything
        assert "adapter-only" not in everything
        assert credentials["values"] == {"FAKE_API_KEY": "s3cr3t-value", "FAKE_ADAPTER_TOKEN": "adapter-only"}
        assert (request["credential_env"], request["launch_env"]) == (["FAKE_API_KEY"], {"PLAIN": "1"})
        assert "s3cr3t-value" not in json.dumps(request)

    async def test_the_specs_credential_reaches_the_binary_through_the_credentials_message_only(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        spawn_envs: list[Mapping[str, str]] = []
        real = LocalEnvironment.exec_stream

        async def recorded(self: LocalEnvironment, cmd: Any, **kwargs: Any) -> Process:
            spawn_envs.append(dict(kwargs.get("env") or {}))
            return await real(self, cmd, **kwargs)

        monkeypatch.setattr(LocalEnvironment, "exec_stream", recorded)
        async with replicate(tmp_path, MODEL_KEY_NOTE + CLEAN) as run:
            attempted = await run.turn(credentials={"FAKE_MODEL_KEY": "m0del-key-value"})
            assert attempted.line.outcome is Outcome.COMPLETED
            credentials, request = run.requests()
        (note,) = [note for note in run.notes() if "model_key" in note]
        assert note["model_key"] is True
        assert credentials["values"] == {"FAKE_MODEL_KEY": "m0del-key-value"}
        assert request["credential_env"] == ["FAKE_MODEL_KEY"]
        assert "FAKE_MODEL_KEY" not in request["launch_env"]
        assert "m0del-key-value" not in json.dumps(request)
        assert spawn_envs
        assert all("FAKE_MODEL_KEY" not in env for env in spawn_envs)
        assert "m0del-key-value" not in "\n".join(line.model_dump_json() for line in run.lines)


class TestAChangedCredential:
    async def test_the_same_values_keep_one_adapter(self, tmp_path: Path) -> None:
        async with replicate(tmp_path, CLEAN) as run:
            for _ in range(2):
                attempted = await run.turn(credentials={"FAKE_MODEL_KEY": "same-value"})
                assert attempted.line.outcome is Outcome.COMPLETED
            assert len(set(run.pids())) == 1
            assert [request["type"] for request in run.requests()] == ["credentials", "turn", "turn"]
        assert len(run.of(ProcessSpawned)) == 1

    async def test_a_changed_value_retires_the_adapter_and_the_new_one_gets_it(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        caplog.set_level(logging.DEBUG, logger="coder_eval")
        async with replicate(tmp_path, CLEAN, retries=True) as run:
            first = await run.turn(credentials={"FAKE_MODEL_KEY": "first-value", "FAKE_OTHER_KEY": "kept-value"})
            second = await run.turn(credentials={"FAKE_OTHER_KEY": "kept-value", "FAKE_MODEL_KEY": "second-value"})
            assert (first.line.outcome, second.line.outcome) == (Outcome.COMPLETED, Outcome.COMPLETED)
            assert (second.line.turn, second.line.attempt) == (2, 1)
            assert len(set(run.pids())) == 2
            sent = [request["values"] for request in run.requests() if request["type"] == "credentials"]
        assert sent == [
            {"FAKE_MODEL_KEY": "first-value", "FAKE_OTHER_KEY": "kept-value"},
            {"FAKE_MODEL_KEY": "second-value", "FAKE_OTHER_KEY": "kept-value"},
        ]
        assert [(line.turn, line.deliberate) for line in run.of(ProcessExited)] == [(2, True), (0, True)]
        assert len(run.of(ProcessSpawned)) == 2
        assert "FAKE_MODEL_KEY" in caplog.text
        assert "FAKE_OTHER_KEY" not in caplog.text
        everything = caplog.text + "\n".join(line.model_dump_json() for line in run.lines)
        assert not any(value in everything for value in ("first-value", "second-value", "kept-value"))

    async def test_a_new_name_restarts_the_adapter_and_reaches_the_binary(self, tmp_path: Path) -> None:
        async with replicate(tmp_path, MODEL_KEY_NOTE + CLEAN) as run:
            assert (await run.turn()).line.outcome is Outcome.COMPLETED
            attempted = await run.turn(credentials={"FAKE_MODEL_KEY": "m0del-key-value"})
            assert attempted.line.outcome is Outcome.COMPLETED
            assert len(set(run.pids())) == 2
        assert [note["model_key"] for note in run.notes() if "model_key" in note] == [False, True]


class TestTheHostSteps:
    async def test_during_runs_beside_the_turn_and_after_after_it(self, tmp_path: Path) -> None:
        harness = FakeAdapterHarness(close_after_s=0.3, after_note=True)
        async with replicate(tmp_path, WAITS_FOR_THE_CLOSE, harness=harness) as run:
            attempted = await run.turn()
            requests = read_fake_requests(run.record)
        assert attempted.line.outcome is Outcome.COMPLETED
        assert [step for step, _, _ in harness.steps] == ["during", "after"]
        (turn_at,) = [t for t, request in requests if isinstance(request, dict) and request["type"] == "turn"]
        (close_at,) = [t for t, request in requests if isinstance(request, dict) and request["type"] == "close"]
        assert 0.2 <= close_at - turn_at < 1.0
        assert [note.get("from") for note in run.notes()] == ["after"]
        assert run.notes()[0]["turn"] == 1

    async def test_after_is_skipped_for_a_turn_that_did_not_end_cleanly(self, tmp_path: Path) -> None:
        harness = FakeAdapterHarness(after_note=True)
        async with replicate(tmp_path, 'raise RuntimeError("no")', harness=harness) as run:
            await run.turn()
        assert [step for step, _, _ in harness.steps] == ["during"]


class TestTheCostCapCannotBeHonoured:
    async def test_the_first_unpriced_generation_kills_the_turn(self, tmp_path: Path) -> None:
        """The stop is asked at the first generation; a slow stop can let the adapter write more after it."""
        async with replicate(tmp_path, UNPRICED_GENERATIONS, limits=RunLimits(max_usd=1.0)) as run:
            crashed = await run.turn()
        assert (crashed.line.outcome, crashed.line.error) == (Outcome.CRASHED, UNENFORCEABLE_COST_REASON)
        assert crashed.error_kind is ErrorCategory.AGENT_CONFIG_ERROR
        assert [line.signal for line in run.of(InterruptSent)] == [STOP_SIGNAL]
        stop_at = next(index for index, line in enumerate(run.lines) if isinstance(line, InterruptSent))
        before = run.lines[:stop_at]
        assert sum(isinstance(line, HarnessLine) and '"gen_end"' in line.line for line in before) == 1
        assert not any('"turn_end"' in line.line for line in stored(run, "stdout"))


class TestTheToolRelay:
    async def test_a_tool_call_runs_the_host_handler_and_returns_its_text(self, tmp_path: Path) -> None:
        async def echo(arguments: Mapping[str, Any]) -> str:
            return f"echo {arguments['x']}"

        async def broken(arguments: Mapping[str, Any]) -> str:
            raise ValueError("boom")

        tools = (
            InProcessTool(ToolSpec("echo", "echo it", {"type": "object"}), echo),
            InProcessTool(ToolSpec("broken", "fails", {"type": "object"}), broken),
        )
        async with replicate(tmp_path, THREE_TOOL_CALLS + CLEAN) as run:
            attempted = await run.turn(in_process_tools=tools)
        assert attempted.line.outcome is Outcome.COMPLETED
        (note,) = [note for note in run.notes() if "texts" in note]
        assert note["texts"] == ["echo 1", "the tool failed: boom", "no tool missing"]
        assert note["tools"] == ["echo", "broken"]

    async def test_a_handler_that_outlives_its_turn_is_cancelled_at_the_turn_end(self, tmp_path: Path) -> None:
        changed: list[str] = []
        entered = asyncio.Event()

        async def slow(arguments: Mapping[str, Any]) -> str:
            entered.set()
            await asyncio.sleep(1.0)
            changed.append("late")
            return "late"

        tools = (InProcessTool(ToolSpec("slow", "outlives the turn", {"type": "object"}), slow),)
        body = 'adapter.control(base.TOOL_CALL, call_id="c1", name="slow", arguments={})\nawait sleep(0.2)\n' + CLEAN
        async with replicate(tmp_path, body) as run:
            attempted = await run.turn(in_process_tools=tools)
            assert entered.is_set()
            await asyncio.sleep(1.5)
            assert (await run.turn()).line.outcome is Outcome.COMPLETED
        assert attempted.line.outcome is Outcome.COMPLETED
        assert changed == []


class TestClose:
    async def test_a_runner_that_started_no_adapter_closes_without_a_line(self, tmp_path: Path) -> None:
        async with replicate(tmp_path, CLEAN) as run:
            await run.runner.close()
            await run.runner.close()
        assert runner_events(run.lines) == ["stream_opened"]

    async def test_close_is_idempotent_and_writes_one_process_exited(self, tmp_path: Path) -> None:
        async with replicate(tmp_path, CLEAN) as run:
            await run.turn()
            await run.runner.close()
            await run.runner.close()
            assert run.requests()[-1] == {"type": "shutdown"}
        assert len(run.of(ProcessExited)) == 1


class TestAnAdapterThatDiesBetweenTurns:
    async def test_the_next_turn_reports_its_exit_and_gets_a_new_one(self, tmp_path: Path) -> None:
        async with replicate(tmp_path, DIES_AFTER_TURN_ONE) as run:
            assert (await run.turn()).line.outcome is Outcome.COMPLETED
            await asyncio.sleep(0.6)
            assert (await run.turn()).line.outcome is Outcome.COMPLETED
        exits = [(line.turn, line.exit_code, line.deliberate) for line in run.of(ProcessExited)]
        assert exits == [(2, 5, False), (0, 0, True)]
        assert [line.turn for line in run.of(ProcessSpawned)] == [1, 2]

    async def test_close_reports_an_adapter_that_died_after_the_last_turn(self, tmp_path: Path) -> None:
        async with replicate(tmp_path, DIES_AFTER_TURN_ONE) as run:
            await run.turn()
            await asyncio.sleep(0.6)
        exits = [(line.turn, line.exit_code, line.deliberate) for line in run.of(ProcessExited)]
        assert exits == [(0, 5, False)]


class TestTheHostStepsThatFail:
    @pytest.mark.parametrize("step", ["during", "after"])
    async def test_a_host_step_that_raises_crashes_the_turn(self, tmp_path: Path, step: str) -> None:
        async with replicate(tmp_path, CLEAN, harness=FakeAdapterHarness(fail_step=step)) as run:
            crashed = await run.turn()
        assert crashed.line.outcome is Outcome.CRASHED
        assert f"the harness's {step} step failed on the host: the {step} step broke" in (crashed.line.error or "")


class TestACancelFromOutsideMidTurn:
    async def test_it_retires_the_adapter_and_leaves_nothing(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        seen = spawns(monkeypatch)
        async with replicate(tmp_path, "await sleep(30)") as run:
            turn = asyncio.ensure_future(run.turn())
            await asyncio.sleep(1.0)
            turn.cancel()
            with pytest.raises(asyncio.CancelledError):
                await turn
            assert seen[0].returncode is not None
        assert [line.signal for line in run.of(ReapDone)] == ["SIGKILL"]


class TestAStartThatTakesTooLong:
    async def test_it_is_a_failed_start(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr("coder_eval.harness.session.START_LIMIT_SECONDS", 0.3)
        async with replicate(tmp_path, CLEAN, prepare="time.sleep(5)") as run:
            crashed = await run.turn()
        assert "no coder_eval_adapter/initialized line within" in (crashed.line.error or "")


class _SlowStart(LocalEnvironment):
    """An environment whose start of a process outlasts the adapter's start limit, as a loaded docker daemon's does."""

    async def exec_stream(self, cmd: Any, **kwargs: Any) -> Process:
        await asyncio.sleep(session.START_LIMIT_SECONDS + 1.0)
        return await super().exec_stream(cmd, **kwargs)


class TestASlowEnvironmentStart:
    async def test_a_slow_environment_start_is_not_the_adapters(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The limit counts from the process that the environment returned (`session.START_LIMIT_SECONDS`)."""
        monkeypatch.setattr("coder_eval.harness.session.START_LIMIT_SECONDS", 2.0 + WINDOWS_START_SECONDS)
        async with replicate(tmp_path, CLEAN, driver=_SlowStart) as run:
            result = await run.turn()
        assert result.line.outcome is Outcome.COMPLETED, result.line.error


class TestAStdinLine:
    async def test_a_line_the_sdk_wrote_to_its_binary_is_stored_as_stdin(self, tmp_path: Path) -> None:
        body = 'adapter.control(base.STDIN_LINE, line="to the binary")\n' + CLEAN
        async with replicate(tmp_path, body) as run:
            await run.turn()
        assert [(line.line, line.turn) for line in stored(run, "stdin")] == [("to the binary", 1)]


class TestTheAttemptAlone:
    def test_its_budgets_are_unread_until_just_before_the_watchers(self, tmp_path: Path) -> None:
        environment = LocalEnvironment(env_spec(tmp_path))
        writer = LineWriter(lambda line: None)
        attempt = TurnAttempt(
            FakeAdapterHarness(),
            environment,
            reducer=None,  # type: ignore[arg-type]
            monitor=None,  # type: ignore[arg-type]
            writer=writer,
            follower=Follower(environment, writer),
            budgets_now=lambda: BUDGETS,
        )
        with pytest.raises(RuntimeError, match="just before the watchers start"):
            _ = attempt.budgets

    async def test_an_adapter_attempt_reads_no_followed_file(self, tmp_path: Path) -> None:
        async with replicate(tmp_path, CLEAN) as run:
            stand_in = CountingFollower(run.env, run.runner._writer)
            run.runner._follower = stand_in
            attempted = await run.turn()
        assert attempted.line.outcome is Outcome.COMPLETED
        assert (stand_in.polls, stand_in.reads) == (0, 0)

    async def test_an_adapter_harness_without_a_session_is_a_config_error(self, tmp_path: Path) -> None:
        async with replicate(tmp_path, CLEAN) as run:
            run.runner._session = None
            refused = await run.turn()
        assert refused.error_kind is ErrorCategory.AGENT_CONFIG_ERROR
        assert "needs the adapter session its runner owns" in (refused.line.error or "")


class TestARequestThatCannotBeSerialised:
    async def test_it_is_a_config_error_that_sends_nothing_and_keeps_the_adapter(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        seen = spawns(monkeypatch)
        harness = FakeAdapterHarness(request={"not json": {1, 2}})
        async with replicate(tmp_path, CLEAN, harness=harness, retries=True) as run:
            refused = await run.turn()
            assert [request["type"] for request in run.requests()] == ["credentials"]
            assert seen[0].returncode is None
        assert (refused.line.outcome, refused.error_kind) == (Outcome.CRASHED, ErrorCategory.AGENT_CONFIG_ERROR)
        assert refused.line.attempt == 1
        assert "not JSON serializable" in (refused.line.error or "")
        assert run.of(ReapDone) == []
        assert [(line.turn, line.deliberate) for line in run.of(ProcessExited)] == [(0, True)]


class TestAHostStepThatFailsMidTurn:
    async def test_a_during_that_raises_stops_the_turn_at_once(self, tmp_path: Path) -> None:
        harness = FakeAdapterHarness(fail_step="during")
        async with replicate(tmp_path, STOPPED_ON_TURN_ONE, harness=harness) as run:
            loop = asyncio.get_running_loop()
            started = loop.time()
            crashed = await run.turn()
            assert loop.time() - started < 4 + WINDOWS_START_SECONDS
            stops = [request for request in run.requests() if request["type"] == "stop"]
        assert (crashed.line.outcome, crashed.error_kind) == (Outcome.CRASHED, ErrorCategory.AGENT_CRASH)
        assert "the harness's during step failed on the host" in (crashed.line.error or "")
        assert stops == [{"type": "stop", "turn": 1, "attempt": 1}]
        assert [line.signal for line in run.of(InterruptSent)] == [STOP_SIGNAL]
        assert [step for step, _, _ in harness.steps] == ["during"]


class TestTheVendorChildExit:
    async def test_a_child_that_exited_1_before_the_turn_ended_crashes_a_clean_turn_end(self, tmp_path: Path) -> None:
        body = 'emit({"method": "turn_started", "params": {"id": "t1"}})\nadapter.child_exited(1)'
        async with replicate(tmp_path, body) as run:
            crashed = await run.turn()
        assert crashed.line.outcome is Outcome.CRASHED
        assert (crashed.line.error or "").startswith("exited 1 before the turn ended")
        assert run.of(ReapDone) == []

    async def test_a_kept_stop_puts_the_child_exit_on_reap_done(self, tmp_path: Path) -> None:
        body = "adapter.child_exited(0)\nawait wait_stop()"
        async with replicate(tmp_path, body, budgets=DEADLINE) as run:
            assert (await run.turn()).line.outcome is Outcome.TIMEOUT
        (reaped,) = run.of(ReapDone)
        assert (reaped.signal, reaped.exit_code) == (STOP_SIGNAL, 0)


class TestAStopBehindAFullPipe:
    async def test_the_stop_is_bounded_and_the_adapter_is_retired(self, tmp_path: Path) -> None:
        async def big(arguments: Mapping[str, Any]) -> str:
            return "x" * (8 * 1024 * 1024)

        tools = (InProcessTool(ToolSpec("big", "a large result", {"type": "object"}), big),)
        body = 'adapter.control(base.TOOL_CALL, call_id="c1", name="big", arguments={})\ntime.sleep(30)'
        async with replicate(tmp_path, body, budgets=DEADLINE) as run:
            loop = asyncio.get_running_loop()
            started = loop.time()
            stopped = await asyncio.wait_for(run.turn(in_process_tools=tools), 15)
            assert loop.time() - started < 1.0 + 0.5 + 0.5 + 3 + WINDOWS_START_SECONDS
        assert stopped.line.outcome is Outcome.TIMEOUT
        assert [line.signal for line in run.of(ReapDone)] == ["SIGKILL"]


class TestTheRuntimeComesFromTheEnvironment:
    async def test_a_container_spec_on_the_local_driver_runs_the_host_files(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        argv: list[list[str]] = []
        real = LocalEnvironment.exec_stream

        async def recorded(self: LocalEnvironment, cmd: Any, **kwargs: Any) -> Process:
            argv.append(list(cmd))
            return await real(self, cmd, **kwargs)

        monkeypatch.setattr(LocalEnvironment, "exec_stream", recorded)
        files = adapter_files(tmp_path / "fake", CLEAN)
        async with replicate(tmp_path, CLEAN, adapter=files) as run:
            attempted = await run.turn(isolation="container")
        assert attempted.line.outcome is Outcome.COMPLETED
        ((_, _, launcher, module, *_),) = argv
        assert (launcher, module) == (str(PACKAGE_DIR / "run.py"), str(files.module_file))


class TestCloseAfterACancel:
    async def test_close_writes_process_exited_at_turn_0_after_a_cancel_during_after(self, tmp_path: Path) -> None:
        harness = FakeAdapterHarness(after_sleep_s=30)
        async with replicate(tmp_path, CLEAN, harness=harness) as run:
            turn = asyncio.ensure_future(run.turn())
            await harness.in_after.wait()
            turn.cancel()
            with pytest.raises(asyncio.CancelledError):
                await turn
            await run.runner.close()
        assert [(line.turn, line.attempt) for line in run.of(ProcessExited)] == [(0, 0)]
