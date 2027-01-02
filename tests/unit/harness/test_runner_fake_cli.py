"""`TurnRunner` against a generated fake CLI: one scenario per way a turn can end.

Every case asserts the full runner-line order, not only the status: the differential gate in
`tests/contract/harness/test_none_end_to_end.py` cannot see a line written with the right
content at the wrong moment, and this suite is what does.

The fake child is a Python script, so these run wherever pytest does, and the SIGINT case is a
body rather than a vendor binary.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import json
import logging
import os
from collections.abc import Mapping, Sequence
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import psutil
import pytest

from coder_eval.env import host
from coder_eval.env.local import LocalEnvironment
from coder_eval.env.protocol import CommandResult, Process
from coder_eval.env.recorder import RecorderLog, parse_entries, unreadable_reason
from coder_eval.harness import runner as runner_module
from coder_eval.harness.attempt import UNENFORCEABLE_COST_REASON, AttemptResult, RunnerBudgets, TurnAttempt
from coder_eval.harness.base import Harness
from coder_eval.harness.follow import Follower
from coder_eval.harness.kill import DRAIN_SECONDS, KILL_GRACE_SECONDS, SIGINT_NAME, SIGKILL_NAME
from coder_eval.harness.launch import AdapterLaunch, CliLaunch, LaunchSpec, credentials_line
from coder_eval.harness.lines import LineWriter
from coder_eval.harness.protocol import HarnessVersionError, probe_executable
from coder_eval.harness.runner import LatchedClock, TurnRunner
from coder_eval.kernel.attempt_state import EMPTY_TURN_REASON, TRUNCATED_STREAM_REASON
from coder_eval.kernel.cost_tag import CostTag
from coder_eval.kernel.facts import Fact, GenerationEnded
from coder_eval.kernel.monitor import TurnMonitor
from coder_eval.kernel.reducer import ClosedAttempt, ReducerError, TurnReducer
from coder_eval.kernel.retry import RetryDecision
from coder_eval.kernel.timing import elapsed_ms
from coder_eval.schema.inputs.limits import RunLimits
from coder_eval.schema.records import views
from coder_eval.schema.records.common import (
    AgentErrorCategory,
    Cost,
    ErrorCategory,
    Outcome,
    ReplicateKey,
    StopOutcome,
    Usage,
)
from coder_eval.schema.records.extension import (
    ObservationExtension,
    Requested,
    TrajectoryExtension,
    TurnEntry,
    extension_of,
)
from coder_eval.schema.records.stream import (
    AttemptEnded,
    BudgetLatched,
    HarnessLine,
    HarnessSource,
    ProcessExited,
    ReapDone,
    RunnerLine,
    StopRequested,
    StreamOpened,
)
from coder_eval.testing.conformance import STOP_EVENTS, read_audit, write_fake_cli
from coder_eval_none.harness import NoneHarness
from tests.fakes import StubVerdict
from tests.process import gone
from tests.unit.harness.conftest import (
    KILLED,
    events,
    install_fake,
    record_as_agent,
    runner_events,
    runner_for,
    sources,
    spec_for,
)
from tests.unit.harness.fake_adapter_harness import FakeAdapterHarness
from tests.unit.harness.fake_harness import (
    BODIES,
    FAKE_EXECUTABLE,
    FAKE_VERSION,
    FINISH_REFUSAL,
    LATE_WRITE_SECONDS,
    WINDOWS_START_SECONDS,
    ErroringFinishHarness,
    ExemptHarness,
    FakeHarness,
    NoStallHarness,
    RefusingFinishHarness,
    SpendAtFinishHarness,
    TagEchoingHarness,
    VersionedHarness,
    fake_contract,
)
from tests.unit.kernel.conftest import criterion


KILL_BUDGETS = RunnerBudgets(interrupt_seconds=0.5, reap_seconds=0.5)
"""Short kill budgets, so a case that ends a hung child is a test and not a wait."""
HANDLER_BUDGETS = RunnerBudgets(interrupt_seconds=10.0, reap_seconds=0.5)
"""For a child that writes in its SIGINT handler: a loaded runner can take more than 0.5 s to run
the handler, and the child exits as soon as it has written, so the long budget costs no wait."""

SIGINT_HANDLER = pytest.mark.skipif(
    os.name == "nt",
    reason="the child writes these lines in its SIGINT handler; on Windows the interrupt is a tree kill"
    + " (ADR 0027#windows-interrupt-kills-tree)",
)

RAN = ["attempt_started", "process_spawned", "process_exited", "attempt_ended"]
"""One attempt that spawned a child and let it end by itself."""


class _MispairedAdapter(FakeAdapterHarness):
    def launch(self, spec: LaunchSpec) -> AdapterLaunch:
        return cast(AdapterLaunch, CliLaunch(argv=(FAKE_EXECUTABLE,)))


class _MispairedCli(FakeHarness):
    def launch(self, spec: LaunchSpec) -> CliLaunch | None:
        return cast(CliLaunch, AdapterLaunch(request={}))


class _SilentAdapter(FakeAdapterHarness):
    def launch(self, spec: LaunchSpec) -> AdapterLaunch:
        return cast(AdapterLaunch, None)


async def drive(
    harness: FakeHarness,
    env: LocalEnvironment,
    fake_dir: Path,
    scenario: str,
    *,
    budgets: RunnerBudgets = KILL_BUDGETS,
    limits: RunLimits | None = None,
    armed: Sequence[object] = (),
    spec: LaunchSpec | None = None,
) -> tuple[TurnRunner, list[HarnessLine | RunnerLine], AttemptEnded]:
    """Install one scenario's child, run a single turn, and hand back what it produced."""
    install_fake(fake_dir, scenario)
    lines: list[HarnessLine | RunnerLine] = []
    runner = runner_for(
        harness,
        env,
        fake_dir,
        lines=lines,
        budgets=budgets,
        limits=limits,
        armed=armed,  # type: ignore[arg-type]
    )
    await runner.open()
    attempted = await runner.run_turn(spec if spec is not None else spec_for(env, fake_dir))
    return runner, lines, attempted.line


class TestTheLatch:
    def test_reading_before_the_first_stamp_raises(self) -> None:
        with pytest.raises(RuntimeError, match="has not been latched"):
            LatchedClock().now()

    def test_two_reads_answer_with_the_one_value_set(self) -> None:
        latch = LatchedClock()
        moment = datetime(2026, 3, 3, 12, 0, 0)  # noqa: DTZ001 — naive UTC, the one stamp basis
        latch.set(moment)
        assert (latch.now(), latch.now()) == (moment, moment)

    def test_a_follow_line_is_written_with_its_stream_name(self) -> None:
        written: list[HarnessLine | RunnerLine] = []
        line = LineWriter(written.append).harness_line("follow", '{"kind": "model_call"}', stream="journal")
        assert written == [line]
        assert (line.src, line.stream, line.line) == ("follow", "journal", '{"kind": "model_call"}')

    async def test_every_fact_is_stamped_with_the_line_that_carried_it(
        self, env: LocalEnvironment, fake_dir: Path
    ) -> None:
        """The latch, stated as the property the replay gate depends on."""
        _, lines, _ = await drive(FakeHarness(), env, fake_dir, "clean")
        stamps = {line.t for line in lines if isinstance(line, HarnessLine)}
        assert len(stamps) == len([line for line in lines if isinstance(line, HarnessLine)])


class TestTheAgentsSpawn:
    async def test_the_cli_child_is_spawned_as_the_agent(
        self, env: LocalEnvironment, fake_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        seen = record_as_agent(monkeypatch)
        await drive(FakeHarness(), env, fake_dir, "clean")
        assert seen == [True]

    async def test_the_cli_childs_exec_env_holds_the_specs_credential(
        self, env: LocalEnvironment, fake_dir: Path
    ) -> None:
        spec = dataclasses.replace(spec_for(env, fake_dir), credentials={"FAKE_MODEL_KEY": "m0del-key-value"})
        _, _, ended = await drive(FakeHarness(), env, fake_dir, "clean", spec=spec)
        assert ended.outcome is Outcome.COMPLETED
        assert read_audit(fake_dir).env["FAKE_MODEL_KEY"] == "m0del-key-value"


class TestACleanTurn:
    async def test_the_status_is_completed(self, env: LocalEnvironment, fake_dir: Path) -> None:
        _, _, ended = await drive(FakeHarness(), env, fake_dir, "clean")
        assert (ended.outcome, ended.error, ended.tool_calls) == (Outcome.COMPLETED, None, 0)

    async def test_the_line_order_is_exactly_the_runner_s_own(self, env: LocalEnvironment, fake_dir: Path) -> None:
        _, lines, _ = await drive(FakeHarness(), env, fake_dir, "clean")
        assert events(lines) == [
            "stream_opened",
            "attempt_started",
            "process_spawned",
            *["stdout"] * 5,
            "process_exited",
            "attempt_ended",
        ]

    async def test_the_session_the_decoder_named_reaches_the_runner(
        self, env: LocalEnvironment, fake_dir: Path
    ) -> None:
        runner, _, _ = await drive(FakeHarness(), env, fake_dir, "clean")
        assert (runner.session, runner.turns, runner.version) == ("s-1", 1, FAKE_VERSION)

    async def test_a_turn_that_names_no_session_keeps_the_one_named_before(
        self, env: LocalEnvironment, fake_dir: Path
    ) -> None:
        runner, _, _ = await drive(FakeHarness(), env, fake_dir, "clean")
        install_fake(fake_dir, "no_session")
        attempted = await runner.run_turn(spec_for(env, fake_dir))
        assert attempted.line.outcome is Outcome.COMPLETED
        assert (runner.session, runner.turns) == ("s-1", 2)

    async def test_the_stdin_a_launch_carries_is_teed_before_the_child_reads_it(
        self, env: LocalEnvironment, fake_dir: Path
    ) -> None:
        harness = FakeHarness(stdin=b"do the task\n")
        _, lines, ended = await drive(harness, env, fake_dir, "reads_stdin")
        assert ended.outcome is Outcome.COMPLETED
        assert runner_events(lines) == ["stream_opened", *RAN]
        assert sources(lines) == ["stdin", *["stdout"] * 4]
        assert [line.line for line in lines if isinstance(line, HarnessLine) and line.src == "stdin"] == ["do the task"]

    async def test_the_stdin_a_launch_carries_is_never_decoded(self, env: LocalEnvironment, fake_dir: Path) -> None:
        """A decoder that read the runner's own prompt would count it as something the harness said."""
        harness = FakeHarness(stdin=b'{"ev": "session", "id": "from-the-prompt"}\n')
        runner, lines, ended = await drive(harness, env, fake_dir, "reads_stdin")
        assert ended.outcome is Outcome.COMPLETED
        assert sources(lines)[0] == "stdin"
        assert runner.session is None

    async def test_the_credentials_line_is_written_first_and_never_stored(
        self, env: LocalEnvironment, fake_dir: Path
    ) -> None:
        values = {"FAKE_TOKEN": "tok-sentinel-71c2"}
        harness = FakeHarness(credentials=values, stdin=b"do the task\n")
        _, lines, ended = await drive(harness, env, fake_dir, "reads_all_stdin")
        assert ended.outcome is Outcome.COMPLETED
        assert [line.line for line in lines if isinstance(line, HarnessLine) and line.src == "stdin"] == ["do the task"]
        assert read_audit(fake_dir).stdin.splitlines() == [
            credentials_line(values).decode().rstrip("\n"),
            "do the task",
        ]
        assert all("tok-sentinel-71c2" not in line.model_dump_json() for line in lines)

    async def test_empty_credentials_still_write_their_line(self, env: LocalEnvironment, fake_dir: Path) -> None:
        _, lines, ended = await drive(FakeHarness(credentials={}), env, fake_dir, "reads_all_stdin")
        assert ended.outcome is Outcome.COMPLETED
        assert read_audit(fake_dir).stdin.splitlines() == [credentials_line({}).decode().rstrip("\n")]
        assert "stdin" not in sources(lines)

    async def test_a_config_file_is_uploaded_before_the_spawn(
        self, env: LocalEnvironment, fake_dir: Path, tmp_path: Path
    ) -> None:
        remote = f"{env.scratch_root}/settings.json"
        harness = FakeHarness(config_files=((remote, b'{"hello": 1}'),))
        _, lines, ended = await drive(harness, env, fake_dir, "clean")
        assert ended.outcome is Outcome.COMPLETED
        assert runner_events(lines) == ["stream_opened", *RAN]
        assert await env.read(remote) == b'{"hello": 1}'


class TestSingle:
    async def test_it_opens_runs_the_one_turn_and_returns_the_folded_trajectory(
        self, env: LocalEnvironment, fake_dir: Path
    ) -> None:
        install_fake(fake_dir, "clean")
        runner = runner_for(NoStallHarness(), env, fake_dir, lines=[], retries=False)
        attempted, trajectory = await runner.single(spec_for(env, fake_dir))
        assert attempted.line.outcome is Outcome.COMPLETED
        assert trajectory == runner.reducer.snapshot()
        assert [step.source for step in trajectory.steps] == ["user", "agent"]

    async def test_a_second_call_refuses_to_reopen(self, env: LocalEnvironment, fake_dir: Path) -> None:
        install_fake(fake_dir, "clean")
        runner = runner_for(NoStallHarness(), env, fake_dir, lines=[], retries=False)
        await runner.single(spec_for(env, fake_dir))
        with pytest.raises(RuntimeError, match="runs once per replicate"):
            await runner.single(spec_for(env, fake_dir))


class TestACrash:
    async def test_a_non_zero_exit_with_no_turn_end_crashes_with_the_stderr_tail(
        self, env: LocalEnvironment, fake_dir: Path, instant_backoff: list[float]
    ) -> None:
        _, lines, ended = await drive(FakeHarness(), env, fake_dir, "crash")
        assert ended.outcome is Outcome.CRASHED
        assert ended.error is not None
        assert "exited 3 before the turn ended" in ended.error
        assert "boom two" in ended.error
        assert runner_events(lines) == ["stream_opened", *RAN * 3]

    async def test_a_crash_with_no_tool_call_is_retried_twice(
        self, env: LocalEnvironment, fake_dir: Path, instant_backoff: list[float]
    ) -> None:
        """Two retries is what the table gives an agent_crash; `tests/unit/kernel/test_retry.py` pins it."""
        _, lines, _ = await drive(FakeHarness(), env, fake_dir, "crash")
        assert runner_events(lines) == ["stream_opened", *RAN * 3]
        assert [line.attempt for line in lines if isinstance(line, AttemptEnded)] == [1, 2, 3]
        assert len(instant_backoff) == 2

    async def test_a_crash_after_a_tool_call_is_not_retried(self, env: LocalEnvironment, fake_dir: Path) -> None:
        _, lines, ended = await drive(FakeHarness(), env, fake_dir, "crash_after_tool")
        assert (ended.outcome, ended.tool_calls) == (Outcome.CRASHED, 1)
        assert runner_events(lines) == ["stream_opened", *RAN]

    async def test_a_crash_with_a_call_still_open_is_not_retried(
        self, env: LocalEnvironment, fake_dir: Path, instant_backoff: list[float]
    ) -> None:
        """The open call may have had its side effect; a retry would repeat it."""
        _, lines, ended = await drive(FakeHarness(), env, fake_dir, "crash_mid_tool")
        assert (ended.outcome, ended.tool_calls) == (Outcome.CRASHED, 1)
        assert runner_events(lines) == ["stream_opened", *RAN]
        assert await env.read(f"{env.workspace_root}/side_effect.txt") == b"x"

    async def test_a_crash_after_a_sub_agent_call_is_not_retried(
        self, env: LocalEnvironment, fake_dir: Path, instant_backoff: list[float]
    ) -> None:
        """The spawning call is still open and the sub-agent's call closed: both count."""
        _, lines, ended = await drive(FakeHarness(), env, fake_dir, "crash_in_a_sub_agent")
        assert (ended.outcome, ended.tool_calls) == (Outcome.CRASHED, 2)
        assert runner_events(lines) == ["stream_opened", *RAN]

    async def test_a_failure_recorded_after_the_turn_end_still_crashes_the_turn(
        self, env: LocalEnvironment, fake_dir: Path, monkeypatch: pytest.MonkeyPatch, instant_backoff: list[float]
    ) -> None:
        """The runner's own failure outranks a `TurnEnded` fact: the sixth finalize row (arch#turn-runner).

        The harness said the turn was over and THEN wrote a line the runner could not read. The
        turn is crashed, not completed, because the stream stopped being trustworthy.
        """
        monkeypatch.setattr("coder_eval.env.host.LINE_LIMIT_BYTES", 4096)
        _, lines, ended = await drive(FakeHarness(), env, fake_dir, "crash_after_the_turn_end")
        assert ended.outcome is Outcome.CRASHED
        assert ended.error is not None
        assert "past the buffer limit" in ended.error
        assert runner_events(lines) == ["stream_opened", *KILLED * 3]

    async def test_a_decoded_error_kind_wins_over_the_runner_s_reading(
        self, env: LocalEnvironment, fake_dir: Path
    ) -> None:
        """The exit code says agent_crash, which is retried; the decoder said agent_auth_error, which is not."""
        install_fake(fake_dir, "auth_error")
        lines: list[HarnessLine | RunnerLine] = []
        runner = runner_for(FakeHarness(), env, fake_dir, lines=lines, budgets=KILL_BUDGETS)
        await runner.open()
        attempted = await runner.run_turn(spec_for(env, fake_dir))
        assert attempted.line.error == "the key was refused"
        assert attempted.error_kind is ErrorCategory.AGENT_AUTH_ERROR
        assert events(lines).count("attempt_started") == 1
        assert "interrupt_sent" not in events(lines), "an error without end_attempt never kills"

    async def test_a_retried_request_warns_and_the_turn_goes_on(
        self, env: LocalEnvironment, fake_dir: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """One WARNING per retried request; the entry keeps it; nothing ends."""
        install_fake(fake_dir, "retried_then_done")
        runner = runner_for(FakeHarness(), env, fake_dir, lines=[], budgets=KILL_BUDGETS)
        await runner.open()
        with caplog.at_level(logging.WARNING, logger="coder_eval.harness.attempt"):
            attempted = await runner.run_turn(spec_for(env, fake_dir))
        assert attempted.line.outcome is Outcome.COMPLETED
        assert attempted.closed is not None
        assert [(r.code, r.http_status) for r in attempted.closed.entry.provider_retries] == [("overloaded", 529)]
        assert attempted.error_kind is None
        warned = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
        assert warned == ["the provider failed a request (overloaded, HTTP 529) and the harness retries it: try again"]

    async def test_an_error_that_ends_the_attempt_kills_a_child_that_never_exits(
        self, env: LocalEnvironment, fake_dir: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """The decoder knows the child will not recover, so the runner ends it now."""
        install_fake(fake_dir, "auth_refused_hangs")
        lines: list[HarnessLine | RunnerLine] = []
        runner = runner_for(FakeHarness(), env, fake_dir, lines=lines, budgets=RunnerBudgets(60.0, 0.5, 0.5))
        await runner.open()
        loop = asyncio.get_running_loop()
        started = loop.time()
        with caplog.at_level(logging.WARNING, logger="coder_eval.harness.runner"):
            attempted = await runner.run_turn(spec_for(env, fake_dir))
        assert loop.time() - started < 5.0 + WINDOWS_START_SECONDS
        assert (attempted.line.outcome, attempted.line.error) == (Outcome.CRASHED, "refused")
        assert attempted.error_kind is ErrorCategory.AGENT_AUTH_ERROR
        assert "interrupt_sent" in events(lines)
        assert "deadline_expired" not in events(lines)
        assert "stall_detected" not in events(lines)
        (message,) = _warnings(caplog)
        assert "crashed (agent_auth_error): refused; final: agent_auth_error is never retried" in message
        assert (await env.sweep()).count == 0

    async def test_each_crashed_attempt_logs_one_warning_with_its_error(
        self, env: LocalEnvironment, fake_dir: Path, instant_backoff: list[float], caplog: pytest.LogCaptureFixture
    ) -> None:
        with caplog.at_level(logging.WARNING, logger="coder_eval.harness.runner"):
            await drive(FakeHarness(), env, fake_dir, "crash")
        messages = _warnings(caplog)
        assert len(messages) == 3
        assert "retry 1 of 2" in messages[0]
        assert "retry 2 of 2" in messages[1]
        assert all("the next attempt starts in" in message for message in messages[:2])
        assert "final: agent_crash allows 2 retries and 2 were made" in messages[2]
        assert all("(agent_crash)" in message and "boom two" in message for message in messages)

    async def test_a_crash_after_a_tool_call_logs_why_it_is_final(
        self, env: LocalEnvironment, fake_dir: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        with caplog.at_level(logging.WARNING, logger="coder_eval.harness.runner"):
            await drive(FakeHarness(), env, fake_dir, "crash_after_tool")
        (message,) = _warnings(caplog)
        assert "final: the attempt made 1 tool call(s)" in message

    async def test_a_config_crash_logs_never_retried(
        self, env: LocalEnvironment, fake_dir: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        install_fake(fake_dir, "clean")
        runner = runner_for(FakeHarness(launch_raises=True), env, fake_dir, lines=[])
        await runner.open()
        with caplog.at_level(logging.WARNING, logger="coder_eval.harness.runner"):
            await runner.run_turn(spec_for(env, fake_dir))
        (message,) = _warnings(caplog)
        assert "(agent_config_error)" in message
        assert "final: agent_config_error is never retried" in message

    async def test_a_turn_without_retries_logs_it_runs_once(
        self, env: LocalEnvironment, fake_dir: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        install_fake(fake_dir, "crash")
        runner = runner_for(FakeHarness(), env, fake_dir, lines=[], budgets=KILL_BUDGETS, retries=False)
        await runner.open()
        with caplog.at_level(logging.WARNING, logger="coder_eval.harness.runner"):
            await runner.run_turn(spec_for(env, fake_dir))
        (message,) = _warnings(caplog)
        assert "final: this turn runs once" in message

    async def test_a_clean_turn_logs_no_crash_line(
        self, env: LocalEnvironment, fake_dir: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        with caplog.at_level(logging.WARNING, logger="coder_eval.harness.runner"):
            await drive(FakeHarness(), env, fake_dir, "clean")
        assert _warnings(caplog) == []

    async def test_a_crash_names_the_request_the_harness_reported(
        self, env: LocalEnvironment, fake_dir: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """The provider's request id follows the error text, end to end."""
        with caplog.at_level(logging.WARNING, logger="coder_eval.harness.runner"):
            await drive(FakeHarness(), env, fake_dir, "auth_error_with_request")
        (message,) = _warnings(caplog)
        assert "crashed (agent_auth_error): the key was refused (request req_fake1); final:" in message

    async def test_a_crash_without_a_request_id_has_no_suffix(
        self, env: LocalEnvironment, fake_dir: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        with caplog.at_level(logging.WARNING, logger="coder_eval.harness.runner"):
            await drive(FakeHarness(), env, fake_dir, "auth_error")
        (message,) = _warnings(caplog)
        assert "crashed (agent_auth_error): the key was refused; final:" in message
        assert "(request " not in message


class TestTheTurnLine:
    """A turn that did not crash logs one INFO line; a crash logs none."""

    @staticmethod
    def _turn_lines(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
        return [record for record in caplog.records if record.getMessage().startswith("turn 1 ended")]

    async def test_a_clean_turn_logs_one_info_line(
        self, env: LocalEnvironment, fake_dir: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        with caplog.at_level(logging.INFO, logger="coder_eval.harness.runner"):
            await drive(FakeHarness(), env, fake_dir, "clean")
        (record,) = self._turn_lines(caplog)
        assert record.levelno == logging.INFO
        message = record.getMessage()
        assert message.startswith("turn 1 ended completed in ")
        assert " out tokens" in message
        assert message.endswith("session s-1")

    async def test_a_crashed_turn_logs_no_turn_line(
        self, env: LocalEnvironment, fake_dir: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        with caplog.at_level(logging.INFO, logger="coder_eval.harness.runner"):
            await drive(FakeHarness(), env, fake_dir, "auth_error")
        assert self._turn_lines(caplog) == []

    def test_an_unmeasured_part_prints_unmeasured_never_zero(self, caplog: pytest.LogCaptureFixture) -> None:
        closed = ClosedAttempt(
            entry=TurnEntry(turn=1, outcome=Outcome.COMPLETED),
            steps=(),
            error=None,
        )
        with caplog.at_level(logging.INFO, logger="coder_eval.harness.runner"):
            runner_module._log_turn(1, closed, None)
        (record,) = self._turn_lines(caplog)
        assert record.getMessage() == (
            "turn 1 ended completed in unmeasured time: unmeasured in / unmeasured out tokens, unmeasured, "
            + "reply 0 chars, session none"
        )

    def test_a_measured_turn_prints_its_numbers(self, caplog: pytest.LogCaptureFixture) -> None:
        """``in`` sums the three prompt buckets; a measured cost prints to four places."""
        entry = TurnEntry(
            turn=2,
            outcome=Outcome.COMPLETED,
            duration_ms=3456,
            usage=Usage(uncached_input=10, cache_creation=1000, cache_read=None, output=42),
            cost=Cost(usd=0.01234, source="native"),
            final_reply="hello",
        )
        closed = ClosedAttempt(entry=entry, steps=(), error=None)
        with caplog.at_level(logging.INFO, logger="coder_eval.harness.runner"):
            runner_module._log_turn(2, closed, "0123456789abcdef")
        (message,) = [r.getMessage() for r in caplog.records if r.getMessage().startswith("turn 2 ended")]
        assert message == (
            "turn 2 ended completed in 3.5s: 1,010 in / 42 out tokens, $0.0123, reply 5 chars, session 01234567"
        )

    def test_a_floor_cost_prints_its_lower_bound(self, caplog: pytest.LogCaptureFixture) -> None:
        """A cost that is not complete is a floor, as on the totals line: ``≥$<usd>``."""
        entry = TurnEntry(turn=1, outcome=Outcome.COMPLETED, cost=Cost(usd=0.01234, source="native", complete=False))
        closed = ClosedAttempt(entry=entry, steps=(), error=None)
        with caplog.at_level(logging.INFO, logger="coder_eval.harness.runner"):
            runner_module._log_turn(1, closed, None)
        (record,) = self._turn_lines(caplog)
        assert ", ≥$0.0123, " in record.getMessage()

    def test_a_floor_with_no_price_is_unmeasured(self, caplog: pytest.LogCaptureFixture) -> None:
        """No ``≥`` before a missing value."""
        entry = TurnEntry(turn=1, outcome=Outcome.COMPLETED, cost=Cost(usd=None, complete=False))
        closed = ClosedAttempt(entry=entry, steps=(), error=None)
        with caplog.at_level(logging.INFO, logger="coder_eval.harness.runner"):
            runner_module._log_turn(1, closed, None)
        (record,) = self._turn_lines(caplog)
        assert ", unmeasured, reply " in record.getMessage()


def _warnings(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [
        record.getMessage()
        for record in caplog.records
        if record.name == "coder_eval.harness.runner" and record.levelno == logging.WARNING
    ]


CHILD_GONE_SECONDS = 2.0
"""How long a killed child may take to leave the process table."""

CHILD_START_SECONDS = 0.5
"""How long a fake child may take to start its body, past which a child still alive has written ``late.txt``."""

REAPED_AT_ONCE_SECONDS = KILL_GRACE_SECONDS if os.name == "nt" else KILL_GRACE_SECONDS / 2
"""How long a child the spawn returns after the kill may take to be reaped "at once".

A drive that waited for the kill instead takes the whole `KILL_GRACE_SECONDS` and then the reap,
so any bound up to the grace tells the two apart. On Windows the reap starts ``taskkill.exe`` and
the child starts through a launcher ``.exe``: 1.1 s to 1.6 s on a GitHub-hosted runner."""


def _child_pid(lines: Sequence[HarnessLine | RunnerLine]) -> int:
    for line in lines:
        if isinstance(line, HarnessLine) and line.line.startswith('{"ev": "child"'):
            return int(json.loads(line.line)["pid"])
    raise AssertionError("the scenario wrote no child pid")


async def _gone(pid: int) -> bool:
    """Whether ``pid`` leaves the process table in time. Polled with `wait_for`, never `sleep`."""
    loop = asyncio.get_running_loop()
    until = loop.time() + CHILD_GONE_SECONDS
    while loop.time() < until:
        if gone(pid):
            return True
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(asyncio.Event().wait(), 0.05)
    return False


async def _kill_quietly(lines: Sequence[HarnessLine | RunnerLine]) -> None:
    with contextlib.suppress(AssertionError, psutil.NoSuchProcess):
        pid = _child_pid(lines)
        if not await _gone(pid):
            psutil.Process(pid).kill()


ORPHAN_KILLED = os.name != "nt"
"""Whether a child that outlives its leader is killed with the turn: by its POSIX group. ``taskkill /T``
finds no tree once the leader has exited (backlog: a Windows job object)."""


class TestWhatATurnLeavesBehind:
    """A child the CLI started is killed with its group when the CLI exits by itself."""

    @pytest.mark.skipif(
        not ORPHAN_KILLED, reason="a child that outlives its leader dies with the POSIX process group; Windows has none"
    )
    async def test_a_child_left_after_a_clean_exit_is_killed_with_the_turn(
        self, env: LocalEnvironment, fake_dir: Path
    ) -> None:
        lines: list[HarnessLine | RunnerLine] = []
        try:
            _, lines, ended = await drive(FakeHarness(), env, fake_dir, "child_left_behind")
            assert ended.outcome is Outcome.COMPLETED
            assert runner_events(lines) == ["stream_opened", *RAN]
            assert await _gone(_child_pid(lines))
        finally:
            await _kill_quietly(lines)

    async def test_a_drain_that_fails_before_the_exit_ends_the_read_at_once(
        self, env: LocalEnvironment, fake_dir: Path, monkeypatch: pytest.MonkeyPatch, instant_backoff: list[float]
    ) -> None:
        """The leader still runs and no deadline is set: only the drain's own failure ends the read."""

        def refuse(self: LineWriter, src: str, text: str, **_: object) -> HarnessLine:
            raise OSError("the stream could not be written")

        monkeypatch.setattr(LineWriter, "harness_line", refuse)
        _, _, ended = await asyncio.wait_for(
            drive(FakeHarness(), env, fake_dir, "hang", budgets=RunnerBudgets(None, 0.5, 0.5)), 20
        )
        assert ended.outcome is Outcome.CRASHED
        assert ended.error is not None
        assert "the stream could not be written" in ended.error

    async def test_a_drain_that_fails_stops_the_other_drain_with_the_read(
        self, env: LocalEnvironment, fake_dir: Path, monkeypatch: pytest.MonkeyPatch, instant_backoff: list[float]
    ) -> None:
        """The stdout drain raises while the CLI keeps writing stderr and ignores SIGINT: no
        stderr line is teed once the read has returned, and no drain task is left running."""
        read_over = False
        late: list[str] = []
        read = TurnAttempt._read_to_the_end
        tee = LineWriter.harness_line

        async def read_then_mark(self: TurnAttempt, proc: Process) -> None:
            nonlocal read_over
            read_over = False
            try:
                await read(self, proc)
            finally:
                read_over = True

        def refuse_stdout(self: LineWriter, src: HarnessSource, text: str, **kw: Any) -> HarnessLine:
            if src == "stdout":
                raise OSError("the stream could not be written")
            if read_over:
                late.append(text)
            return tee(self, src, text, **kw)

        monkeypatch.setattr(TurnAttempt, "_read_to_the_end", read_then_mark)
        monkeypatch.setattr(LineWriter, "harness_line", refuse_stdout)
        _, _, ended = await asyncio.wait_for(
            drive(FakeHarness(), env, fake_dir, "hang_talking_on_stderr", budgets=RunnerBudgets(None, 0.5, 0.5)), 20
        )
        assert ended.outcome is Outcome.CRASHED
        assert late == []
        assert not [task for task in asyncio.all_tasks() if task.get_coro().__qualname__ == "TurnAttempt._drain"]

    async def test_a_leader_seen_to_exit_with_a_failed_drain_still_has_its_group_killed(self) -> None:
        """One wait can return the leader's exit and a drain's failure together: the group kill
        comes first, then the drain's error."""
        exited = asyncio.Event()
        kills: list[bool] = []

        async def leader_exits() -> int:
            exited.set()
            return 0

        async def fail_at_the_exit() -> None:
            await exited.wait()
            raise OSError("the stream could not be written")

        async def record(_: object) -> None:
            kills.append(True)

        attempt = cast(TurnAttempt, SimpleNamespace(_env=SimpleNamespace(kill=record)))
        proc = cast(Process, SimpleNamespace(exited=leader_exits))
        drains = {asyncio.create_task(fail_at_the_exit())}
        with pytest.raises(OSError, match="could not be written"):
            await TurnAttempt._leader_then_pipes(attempt, proc, drains)
        assert kills == [True]


class TestTheDeadline:
    @pytest.mark.parametrize("task_timeout_s", [None, 0.0], ids=["turn-budget", "task-deadline-passed"])
    async def test_a_deadline_during_the_spawn_reaps_the_child_at_once(
        self, env: LocalEnvironment, fake_dir: Path, task_timeout_s: float | None
    ) -> None:
        """The kill found no child yet, so the child the spawn returns is reaped at once and writes nothing."""
        install_fake(fake_dir, "hang_then_write")
        lines: list[HarnessLine | RunnerLine] = []
        runner = TurnRunner(
            FakeHarness(),
            env,
            requested=Requested(),
            contract=FakeHarness.contract,
            limits=None,
            armed=(),
            stream=lines.append,
            budgets=RunnerBudgets(0.0 if task_timeout_s is None else None, 0.5, 0.5),
            path_prepend=(str(fake_dir),),
            task_timeout_s=task_timeout_s,
        )
        await runner.open()
        clock = asyncio.get_running_loop()
        started = clock.time()
        attempted = await asyncio.wait_for(runner.run_turn(spec_for(env, fake_dir)), 12)
        assert attempted.line.outcome is Outcome.TIMEOUT
        assert clock.time() - started < REAPED_AT_ONCE_SECONDS
        assert (await env.sweep()).count == 0
        await asyncio.sleep(max(0.0, started + LATE_WRITE_SECONDS + CHILD_START_SECONDS - clock.time()))
        assert not (Path(env.workspace_root) / "late.txt").exists()
        assert runner_events(lines) == [
            "stream_opened",
            "attempt_started",
            "deadline_expired",
            "process_spawned",
            "interrupt_sent",
            "reap_done",
            "process_exited",
            "attempt_ended",
        ]

    async def test_a_deadline_before_the_spawn_spawns_nothing(self, env: LocalEnvironment, fake_dir: Path) -> None:
        """The config upload yields, so the deadline lands first and the drive never spawns the child."""
        harness = FakeHarness(config_files=((f"{env.scratch_root}/settings.json", b"{}"),))
        _, lines, ended = await drive(harness, env, fake_dir, "hang_then_write", budgets=RunnerBudgets(0.0, 0.5, 0.5))
        assert ended.outcome is Outcome.TIMEOUT
        assert runner_events(lines) == ["stream_opened", "attempt_started", "deadline_expired", "attempt_ended"]
        assert not (Path(env.workspace_root) / "late.txt").exists()

    async def test_a_hung_child_times_out_and_is_reaped(self, env: LocalEnvironment, fake_dir: Path) -> None:
        _, lines, ended = await drive(FakeHarness(), env, fake_dir, "hang", budgets=RunnerBudgets(1.0, 0.5, 0.5))
        assert ended.outcome is Outcome.TIMEOUT
        assert ended.error is not None
        assert "timed out after 1s" in ended.error
        assert events(lines) == [
            "stream_opened",
            "attempt_started",
            "process_spawned",
            "stdout",
            "deadline_expired",
            "interrupt_sent",
            "reap_done",
            "process_exited",
            "attempt_ended",
        ]

    async def test_timeout_outcome_is_not_retried(self, env: LocalEnvironment, fake_dir: Path) -> None:
        """A timeout is terminal."""
        _, lines, _ = await drive(FakeHarness(), env, fake_dir, "hang", budgets=RunnerBudgets(1.0, 0.5, 0.5))
        assert runner_events(lines) == [
            "stream_opened",
            "attempt_started",
            "process_spawned",
            "deadline_expired",
            *KILLED[2:],
        ]

    async def test_the_child_is_gone_and_nothing_is_left_to_sweep(self, env: LocalEnvironment, fake_dir: Path) -> None:
        await drive(FakeHarness(), env, fake_dir, "hang", budgets=RunnerBudgets(1.0, 0.5, 0.5))
        assert (await env.sweep()).count == 0

    async def test_the_exit_is_marked_deliberate(self, env: LocalEnvironment, fake_dir: Path) -> None:
        _, lines, _ = await drive(FakeHarness(), env, fake_dir, "hang", budgets=RunnerBudgets(1.0, 0.5, 0.5))
        exited = [line for line in lines if getattr(line, "event", None) == "process_exited"]
        assert [getattr(line, "deliberate", None) for line in exited] == [True]

    async def test_no_deadline_task_runs_without_a_budget(self, env: LocalEnvironment, fake_dir: Path) -> None:
        _, lines, ended = await drive(FakeHarness(), env, fake_dir, "clean", budgets=RunnerBudgets(None))
        assert ended.outcome is Outcome.COMPLETED
        assert runner_events(lines) == ["stream_opened", *RAN]

    async def test_successful_turn_past_deadline_is_not_misclassified(
        self, env: LocalEnvironment, fake_dir: Path
    ) -> None:
        """A turn that ended before the budget stays completed once the wall clock crosses it.

        Only the deadline FLAG says timeout, and
        the watcher that would set it is cancelled when the attempt ends. The sleep here is what
        takes the wall clock past the budget, so nothing but a leaked watcher could reclassify it.
        """
        budget = 0.5 + WINDOWS_START_SECONDS
        _, lines, ended = await drive(FakeHarness(), env, fake_dir, "clean", budgets=RunnerBudgets(budget, 0.5, 0.5))
        await asyncio.sleep(budget * 2)
        assert ended.outcome is Outcome.COMPLETED
        assert runner_events(lines) == ["stream_opened", *RAN]

    async def test_a_child_holding_stdout_does_not_turn_a_finished_turn_into_a_timeout(
        self, env: LocalEnvironment, fake_dir: Path
    ) -> None:
        lines: list[HarnessLine | RunnerLine] = []
        loop = asyncio.get_running_loop()
        started = loop.time()
        try:
            _, lines, ended = await drive(
                FakeHarness(), env, fake_dir, "child_holds_stdout", budgets=RunnerBudgets(5.0, 0.5, 0.5)
            )
            assert ended.outcome is Outcome.COMPLETED
            assert loop.time() - started < DRAIN_SECONDS + 1 + WINDOWS_START_SECONDS
            assert runner_events(lines) == ["stream_opened", *RAN]
            assert await _gone(_child_pid(lines)) is ORPHAN_KILLED
        finally:
            await _kill_quietly(lines)

    async def test_with_no_deadline_the_turn_does_not_wait_for_the_child(
        self, env: LocalEnvironment, fake_dir: Path
    ) -> None:
        install_fake(fake_dir, "child_holds_stdout")
        lines: list[HarnessLine | RunnerLine] = []
        runner = runner_for(FakeHarness(), env, fake_dir, lines=lines, budgets=RunnerBudgets(None, 0.5, 0.5))
        await runner.open()
        loop = asyncio.get_running_loop()
        started = loop.time()
        try:
            attempted = await asyncio.wait_for(runner.run_turn(spec_for(env, fake_dir)), 10)
            assert attempted.line.outcome is Outcome.COMPLETED
            assert loop.time() - started < DRAIN_SECONDS + 1 + WINDOWS_START_SECONDS
        finally:
            await _kill_quietly(lines)

    async def test_the_lines_written_before_the_exit_are_all_teed(self, env: LocalEnvironment, fake_dir: Path) -> None:
        lines: list[HarnessLine | RunnerLine] = []
        try:
            _, lines, _ = await drive(
                FakeHarness(), env, fake_dir, "child_holds_stdout", budgets=RunnerBudgets(5.0, 0.5, 0.5)
            )
            teed = [json.loads(line.line)["ev"] for line in lines if isinstance(line, HarnessLine)]
            assert teed == ["child", "turn_started", "gen_start", "gen_end", "turn_end"]
        finally:
            await _kill_quietly(lines)

    async def test_communicate_watchdog_records_turn_timeout(self, env: LocalEnvironment, fake_dir: Path) -> None:
        """The communicate watchdog records a turn timeout and never raises it."""
        _, _, ended = await drive(FakeHarness(), env, fake_dir, "hang", budgets=RunnerBudgets(1.0, 0.5, 0.5))
        assert ended.outcome is Outcome.TIMEOUT

    async def test_the_deadline_covers_a_stdin_payload_the_child_never_reads(
        self, env: LocalEnvironment, fake_dir: Path
    ) -> None:
        """A child that never drains its stdin blocks the write: the deadline is armed for it.

        The payload is far larger than a pipe buffer, so `stdin.drain()` cannot finish until
        something ends the child — which is the deadline's job and nothing else's.
        """
        harness = FakeHarness(stdin=b"x" * 200_000 + b"\n")
        _, lines, ended = await drive(harness, env, fake_dir, "hang", budgets=RunnerBudgets(1.0, 0.5, 0.5))
        assert ended.outcome is Outcome.TIMEOUT
        assert "deadline_expired" in runner_events(lines)

    async def test_process_error_after_watchdog_kill_records_turn_timeout(
        self, env: LocalEnvironment, fake_dir: Path
    ) -> None:
        """The non-zero exit the kill causes is not a crash: the flag decides, not the exit."""
        _, lines, ended = await drive(
            FakeHarness(), env, fake_dir, "ignore_sigint", budgets=RunnerBudgets(1.0, 0.5, 0.5)
        )
        reaped = [line for line in lines if getattr(line, "event", None) == "reap_done"]
        assert ended.outcome is Outcome.TIMEOUT
        assert [getattr(line, "exit_code", None) for line in reaped] != [0]

    @pytest.mark.skipif(
        os.name == "nt",
        reason="the kill outlives the deadline only while the child ignores SIGINT; on Windows the stop is a tree"
        + " kill (ADR 0027#windows-interrupt-kills-tree)",
    )
    async def test_the_stop_that_asked_for_the_kill_is_the_outcome(self, env: LocalEnvironment, fake_dir: Path) -> None:
        """A deadline that expires while the cap's kill runs records nothing (ADR 0007#deadline-runner-state-not)."""
        runner, lines, ended = await drive(
            FakeHarness(),
            env,
            fake_dir,
            "tool_then_ignore_sigint",
            budgets=RunnerBudgets(turn_timeout_s=0.6, interrupt_seconds=2.0, reap_seconds=0.5),
            limits=RunLimits(max_tool_calls=1),
        )
        assert ended.outcome is Outcome.TOOL_CALL_CAP
        assert runner.reducer.entries[-1].hit_tool_call_cap
        assert runner_events(lines) == list(STOP_EVENTS)

    @pytest.mark.skipif(
        os.name == "nt",
        reason="the kill outlives the deadline only while the child ignores SIGINT; on Windows the stop is a tree"
        + " kill (ADR 0027#windows-interrupt-kills-tree)",
    )
    async def test_the_stall_that_asked_for_the_kill_is_the_outcome(
        self, env: LocalEnvironment, fake_dir: Path
    ) -> None:
        """Any runner kill keeps its outcome, not only a stop: the deadline records nothing during it."""
        _, lines, ended = await drive(
            FakeHarness(),
            env,
            fake_dir,
            "stall_then_ignore_sigint",
            budgets=RunnerBudgets(turn_timeout_s=1.8, interrupt_seconds=1.5, reap_seconds=0.5),
            limits=RunLimits(max_turn_retries=0),
        )
        assert ended.outcome is Outcome.CRASHED
        assert ended.error is not None
        assert "no output for 1s while a generation was open" in ended.error
        assert runner_events(lines) == [
            "stream_opened",
            "attempt_started",
            "process_spawned",
            "stall_detected",
            *KILLED[2:],
        ]


class _Watched(list[HarnessLine | RunnerLine]):
    """The collected lines, and an event set on the first ``stdout`` line: the turn is mid-drive."""

    def __init__(self) -> None:
        super().__init__()
        self.stdout_seen = asyncio.Event()

    def append(self, line: HarnessLine | RunnerLine) -> None:
        super().append(line)
        if isinstance(line, HarnessLine) and line.src == "stdout":
            self.stdout_seen.set()


class TestTheKillPath:
    @pytest.mark.parametrize("cancels", [1, 2], ids=["one-cancel", "two-cancels"])
    async def test_a_cancel_from_outside_reaps_the_child_once(
        self, env: LocalEnvironment, fake_dir: Path, cancels: int
    ) -> None:
        """One cancel already needs the shutdown to reap the child; `finished` absorbs a second."""
        install_fake(fake_dir, "hang")
        lines = _Watched()
        runner = runner_for(FakeHarness(), env, fake_dir, lines=lines, budgets=KILL_BUDGETS)
        await runner.open()
        turn = asyncio.create_task(runner.run_turn(spec_for(env, fake_dir)))
        await asyncio.wait_for(lines.stdout_seen.wait(), 10)
        for _ in range(cancels):
            turn.cancel()
            for _ in range(3):
                await asyncio.sleep(0)
        with pytest.raises(asyncio.CancelledError):
            await turn
        emitted = runner_events(lines)
        assert (emitted.count("interrupt_sent"), emitted.count("reap_done")) == (1, 1)
        assert (await env.sweep()).count == 0
        assert [task for task in asyncio.all_tasks() if task is not asyncio.current_task() and not task.done()] == []

    async def test_a_child_that_ignores_sigint_is_killed_inside_the_budgets(
        self, env: LocalEnvironment, fake_dir: Path
    ) -> None:
        """The two budgets are separate and both bounded: the reap cannot outlast their sum.

        Measured on the stream's own stamps rather than on this process's clock, which a loaded
        test machine moves and the budgets do not.
        """
        budgets = RunnerBudgets(0.5, 0.5, 0.5)
        _, lines, _ = await drive(FakeHarness(), env, fake_dir, "ignore_sigint", budgets=budgets)
        sent = [line for line in lines if getattr(line, "event", None) == "interrupt_sent"]
        reaped = [line for line in lines if getattr(line, "event", None) == "reap_done"]
        assert [getattr(line, "signal", None) for line in reaped] == [SIGKILL_NAME if host.POSIX else SIGINT_NAME]
        bound = budgets.interrupt_seconds + budgets.reap_seconds + 1.0 + WINDOWS_START_SECONDS
        assert elapsed_ms(sent[0].t, reaped[0].t) < bound * 1000

    async def test_kill_is_noop_when_nothing_was_spawned(self, env: LocalEnvironment, fake_dir: Path) -> None:
        """A kill with nothing spawned is safe."""
        attempt = _bare_attempt(env)
        await attempt._kill()
        assert attempt.deliberate is False

    async def test_kill_terminates_active_subprocess(self, env: LocalEnvironment, fake_dir: Path) -> None:
        """A live child is signalled, reaped and reported."""
        _, lines, _ = await drive(FakeHarness(), env, fake_dir, "hang", budgets=RunnerBudgets(0.5, 0.5, 0.5))
        assert runner_events(lines) == [
            "stream_opened",
            "attempt_started",
            "process_spawned",
            "deadline_expired",
            *KILLED[2:],
        ]

    async def test_kill_skips_already_exited_process(self, env: LocalEnvironment, fake_dir: Path) -> None:
        """A child that already exited is never signalled, so no reap line is written."""
        _, lines, _ = await drive(FakeHarness(), env, fake_dir, "clean")
        assert runner_events(lines) == ["stream_opened", *RAN]

    async def test_a_kill_mid_turn_leaves_the_environment_able_to_sweep_and_stop(
        self, env: LocalEnvironment, fake_dir: Path
    ) -> None:
        """The kill's own sweep is not the end of the environment's bookkeeping.

        A turn killed mid-flight sweeps; what the environment starts afterwards is still its own
        to sweep and to stop.
        """
        await drive(FakeHarness(), env, fake_dir, "hang", budgets=RunnerBudgets(0.5, 0.5, 0.5))
        install_fake(fake_dir, "hang")
        after = await env.exec_stream([FAKE_EXECUTABLE], path_prepend=[str(fake_dir)])
        assert await env.is_alive(after)
        assert (await env.sweep()).pids == (after.pid,)
        await env.stop()


class TestTheStallWatchdog:
    async def test_a_quiet_generation_stalls_and_crashes(
        self, env: LocalEnvironment, fake_dir: Path, instant_backoff: list[float]
    ) -> None:
        _, lines, ended = await drive(FakeHarness(), env, fake_dir, "stall_in_generation")
        assert ended.outcome is Outcome.CRASHED
        assert ended.error is not None
        assert "no output for 1s while a generation was open" in ended.error
        assert runner_events(lines) == [
            "stream_opened",
            *["attempt_started", "process_spawned", "stall_detected", *KILLED[2:]] * 3,
        ]

    async def test_a_running_tool_disarms_the_watchdog(self, env: LocalEnvironment, fake_dir: Path) -> None:
        _, lines, ended = await drive(FakeHarness(), env, fake_dir, "stall_with_a_tool_running")
        assert ended.outcome is Outcome.COMPLETED
        assert runner_events(lines) == ["stream_opened", *RAN]

    @pytest.mark.parametrize(
        "body", ["quiet_request_between_generations", "quiet_request_after_an_abandoned_generation"]
    )
    async def test_a_quiet_request_between_generations_runs_to_the_deadline(
        self, env: LocalEnvironment, fake_dir: Path, body: str
    ) -> None:
        """An open request is no open generation, so the attempt is a timeout, which is not retried.

        A generation that never ended is over when the next one of its thread starts."""
        _, lines, ended = await drive(FakeHarness(), env, fake_dir, body, budgets=RunnerBudgets(2.5, 0.5, 0.5))
        assert ended.outcome is Outcome.TIMEOUT
        assert runner_events(lines) == [
            "stream_opened",
            "attempt_started",
            "process_spawned",
            "deadline_expired",
            *KILLED[2:],
        ]

    async def test_lines_arriving_keep_re_arming_it(self, env: LocalEnvironment, fake_dir: Path) -> None:
        _, lines, ended = await drive(FakeHarness(), env, fake_dir, "slow_lines")
        assert ended.outcome is Outcome.COMPLETED
        assert runner_events(lines) == ["stream_opened", *RAN]

    async def test_no_stall_budget_starts_no_watchdog(self, env: LocalEnvironment, fake_dir: Path) -> None:
        _, lines, ended = await drive(
            NoStallHarness(), env, fake_dir, "stall_in_generation", budgets=RunnerBudgets(1.5, 0.5, 0.5)
        )
        assert ended.outcome is Outcome.TIMEOUT
        assert runner_events(lines) == [
            "stream_opened",
            "attempt_started",
            "process_spawned",
            "deadline_expired",
            *KILLED[2:],
        ]


class TestAnEmptyTurn:
    async def test_a_clean_exit_that_wrote_nothing_is_crashed(
        self, env: LocalEnvironment, fake_dir: Path, instant_backoff: list[float]
    ) -> None:
        _, lines, ended = await drive(FakeHarness(), env, fake_dir, "empty")
        assert (ended.outcome, ended.error) == (Outcome.CRASHED, EMPTY_TURN_REASON)
        assert events(lines) == ["stream_opened", *RAN * 3]

    async def test_a_contract_that_exempts_it_keeps_the_turn_completed(
        self, env: LocalEnvironment, fake_dir: Path
    ) -> None:
        _, lines, ended = await drive(ExemptHarness(), env, fake_dir, "empty")
        assert ended.outcome is Outcome.COMPLETED
        assert events(lines) == ["stream_opened", *RAN]


class TestATruncatedStream:
    """Exit 0 with no `TurnEnded` from `decode` or `finish`."""

    @staticmethod
    async def _attempt(env: LocalEnvironment, fake_dir: Path, scenario: str, harness: FakeHarness) -> AttemptResult:
        install_fake(fake_dir, scenario)
        runner = runner_for(harness, env, fake_dir, lines=[], budgets=KILL_BUDGETS)
        await runner.open()
        return await runner.run_turn(spec_for(env, fake_dir))

    @pytest.mark.usefixtures("instant_backoff")
    async def test_a_clean_exit_after_a_generation_is_crashed(self, env: LocalEnvironment, fake_dir: Path) -> None:
        _, lines, ended = await drive(FakeHarness(finish_ends_the_turn=False), env, fake_dir, "truncated")
        assert (ended.outcome, ended.error) == (Outcome.CRASHED, TRUNCATED_STREAM_REASON)
        assert runner_events(lines) == ["stream_opened", *RAN * 3]

    @pytest.mark.usefixtures("instant_backoff")
    async def test_the_attempt_s_kind_is_crash_and_its_entry_names_the_reason(
        self, env: LocalEnvironment, fake_dir: Path
    ) -> None:
        attempted = await self._attempt(env, fake_dir, "truncated", FakeHarness(finish_ends_the_turn=False))
        assert attempted.closed is not None
        entry = attempted.closed.entry
        assert (attempted.error_kind, entry.outcome) == (ErrorCategory.AGENT_CRASH, Outcome.CRASHED)
        assert attempted.closed.error == TRUNCATED_STREAM_REASON

    @pytest.mark.usefixtures("instant_backoff")
    async def test_an_exit_that_wrote_nothing_keeps_the_empty_turn_reason(
        self, env: LocalEnvironment, fake_dir: Path
    ) -> None:
        _, _, ended = await drive(FakeHarness(finish_ends_the_turn=False), env, fake_dir, "empty")
        assert (ended.outcome, ended.error) == (Outcome.CRASHED, EMPTY_TURN_REASON)

    @pytest.mark.usefixtures("instant_backoff")
    async def test_an_exit_whose_only_fact_is_harness_applied_is_the_empty_turn(
        self, env: LocalEnvironment, fake_dir: Path
    ) -> None:
        """A read-back model is not output: the turn wrote nothing, so the empty-turn rule names it."""
        _, _, ended = await drive(FakeHarness(finish_ends_the_turn=False), env, fake_dir, "applied_only")
        assert (ended.outcome, ended.error) == (Outcome.CRASHED, EMPTY_TURN_REASON)

    @pytest.mark.usefixtures("instant_backoff")
    async def test_a_non_zero_exit_keeps_its_exit_reason(self, env: LocalEnvironment, fake_dir: Path) -> None:
        _, _, ended = await drive(FakeHarness(finish_ends_the_turn=False), env, fake_dir, "crash")
        assert ended.outcome is Outcome.CRASHED
        assert ended.error is not None
        assert ended.error.startswith("exited 3 before the turn ended")

    async def test_a_turn_end_the_stream_reported_stays_completed(self, env: LocalEnvironment, fake_dir: Path) -> None:
        _, lines, ended = await drive(FakeHarness(finish_ends_the_turn=False), env, fake_dir, "clean")
        assert (ended.outcome, ended.error) == (Outcome.COMPLETED, None)
        assert runner_events(lines) == ["stream_opened", *RAN]

    async def test_a_turn_end_that_finish_reported_stays_completed(self, env: LocalEnvironment, fake_dir: Path) -> None:
        """How Pi, OpenCode and Delegate end a normal turn: the `TurnEnded` comes from `finish`."""
        _, lines, ended = await drive(FakeHarness(), env, fake_dir, "truncated")
        assert (ended.outcome, ended.error) == (Outcome.COMPLETED, None)
        assert runner_events(lines) == ["stream_opened", *RAN]

    async def test_no_launch_stays_completed(self, env: LocalEnvironment, fake_dir: Path) -> None:
        lines: list[HarnessLine | RunnerLine] = []
        runner = runner_for(NoneHarness(), env, fake_dir, lines=lines, budgets=KILL_BUDGETS)
        await runner.open()
        attempted = await runner.run_turn(spec_for(env, fake_dir))
        assert (attempted.line.outcome, attempted.error_kind) == (Outcome.COMPLETED, None)


class TestOrphanTools:
    async def test_a_call_nobody_closed_is_unknown_and_untimed(self, env: LocalEnvironment, fake_dir: Path) -> None:
        runner, lines, ended = await drive(FakeHarness(), env, fake_dir, "orphan_tool")
        assert ended.outcome is Outcome.COMPLETED
        assert runner_events(lines) == ["stream_opened", *RAN]
        extensions = [
            extension_of(result.extra, ObservationExtension)
            for step in views.agent_steps(runner.reducer.snapshot())
            if step.observation is not None
            for result in step.observation.results
        ]
        assert [extension.status for extension in extensions if extension is not None] == ["unknown"]
        assert [extension.duration_ms for extension in extensions if extension is not None] == [None]


class TestShouldStop:
    async def test_a_tool_call_cap_stops_the_turn(self, env: LocalEnvironment, fake_dir: Path) -> None:
        _, lines, ended = await drive(FakeHarness(), env, fake_dir, "two_tools", limits=RunLimits(max_tool_calls=1))
        assert ended.outcome is Outcome.TOOL_CALL_CAP
        assert runner_events(lines) == list(STOP_EVENTS)

    async def test_a_kill_that_landed_finalizes_without_the_abandon_grace(
        self, env: LocalEnvironment, fake_dir: Path
    ) -> None:
        """The grace is for pipes the kill did NOT close (arch#turn-runner); these closed with the exit.

        Held past the reap, the turn keeps its stall and deadline watchdogs armed over a child
        that is already gone, and either one can write a line for something that never happened.
        """
        _, lines, _ = await drive(FakeHarness(), env, fake_dir, "two_tools", limits=RunLimits(max_tool_calls=1))
        (reaped,) = [line for line in lines if isinstance(line, ReapDone)]
        (exited,) = [line for line in lines if isinstance(line, ProcessExited)]
        assert elapsed_ms(reaped.t, exited.t) < KILL_GRACE_SECONDS * 1000

    async def test_a_token_budget_latches_the_figures_that_tripped_it(
        self, env: LocalEnvironment, fake_dir: Path
    ) -> None:
        _, lines, ended = await drive(FakeHarness(), env, fake_dir, "two_tools", limits=RunLimits(max_output_tokens=1))
        latched = [line for line in lines if getattr(line, "event", None) == "budget_latched"]
        assert ended.outcome is Outcome.TOKEN_BUDGET
        assert [getattr(line, "budget", None) for line in latched] == ["output_tokens"]
        assert runner_events(lines) == [
            "stream_opened",
            "attempt_started",
            "process_spawned",
            "stop_requested",
            "budget_latched",
            *KILLED[2:],
        ]

    async def test_an_armed_criterion_writes_its_early_stop_record(self, env: LocalEnvironment, fake_dir: Path) -> None:
        verdict = StubVerdict(criterion(stop_on_pass=True), ["pass"])
        _, lines, ended = await drive(FakeHarness(), env, fake_dir, "two_tools", armed=[verdict])
        assert ended.outcome is Outcome.STOPPED_EARLY
        assert runner_events(lines) == [
            "stream_opened",
            "attempt_started",
            "process_spawned",
            "stop_requested",
            "early_stop_fired",
            *KILLED[2:],
        ]

    async def test_a_stop_latched_on_the_fact_that_ended_the_turn_leaves_it_completed(
        self, env: LocalEnvironment, fake_dir: Path
    ) -> None:
        """The monitor keeps the latch; only a stop that had something to end is a stopped turn.

        The armed set is evaluated on ``ToolEnded`` and ``TurnEnded`` only, so a turn with no
        tool call latches on the very line that ended it.
        """
        verdict = StubVerdict(criterion(stop_on_pass=True), ["pass"])
        _, lines, ended = await drive(FakeHarness(), env, fake_dir, "clean", armed=[verdict])
        assert ended.outcome is Outcome.COMPLETED
        assert runner_events(lines) == [
            "stream_opened",
            "attempt_started",
            "process_spawned",
            "stop_requested",
            "early_stop_fired",
            *KILLED[2:],
        ]

    @pytest.mark.parametrize(
        ("scenario", "limits", "reason"),
        [
            ("tokens_on_the_last_line", RunLimits(max_output_tokens=1), Outcome.TOKEN_BUDGET),
            ("cost_on_the_last_line", RunLimits(max_usd=0.0001), Outcome.COST_BUDGET),
        ],
        ids=["tokens", "usd"],
    )
    async def test_a_budget_crossed_on_the_line_that_ended_the_turn_stops_it(
        self, env: LocalEnvironment, fake_dir: Path, scenario: str, limits: RunLimits, reason: StopOutcome
    ) -> None:
        """A budget the turn went over is a stopped turn even when nothing was left to end.

        Claude Code reports a turn's spend on the ``result`` line that also ends it, so a
        one-message turn over ``max_usd`` latches its stop there and nowhere earlier.
        """
        _, lines, ended = await drive(FakeHarness(), env, fake_dir, scenario, limits=limits)
        assert ended.outcome is reason
        assert runner_events(lines)[3:5] == ["stop_requested", "budget_latched"]

    @pytest.mark.parametrize(
        ("harness", "scenario"),
        [(FakeHarness, "tokens_on_the_last_line"), (SpendAtFinishHarness, "open_generation")],
        ids=["decoded", "closing"],
    )
    async def test_the_monitor_reads_a_fact_the_reducer_has_folded(
        self,
        env: LocalEnvironment,
        fake_dir: Path,
        monkeypatch: pytest.MonkeyPatch,
        harness: type[FakeHarness],
        scenario: str,
    ) -> None:
        """A budget read on the fact that crosses it sees that fact's spend, never one fact late."""
        seen: list[int | None] = []
        observe = TurnMonitor.observe

        def spy(monitor: TurnMonitor, fact: Fact) -> None:
            if isinstance(fact, GenerationEnded):
                seen.append(monitor.usage.output)
            observe(monitor, fact)

        monkeypatch.setattr(TurnMonitor, "observe", spy)
        await drive(harness(), env, fake_dir, scenario)
        assert seen == [50]

    async def test_a_budget_crossed_by_the_closing_facts_stops_the_turn(
        self, env: LocalEnvironment, fake_dir: Path
    ) -> None:
        """The spend `finish` books latches the budget with no kill, on the ``attempt_ended`` stamp
        (arch#turn-runner)."""
        _, lines, ended = await drive(
            SpendAtFinishHarness(), env, fake_dir, "open_generation", limits=RunLimits(max_output_tokens=1)
        )
        assert ended.outcome is Outcome.TOKEN_BUDGET
        assert runner_events(lines) == [
            "stream_opened",
            "attempt_started",
            "process_spawned",
            "process_exited",
            "stop_requested",
            "budget_latched",
            "attempt_ended",
        ]
        late = [line for line in lines if isinstance(line, StopRequested | BudgetLatched)]
        assert [line.t for line in late] == [ended.t, ended.t]

    async def test_a_finish_that_raises_after_its_spend_keeps_the_outcome_it_was_told(
        self, env: LocalEnvironment, fake_dir: Path
    ) -> None:
        """The spend that `finish` yielded before it raised still latches the budget, and the line
        keeps the outcome that `finish` was told."""
        _, _, ended = await drive(
            SpendAtFinishHarness(raises=True), env, fake_dir, "open_generation", limits=RunLimits(max_output_tokens=1)
        )
        assert ended.outcome is Outcome.TOKEN_BUDGET
        assert ended.finish_outcome is Outcome.COMPLETED

    async def test_a_budget_the_closing_facts_cross_after_the_deadline_writes_no_stop(
        self, env: LocalEnvironment, fake_dir: Path
    ) -> None:
        """The deadline's ``TIMEOUT`` stands, so a late latch would record a stop that ended nothing."""
        runner, lines, ended = await drive(
            SpendAtFinishHarness(),
            env,
            fake_dir,
            "hang",
            budgets=RunnerBudgets(0.5, 0.5, 0.5),
            limits=RunLimits(max_output_tokens=1),
        )
        assert runner.monitor.should_stop() is Outcome.TOKEN_BUDGET
        assert ended.outcome is Outcome.TIMEOUT
        assert not {"stop_requested", "budget_latched"} & set(runner_events(lines))

    async def test_a_budget_the_closing_facts_cross_under_an_unenforceable_cost_cap_writes_no_stop(
        self, env: LocalEnvironment, fake_dir: Path
    ) -> None:
        """The unenforceable cap's ``CRASHED`` stands, so a late latch would record a stop that ended nothing."""
        runner, lines, ended = await drive(
            SpendAtFinishHarness(),
            env,
            fake_dir,
            "unpriced_crash",
            limits=RunLimits(max_output_tokens=60, max_usd=1.0),
        )
        assert runner.monitor.should_stop() is Outcome.TOKEN_BUDGET
        assert (ended.outcome, ended.error) == (Outcome.CRASHED, UNENFORCEABLE_COST_REASON)
        assert not {"stop_requested", "budget_latched"} & set(runner_events(lines))

    async def test_a_budget_crossed_mid_turn_stops_it(self, env: LocalEnvironment, fake_dir: Path) -> None:
        _, lines, ended = await drive(FakeHarness(), env, fake_dir, "clean", limits=RunLimits(max_output_tokens=1))
        assert ended.outcome is Outcome.TOKEN_BUDGET
        assert runner_events(lines)[:5] == [
            "stream_opened",
            "attempt_started",
            "process_spawned",
            "stop_requested",
            "budget_latched",
        ]


class TestWhatTheRunnerRefuses:
    async def test_an_over_long_line_crashes_with_the_limit_named(
        self, env: LocalEnvironment, fake_dir: Path, monkeypatch: pytest.MonkeyPatch, instant_backoff: list[float]
    ) -> None:
        monkeypatch.setattr("coder_eval.env.host.LINE_LIMIT_BYTES", 4096)
        _, lines, ended = await drive(FakeHarness(), env, fake_dir, "huge_line")
        assert ended.outcome is Outcome.CRASHED
        assert ended.error is not None
        assert "past the buffer limit" in ended.error
        assert runner_events(lines) == ["stream_opened", *KILLED * 3]

    async def test_a_refused_fact_crashes_the_attempt_and_kills_the_child(
        self, env: LocalEnvironment, fake_dir: Path, instant_backoff: list[float]
    ) -> None:
        _, lines, ended = await drive(FakeHarness(), env, fake_dir, "reducer_refusal")
        assert ended.outcome is Outcome.CRASHED
        assert ended.error is not None
        assert ended.error.startswith("the turn could not be folded:")
        assert runner_events(lines) == ["stream_opened", *KILLED * 3]

    async def test_a_launch_that_raises_is_a_config_crash_and_is_never_retried(
        self, env: LocalEnvironment, fake_dir: Path
    ) -> None:
        install_fake(fake_dir, "clean")
        lines: list[HarnessLine | RunnerLine] = []
        runner = runner_for(FakeHarness(launch_raises=True), env, fake_dir, lines=lines)
        await runner.open()
        attempted = await runner.run_turn(spec_for(env, fake_dir))
        assert attempted.line.outcome is Outcome.CRASHED
        assert attempted.line.error is not None
        assert "could not build its launch" in attempted.line.error
        assert runner_events(lines) == ["stream_opened", "attempt_started", "attempt_ended"]

    @pytest.mark.parametrize(
        ("harness", "returned"),
        [
            (_MispairedAdapter(), "CliLaunch"),
            (_MispairedCli(), "AdapterLaunch"),
            (_SilentAdapter(), "NoneType"),
        ],
        ids=["adapter-given-cli", "cli-given-adapter", "adapter-given-none"],
    )
    async def test_a_launch_its_base_cannot_drive_is_a_config_crash(
        self, env: LocalEnvironment, fake_dir: Path, harness: Harness, returned: str
    ) -> None:
        """One check in core in place of one per plugin, before any config file is uploaded."""
        install_fake(fake_dir, "clean")
        lines: list[HarnessLine | RunnerLine] = []
        runner = runner_for(harness, env, fake_dir, lines=lines)
        await runner.open()
        attempted = await runner.run_turn(spec_for(env, fake_dir))
        assert attempted.error_kind is ErrorCategory.AGENT_CONFIG_ERROR
        assert attempted.line.error is not None
        assert f"returned {returned}, which its base class cannot drive" in attempted.line.error
        assert runner_events(lines) == ["stream_opened", "attempt_started", "attempt_ended"]

    async def test_a_refused_launch_uploads_no_config_file(self, env: LocalEnvironment, fake_dir: Path) -> None:
        staged = fake_dir / "staged.json"

        class Uploading(FakeHarness):
            def launch(self, spec: LaunchSpec) -> CliLaunch | None:
                return cast(CliLaunch, AdapterLaunch(request={}, config_files=((str(staged), b"{}"),)))

        install_fake(fake_dir, "clean")
        runner = runner_for(Uploading(), env, fake_dir, lines=[])
        await runner.open()
        attempted = await runner.run_turn(spec_for(env, fake_dir))
        assert attempted.error_kind is ErrorCategory.AGENT_CONFIG_ERROR
        assert not staged.exists()

    async def test_an_adapter_launch_that_raises_is_never_driven(
        self, env: LocalEnvironment, fake_dir: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """The build's failure stands alone: no second "cannot drive" refusal of the missing launch."""

        class Unlaunchable(FakeAdapterHarness):
            def launch(self, spec: LaunchSpec) -> AdapterLaunch:
                raise ValueError("no agent HOME")

        install_fake(fake_dir, "clean")
        runner = runner_for(Unlaunchable(), env, fake_dir, lines=[])
        await runner.open()
        attempted = await runner.run_turn(spec_for(env, fake_dir))
        assert attempted.error_kind is ErrorCategory.AGENT_CONFIG_ERROR
        assert attempted.line.error is not None
        assert "could not build its launch: no agent HOME" in attempted.line.error
        assert "cannot drive" not in caplog.text

    async def test_a_config_file_that_cannot_be_uploaded_is_a_config_crash(
        self, env: LocalEnvironment, fake_dir: Path, tmp_path: Path
    ) -> None:
        install_fake(fake_dir, "clean")
        a_file = tmp_path / "f.txt"
        a_file.write_text("not a directory")
        harness = FakeHarness(config_files=((str(a_file / "nope.json"), b"{}"),))
        lines: list[HarnessLine | RunnerLine] = []
        runner = runner_for(harness, env, fake_dir, lines=lines)
        await runner.open()
        attempted = await runner.run_turn(spec_for(env, fake_dir))
        assert attempted.line.outcome is Outcome.CRASHED
        assert runner_events(lines) == ["stream_opened", "attempt_started", "attempt_ended"]

    async def test_stderr_lines_are_teed_and_decoded_like_any_other(
        self, env: LocalEnvironment, fake_dir: Path
    ) -> None:
        """The decoder reads stderr the way it reads stdout, and this one yields nothing from it.

        An exempt contract, so the empty turn the ignored line leaves behind is not retried and
        the case is about the tee rather than about the retry table.
        """
        runner, lines, ended = await drive(ExemptHarness(), env, fake_dir, "stderr_only")
        assert sources(lines) == ["stderr"]
        assert ended.outcome is Outcome.COMPLETED
        assert runner_events(lines) == ["stream_opened", *RAN]
        assert views.agent_steps(runner.reducer.snapshot()) == []


class TestOpen:
    async def test_the_version_is_recorded_before_the_range_refuses_it(
        self, env: LocalEnvironment, fake_dir: Path
    ) -> None:
        write_fake_cli(fake_dir, FAKE_EXECUTABLE, body=BODIES["clean"], version="0.1.0")
        lines: list[HarnessLine | RunnerLine] = []
        runner = runner_for(VersionedHarness(), env, fake_dir, lines=lines)
        with pytest.raises(HarnessVersionError, match=r"0\.1\.0"):
            await runner.open()
        opened = [line for line in lines if getattr(line, "event", None) == "stream_opened"]
        assert [getattr(line, "harness_version", None) for line in opened] == ["0.1.0"]

    async def test_an_unreadable_version_is_recorded_before_the_range_refuses_it(
        self, env: LocalEnvironment, fake_dir: Path
    ) -> None:
        write_fake_cli(fake_dir, FAKE_EXECUTABLE, body=BODIES["clean"], version="2.1.0", version_exit=2)
        lines: list[HarnessLine | RunnerLine] = []
        runner = runner_for(VersionedHarness(), env, fake_dir, lines=lines)
        with pytest.raises(HarnessVersionError) as refused:
            await runner.open()
        assert str(refused.value) == (
            f"harness {VersionedHarness.kind!r} did not report its version, so the range this decoder "
            + "was written against (>= 2.0.0) cannot be checked: the CLI or SDK is missing from this "
            + "environment, its version command failed, or it timed out"
        )
        opened = [line for line in lines if getattr(line, "event", None) == "stream_opened"]
        assert [getattr(line, "harness_version", "absent") for line in opened] == [None]
        assert runner.version is None

    async def test_an_unreadable_version_with_no_range_opens(self, env: LocalEnvironment, fake_dir: Path) -> None:
        write_fake_cli(fake_dir, FAKE_EXECUTABLE, body=BODIES["clean"], version="2.1.0", version_exit=2)
        lines: list[HarnessLine | RunnerLine] = []
        runner = runner_for(FakeHarness(), env, fake_dir, lines=lines)
        assert FakeHarness.contract.version_range is None
        opened = await runner.open()
        assert opened is None
        assert runner_events(lines) == ["stream_opened"]

    async def test_a_version_inside_the_range_opens(self, env: LocalEnvironment, fake_dir: Path) -> None:
        write_fake_cli(fake_dir, FAKE_EXECUTABLE, body=BODIES["clean"], version="2.1.0")
        lines: list[HarnessLine | RunnerLine] = []
        runner = runner_for(VersionedHarness(), env, fake_dir, lines=lines)
        opened = await runner.open()
        assert opened == "2.1.0"

    async def test_a_second_open_is_refused_so_no_fold_is_discarded(
        self, env: LocalEnvironment, fake_dir: Path
    ) -> None:
        """Opening twice would write a second header and drop the first replicate's fold."""
        install_fake(fake_dir, "clean")
        lines: list[HarnessLine | RunnerLine] = []
        runner = runner_for(FakeHarness(), env, fake_dir, lines=lines)
        await runner.open()
        with pytest.raises(RuntimeError, match="open\\(\\) runs once"):
            await runner.open()
        assert runner_events(lines) == ["stream_opened"]

    async def test_the_reducer_and_the_monitor_exist_only_after_open(
        self, env: LocalEnvironment, fake_dir: Path
    ) -> None:
        runner = runner_for(FakeHarness(), env, fake_dir, lines=[])
        with pytest.raises(RuntimeError, match="open\\(\\) builds the reducer"):
            _ = runner.reducer
        with pytest.raises(RuntimeError, match="open\\(\\) builds the monitor"):
            _ = runner.monitor


class TestCommandVersion:
    """The version a harness reports, over `probe_executable`."""

    async def test_the_first_non_empty_stdout_line(self, env: LocalEnvironment, fake_dir: Path) -> None:
        write_fake_cli(fake_dir, FAKE_EXECUTABLE, body=BODIES["clean"], version="\n  tool 1.2.3  \nextra")
        assert await probe_executable(env, FAKE_EXECUTABLE, path_prepend=[str(fake_dir)]) == "tool 1.2.3"

    async def test_an_accept_predicate_skips_the_envelope_before_the_version(
        self, env: LocalEnvironment, fake_dir: Path
    ) -> None:
        """A CLI that prints a sync envelope first still yields its version line."""
        write_fake_cli(fake_dir, FAKE_EXECUTABLE, body=BODIES["clean"], version='{"Result": "Sync"}\n1.2.3\nextra')
        found = await probe_executable(
            env, FAKE_EXECUTABLE, path_prepend=[str(fake_dir)], accept=lambda line: line[0].isdigit()
        )
        assert found == "1.2.3"

    async def test_no_acceptable_line_is_unknown(self, env: LocalEnvironment, fake_dir: Path) -> None:
        write_fake_cli(fake_dir, FAKE_EXECUTABLE, body=BODIES["clean"], version='{"Result": "Sync"}')
        assert await probe_executable(env, FAKE_EXECUTABLE, path_prepend=[str(fake_dir)], accept=str.isdigit) is None

    async def test_a_non_zero_exit_is_unknown(self, env: LocalEnvironment, fake_dir: Path) -> None:
        write_fake_cli(fake_dir, FAKE_EXECUTABLE, body=BODIES["clean"], version="1.0", version_exit=2)
        assert await probe_executable(env, FAKE_EXECUTABLE, path_prepend=[str(fake_dir)]) is None

    async def test_the_args_replace_the_version_flag(self, env: LocalEnvironment, fake_dir: Path) -> None:
        """A kind whose version lives behind a script, not a flag, names its own argv."""
        write_fake_cli(fake_dir, FAKE_EXECUTABLE, body='write(" ".join(sys.argv[1:]))', version="1.0")
        found = await probe_executable(env, FAKE_EXECUTABLE, path_prepend=[str(fake_dir)], args=("-e", "probe", "x"))
        assert found == "-e probe x"

    async def test_a_missing_binary_is_unknown(self, env: LocalEnvironment) -> None:
        assert await probe_executable(env, "coder-eval-no-such-binary-7f3a") is None

    @pytest.mark.parametrize("overlay", [{"UIPATH_CLI_DISABLE_VERSION_SYNC": "1"}, None], ids=["overlay", "none"])
    async def test_the_overlay_reaches_the_command(
        self, env: LocalEnvironment, monkeypatch: pytest.MonkeyPatch, overlay: dict[str, str] | None
    ) -> None:
        seen: list[Mapping[str, str] | None] = []
        real_exec = env.exec

        async def recording_exec(cmd: Sequence[str], **kwargs: Any) -> CommandResult:
            seen.append(kwargs.get("env"))
            return await real_exec(cmd, **kwargs)

        monkeypatch.setattr(env, "exec", recording_exec)
        await probe_executable(env, "coder-eval-no-such-binary-7f3a", overlay=overlay)
        assert seen == [overlay]

    async def test_the_base_default_is_unknown(self, env: LocalEnvironment) -> None:
        """A kind with no CLI probes nothing."""
        assert await NoneHarness().probe(env) is None


def _bare_attempt(env: LocalEnvironment) -> TurnAttempt:
    """An attempt that never launched anything, for the kill-path no-op case."""
    from coder_eval.harness.attempt import LineWriter

    writer = LineWriter(lambda line: None)
    writer.open_attempt(1, 1)
    return TurnAttempt(
        FakeHarness(),
        env,
        reducer=None,  # type: ignore[arg-type]
        monitor=None,  # type: ignore[arg-type]
        writer=writer,
        follower=Follower(env, writer),
        budgets_now=lambda: KILL_BUDGETS,
    )


class TestTheRetryLifecycle:
    """What a retried turn leaves behind.

    The table's own waits are minutes long, so these script `decide_retry` and assert the loop
    the runner drives; `tests/unit/kernel/test_retry.py` pins the numbers it replaces.
    """

    @staticmethod
    def _instant_retries(monkeypatch: pytest.MonkeyPatch, *, limit: int) -> None:
        def scripted(
            kind: AgentErrorCategory,
            *,
            tool_calls: int,
            retries_made: int,
            jitter_fraction: float,
            cap: int | None = None,
        ) -> RetryDecision:
            if tool_calls > 0 or retries_made >= limit:
                return RetryDecision(retry=False, delay_s=None, reason=f"{kind.value} is final here")
            return RetryDecision(retry=True, delay_s=0.0, reason=f"{kind.value} retry {retries_made + 1}")

        monkeypatch.setattr("coder_eval.harness.runner.decide_retry", scripted)

    async def test_turn_timeout_is_per_attempt_not_cycle(
        self, env: LocalEnvironment, fake_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Each attempt gets the whole budget again; three attempts of 0.4s never exhaust 1.5s."""
        self._instant_retries(monkeypatch, limit=2)
        _, lines, ended = await drive(FakeHarness(), env, fake_dir, "slow_crash", budgets=RunnerBudgets(1.5, 0.5, 0.5))
        outcomes = [line.outcome for line in lines if isinstance(line, AttemptEnded)]
        assert outcomes == [Outcome.CRASHED, Outcome.CRASHED, Outcome.CRASHED]
        assert ended.outcome is Outcome.CRASHED

    async def test_crash_then_success_appends_both_records_same_iteration(
        self, env: LocalEnvironment, fake_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._instant_retries(monkeypatch, limit=2)
        runner, lines, ended = await drive(FakeHarness(), env, fake_dir, "crash_then_clean")
        ends = [line for line in lines if isinstance(line, AttemptEnded)]
        assert [(line.turn, line.attempt, line.outcome) for line in ends] == [
            (1, 1, Outcome.CRASHED),
            (1, 2, Outcome.COMPLETED),
        ]
        assert [(entry.turn, entry.attempt) for entry in views.turn_entries(runner.reducer.snapshot())] == [
            (1, 1),
            (1, 2),
        ]
        assert ended.outcome is Outcome.COMPLETED

    async def test_every_attempt_crashing_appends_every_partial_before_the_error(
        self, env: LocalEnvironment, fake_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._instant_retries(monkeypatch, limit=2)
        runner, _, ended = await drive(FakeHarness(), env, fake_dir, "crash")
        entries = views.turn_entries(runner.reducer.snapshot())
        assert [(entry.turn, entry.attempt, entry.outcome) for entry in entries] == [
            (1, 1, Outcome.CRASHED),
            (1, 2, Outcome.CRASHED),
            (1, 3, Outcome.CRASHED),
        ]
        assert ended.outcome is Outcome.CRASHED


class TestTheCostCapCannotBeHonoured:
    async def test_an_unpriceable_turn_under_max_usd_is_a_config_crash(
        self, env: LocalEnvironment, fake_dir: Path
    ) -> None:
        """A `max_usd` nobody can evaluate is refused, never silently ignored."""
        _, _, ended = await drive(ExemptHarness(), env, fake_dir, "clean", limits=RunLimits(max_usd=1.0))
        assert (ended.outcome, ended.error) == (Outcome.CRASHED, UNENFORCEABLE_COST_REASON)

    async def test_an_unpriceable_generation_under_max_usd_kills_the_turn(
        self, env: LocalEnvironment, fake_dir: Path
    ) -> None:
        """The first generation nothing can price ends the attempt; the turn never runs to its end.

        The kill is counted at its `interrupt_sent`: a slow tree kill can let the child write one
        more generation after it, a second later.
        """
        _, lines, ended = await drive(
            ExemptHarness(), env, fake_dir, "unpriced_generations", limits=RunLimits(max_usd=1.0)
        )
        assert (ended.outcome, ended.error) == (Outcome.CRASHED, UNENFORCEABLE_COST_REASON)
        assert runner_events(lines) == ["stream_opened", *KILLED]
        kill_at = next(index for index, line in enumerate(lines) if getattr(line, "event", None) == "interrupt_sent")
        assert sum(isinstance(line, HarnessLine) and '"gen_end"' in line.line for line in lines[:kill_at]) == 1
        assert not any(isinstance(line, HarnessLine) and '"turn_end"' in line.line for line in lines)

    async def test_the_kind_is_config_and_it_is_not_retried(
        self, env: LocalEnvironment, fake_dir: Path, instant_backoff: list[float]
    ) -> None:
        install_fake(fake_dir, "unpriced_generations")
        lines: list[HarnessLine | RunnerLine] = []
        runner = runner_for(ExemptHarness(), env, fake_dir, lines=lines, limits=RunLimits(max_usd=1.0))
        await runner.open()
        attempted = await runner.run_turn(spec_for(env, fake_dir))
        assert runner_events(lines).count("attempt_started") == 1
        assert instant_backoff == []
        assert runner.monitor.unenforceable
        assert attempted.error_kind is ErrorCategory.AGENT_CONFIG_ERROR

    @SIGINT_HANDLER
    async def test_an_error_the_killed_child_writes_does_not_make_the_kill_retryable(
        self, env: LocalEnvironment, fake_dir: Path, instant_backoff: list[float]
    ) -> None:
        """The interrupt makes the child write an agent_crash; the kind stays agent_config_error, so no retry."""
        _, lines, ended = await drive(
            ExemptHarness(),
            env,
            fake_dir,
            "unpriced_then_error_on_interrupt",
            budgets=HANDLER_BUDGETS,
            limits=RunLimits(max_usd=1.0),
        )
        assert (ended.outcome, ended.error) == (Outcome.CRASHED, UNENFORCEABLE_COST_REASON)
        assert any(isinstance(line, HarnessLine) and '"error"' in line.line for line in lines)
        assert runner_events(lines).count("attempt_started") == 1

    @SIGINT_HANDLER
    async def test_a_cost_the_killed_child_writes_does_not_undo_the_kill(
        self, env: LocalEnvironment, fake_dir: Path, instant_backoff: list[float]
    ) -> None:
        """The interrupt makes the child price its spend; the kill on the cap still records the config crash."""
        runner, lines, ended = await drive(
            ExemptHarness(),
            env,
            fake_dir,
            "unpriced_then_priced_on_interrupt",
            budgets=HANDLER_BUDGETS,
            limits=RunLimits(max_usd=1.0),
        )
        assert (ended.outcome, ended.error) == (Outcome.CRASHED, UNENFORCEABLE_COST_REASON)
        assert runner_events(lines).count("attempt_started") == 1
        assert instant_backoff == []
        assert runner.monitor.unenforceable is True

    @SIGINT_HANDLER
    async def test_a_cap_that_rises_during_another_kill_keeps_that_kill_s_outcome(
        self, env: LocalEnvironment, fake_dir: Path
    ) -> None:
        """The deadline kills first; the child's unpriced then priced spend on the interrupt keeps ``TIMEOUT``."""
        _, lines, ended = await drive(
            ExemptHarness(),
            env,
            fake_dir,
            "priced_after_unpriced_on_interrupt",
            budgets=RunnerBudgets(0.5, 10.0, 0.5),
            limits=RunLimits(max_usd=1.0),
        )
        written = [line.line for line in lines if isinstance(line, HarnessLine) and line.src == "stdout"]
        assert any('"gen_end"' in text for text in written), "the interrupt handler wrote the unpriced generation"
        assert any('"usd": 0.01' in text for text in written), "the interrupt handler wrote the priced result"
        assert ended.outcome is Outcome.TIMEOUT

    async def test_no_stop_requested_line_is_written(self, env: LocalEnvironment, fake_dir: Path) -> None:
        """An unenforceable cap latched no stop, so the kill writes no `stop_requested`."""
        _, lines, ended = await drive(
            ExemptHarness(), env, fake_dir, "unpriced_generations", limits=RunLimits(max_usd=1.0)
        )
        assert ended.outcome is Outcome.CRASHED
        assert "stop_requested" not in runner_events(lines)
        assert "budget_latched" not in runner_events(lines)

    @SIGINT_HANDLER
    async def test_lines_after_the_kill_latch_no_stop(self, env: LocalEnvironment, fake_dir: Path) -> None:
        """Tool calls the killed child writes past `max_tool_calls` still latch nothing (arch#turn-runner)."""
        _, lines, ended = await drive(
            ExemptHarness(),
            env,
            fake_dir,
            "unpriced_then_tools_on_interrupt",
            budgets=HANDLER_BUDGETS,
            limits=RunLimits(max_usd=1.0, max_tool_calls=1),
        )
        assert sum(isinstance(line, HarnessLine) and '"tool_end"' in line.line for line in lines) == 3
        assert ended.outcome is Outcome.CRASHED
        assert not {"stop_requested", "budget_latched"} & set(runner_events(lines))

    async def test_the_retry_reads_the_kind_the_attempt_recorded(
        self, env: LocalEnvironment, fake_dir: Path, monkeypatch: pytest.MonkeyPatch, instant_backoff: list[float]
    ) -> None:
        """A cost-reporting harness that crashes unpriced records agent_crash; `end_attempt` then sets
        `unenforceable`, and the retry must still read agent_crash, not agent_config_error."""
        recorded: list[AgentErrorCategory | None] = []
        retried: list[AgentErrorCategory] = []
        attempt_of = TurnRunner._attempt
        decide = runner_module.decide_retry

        async def spy_attempt(self: TurnRunner, *args: Any, **kwargs: Any) -> AttemptResult:
            attempted = await attempt_of(self, *args, **kwargs)
            recorded.append(attempted.error_kind)
            return attempted

        def spy_decide(kind: AgentErrorCategory, **kwargs: Any) -> RetryDecision:
            retried.append(kind)
            return decide(kind, **kwargs)

        monkeypatch.setattr(TurnRunner, "_attempt", spy_attempt)
        monkeypatch.setattr(runner_module, "decide_retry", spy_decide)
        _, lines, ended = await drive(
            _ReportingHarness(), env, fake_dir, "unpriced_crash", limits=RunLimits(max_usd=1.0)
        )
        assert recorded == [ErrorCategory.AGENT_CRASH, ErrorCategory.AGENT_CONFIG_ERROR]
        assert retried == recorded
        assert runner_events(lines).count("attempt_started") == 2
        assert (ended.outcome, ended.error) == (Outcome.CRASHED, UNENFORCEABLE_COST_REASON)


class TestWhatTheRunnerRecords:
    async def test_the_recorder_log_becomes_recorder_lines_with_the_shim_s_own_stamp(
        self, env: LocalEnvironment, fake_dir: Path
    ) -> None:
        path = f"{env.scratch_root}/record_cli.jsonl"
        entries = '{"recorded_at": "2026-03-03T08:00:00.500Z", "tool": "uip", "argv": ["uip"]}\nnot json\n'
        await env.exec(["sh", "-c", f"printf '%s' '{entries}' > {path}"])
        install_fake(fake_dir, "clean")
        lines: list[HarnessLine | RunnerLine] = []
        runner = runner_for(
            FakeHarness(), env, fake_dir, lines=lines, budgets=KILL_BUDGETS, recorder=RecorderLog(env, path)
        )
        await runner.open()
        await runner.run_turn(spec_for(env, fake_dir))
        recorded = [line for line in lines if isinstance(line, HarnessLine) and line.src == "recorder"]
        assert sources(lines)[-2:] == ["recorder", "recorder"], "the ingest follows the turn it belongs to"
        assert [line.line for line in recorded] == [entries.splitlines()[0], "not json"]
        assert recorded[0].recorded_at is not None
        assert recorded[1].recorded_at is None
        assert recorded[0].recorded_at.tzinfo is None, "the shim's own stamp is naive UTC like t (arch#values-records)"
        assert elapsed_ms(recorded[0].recorded_at, recorded[0].t) > 0, "the two stamps of one line must compare"

    async def test_a_recorder_line_nested_past_the_parsers_depth_is_kept_and_the_turn_ends(
        self, env: LocalEnvironment, fake_dir: Path
    ) -> None:
        """The agent can write the log, so a line that `json.loads` cannot parse must not crash the turn."""
        path = f"{env.scratch_root}/record_cli.jsonl"
        deep = "[" * 100_000
        text = '{"tool": "uip", "argv": ["uip"]}\n' + deep + "\n"
        await asyncio.to_thread(Path(path).write_text, text, encoding="utf-8")
        install_fake(fake_dir, "clean")
        lines: list[HarnessLine | RunnerLine] = []
        runner = runner_for(
            FakeHarness(), env, fake_dir, lines=lines, budgets=KILL_BUDGETS, recorder=RecorderLog(env, path)
        )
        await runner.open()
        attempted = await runner.run_turn(spec_for(env, fake_dir))
        assert attempted.line.outcome is Outcome.COMPLETED
        recorded = [line for line in lines if isinstance(line, HarnessLine) and line.src == "recorder"]
        assert [line.line for line in recorded] == ['{"tool": "uip", "argv": ["uip"]}', deep]
        assert recorded[1].recorded_at is None

    @pytest.mark.parametrize("stamp", ["9999-12-31T23:59:59-23:59", "0001-01-01T00:00:00+23:59"])
    async def test_a_recorder_stamp_past_the_date_range_in_utc_is_kept_and_the_turn_ends(
        self, env: LocalEnvironment, fake_dir: Path, stamp: str
    ) -> None:
        """The agent can write the log, so a stamp that UTC cannot hold must not crash the turn."""
        path = f"{env.scratch_root}/record_cli.jsonl"
        forged = f'{{"tool": "uip", "argv": ["uip"], "recorded_at": "{stamp}"}}'
        text = '{"tool": "uip", "argv": ["uip"]}\n' + forged + "\n"
        await asyncio.to_thread(Path(path).write_text, text, encoding="utf-8")
        install_fake(fake_dir, "clean")
        lines: list[HarnessLine | RunnerLine] = []
        runner = runner_for(
            FakeHarness(), env, fake_dir, lines=lines, budgets=KILL_BUDGETS, recorder=RecorderLog(env, path)
        )
        await runner.open()
        attempted = await runner.run_turn(spec_for(env, fake_dir))
        assert attempted.line.outcome is Outcome.COMPLETED
        recorded = [line for line in lines if isinstance(line, HarnessLine) and line.src == "recorder"]
        assert [line.line for line in recorded] == ['{"tool": "uip", "argv": ["uip"]}', forged]
        assert recorded[1].recorded_at is None

    async def test_a_recorder_log_that_cannot_be_read_marks_the_evidence_unusable(
        self, env: LocalEnvironment, fake_dir: Path
    ) -> None:
        log = RecorderLog(env, f"{env.scratch_root}/record_cli.jsonl")

        async def broken_read(target: str) -> bytes:
            raise OSError("the log is gone")

        env.read = broken_read  # type: ignore[method-assign]
        install_fake(fake_dir, "clean")
        lines: list[HarnessLine | RunnerLine] = []
        runner = runner_for(FakeHarness(), env, fake_dir, lines=lines, budgets=KILL_BUDGETS, recorder=log)
        await runner.open()
        attempted = await runner.run_turn(spec_for(env, fake_dir))
        assert attempted.line.outcome is Outcome.COMPLETED
        (marker,) = [line.line for line in lines if isinstance(line, HarnessLine) and line.src == "recorder"]
        assert unreadable_reason([marker]) == "OSError: the log is gone"
        assert parse_entries([marker]) == ([], 0)

    async def test_a_later_read_that_covers_the_lost_lines_writes_one_recovery_line(
        self, env: LocalEnvironment, fake_dir: Path
    ) -> None:
        """The failed read did not move the offset, so the next read returns the lost lines."""
        path = f"{env.scratch_root}/record_cli.jsonl"
        await env.exec(["sh", "-c", f'printf \'%s\\n\' \'{{"tool": "uip", "argv": ["uip"]}}\' > {path}'])
        log = RecorderLog(env, path)
        real_read = env.read
        failures = iter([OSError("a docker exec failed")])

        async def flaky_read(target: str) -> bytes:
            if (failure := next(failures, None)) is not None:
                raise failure
            return await real_read(target)

        env.read = flaky_read  # type: ignore[method-assign]
        install_fake(fake_dir, "clean")
        lines: list[HarnessLine | RunnerLine] = []
        runner = runner_for(FakeHarness(), env, fake_dir, lines=lines, budgets=KILL_BUDGETS, recorder=log)
        await runner.open()
        await runner.run_turn(spec_for(env, fake_dir))
        await runner.run_turn(spec_for(env, fake_dir))
        recorded = [line.line for line in lines if isinstance(line, HarnessLine) and line.src == "recorder"]
        assert len(recorded) == 3
        assert unreadable_reason(recorded[:1]) == "OSError: a docker exec failed"
        assert unreadable_reason(recorded) is None
        assert [argv for argv, _ in parse_entries(recorded)[0]] == [["uip"]]

    async def test_a_reducer_that_refuses_the_turn_is_a_crash_with_no_outcome(
        self, env: LocalEnvironment, fake_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The only producer of ``AttemptResult.closed is None``.

        The reducer closes the attempt on every raise, so the runner cannot re-ask: it records
        the refusal as the turn's own failure and writes the one `attempt_ended` line it owes.
        """

        def refuse(self: TurnReducer, status: str, **fields: object) -> None:
            raise ReducerError("the arithmetic does not hold")

        install_fake(fake_dir, "clean")
        lines: list[HarnessLine | RunnerLine] = []
        runner = runner_for(FakeHarness(), env, fake_dir, lines=lines, budgets=KILL_BUDGETS, retries=False)
        await runner.open()
        monkeypatch.setattr(TurnReducer, "end_turn", refuse)
        attempted = await runner.run_turn(spec_for(env, fake_dir))
        assert attempted.closed is None
        assert attempted.line.outcome is Outcome.CRASHED
        assert attempted.line.error == "the reducer refused the turn: the arithmetic does not hold"
        assert runner_events(lines) == ["stream_opened", *RAN]

    async def test_a_finish_that_raises_crashes_the_turn_it_could_not_close(
        self, env: LocalEnvironment, fake_dir: Path
    ) -> None:
        """A failed terminal decode is a failed turn, not a plausible completed one (arch#turn-runner).

        `_apply_finish` already records the failure through `_fail`; the verdict is what has to
        READ it, and it did not — it was computed before the finish facts were folded, so the
        reducer closed on the status the stream had before the harness said it could not close.
        """
        install_fake(fake_dir, "clean")
        lines: list[HarnessLine | RunnerLine] = []
        runner = runner_for(RefusingFinishHarness(), env, fake_dir, lines=lines, budgets=KILL_BUDGETS, retries=False)
        await runner.open()
        attempted = await runner.run_turn(spec_for(env, fake_dir))
        assert attempted.line.outcome is Outcome.CRASHED
        assert attempted.line.error == f"the harness could not close the turn: {FINISH_REFUSAL}"
        assert attempted.closed is not None
        assert attempted.closed.entry.outcome is Outcome.CRASHED

    async def test_a_finish_that_decodes_a_failure_crashes_the_turn(
        self, env: LocalEnvironment, fake_dir: Path
    ) -> None:
        """A `HarnessError` the terminal facts carry outranks the status the stream had."""
        install_fake(fake_dir, "clean")
        lines: list[HarnessLine | RunnerLine] = []
        runner = runner_for(ErroringFinishHarness(), env, fake_dir, lines=lines, budgets=KILL_BUDGETS, retries=False)
        await runner.open()
        attempted = await runner.run_turn(spec_for(env, fake_dir))
        assert attempted.line.outcome is Outcome.CRASHED
        assert attempted.line.error == FINISH_REFUSAL
        assert attempted.error_kind is ErrorCategory.AGENT_INVALID_OUTPUT


class _ReportingHarness(FakeHarness):
    """A fake whose contract trusts the harness's own cost, as Claude Code's does."""

    contract = fake_contract().model_copy(update={"reports_cost": True})


class TestTheCostTagSeam:
    """`reports_cost=` overrides the contract, and every attempt carries its own tag."""

    @staticmethod
    async def _cost_of(
        harness: FakeHarness,
        env: LocalEnvironment,
        fake_dir: Path,
        *,
        trust: bool,
        model: str = "claude-haiku-4-5",
    ) -> tuple[str, bool]:
        install_fake(fake_dir, "reported_cost")
        runner = TurnRunner(
            harness,
            env,
            requested=Requested(model=model),
            contract=type(harness).contract,
            limits=RunLimits(max_usd=1000.0),
            armed=(),
            stream=[].append,
            budgets=KILL_BUDGETS,
            path_prepend=(str(fake_dir),),
            trust_reported_cost=trust,
        )
        await runner.open()
        await runner.run_turn(spec_for(env, fake_dir))
        entry = views.turn_entries(runner.reducer.snapshot())[-1]
        assert entry.cost is not None
        return entry.cost.source, runner.monitor.unenforceable

    async def test_the_contract_decides_when_nothing_overrides_it(self, env: LocalEnvironment, fake_dir: Path) -> None:
        assert await self._cost_of(_ReportingHarness(), env, fake_dir, trust=True) == ("native", False)

    async def test_a_gateway_override_reaches_the_reducer_and_the_monitor(
        self, env: LocalEnvironment, fake_dir: Path
    ) -> None:
        """The reducer prices by the card, and the monitor still enforces `max_usd` from it."""
        assert await self._cost_of(_ReportingHarness(), env, fake_dir, trust=False) == ("rate_card", False)

    async def test_a_harness_that_reports_cost_without_promising_it_is_still_believed(
        self, env: LocalEnvironment, fake_dir: Path
    ) -> None:
        """Pi and OpenCode report a cost on some turns and so declare ``reports_cost=False``; that
        flag is about enforcing ``max_usd``, not about trusting the number they do report."""
        assert await self._cost_of(FakeHarness(), env, fake_dir, trust=True) == ("native", False)

    async def test_the_override_makes_the_monitor_demand_a_priceable_turn(
        self, env: LocalEnvironment, fake_dir: Path
    ) -> None:
        """Off the card, a trusted report would satisfy `max_usd`; a gateway's guess cannot."""
        trusted = await self._cost_of(_ReportingHarness(), env, fake_dir, trust=True, model="nowhere/x")
        assert trusted == ("native", False)
        gateway = await self._cost_of(_ReportingHarness(), env, fake_dir, trust=False, model="nowhere/x")
        assert gateway[1] is True

    async def test_a_task_deadline_cuts_a_turn_through_the_runners_own_kill(
        self, env: LocalEnvironment, fake_dir: Path
    ) -> None:
        install_fake(fake_dir, "hang")
        lines: list[HarnessLine | RunnerLine] = []
        runner = TurnRunner(
            FakeHarness(),
            env,
            requested=Requested(),
            contract=FakeHarness.contract,
            limits=None,
            armed=(),
            stream=lines.append,
            budgets=RunnerBudgets(turn_timeout_s=300, interrupt_seconds=0.5, reap_seconds=0.5),
            path_prepend=(str(fake_dir),),
            task_timeout_s=0.5,
        )
        await runner.open()
        attempted = await runner.run_turn(spec_for(env, fake_dir))
        assert attempted.line.outcome is Outcome.TIMEOUT
        assert "interrupt_sent" in runner_events(lines)

    async def test_a_retry_re_renders_the_tag_with_its_own_attempt(
        self, env: LocalEnvironment, fake_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        TestTheRetryLifecycle._instant_retries(monkeypatch, limit=2)
        TagEchoingHarness.specs.clear()
        harness = TagEchoingHarness()
        tag = CostTag(
            run_id="r1", key=ReplicateKey(variant_id="v", task_id="t", replicate=0), nonce="n", turn=1, attempt=1
        )
        spec = dataclasses.replace(spec_for(env, fake_dir), cost_tag=tag)
        await drive(harness, env, fake_dir, "crash_then_clean", spec=spec)
        assert [(one.attempt, one.cost_tag.attempt if one.cost_tag else None) for one in harness.specs] == [
            (1, 1),
            (2, 2),
        ]
        assert [one.cost_tag.header()[1] for one in harness.specs if one.cost_tag] == [
            "run=r1;key=v/t/0;nonce=n;turn=1;attempt=1",
            "run=r1;key=v/t/0;nonce=n;turn=1;attempt=2",
        ]
        spawned = read_audit(fake_dir).env["ANTHROPIC_CUSTOM_HEADERS"]
        assert spawned == "x-ce-cost: run=r1;key=v/t/0;nonce=n;turn=1;attempt=2", (
            "the child of attempt 2 got its own tag"
        )

    async def test_a_spec_without_a_tag_stays_without_one(self, env: LocalEnvironment, fake_dir: Path) -> None:
        TagEchoingHarness.specs.clear()
        harness = TagEchoingHarness()
        await drive(harness, env, fake_dir, "clean")
        assert [(one.attempt, one.cost_tag) for one in harness.specs] == [(1, None)]


async def test_the_runner_records_the_contract_it_was_given(env: LocalEnvironment, fake_dir: Path) -> None:
    """The fold and the record read the contract the runner was given, not the class constant."""
    given = fake_contract(stall_seconds=None, credential_variables=("FAKE_PRIMARY_KEY",))
    install_fake(fake_dir, "clean")
    lines: list[HarnessLine | RunnerLine] = []
    runner = runner_for(FakeHarness(), env, fake_dir, lines=lines, contract=given)

    _, trajectory = await runner.single(spec_for(env, fake_dir))

    recorded = extension_of(trajectory.extra, TrajectoryExtension)
    assert recorded is not None
    assert recorded.harness.contract == given != FakeHarness.contract
    assert runner.contract is given


async def test_the_watchdog_reads_the_contract_it_was_given(env: LocalEnvironment, fake_dir: Path) -> None:
    """The given contract arms no watchdog, so a quiet generation runs to the deadline; the class's stalls it."""
    install_fake(fake_dir, "stall_in_generation")
    lines: list[HarnessLine | RunnerLine] = []
    given = fake_contract(stall_seconds=None)
    runner = runner_for(FakeHarness(), env, fake_dir, lines=lines, budgets=RunnerBudgets(1.5, 0.5, 0.5), contract=given)
    await runner.open()

    attempted = await runner.run_turn(spec_for(env, fake_dir))

    assert attempted.line.outcome is Outcome.TIMEOUT
    assert "stall_detected" not in runner_events(lines)


async def test_the_stream_header_names_the_sdk_of_the_contract_it_was_given(
    env: LocalEnvironment, fake_dir: Path
) -> None:
    """The header's SDK and its raw kind both come from the given contract, so the two agree."""
    given = fake_contract(sdk_package="pydantic")
    lines: list[HarnessLine | RunnerLine] = []
    runner = runner_for(FakeHarness(), env, fake_dir, lines=lines, contract=given)

    await runner.open()

    (opened,) = [line for line in lines if isinstance(line, StreamOpened)]
    assert (opened.raw_kind, opened.sdk_package) == ("sdk_message", "pydantic")
