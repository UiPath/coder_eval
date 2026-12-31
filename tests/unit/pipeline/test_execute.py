"""`execute()` over the fake CLI kind and a local environment: the records and the phase order.

The fake child is a generated script (`tests/unit/harness/fake_harness.py`), so every scenario is
the pipeline's own composition — build, probe, turns, reap, sweep, the fold, then `post_run` as
its caller runs it after the grade — with no real CLI and no model call.
"""

from __future__ import annotations

import asyncio
import dataclasses
import errno
import logging
import os
from collections.abc import Callable, Mapping
from functools import partial
from pathlib import Path, PurePosixPath
from typing import Any, cast

import pytest

from coder_eval.env.build import WorkspaceBuild
from coder_eval.env.local import LocalEnvironment
from coder_eval.env.protocol import BuildError, EnvError, Environment, HandOverError, SweepReport
from coder_eval.env.steps import ImageVersionsStep
from coder_eval.env.workspace import post_run_step, require_contract, require_task
from coder_eval.harness import attempt as attempt_module
from coder_eval.harness.attempt import AttemptResult
from coder_eval.harness.launch import LaunchSpec
from coder_eval.harness.runner import TurnRunner
from coder_eval.kernel.errors import JudgeInfrastructureError
from coder_eval.kernel.retry import RetryDecision, decide_retry
from coder_eval.kernel.timing import utc_now
from coder_eval.pipeline import execute as execute_module
from coder_eval.pipeline import execute_records
from coder_eval.pipeline import run as run_module
from coder_eval.pipeline.admit import admit
from coder_eval.pipeline.execute import (
    REQUESTED_STOPS,
    ExecutedReplicate,
    _ended_by,
    _log_start,
    execute,
    finalize,
    graded_and_finalized,
)
from coder_eval.pipeline.grade import dialog_grader
from coder_eval.pipeline.host_versions import git_short_head
from coder_eval.pipeline.options import EXECUTE_AND_GRADE, RunOptions
from coder_eval.pipeline.redact import Redactor
from coder_eval.pipeline.run import run
from coder_eval.pipeline.run_layout import EXECUTION_JSON, ROWS_JSONL, STREAM_JSONL, TRAJECTORY_JSON
from coder_eval.pipeline.run_store import RunStore
from coder_eval.pipeline.session import Session
from coder_eval.pipeline.store_status import Executed
from coder_eval.schema.inputs.enums import PreservationMode
from coder_eval.schema.inputs.routing import LiteLLMRoute
from coder_eval.schema.records.atif import Trajectory
from coder_eval.schema.records.common import AgentErrorCategory, ErrorCategory, FailureBoundary, Outcome
from coder_eval.schema.records.execution import ExecutionError
from coder_eval.schema.records.extension import TrajectoryExtension, extension_of
from coder_eval.schema.records.grade import Grade
from coder_eval.schema.records.plan import Plan, Routes, StagedPlugins, TaskPlan
from coder_eval.schema.records.stream import (
    AttemptEnded,
    AttemptStarted,
    HarnessLine,
    PhaseEnded,
    PhaseStarted,
    RunnerLine,
    parse_stream_line,
)
from coder_eval.schema.records.views import turn_entries
from coder_eval.schema.settings import HarnessSettings, Settings
from tests import factories
from tests.unit.harness.conftest import install_fake
from tests.unit.harness.fake_harness import FAKE_KIND, RESOLVED_HOME_FILE, RESOLVED_MODEL, FakeHarness, ResolvingHarness
from tests.unit.harness.fake_simulator import ScriptedGrader, ScriptedUserSimulator
from tests.unit.pipeline.conftest import (
    FAKE_CRITERIA,
    KEY_A,
    PROOF_IS_THERE,
    SIMULATION,
    WRITE_PROOF,
    compile_fake,
    fake_environ,
    fake_task,
)
from tests.unit.pipeline.test_host_versions import git_checkout


pytestmark = pytest.mark.usefixtures("fake_kind")


@pytest.fixture
def distinct_backoff(instant_backoff: list[float], monkeypatch: pytest.MonkeyPatch) -> None:
    """Retry ``n`` of a turn waits ``0.001 * n`` seconds, so a record shows which wait it kept."""

    def scripted(
        kind: AgentErrorCategory,
        *,
        tool_calls: int,
        retries_made: int,
        jitter_fraction: float,
        cap: int | None = None,
    ) -> RetryDecision:
        decision = decide_retry(
            kind, tool_calls=tool_calls, retries_made=retries_made, jitter_fraction=jitter_fraction, cap=cap
        )
        if decision.delay_s is None:
            return decision
        return dataclasses.replace(decision, delay_s=0.001 * (retries_made + 1))

    monkeypatch.setattr("coder_eval.harness.runner.decide_retry", scripted)


async def _execute(
    tmp_path: Path,
    fake_dir: Path,
    plan: Plan,
    entry: TaskPlan | None = None,
    *,
    post_runs: int = 0,
    harness_settings: Mapping[str, HarnessSettings] | None = None,
    **kwargs: Any,
) -> tuple[RunStore, ExecutedReplicate]:
    """`execute`, then ``post_runs`` calls of ``post_run`` as the caller makes them, then `finalize`."""
    store = RunStore(tmp_path / "run", redactor=Redactor())
    store.write_plan(plan)
    entry = entry or plan.tasks[0]
    executed = await execute(
        entry,
        session=Session.from_environ(
            fake_environ(fake_dir, tmp_path / "home"),
            settings=Settings(),
            host_home=tmp_path / "home",
            harness_settings=harness_settings,
        ),
        store=store,
        **kwargs,
    )
    for _ in range(post_runs):
        await executed.post_run()
    await finalize(executed.env, entry.key, store=store, preservation=entry.preservation, keep=frozenset())
    return store, executed


def _plan(tmp_path: Path, **fields: Any) -> Plan:
    return compile_fake([fake_task(tmp_path / "tasks", **fields)])


def _with_limits(plan: Plan, **limits: Any) -> Plan:
    """``plan`` with its one entry's run limits patched past the load-time floors, for a fast case."""
    entry = plan.tasks[0]
    assert entry.task is not None
    base = entry.task.run_limits
    assert base is not None
    task = entry.task.model_copy(update={"run_limits": base.model_copy(update=limits)})
    return plan.model_copy(update={"tasks": [entry.model_copy(update={"task": task})]})


def _stream(store: RunStore, entry: TaskPlan) -> list[HarnessLine | RunnerLine]:
    return [parse_stream_line(line) for line in store.stream_path(entry.key).read_text(encoding="utf-8").splitlines()]


def _runner_events(store: RunStore, entry: TaskPlan) -> list[str]:
    """The runner's own lines in order, a phase line named with its phase."""
    parsed = _stream(store, entry)
    return [
        f"{line.event}:{line.phase}" if isinstance(line, PhaseStarted | PhaseEnded) else line.event
        for line in parsed
        if not isinstance(line, HarnessLine)
    ]


class TestACleanReplicate:
    async def test_it_writes_the_three_records_and_the_row(self, tmp_path: Path, fake_dir: Path) -> None:
        install_fake(fake_dir, "clean")
        plan = _plan(tmp_path)
        store, executed = await _execute(tmp_path, fake_dir, plan)
        entry = plan.tasks[0]
        assert executed.execution.outcome is Outcome.COMPLETED
        assert {path.name for path in store.replicate_dir(entry.key).iterdir()} >= {
            STREAM_JSONL,
            TRAJECTORY_JSON,
            EXECUTION_JSON,
        }
        assert (store.run_dir / ROWS_JSONL).exists()
        assert isinstance(store.status(entry.key), Executed)

    async def test_a_harness_that_counts_model_turns_records_the_count(self, tmp_path: Path, fake_dir: Path) -> None:
        install_fake(fake_dir, "clean")
        _, executed = await _execute(tmp_path, fake_dir, _plan(tmp_path))
        assert isinstance(executed.execution.model_turns, int)

    async def test_a_harness_that_does_not_count_model_turns_records_none(self, tmp_path: Path, fake_dir: Path) -> None:
        """R04: the monitor's zero is no measurement for a stream with no per-response turn."""
        install_fake(fake_dir, "clean")
        plan = _plan(tmp_path)
        entry = plan.tasks[0]
        assert entry.harness.contract is not None
        contract = entry.harness.contract.model_copy(update={"cooperative_stop": False})
        entry = entry.model_copy(update={"harness": entry.harness.model_copy(update={"contract": contract})})
        _, executed = await _execute(tmp_path, fake_dir, plan.model_copy(update={"tasks": [entry]}))
        assert executed.execution.model_turns is None

    async def test_pre_run_and_post_run_are_recorded(self, tmp_path: Path, fake_dir: Path) -> None:
        install_fake(fake_dir, "clean")
        plan = _plan(tmp_path, post_run=[{"command": PROOF_IS_THERE}])
        store, executed = await _execute(tmp_path, fake_dir, plan, post_runs=1)
        stored = store.load(plan.tasks[0].key).executed()
        assert [(result.command, result.exit_code) for result in stored.pre_run] == [(WRITE_PROOF, 0)]
        assert [(result.command, result.exit_code) for result in stored.post_run] == [(PROOF_IS_THERE, 0)]
        assert stored.timing.setup_ms is not None
        assert stored.timing.teardown_ms is not None
        assert executed.execution.post_run == []

    async def test_execute_leaves_post_run_to_its_caller(self, tmp_path: Path, fake_dir: Path) -> None:
        install_fake(fake_dir, "clean")
        plan = _plan(tmp_path, post_run=[{"command": PROOF_IS_THERE}])
        key = plan.tasks[0].key
        store = RunStore(tmp_path / "run", redactor=Redactor())
        store.write_plan(plan)
        executed = await execute(
            plan.tasks[0],
            session=Session.from_environ(
                fake_environ(fake_dir, tmp_path / "home"), settings=Settings(), host_home=tmp_path / "home"
            ),
            store=store,
        )
        try:
            assert store.load(key).executed().post_run == []
            await executed.post_run()
            assert [(r.command, r.exit_code) for r in store.load(key).executed().post_run] == [(PROOF_IS_THERE, 0)]
        finally:
            await finalize(executed.env, key, store=store, preservation=plan.tasks[0].preservation, keep=frozenset())

    async def test_post_run_runs_once(self, tmp_path: Path, fake_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        ran: list[str] = []
        real_exec = LocalEnvironment.exec

        async def executed(self: LocalEnvironment, cmd: Any, **kwargs: Any) -> Any:
            if cmd == PROOF_IS_THERE:
                ran.append(cmd)
            return await real_exec(self, cmd, **kwargs)

        monkeypatch.setattr(LocalEnvironment, "exec", executed)
        install_fake(fake_dir, "clean")
        await _execute(tmp_path, fake_dir, _plan(tmp_path, post_run=[{"command": PROOF_IS_THERE}]), post_runs=2)
        assert ran == [PROOF_IS_THERE]

    async def test_no_post_run_writes_nothing_more(
        self, tmp_path: Path, fake_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        writes: list[object] = []
        real_write = RunStore.write_execution

        def counted(self: RunStore, key: Any, record: Any) -> None:
            writes.append(key)
            real_write(self, key, record)

        monkeypatch.setattr(RunStore, "write_execution", counted)
        install_fake(fake_dir, "clean")
        plan = _plan(tmp_path)
        store, _ = await _execute(tmp_path, fake_dir, plan, post_runs=1)
        assert "phase_started:post_run" not in _runner_events(store, plan.tasks[0])
        assert len(writes) == 1
        assert store.load(plan.tasks[0].key).executed().timing.teardown_ms is None

    async def test_post_run_is_skipped_when_the_material_cannot_be_removed(
        self, tmp_path: Path, fake_dir: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        ran: list[str] = []
        real_exec = LocalEnvironment.exec

        async def executed(self: LocalEnvironment, cmd: Any, **kwargs: Any) -> Any:
            if cmd == PROOF_IS_THERE:
                ran.append(cmd)
            return await real_exec(self, cmd, **kwargs)

        async def stuck(_self: LocalEnvironment, path: str) -> None:
            raise EnvError(f"{path} is still there")

        monkeypatch.setattr(LocalEnvironment, "exec", executed)
        monkeypatch.setattr(LocalEnvironment, "remove", stuck)
        install_fake(fake_dir, "clean")
        plan = _plan(tmp_path, post_run=[{"command": PROOF_IS_THERE}])
        with caplog.at_level(logging.ERROR):
            await _execute(tmp_path, fake_dir, plan, post_runs=1)
        assert ran == []
        (error,) = [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR]
        assert error.startswith(
            f"{plan.tasks[0].key}: the grading material could not be removed, so post_run is skipped: "
        )

    async def test_the_phase_lines_run_in_the_documented_order(self, tmp_path: Path, fake_dir: Path) -> None:
        install_fake(fake_dir, "clean")
        plan = _plan(tmp_path, post_run=[{"command": PROOF_IS_THERE}])
        store, _ = await _execute(tmp_path, fake_dir, plan, post_runs=1)
        assert _runner_events(store, plan.tasks[0]) == [
            "stream_opened",
            "phase_started:build",
            "phase_ended:build",
            "phase_started:turns",
            "attempt_started",
            "process_spawned",
            "process_exited",
            "attempt_ended",
            "phase_ended:turns",
            "outcome",
            "phase_started:post_run",
            "phase_ended:post_run",
        ]

    async def test_the_image_versions_land_in_the_versions(
        self, tmp_path: Path, fake_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        async def declared(_self: ImageVersionsStep, _env: Environment, build: WorkspaceBuild) -> None:
            build.image_versions = {"flow-sdk": "6.87.1"}

        monkeypatch.setattr(ImageVersionsStep, "apply", declared)
        install_fake(fake_dir, "clean")
        _, executed = await _execute(tmp_path, fake_dir, _plan(tmp_path))
        assert executed.execution.environment.versions.image_versions == {"flow-sdk": "6.87.1"}

    async def test_the_identity_carries_the_row_and_no_nonce_off_a_gateway(
        self, tmp_path: Path, fake_dir: Path
    ) -> None:
        install_fake(fake_dir, "clean")
        _, executed = await _execute(tmp_path, fake_dir, _plan(tmp_path))
        identity = executed.execution.identity
        assert (identity.run_id, identity.execution_nonce) == ("2026-03-05_10-00-00", None)
        assert executed.execution.environment.versions.harness_cli == "1.2.3"
        assert executed.execution.environment.kind == "local"

    async def test_the_versions_hold_the_host_and_the_harness_packages(
        self, tmp_path: Path, fake_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(execute_records, "harness_packages", lambda _harness: {"fake-plugin": "9.9"})
        monkeypatch.setattr(execute_records, "judge_packages", lambda _task: {"judge-sdk": "1.0"})
        install_fake(fake_dir, "clean")
        _, executed = await _execute(tmp_path, fake_dir, _plan(tmp_path))
        packages = executed.execution.environment.versions.packages
        assert (packages["fake-plugin"], packages["judge-sdk"]) == ("9.9", "1.0")
        assert "pydantic" in packages

    async def test_the_versions_hold_the_commit_of_the_first_staged_plugin(
        self, tmp_path: Path, fake_dir: Path
    ) -> None:
        checkout = git_checkout(tmp_path / "skills")
        (checkout / "plugin").mkdir()
        plan = _plan(tmp_path)
        staged = StagedPlugins(sources=[str(checkout / "plugin")])
        entry = plan.tasks[0].model_copy(update={"staged_plugins": staged})
        install_fake(fake_dir, "clean")
        _, executed = await _execute(tmp_path, fake_dir, plan.model_copy(update={"tasks": [entry]}))
        commit = executed.execution.environment.versions.skills_git_commit
        assert commit is not None
        assert commit == git_short_head(checkout)


class TestTheBuild:
    async def test_a_failing_pre_run_with_fail_on_error_is_a_build_failure(
        self, tmp_path: Path, fake_dir: Path
    ) -> None:
        install_fake(fake_dir, "clean")
        plan = _plan(tmp_path, pre_run=[{"command": "exit 7", "fail_on_error": True}])
        store, executed = await _execute(tmp_path, fake_dir, plan)
        entry = plan.tasks[0]
        assert executed.execution.outcome is Outcome.BUILD_FAILED
        assert [(result.command, result.exit_code) for result in executed.execution.pre_run] == [("exit 7", 7)]
        assert (executed.build, executed.trajectory) == (None, None)
        assert not (store.replicate_dir(entry.key) / TRAJECTORY_JSON).exists()
        assert isinstance(store.status(entry.key), Executed)

    async def test_a_failing_pre_run_without_fail_on_error_still_runs_the_agent(
        self, tmp_path: Path, fake_dir: Path
    ) -> None:
        install_fake(fake_dir, "clean")
        plan = _plan(tmp_path, pre_run=[{"command": "exit 7", "fail_on_error": False}])
        _, executed = await _execute(tmp_path, fake_dir, plan)
        assert executed.execution.outcome is Outcome.COMPLETED

    async def test_a_version_outside_the_contract_range_is_a_build_failure_naming_both(
        self, tmp_path: Path, fake_dir: Path, fake_kind: Callable[[str], None]
    ) -> None:
        fake_kind("VersionedHarness")
        install_fake(fake_dir, "clean")
        _, executed = await _execute(tmp_path, fake_dir, _plan(tmp_path))
        assert executed.execution.outcome is Outcome.BUILD_FAILED
        assert executed.execution.error is not None
        assert "'1.2.3'" in executed.execution.error.message
        assert "2.0.0" in executed.execution.error.message
        assert executed.execution.environment.versions.harness_cli == "1.2.3"
        assert _error(executed).boundary is FailureBoundary.SANDBOX

    async def test_a_failing_pre_run_is_the_task(self, tmp_path: Path, fake_dir: Path) -> None:
        """The task's own command failed: the `BuildError`'s boundary reaches the record."""
        install_fake(fake_dir, "clean")
        plan = _plan(tmp_path, pre_run=[{"command": "exit 7", "fail_on_error": True}])
        _, executed = await _execute(tmp_path, fake_dir, plan)
        error = _error(executed)
        assert (executed.execution.outcome, error.boundary) == (Outcome.BUILD_FAILED, FailureBoundary.TASK)
        assert error.category is ErrorCategory.SANDBOX_SETUP_ERROR


class TestTheSkillTrees:
    async def test_the_runs_trees_root_reaches_the_environment(
        self, tmp_path: Path, fake_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The one carrier of the host root is `EnvSpec.skill_trees`."""
        install_fake(fake_dir, "clean")
        seen: list[object] = []
        real = execute_module.environment_for

        def spied(*args: Any, **kwargs: Any) -> Environment:
            seen.append(kwargs.get("skill_trees"))
            return real(*args, **kwargs)

        monkeypatch.setattr(execute_module, "environment_for", spied)
        await _execute(tmp_path, fake_dir, _plan(tmp_path), skill_trees=tmp_path / "trees")
        assert seen == [tmp_path / "trees"]


class TestTheVendorDir:
    async def test_the_harnesss_vendor_dir_reaches_the_environment(
        self, tmp_path: Path, fake_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        install_fake(fake_dir, "clean")
        seen: list[object] = []
        real = execute_module.environment_for

        def spied(*args: Any, **kwargs: Any) -> Environment:
            seen.append(kwargs.get("vendor_dir"))
            return real(*args, **kwargs)

        monkeypatch.setattr(execute_module, "environment_for", spied)
        monkeypatch.setattr(FakeHarness, "vendor_dir", classmethod(lambda cls, environ: tmp_path / "node_modules"))
        await _execute(tmp_path, fake_dir, _plan(tmp_path))
        assert seen == [tmp_path / "node_modules"]


class TestTheRequestedModel:
    async def test_the_harnesss_effective_model_is_recorded(
        self, tmp_path: Path, fake_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Execute records the model `plan` stored and does not ask the harness again with its own settings."""
        install_fake(fake_dir, "clean")

        def pinned(cls: type[FakeHarness], config: object, route: object, harness_settings: object) -> str:
            return "pinned-model"

        def refused(cls: type[FakeHarness], config: object, route: object, harness_settings: object) -> str:
            raise AssertionError("execute asked the harness for the model again")

        monkeypatch.setattr(FakeHarness, "effective_model", classmethod(pinned))
        plan = _plan(tmp_path)
        entry = plan.tasks[0]
        assert entry.effective_model == "pinned-model"
        monkeypatch.setattr(FakeHarness, "effective_model", classmethod(refused))
        mine = HarnessSettings.model_construct()
        _, executed = await _execute(tmp_path, fake_dir, plan, harness_settings={entry.harness.kind: mine})
        assert executed.execution.harness.requested.model == "pinned-model"


def _error(executed: ExecutedReplicate) -> ExecutionError:
    error = executed.execution.error
    assert error is not None
    return error


class TestTheHandOver:
    """The agent owns its files before its first turn."""

    async def test_it_runs_after_the_build_and_before_the_first_turn(
        self, tmp_path: Path, fake_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        order: list[str] = []
        real_stream = LocalEnvironment.exec_stream

        async def handed(_self: LocalEnvironment, build: object) -> None:
            order.append(f"hand_over:{type(build).__name__}")

        async def spawned(self: LocalEnvironment, cmd: Any, **kwargs: Any) -> Any:
            order.append("agent" if kwargs.get("as_agent") else "framework")
            return await real_stream(self, cmd, **kwargs)

        monkeypatch.setattr(LocalEnvironment, "hand_over", handed)
        monkeypatch.setattr(LocalEnvironment, "exec_stream", spawned)
        install_fake(fake_dir, "clean")
        _, executed = await _execute(tmp_path, fake_dir, _plan(tmp_path))
        assert executed.execution.outcome is Outcome.COMPLETED
        assert order.index("hand_over:WorkspaceBuild") < order.index("agent")

    async def test_post_run_does_not_hand_over_again(
        self, tmp_path: Path, fake_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        order: list[str] = []
        real_exec = LocalEnvironment.exec

        async def handed(_self: LocalEnvironment, _build: object) -> None:
            order.append("hand_over")

        async def executed(self: LocalEnvironment, cmd: Any, **kwargs: Any) -> Any:
            if cmd == PROOF_IS_THERE:
                order.append("post_run")
            return await real_exec(self, cmd, **kwargs)

        monkeypatch.setattr(LocalEnvironment, "hand_over", handed)
        monkeypatch.setattr(LocalEnvironment, "exec", executed)
        install_fake(fake_dir, "clean")
        await _execute(tmp_path, fake_dir, _plan(tmp_path, post_run=[{"command": PROOF_IS_THERE}]), post_runs=1)
        assert order == ["hand_over", "post_run"]

    async def test_a_post_run_command_is_swept_after_so_nothing_it_left_runs_during_the_preserve(
        self, tmp_path: Path, fake_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        order: list[str] = []
        reports = iter((SweepReport((11,)), SweepReport((22,)), SweepReport()))
        real_exec = LocalEnvironment.exec
        real_stop = LocalEnvironment.stop

        async def stopped(self: LocalEnvironment) -> None:
            order.append("stop")
            await real_stop(self)

        async def handed(_self: LocalEnvironment, _build: object) -> None:
            order.append("hand_over")

        async def swept(_self: LocalEnvironment) -> SweepReport:
            order.append("sweep")
            return next(reports)

        async def executed(self: LocalEnvironment, cmd: Any, **kwargs: Any) -> Any:
            if cmd == PROOF_IS_THERE:
                order.append("post_run")
            return await real_exec(self, cmd, **kwargs)

        monkeypatch.setattr(LocalEnvironment, "hand_over", handed)
        monkeypatch.setattr(LocalEnvironment, "sweep", swept)
        monkeypatch.setattr(LocalEnvironment, "exec", executed)
        monkeypatch.setattr(LocalEnvironment, "stop", stopped)
        install_fake(fake_dir, "clean")
        plan = _plan(tmp_path, post_run=[{"command": PROOF_IS_THERE}])
        store = RunStore(tmp_path / "run", redactor=Redactor())
        store.write_plan(plan)
        replicate = await execute(
            plan.tasks[0],
            session=Session.from_environ(
                fake_environ(fake_dir, tmp_path / "home"), settings=Settings(), host_home=tmp_path / "home"
            ),
            store=store,
        )
        try:
            assert order == ["hand_over", "sweep"]
            assert replicate.swept == SweepReport((11,))
            await replicate.post_run()
        finally:
            await finalize(
                replicate.env, plan.tasks[0].key, store=store, preservation=plan.tasks[0].preservation, keep=frozenset()
            )
        assert order[: order.index("stop")] == ["hand_over", "sweep", "post_run", "sweep"]

    async def test_no_post_run_sweeps_once(
        self, tmp_path: Path, fake_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        calls: list[str] = []
        real_stop = LocalEnvironment.stop

        async def swept(_self: LocalEnvironment) -> SweepReport:
            calls.append("sweep")
            return SweepReport()

        async def stopped(self: LocalEnvironment) -> None:
            calls.append("stop")
            await real_stop(self)

        monkeypatch.setattr(LocalEnvironment, "sweep", swept)
        monkeypatch.setattr(LocalEnvironment, "stop", stopped)
        install_fake(fake_dir, "clean")
        _, replicate = await _execute(tmp_path, fake_dir, _plan(tmp_path))
        assert calls[: calls.index("stop")] == ["sweep"]
        assert replicate.swept == SweepReport()

    async def test_no_post_run_hands_over_once(
        self, tmp_path: Path, fake_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        handed: list[object] = []

        async def counted(_self: LocalEnvironment, build: object) -> None:
            handed.append(build)

        monkeypatch.setattr(LocalEnvironment, "hand_over", counted)
        install_fake(fake_dir, "clean")
        await _execute(tmp_path, fake_dir, _plan(tmp_path))
        assert len(handed) == 1

    async def test_a_failed_hand_over_is_a_build_failure_on_its_boundary(
        self, tmp_path: Path, fake_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        async def refused(_self: LocalEnvironment, _build: object) -> None:
            raise BuildError("HOME is on a read-only volume")

        monkeypatch.setattr(LocalEnvironment, "hand_over", refused)
        install_fake(fake_dir, "clean")
        _, executed = await _execute(tmp_path, fake_dir, _plan(tmp_path))
        assert executed.execution.outcome is Outcome.BUILD_FAILED
        assert _error(executed).boundary is FailureBoundary.SANDBOX
        assert "read-only volume" in _error(executed).message


class TestTheFailureBoundary:
    """Whose fault the last attempt's failure was."""

    def test_an_entry_that_did_not_resolve_is_the_task(self) -> None:
        unresolved = factories.task_plan()
        for build in (require_task, post_run_step):
            with pytest.raises(BuildError, match="did not resolve") as raised:
                build(unresolved)
            assert raised.value.boundary is FailureBoundary.TASK

    async def test_an_entry_with_no_agent_block_is_the_task(self, tmp_path: Path, fake_dir: Path) -> None:
        plan = _plan(tmp_path)
        entry = plan.tasks[0]
        assert entry.task is not None
        agentless = entry.model_copy(update={"task": entry.task.model_copy(update={"agent": None})})
        with pytest.raises(BuildError, match="carries no agent block") as raised:
            await _execute(tmp_path, fake_dir, plan, agentless)
        assert raised.value.boundary is FailureBoundary.TASK

    async def test_an_entry_that_records_no_contract_is_the_task(self, tmp_path: Path, fake_dir: Path) -> None:
        plan = _plan(tmp_path)
        entry = plan.tasks[0]
        uncontracted = entry.model_copy(update={"harness": entry.harness.model_copy(update={"contract": None})})
        with pytest.raises(BuildError, match="records no harness contract") as raised:
            await _execute(tmp_path, fake_dir, plan, uncontracted)
        assert raised.value.boundary is FailureBoundary.TASK

    def test_require_contract_gives_the_recorded_contract_or_refuses(self, tmp_path: Path) -> None:
        entry = _plan(tmp_path).tasks[0]
        assert entry.harness.contract is not None
        assert require_contract(entry) is entry.harness.contract
        uncontracted = entry.model_copy(update={"harness": entry.harness.model_copy(update={"contract": None})})
        with pytest.raises(BuildError, match="records no harness contract") as raised:
            require_contract(uncontracted)
        assert raised.value.boundary is FailureBoundary.TASK

    async def test_a_crash_the_decoder_named_auth_keeps_its_kind(self, tmp_path: Path, fake_dir: Path) -> None:
        """The regression: the decoder's kind used to be dropped, and every crash read `agent_crash`."""
        install_fake(fake_dir, "auth_error")
        _, executed = await _execute(tmp_path, fake_dir, _plan(tmp_path))
        error = _error(executed)
        assert executed.execution.outcome is Outcome.CRASHED
        assert (error.category, error.boundary) == (ErrorCategory.AGENT_AUTH_ERROR, FailureBoundary.PROVIDER)

    async def test_a_launch_the_runner_failed_with_config_is_the_harness(
        self, tmp_path: Path, fake_dir: Path, fake_kind: Callable[[str], None]
    ) -> None:
        fake_kind("UnlaunchableHarness")
        install_fake(fake_dir, "clean")
        _, executed = await _execute(tmp_path, fake_dir, _plan(tmp_path))
        error = _error(executed)
        assert executed.execution.outcome is Outcome.CRASHED
        assert (error.category, error.boundary) == (ErrorCategory.AGENT_CONFIG_ERROR, FailureBoundary.HARNESS)

    async def test_a_plain_crash_is_the_harness(self, tmp_path: Path, fake_dir: Path) -> None:
        install_fake(fake_dir, "crash")
        _, executed = await _execute(tmp_path, fake_dir, _plan(tmp_path))
        error = _error(executed)
        assert (error.category, error.boundary) == (ErrorCategory.AGENT_CRASH, FailureBoundary.HARNESS)

    @pytest.mark.parametrize(
        ("raised", "boundary", "bucket"),
        [
            (EnvError("no pid line from docker exec"), FailureBoundary.SANDBOX, "infra_error"),
            (OSError(errno.EMFILE, "too many open files"), FailureBoundary.SANDBOX, "infra_error"),
            (OSError(errno.ENOMEM, "cannot allocate memory"), FailureBoundary.SANDBOX, "infra_error"),
            (FileNotFoundError(errno.ENOENT, "no such cli"), FailureBoundary.HARNESS, "error"),
        ],
        ids=["env_error", "emfile", "enomem", "enoent"],
    )
    async def test_an_environment_fault_in_the_drive_is_the_sandbox(
        self,
        tmp_path: Path,
        fake_dir: Path,
        monkeypatch: pytest.MonkeyPatch,
        raised: Exception,
        boundary: FailureBoundary,
        bucket: str,
    ) -> None:
        """The category stays the runner's (a launch that never started); only the boundary moves."""

        async def broken(*_args: Any, **_kwargs: Any) -> Any:
            raise raised

        monkeypatch.setattr(LocalEnvironment, "exec_stream", broken)
        install_fake(fake_dir, "clean")
        store, executed = await _execute(tmp_path, fake_dir, _plan(tmp_path))
        error = _error(executed)
        assert (error.category, error.boundary) == (ErrorCategory.AGENT_CONFIG_ERROR, boundary)
        assert store.reindex().rows[0].category == bucket

    async def test_a_host_resource_fault_after_the_spawn_is_the_harness(
        self, tmp_path: Path, fake_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The allowlist moves a fault to the sandbox only before the agent started."""

        async def broken(*_args: Any, **_kwargs: Any) -> None:
            raise OSError(errno.EMFILE, "too many open files")

        monkeypatch.setattr(attempt_module, "_write_stdin", broken)
        install_fake(fake_dir, "clean")
        _, executed = await _execute(tmp_path, fake_dir, _plan(tmp_path))
        error = _error(executed)
        assert (error.category, error.boundary) == (ErrorCategory.AGENT_CRASH, FailureBoundary.HARNESS)

    async def test_a_decoded_kind_drops_the_runner_s_boundary(
        self, tmp_path: Path, fake_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The decoder's kind wins, and the boundary is that kind's, not the runner's sandbox."""
        real = attempt_module.TurnAttempt._read_to_the_end

        async def then_broken(self: attempt_module.TurnAttempt, proc: Any) -> None:
            await real(self, proc)
            raise EnvError("the docker exec stream broke")

        monkeypatch.setattr(attempt_module.TurnAttempt, "_read_to_the_end", then_broken)
        install_fake(fake_dir, "auth_error")
        _, executed = await _execute(tmp_path, fake_dir, _plan(tmp_path))
        error = _error(executed)
        assert (error.category, error.boundary) == (ErrorCategory.AGENT_AUTH_ERROR, FailureBoundary.PROVIDER)

    async def test_a_config_upload_fault_is_the_sandbox(
        self, tmp_path: Path, fake_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        async def broken(*_args: Any, **_kwargs: Any) -> Any:
            raise EnvError("the upload failed")

        monkeypatch.setattr(attempt_module, "stage_config_files", broken)
        install_fake(fake_dir, "clean")
        _, executed = await _execute(tmp_path, fake_dir, _plan(tmp_path))
        assert _error(executed).boundary is FailureBoundary.SANDBOX

    def test_a_timeout_keeps_its_own_category_whatever_the_decoder_saw(self) -> None:
        """The runner ended the turn on purpose; a rate limit seen on the way does not rename it."""
        ended = AttemptEnded(t=utc_now(), turn=1, attempt=1, outcome=Outcome.TIMEOUT, tool_calls=0)
        error = _ended_by(AttemptResult(ended, None, ErrorCategory.AGENT_RATE_LIMIT), None, delay_s=None).error
        assert error is not None
        assert (error.category, error.boundary) == (ErrorCategory.AGENT_TIMEOUT, FailureBoundary.AGENT)

    def test_a_timeout_is_never_retryable_and_keeps_the_wait_before_its_attempt(self) -> None:
        ended = AttemptEnded(t=utc_now(), turn=1, attempt=2, outcome=Outcome.TIMEOUT, tool_calls=0)
        error = _ended_by(AttemptResult(ended, None, None), None, delay_s=5.0).error
        assert error is not None
        assert (error.retryable, error.retry_delay_seconds) == (False, 5.0)

    @pytest.mark.parametrize(("alive", "boundary"), [(False, FailureBoundary.SANDBOX), (True, FailureBoundary.HARNESS)])
    async def test_a_crash_asks_whether_the_environment_still_runs(
        self,
        tmp_path: Path,
        fake_dir: Path,
        monkeypatch: pytest.MonkeyPatch,
        alive: bool,
        boundary: FailureBoundary,
    ) -> None:
        asked: list[bool] = []

        async def probe(_self: LocalEnvironment) -> bool:
            asked.append(alive)
            return alive

        monkeypatch.setattr(LocalEnvironment, "healthy", probe)
        install_fake(fake_dir, "crash")
        _, executed = await _execute(tmp_path, fake_dir, _plan(tmp_path))
        assert asked == [alive]
        assert (_error(executed).category, _error(executed).boundary) == (ErrorCategory.AGENT_CRASH, boundary)

    async def test_a_timeout_never_asks(self, tmp_path: Path, fake_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """The runner ended a timeout on purpose; nothing about the environment is in question."""
        asked: list[str] = []

        async def probe(_self: LocalEnvironment) -> bool:
            asked.append("asked")
            return False

        monkeypatch.setattr(LocalEnvironment, "healthy", probe)
        install_fake(fake_dir, "hang")
        _, executed = await _execute(tmp_path, fake_dir, _with_limits(_plan(tmp_path), turn_timeout=1))
        assert (executed.execution.outcome, asked) == (Outcome.TIMEOUT, [])

    async def test_a_timeout_is_the_agent(self, tmp_path: Path, fake_dir: Path) -> None:
        install_fake(fake_dir, "hang")
        plan = _with_limits(_plan(tmp_path), turn_timeout=1)
        _, executed = await _execute(tmp_path, fake_dir, plan)
        assert _error(executed).boundary is FailureBoundary.AGENT


class TestTheTurns:
    async def test_a_crash_is_crashed(self, tmp_path: Path, fake_dir: Path) -> None:
        install_fake(fake_dir, "crash")
        _, executed = await _execute(tmp_path, fake_dir, _plan(tmp_path))
        assert executed.execution.outcome is Outcome.CRASHED
        assert executed.trajectory is not None
        assert len(turn_entries(executed.trajectory)) > 1, "a crash with no tool call is retried"

    async def test_a_hang_past_the_turn_timeout_is_a_timeout(self, tmp_path: Path, fake_dir: Path) -> None:
        install_fake(fake_dir, "hang")
        plan = _with_limits(_plan(tmp_path), turn_timeout=1)
        store, executed = await _execute(tmp_path, fake_dir, plan)
        assert executed.execution.outcome is Outcome.TIMEOUT
        assert executed.execution.cost.complete is False, "a timeout lost an in-flight turn (ADR 0008)"
        assert store.reindex().rows[0].cost_complete is False

    async def test_the_task_deadline_bounds_a_single_shot_turn(self, tmp_path: Path, fake_dir: Path) -> None:
        install_fake(fake_dir, "hang")
        plan = _with_limits(_plan(tmp_path), task_timeout=1, turn_timeout=300)
        _, executed = await _execute(tmp_path, fake_dir, plan)
        assert executed.execution.outcome is Outcome.TIMEOUT

    async def test_a_token_budget_the_fake_trips_is_a_token_budget(self, tmp_path: Path, fake_dir: Path) -> None:
        install_fake(fake_dir, "clean")
        plan = _plan(tmp_path, run_limits={"max_total_tokens": 1})
        _, executed = await _execute(tmp_path, fake_dir, plan)
        assert executed.execution.outcome is Outcome.TOKEN_BUDGET
        error = executed.execution.error
        assert error is not None
        assert error.message.startswith("total_tokens budget exceeded: "), error.message
        assert error.message.endswith(" > 1 (iteration 1)"), error.message

    @pytest.mark.skipif(
        os.name == "nt",
        reason="the child writes its error in its SIGINT handler; on Windows the interrupt is a tree kill"
        + " (ADR 0027#windows-interrupt-kills-tree)",
    )
    async def test_a_budget_stop_the_cli_reports_as_an_error_still_names_the_budget(
        self, tmp_path: Path, fake_dir: Path
    ) -> None:
        install_fake(fake_dir, "unpriced_then_error_on_interrupt")
        plan = _plan(tmp_path, run_limits={"max_total_tokens": 1})
        _, executed = await _execute(tmp_path, fake_dir, plan)
        assert executed.execution.outcome is Outcome.TOKEN_BUDGET
        error = executed.execution.error
        assert error is not None
        assert error.message.startswith("total_tokens budget exceeded: "), error.message

    @pytest.mark.usefixtures("distinct_backoff")
    @pytest.mark.parametrize("scenario", ["crash", "empty"], ids=["agent-crash", "empty-turn-no-kind"])
    async def test_a_crash_the_runner_retried_records_its_kind_retryable_and_the_last_wait(
        self, tmp_path: Path, fake_dir: Path, scenario: str
    ) -> None:
        """An empty turn names no kind and is retried as the ``AGENT_CRASH`` it is recorded as."""
        install_fake(fake_dir, scenario)
        plan = _plan(tmp_path)
        store, executed = await _execute(tmp_path, fake_dir, plan)
        error = _error(executed)
        started = [line for line in _stream(store, plan.tasks[0]) if isinstance(line, AttemptStarted)]
        assert [(line.attempt, line.delay_s) for line in started] == [(1, None), (2, 0.001), (3, 0.002)]
        assert (error.attempt, error.retryable, error.retry_delay_seconds) == (3, True, 0.002)

    async def test_a_kind_that_is_never_retried_records_no_retry_and_no_wait(
        self, tmp_path: Path, fake_dir: Path
    ) -> None:
        install_fake(fake_dir, "auth_refused_hangs")
        _, executed = await _execute(tmp_path, fake_dir, _plan(tmp_path))
        error = _error(executed)
        assert error.category is ErrorCategory.AGENT_AUTH_ERROR
        assert (error.attempt, error.retryable, error.retry_delay_seconds) == (1, False, None)

    async def test_a_cap_the_run_asked_for_records_no_error(self, tmp_path: Path, fake_dir: Path) -> None:
        """A stop the run requested is no failure of the harness."""
        install_fake(fake_dir, "two_tools")
        plan = _with_limits(_plan(tmp_path), max_tool_calls=1)
        _, executed = await _execute(tmp_path, fake_dir, plan)
        assert executed.execution.outcome is Outcome.TOOL_CALL_CAP
        assert executed.execution.error is None

    async def test_a_dialog_runs_its_turns_against_the_simulated_user(
        self, tmp_path: Path, fake_dir: Path, fake_kind: Callable[[str], None]
    ) -> None:
        fake_kind("ResumingHarness")
        install_fake(fake_dir, "clean")
        plan = _plan(
            tmp_path,
            simulation={**SIMULATION, "check_criteria": "end_of_dialog"},
        )
        grader = ScriptedGrader()
        _, executed = await _execute(
            tmp_path,
            fake_dir,
            plan,
            simulator_factory=lambda _plan, _session: ScriptedUserSimulator(["and again"]),
            grader_for=lambda _env, _build, _snapshot: grader,
        )
        assert executed.execution.dialog is not None
        assert executed.execution.dialog.total_turns == 2
        assert grader.checks == 0, "the final grade is the end-of-dialog check"

    async def test_the_between_turn_grader_gets_the_run_so_far(
        self, tmp_path: Path, fake_dir: Path, fake_kind: Callable[[str], None]
    ) -> None:
        seen: list[int] = []

        class Snapshotting(ScriptedGrader):
            def __init__(self, snapshot: Callable[[], Trajectory]) -> None:
                super().__init__()
                self._snapshot = snapshot

            async def check(self) -> bool | None:
                seen.append(len(turn_entries(self._snapshot())))
                return None

        fake_kind("ResumingHarness")
        install_fake(fake_dir, "clean")
        plan = _plan(tmp_path, simulation={**SIMULATION, "check_criteria": "every_turn"})
        await _execute(
            tmp_path,
            fake_dir,
            plan,
            simulator_factory=lambda _plan, _session: ScriptedUserSimulator(["and again"]),
            grader_for=lambda _env, _build, snapshot: Snapshotting(snapshot),
        )
        assert seen == [1, 2]

    async def test_a_trajectory_criterion_the_first_turn_passes_stops_the_dialog_early(
        self, tmp_path: Path, fake_dir: Path, fake_kind: Callable[[str], None]
    ) -> None:
        """The real `dialog_grader` reads `runner.reducer.snapshot`: with no trajectory the guard fails
        (arch#dialog)."""
        fake_kind("ResumingHarness")
        install_fake(fake_dir, "two_tools_then_exit")
        ran_bash = {"type": "command_executed", "tool_name": "Bash", "min_count": 1, "description": "ran Bash"}
        plan = _plan(
            tmp_path,
            simulation={**SIMULATION, "check_criteria": "every_turn", "stop_on_criteria_pass": True},
            success_criteria=[*FAKE_CRITERIA, ran_bash],
        )
        store = RunStore(tmp_path / "run", redactor=Redactor())
        _, executed = await _execute(
            tmp_path,
            fake_dir,
            plan,
            simulator_factory=lambda _plan, _session: ScriptedUserSimulator(["and again"]),
            grader_for=dialog_grader(
                plan.tasks[0],
                session=Session.from_environ({}, settings=Settings(), host_home=tmp_path / "home"),
                store=store,
            ),
        )
        dialog = executed.execution.dialog
        assert dialog is not None
        assert (dialog.stop_reason, dialog.total_turns) == ("criteria_passed", 1)

    async def test_a_hand_over_that_fails_between_turns_ends_the_phase_and_keeps_the_turns(
        self, tmp_path: Path, fake_dir: Path, fake_kind: Callable[[str], None]
    ) -> None:
        """The turns that ran were paid for: the record keeps them, on the sandbox boundary."""

        class HandOverFails(ScriptedGrader):
            async def check(self) -> bool | None:
                raise HandOverError("could not hand ['/work'] over to uid 1000: read-only")

        fake_kind("ResumingHarness")
        install_fake(fake_dir, "clean")
        plan = _plan(tmp_path, simulation={**SIMULATION, "check_criteria": "every_turn"})
        _, executed = await _execute(
            tmp_path,
            fake_dir,
            plan,
            simulator_factory=lambda _plan, _session: ScriptedUserSimulator(["and again"]),
            grader_for=lambda _env, _build, _snapshot: HandOverFails(),
        )
        assert executed.execution.outcome is Outcome.CRASHED
        assert _error(executed).boundary is FailureBoundary.SANDBOX
        assert executed.trajectory is not None
        assert len(turn_entries(executed.trajectory)) == 1

    async def test_a_dialog_with_nothing_to_bind_its_grader_is_refused_before_anything_starts(
        self, tmp_path: Path, fake_dir: Path, fake_kind: Callable[[str], None]
    ) -> None:
        fake_kind("ResumingHarness")
        install_fake(fake_dir, "clean")
        plan = _plan(tmp_path, simulation=SIMULATION)
        store = RunStore(tmp_path / "run", redactor=Redactor())
        store.write_plan(plan)
        with pytest.raises(ValueError, match="nothing binds its grader"):
            await execute(
                plan.tasks[0],
                session=Session.from_environ(
                    fake_environ(fake_dir, tmp_path / "home"), settings=Settings(), host_home=tmp_path / "home"
                ),
                store=store,
            )
        assert not store.stream_path(plan.tasks[0].key).exists(), "nothing ran, so nothing was written"

    async def test_the_task_deadline_ends_a_dialog_through_the_runner(
        self, tmp_path: Path, fake_dir: Path, fake_kind: Callable[[str], None]
    ) -> None:
        """The turn is killed by the runner, so it keeps its entry and the dialog keeps its record."""
        fake_kind("ResumingHarness")
        install_fake(fake_dir, "hang")
        plan = _with_limits(_plan(tmp_path, simulation=SIMULATION), task_timeout=1)
        _, executed = await _execute(
            tmp_path,
            fake_dir,
            plan,
            simulator_factory=lambda _plan, _session: ScriptedUserSimulator(["and again"]),
            grader_for=lambda _env, _build, _snapshot: ScriptedGrader(),
        )
        assert executed.execution.outcome is Outcome.TIMEOUT
        assert executed.execution.dialog is not None
        assert (executed.execution.dialog.total_turns, executed.execution.dialog.stop_reason) == (
            1,
            "run_limit_exceeded",
        )
        assert executed.trajectory is not None
        assert len(turn_entries(executed.trajectory)) == 1

    @pytest.mark.usefixtures("distinct_backoff")
    async def test_a_crashed_turn_ends_a_dialog_and_the_replicate_is_crashed(
        self, tmp_path: Path, fake_dir: Path, fake_kind: Callable[[str], None]
    ) -> None:
        """A crash after its retries is recorded, not raised, although the kind promised resume."""
        fake_kind("ResumingHarness")
        install_fake(fake_dir, "crash")
        plan = _plan(tmp_path, simulation=SIMULATION)
        _, executed = await _execute(
            tmp_path,
            fake_dir,
            plan,
            simulator_factory=lambda _plan, _session: ScriptedUserSimulator(["and again"]),
            grader_for=lambda _env, _build, _snapshot: ScriptedGrader(),
        )
        assert executed.execution.outcome is Outcome.CRASHED
        assert _error(executed).category is ErrorCategory.AGENT_CRASH
        assert _error(executed).retryable is True
        assert _error(executed).retry_delay_seconds == 0.002, "the wait before the third and last attempt"
        assert executed.execution.dialog is not None
        assert (executed.execution.dialog.total_turns, executed.execution.dialog.stop_reason) == (1, "agent_crashed")
        assert executed.trajectory is not None
        entries = turn_entries(executed.trajectory)
        assert {(entry.turn, entry.outcome) for entry in entries} == {(1, Outcome.CRASHED)}
        assert [entry.attempt for entry in entries] == list(range(1, len(entries) + 1)), "each attempt keeps its entry"
        assert len(entries) > 1

    @pytest.mark.usefixtures("distinct_backoff")
    async def test_a_dialog_whose_last_turn_failed_on_its_first_attempt_records_no_wait(
        self, tmp_path: Path, fake_dir: Path, fake_kind: Callable[[str], None]
    ) -> None:
        """The wait before a retry of an earlier turn is not the wait before the attempt that ended the phase."""
        fake_kind("ResumingHarness")
        install_fake(fake_dir, "crash_then_clean_then_auth_error")
        plan = _plan(tmp_path, simulation=SIMULATION)
        store, executed = await _execute(
            tmp_path,
            fake_dir,
            plan,
            simulator_factory=lambda _plan, _session: ScriptedUserSimulator(["and again"]),
            grader_for=lambda _env, _build, _snapshot: ScriptedGrader(),
        )
        started = [line for line in _stream(store, plan.tasks[0]) if isinstance(line, AttemptStarted)]
        assert [(line.turn, line.attempt, line.delay_s) for line in started] == [
            (1, 1, None),
            (1, 2, 0.001),
            (2, 1, None),
        ]
        error = _error(executed)
        assert error.category is ErrorCategory.AGENT_AUTH_ERROR
        assert (error.attempt, error.retryable, error.retry_delay_seconds) == (1, False, None)

    async def test_a_simulator_that_fails_to_open_ends_the_replicate_crashed_on_the_framework(
        self, tmp_path: Path, fake_dir: Path, fake_kind: Callable[[str], None]
    ) -> None:
        """arch#dialog: no agent turn ran, and the row is an infra error, not a verdict-led COMPLETED."""
        fake_kind("ResumingHarness")
        install_fake(fake_dir, "clean")
        plan = _plan(tmp_path, simulation=SIMULATION, initial_prompt=None)
        store, executed = await _execute(
            tmp_path,
            fake_dir,
            plan,
            simulator_factory=lambda _plan, _session: ScriptedUserSimulator([], raises=True),
            grader_for=lambda _env, _build, _snapshot: ScriptedGrader(),
        )
        assert executed.execution.outcome is Outcome.CRASHED
        error = _error(executed)
        assert (error.boundary, error.component) == (FailureBoundary.FRAMEWORK, "simulator")
        assert "before the first agent turn (stop_reason=error)" in error.message, error.message
        assert "its call failed: RuntimeError: this simulator always fails" in error.message
        dialog = executed.execution.dialog
        assert dialog is not None
        assert (dialog.stop_reason, dialog.total_turns, dialog.simulator_failures) == ("error", 0, 1)
        assert executed.trajectory is None, "no agent turn ran, so there is nothing to fold"
        assert not (store.replicate_dir(plan.tasks[0].key) / TRAJECTORY_JSON).exists()

    @pytest.mark.parametrize(
        ("initial_prompt", "message"),
        [
            ("make a file", "the user simulator failed after 1 agent turn(s): its reply was cut (refusal)"),
            (None, "the user simulator ended the dialog before the first agent turn (stop_reason=error)"),
        ],
    )
    async def test_a_cut_reply_crashes_the_replicate_and_the_error_says_why(
        self,
        tmp_path: Path,
        fake_dir: Path,
        fake_kind: Callable[[str], None],
        initial_prompt: str | None,
        message: str,
    ) -> None:
        """The boundary keeps the row out of the pass rate; the reason lets a reader compare agents."""
        fake_kind("ResumingHarness")
        install_fake(fake_dir, "clean")
        plan = _plan(tmp_path, simulation=SIMULATION, initial_prompt=initial_prompt)
        _, executed = await _execute(
            tmp_path,
            fake_dir,
            plan,
            simulator_factory=lambda _plan, _session: ScriptedUserSimulator(["now delete"], cut="refusal"),
            grader_for=lambda _env, _build, _snapshot: ScriptedGrader(),
        )
        assert executed.execution.outcome is Outcome.CRASHED
        error = _error(executed)
        assert (error.boundary, error.component) == (FailureBoundary.FRAMEWORK, "simulator")
        assert error.message.startswith(message), error.message
        assert "its reply was cut (refusal)" in error.message

    async def test_a_simulator_that_fails_mid_dialog_ends_the_replicate_crashed(
        self, tmp_path: Path, fake_dir: Path, fake_kind: Callable[[str], None]
    ) -> None:
        """arch#dialog: the completed first turn does not make the dialog COMPLETED."""
        fake_kind("ResumingHarness")
        install_fake(fake_dir, "clean")
        plan = _plan(tmp_path, simulation=SIMULATION)
        _, executed = await _execute(
            tmp_path,
            fake_dir,
            plan,
            simulator_factory=lambda _plan, _session: ScriptedUserSimulator([], raises=True),
            grader_for=lambda _env, _build, _snapshot: ScriptedGrader(),
        )
        assert executed.execution.outcome is Outcome.CRASHED
        error = _error(executed)
        assert (error.boundary, error.component) == (FailureBoundary.FRAMEWORK, "simulator")
        assert error.message.startswith("the user simulator failed after 1 agent turn(s)"), error.message
        assert "its call failed: RuntimeError: this simulator always fails" in error.message
        dialog = executed.execution.dialog
        assert dialog is not None
        assert (dialog.stop_reason, dialog.total_turns, dialog.simulator_failures) == ("error", 1, 1)
        assert executed.trajectory is not None
        assert {(entry.turn, entry.outcome) for entry in turn_entries(executed.trajectory)} == {(1, Outcome.COMPLETED)}

    async def test_a_simulator_stop_token_at_the_opener_ends_the_replicate_before_the_first_turn(
        self, tmp_path: Path, fake_dir: Path, fake_kind: Callable[[str], None]
    ) -> None:
        """arch#dialog: no agent turn ran, so there is nothing to give a verdict on, and no failure."""
        fake_kind("ResumingHarness")
        install_fake(fake_dir, "clean")
        plan = _plan(tmp_path, simulation=SIMULATION, initial_prompt=None)
        store, executed = await _execute(
            tmp_path,
            fake_dir,
            plan,
            simulator_factory=lambda _plan, _session: ScriptedUserSimulator(["<<<DONE>>>"]),
            grader_for=lambda _env, _build, _snapshot: ScriptedGrader(),
        )
        assert executed.execution.outcome is Outcome.ENDED_BEFORE_FIRST_TURN
        assert executed.execution.error is None
        dialog = executed.execution.dialog
        assert dialog is not None
        assert (dialog.stop_reason, dialog.total_turns, dialog.simulator_failures) == ("stop_token", 0, 0)
        assert executed.trajectory is None
        assert not (store.replicate_dir(plan.tasks[0].key) / TRAJECTORY_JSON).exists()

    async def test_a_stop_token_opener_row_is_ungraded_and_runs_no_judge(
        self,
        tmp_path: Path,
        fake_dir: Path,
        fake_kind: Callable[[str], None],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """arch#dialog through `run()`: the row is `ungraded`, only the diagnostic subset runs, exit 1."""
        fake_kind("ResumingHarness")
        install_fake(fake_dir, "clean")
        monkeypatch.setattr(
            run_module,
            "execute",
            partial(execute, simulator_factory=lambda _plan, _session: ScriptedUserSimulator(["<<<DONE>>>"])),
        )
        judged = {"type": "llm_judge", "prompt": "grade it", "description": "judge", "enabled": True}
        plan = _plan(tmp_path, simulation=SIMULATION, initial_prompt=None, success_criteria=[*FAKE_CRITERIA, judged])
        store = RunStore(tmp_path / "run", redactor=Redactor())
        session = Session.from_environ(
            fake_environ(fake_dir, tmp_path / "home"),
            settings=Settings(runs_dir=tmp_path / "elsewhere", anthropic_api_key="test-key"),
            host_home=tmp_path / "home",
        )
        outcome = await run(
            admit(plan, RunOptions(phases=EXECUTE_AND_GRADE), store, session),
            session,
        )
        stored = store.load(plan.tasks[0].key)
        assert stored.execution is not None
        assert stored.execution.outcome is Outcome.ENDED_BEFORE_FIRST_TURN
        (graded,) = stored.grades
        assert graded.criteria == []
        assert [(result.type, result.status) for result in graded.diagnostics] == [
            ("file_exists", "evaluated"),
            ("llm_judge", "not_evaluated"),
        ]
        (row,) = outcome.index.rows
        assert row.category == "ungraded"
        assert outcome.exit_code() == 1

    @pytest.mark.parametrize("initial_prompt", [None, "go"], ids=["at_the_opener", "mid_dialog"])
    async def test_a_failed_simulator_row_runs_only_the_diagnostic_criteria(
        self,
        tmp_path: Path,
        fake_dir: Path,
        fake_kind: Callable[[str], None],
        monkeypatch: pytest.MonkeyPatch,
        initial_prompt: str | None,
    ) -> None:
        """arch#dialog through `run()`: the grade checks the read-only subset (arch#checkers), no more."""
        fake_kind("ResumingHarness")
        install_fake(fake_dir, "clean")
        monkeypatch.setattr(
            run_module,
            "execute",
            partial(execute, simulator_factory=lambda _plan, _session: ScriptedUserSimulator([], raises=True)),
        )
        listed = {"type": "command_executed", "tool_name": "Bash", "command_pattern": "ls", "description": "ls"}
        plan = _plan(
            tmp_path, simulation=SIMULATION, initial_prompt=initial_prompt, success_criteria=[*FAKE_CRITERIA, listed]
        )
        store = RunStore(tmp_path / "run", redactor=Redactor())
        session = Session.from_environ(
            fake_environ(fake_dir, tmp_path / "home"),
            settings=Settings(runs_dir=tmp_path / "elsewhere", anthropic_api_key="test-key"),
            host_home=tmp_path / "home",
        )
        await run(
            admit(plan, RunOptions(phases=EXECUTE_AND_GRADE), store, session),
            session,
        )
        stored = store.load(plan.tasks[0].key)
        assert stored.execution is not None
        assert stored.execution.outcome is Outcome.CRASHED
        (graded,) = stored.grades
        assert graded.criteria == []
        assert [(result.type, result.status) for result in graded.diagnostics] == [
            ("file_exists", "evaluated"),
            ("command_executed", "not_evaluated"),
        ]

    @pytest.mark.parametrize(
        "failure",
        [EnvError("the container is gone"), JudgeInfrastructureError("the judge has no credential")],
        ids=["env_error", "judge_infrastructure"],
    )
    async def test_a_grader_that_fails_between_turns_ends_the_replicate_crashed_on_the_framework(
        self, tmp_path: Path, fake_dir: Path, fake_kind: Callable[[str], None], failure: Exception
    ) -> None:
        """arch#dialog: the framework cut the dialog short, so the completed turn gives no verdict."""

        class Fails(ScriptedGrader):
            async def check(self) -> bool | None:
                raise failure

        fake_kind("ResumingHarness")
        install_fake(fake_dir, "clean")
        plan = _plan(tmp_path, simulation={**SIMULATION, "check_criteria": "every_turn"})
        _, executed = await _execute(
            tmp_path,
            fake_dir,
            plan,
            simulator_factory=lambda _plan, _session: ScriptedUserSimulator(["and again"]),
            grader_for=lambda _env, _build, _snapshot: Fails(),
        )
        assert executed.execution.outcome is Outcome.CRASHED
        error = _error(executed)
        assert (error.boundary, error.component) == (FailureBoundary.FRAMEWORK, "grader")
        assert error.message == "the between-turn grader failed after 1 agent turn(s); see task.log"
        dialog = executed.execution.dialog
        assert dialog is not None
        assert (dialog.stop_reason, dialog.total_turns, dialog.simulator_failures) == ("error", 1, 0)
        assert executed.trajectory is not None

    async def test_a_grader_that_fails_at_the_end_of_the_dialog_keeps_the_last_attempts_outcome(
        self, tmp_path: Path, fake_dir: Path, fake_kind: Callable[[str], None]
    ) -> None:
        """The dialog ran to its own stop rule; the grade phase grades it again."""
        fake_kind("ResumingHarness")
        install_fake(fake_dir, "clean")
        plan = _plan(tmp_path, simulation={**SIMULATION, "check_criteria": "end_of_dialog"})
        _, executed = await _execute(
            tmp_path,
            fake_dir,
            plan,
            simulator_factory=lambda _plan, _session: ScriptedUserSimulator(["and again"]),
            grader_for=lambda _env, _build, _snapshot: ScriptedGrader(raises=True),
        )
        assert executed.execution.outcome is Outcome.COMPLETED
        assert executed.execution.dialog is not None
        assert executed.execution.dialog.total_turns == 2

    async def test_a_failed_between_turn_grader_row_runs_only_the_diagnostic_criteria(
        self, tmp_path: Path, fake_dir: Path, fake_kind: Callable[[str], None], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """arch#dialog through `run()`: the grade checks the read-only subset (arch#checkers), no more."""
        fake_kind("ResumingHarness")
        install_fake(fake_dir, "clean")
        monkeypatch.setattr(
            run_module,
            "execute",
            partial(execute, simulator_factory=lambda _plan, _session: ScriptedUserSimulator(["and again"])),
        )
        monkeypatch.setattr(
            run_module,
            "dialog_grader",
            lambda *_args, **_kwargs: lambda _env, _build, _snapshot: ScriptedGrader(raises=True),
        )
        listed = {"type": "command_executed", "tool_name": "Bash", "command_pattern": "ls", "description": "ls"}
        plan = _plan(
            tmp_path,
            simulation={**SIMULATION, "check_criteria": "every_turn"},
            success_criteria=[*FAKE_CRITERIA, listed],
        )
        store = RunStore(tmp_path / "run", redactor=Redactor())
        session = Session.from_environ(
            fake_environ(fake_dir, tmp_path / "home"),
            settings=Settings(runs_dir=tmp_path / "elsewhere", anthropic_api_key="test-key"),
            host_home=tmp_path / "home",
        )
        await run(
            admit(plan, RunOptions(phases=EXECUTE_AND_GRADE), store, session),
            session,
        )
        stored = store.load(plan.tasks[0].key)
        assert stored.execution is not None
        assert stored.execution.outcome is Outcome.CRASHED
        (graded,) = stored.grades
        assert graded.criteria == []
        assert [result.type for result in graded.diagnostics] == ["file_exists", "command_executed"]


class TestAFailureAfterTheStart:
    async def test_the_runner_is_closed_when_the_turns_raise(
        self, tmp_path: Path, fake_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A replicate's adapter ends with its turns, however they end."""
        install_fake(fake_dir, "clean")
        closed: list[str] = []
        real_close = TurnRunner.close

        async def counted(self: TurnRunner) -> None:
            closed.append("close")
            await real_close(self)

        async def broken(*_args: Any, **_kwargs: Any) -> None:
            raise RuntimeError("the turns broke")

        monkeypatch.setattr(TurnRunner, "close", counted)
        monkeypatch.setattr(execute_module._Execution, "_turns", broken)
        with pytest.raises(RuntimeError, match="the turns broke"):
            await _execute(tmp_path, fake_dir, _plan(tmp_path))
        assert closed == ["close"]

    async def test_a_cli_kind_carries_no_adapter_files(
        self, tmp_path: Path, fake_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        install_fake(fake_dir, "clean")
        seen: list[object] = []
        real = execute_module.environment_for

        def spied(*args: Any, **kwargs: Any) -> Environment:
            seen.append(kwargs.get("adapter", "missing"))
            return real(*args, **kwargs)

        monkeypatch.setattr(execute_module, "environment_for", spied)
        await _execute(tmp_path, fake_dir, _plan(tmp_path))
        assert seen == [None]

    async def test_the_environment_is_stopped_before_the_failure_propagates(
        self, tmp_path: Path, fake_dir: Path, fake_kind: Callable[[str], None], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fake_kind("ResumingHarness")
        install_fake(fake_dir, "clean")
        stops: list[str] = []
        real_stop = LocalEnvironment.stop

        async def counted(self: LocalEnvironment) -> None:
            stops.append("stop")
            await real_stop(self)

        monkeypatch.setattr(LocalEnvironment, "stop", counted)

        def broken(_plan: TaskPlan, _settings: Settings) -> ScriptedUserSimulator:
            raise RuntimeError("the simulator cannot be built")

        plan = _plan(tmp_path, simulation=SIMULATION)
        store = RunStore(tmp_path / "run", redactor=Redactor())
        store.write_plan(plan)
        with pytest.raises(RuntimeError, match="cannot be built"):
            await execute(
                plan.tasks[0],
                session=Session.from_environ(
                    fake_environ(fake_dir, tmp_path / "home"), settings=Settings(), host_home=tmp_path / "home"
                ),
                store=store,
                simulator_factory=broken,
                grader_for=lambda _env, _build, _snapshot: ScriptedGrader(),
            )
        assert stops == ["stop"]

    async def test_the_failure_path_prunes_nothing(
        self, tmp_path: Path, fake_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """No grade saw the workspace of a replicate that raises, so every tree stays."""
        from coder_eval.pipeline import execute as execute_module

        kept: list[frozenset[str] | None] = []
        real_finalize = execute_module.finalize

        async def recording(*args: Any, keep: frozenset[str] | None, **kwargs: Any) -> None:
            kept.append(keep)
            await real_finalize(*args, keep=keep, **kwargs)

        async def broken(*_args: Any, **_kwargs: Any) -> ExecutedReplicate:
            raise RuntimeError("the run broke")

        monkeypatch.setattr(execute_module, "finalize", recording)
        monkeypatch.setattr(execute_module._Execution, "run", broken)
        plan = _plan(tmp_path, sandbox={"driver": "tempdir", "python": {"env_packages": ["requests"]}})
        store = RunStore(tmp_path / "run", redactor=Redactor())
        store.write_plan(plan)
        with pytest.raises(RuntimeError, match="the run broke"):
            await execute(
                plan.tasks[0],
                session=Session.from_environ(
                    fake_environ(fake_dir, tmp_path / "home"), settings=Settings(), host_home=tmp_path / "home"
                ),
                store=store,
            )
        assert kept == [None]


class TestTheTaskLog:
    async def test_two_replicates_at_once_each_log_only_their_own_lines(
        self, tmp_path: Path, fake_dir: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        caplog.set_level(logging.INFO)
        install_fake(fake_dir, "clean")
        plan = compile_fake([fake_task(tmp_path / "tasks")], repeats=2)
        store = RunStore(tmp_path / "run", redactor=Redactor())
        store.write_plan(plan)

        async def one(entry: TaskPlan) -> None:
            executed = await execute(
                entry,
                session=Session.from_environ(
                    fake_environ(fake_dir, tmp_path / "home"), settings=Settings(), host_home=tmp_path / "home"
                ),
                store=store,
            )
            await finalize(executed.env, entry.key, store=store, preservation=entry.preservation, keep=frozenset())

        await asyncio.gather(*(one(entry) for entry in plan.tasks))
        logs = [store.task_log_path(entry.key).read_text(encoding="utf-8") for entry in plan.tasks]
        assert [log.count("executing on") for log in logs] == [1, 1]


class TestTheStartLine:
    async def test_the_start_line_names_harness_model_driver_and_route(
        self, tmp_path: Path, fake_dir: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        install_fake(fake_dir, "clean")
        plan = _plan(tmp_path)
        entry = plan.tasks[0]
        with caplog.at_level(logging.INFO, logger="coder_eval.pipeline.execute"):
            await _execute(tmp_path, fake_dir, plan)
        (line,) = [record.getMessage() for record in caplog.records if record.getMessage().startswith("executing on")]
        route = entry.routes.agent.kind if entry.routes.agent is not None else "none"
        assert line.startswith(f"executing on {entry.harness.kind} (model ")
        assert line.endswith(f", driver {entry.driver}, route {route})")

    async def test_the_start_line_names_the_model_the_plan_stored(
        self, tmp_path: Path, fake_dir: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        install_fake(fake_dir, "clean")
        plan = _plan(tmp_path, agent={"type": FAKE_KIND, "model": "fake/asked"})
        entry = plan.tasks[0].model_copy(update={"effective_model": "pinned-model"})
        plan = plan.model_copy(update={"tasks": [entry]})
        with caplog.at_level(logging.INFO, logger="coder_eval.pipeline.execute"):
            await _execute(tmp_path, fake_dir, plan)
        (line,) = [record.getMessage() for record in caplog.records if record.getMessage().startswith("executing on")]
        assert "(model pinned-model," in line

    async def test_the_start_line_names_the_credential_and_never_its_value(
        self, tmp_path: Path, fake_dir: Path, fake_kind: Callable[[str], None], caplog: pytest.LogCaptureFixture
    ) -> None:
        fake_kind("CredentialedHarness")
        install_fake(fake_dir, "clean")
        plan = _plan(tmp_path)
        entry = plan.tasks[0]
        store = RunStore(tmp_path / "run", redactor=Redactor())
        store.write_plan(plan)
        environ = fake_environ(fake_dir, tmp_path / "home") | {"FAKE_PRIMARY_KEY": "value-not-logged"}
        with caplog.at_level(logging.DEBUG):
            executed = await execute(
                entry,
                session=Session.from_environ(environ, settings=Settings(), host_home=tmp_path / "home"),
                store=store,
            )
            await finalize(executed.env, entry.key, store=store, preservation=entry.preservation, keep=frozenset())
        (line,) = [record.getMessage() for record in caplog.records if record.getMessage().startswith("executing on")]
        assert entry.routes.agent is not None
        assert line.endswith(f", route {entry.routes.agent.kind}, auth FAKE_PRIMARY_KEY)")
        assert not [record for record in caplog.records if "value-not-logged" in record.getMessage()]

    @pytest.mark.parametrize(
        ("routed", "environ", "tail"),
        [
            (True, {"FAKE_PRIMARY_KEY": "v"}, "route direct, auth FAKE_PRIMARY_KEY)"),
            (True, {}, "route direct, auth none)"),
            (False, {"FAKE_PRIMARY_KEY": "v"}, "route none, auth FAKE_PRIMARY_KEY)"),
            (False, {}, "route none)"),
        ],
        ids=["direct-set", "direct-unset", "unrouted-set", "unrouted-unset"],
    )
    def test_the_auth_part_names_only_the_credential_the_launch_carries(
        self,
        tmp_path: Path,
        fake_kind: Callable[[str], None],
        caplog: pytest.LogCaptureFixture,
        routed: bool,
        environ: dict[str, str],
        tail: str,
    ) -> None:
        """A harness that reads no route may authenticate with a task secret, so no set name is no claim."""
        fake_kind("CredentialedHarness")
        entry = _plan(tmp_path).tasks[0]
        assert entry.routes.agent is not None
        assert entry.routes.agent.kind == "direct"
        if not routed:
            entry = entry.model_copy(update={"routes": Routes()})
        with caplog.at_level(logging.INFO, logger="coder_eval.pipeline.execute"):
            _log_start(entry, None, environ)
        (line,) = [record.getMessage() for record in caplog.records]
        assert line.endswith(tail)


class TestTheAgentsCredential:
    async def test_the_launch_carries_the_first_credential_and_withholds_the_rest(
        self, tmp_path: Path, fake_dir: Path, fake_kind: Callable[[str], None], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fake_kind("CredentialedHarness")
        install_fake(fake_dir, "clean")
        seen: list[LaunchSpec] = []
        real = execute_module.launch_spec

        def recorded(*args: Any, **kwargs: Any) -> LaunchSpec:
            seen.append(spec := real(*args, **kwargs))
            return spec

        monkeypatch.setattr(execute_module, "launch_spec", recorded)
        plan = _plan(tmp_path)
        entry = plan.tasks[0]
        store = RunStore(tmp_path / "run", redactor=Redactor())
        store.write_plan(plan)
        keys = {"FAKE_PRIMARY_KEY": "primary-value", "FAKE_SECONDARY_TOKEN": "secondary-value"}
        environ = fake_environ(fake_dir, tmp_path / "home") | keys
        executed = await execute(
            entry,
            session=Session.from_environ(environ, settings=Settings(), host_home=tmp_path / "home"),
            store=store,
        )
        await finalize(executed.env, entry.key, store=store, preservation=entry.preservation, keep=frozenset())
        (spec,) = seen
        assert (spec.credentials, spec.withheld) == ({"FAKE_PRIMARY_KEY": "primary-value"}, ("FAKE_SECONDARY_TOKEN",))


class TestTheEarlyStopGate:
    async def test_the_task_gate_threshold_reaches_the_runner(
        self, tmp_path: Path, fake_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A run below the default gate decides its early stop at the task's own threshold."""
        from coder_eval.pipeline import execute as execute_module

        seen: list[float] = []
        real = execute_module.TurnRunner

        def spy(*args: Any, **kwargs: Any) -> Any:
            seen.append(kwargs["gate_threshold"])
            return real(*args, **kwargs)

        monkeypatch.setattr(execute_module, "TurnRunner", spy)
        install_fake(fake_dir, "clean")
        await _execute(tmp_path, fake_dir, _with_limits(_plan(tmp_path), stop_early_gate_threshold=0.7))
        assert seen == [0.7]


class TestTheClaudeHomeOptOut:
    @pytest.mark.parametrize(
        ("key_set", "gateway", "no_claude_mount", "expected"),
        [
            (False, False, False, (".fake/settings", ".fake/login")),
            (True, False, False, (".fake/settings",)),
            (False, True, False, (".fake/settings",)),
            (False, False, True, ()),
        ],
        ids=["login-is-the-credential", "key-set", "gateway-route", "opt-out"],
    )
    async def test_the_steps_get_the_home_copies_of_the_launch(
        self,
        tmp_path: Path,
        fake_dir: Path,
        monkeypatch: pytest.MonkeyPatch,
        key_set: bool,
        gateway: bool,
        no_claude_mount: bool,
        expected: tuple[str, ...],
    ) -> None:
        """The workspace steps get `home_copies` of the running harness's contract and the launch's credential.

        The fake contract lists no file and no credential variable of its own, so the case lists
        them: with empty lists every case would pass whether or not `execute` passed them.
        """
        from coder_eval.env import workspace

        listed = FakeHarness.contract.model_copy(
            update={
                "home_files": (".fake/settings",),
                "login_files": (".fake/login",),
                "credential_variables": ("FAKE_LOGIN_KEY",),
            }
        )
        monkeypatch.setattr(FakeHarness, "contract", listed)
        seen: list[tuple[str, ...]] = []
        real = workspace.build_steps

        def spy(task_plan: TaskPlan, *, home_files: tuple[str, ...] = (), **rest: Any) -> list[Any]:
            seen.append(home_files)
            return real(task_plan, home_files=home_files, **rest)

        monkeypatch.setattr(workspace, "build_steps", spy)
        install_fake(fake_dir, "clean")
        plan = _plan(tmp_path)
        if gateway:
            routed = plan.tasks[0].model_copy(update={"routes": Routes(agent=LiteLLMRoute())})
            plan = plan.model_copy(update={"tasks": [routed]})
        store = RunStore(tmp_path / "run", redactor=Redactor())
        store.write_plan(plan)
        entry = plan.tasks[0]
        environ = fake_environ(fake_dir, tmp_path / "home") | ({"FAKE_LOGIN_KEY": "k"} if key_set else {})
        executed = await execute(
            entry,
            session=Session.from_environ(
                environ,
                settings=Settings(no_claude_mount=no_claude_mount),
                host_home=tmp_path / "home",
            ),
            store=store,
        )
        await finalize(executed.env, entry.key, store=store, preservation=entry.preservation, keep=frozenset())
        assert seen == [expected]


class _CapturedOnStop:
    """A `working_dir`-shaped environment: its workspace reaches the host only when it stops."""

    def __init__(self, artifacts: Path, *, capture_fails: bool = False) -> None:
        self._artifacts = artifacts
        self._capture_fails = capture_fails
        self.host_workspace: Path | None = None
        self.capture_error: str | None = None
        self.workspace_root = PurePosixPath("/app")

    async def stop(self) -> None:
        if self._capture_fails:
            self.capture_error = "docker cp failed"
            raise EnvError("the container is gone")
        (self._artifacts / "__pycache__").mkdir(parents=True)
        (self._artifacts / "proof.txt").write_text("captured", encoding="utf-8")
        self.host_workspace = self._artifacts

    async def give_back(self) -> None:
        """Nothing: the captured copy is the host user's already."""

    async def remove(self, path: str) -> None:
        raise AssertionError(f"the host prune needs no container, yet {path} was sent to it")


class _OnTheHost:
    """A bind-mount-shaped environment that notes when it stops."""

    def __init__(self, workspace: Path, events: list[str]) -> None:
        self.host_workspace: Path | None = workspace
        self._events = events

    async def stop(self) -> None:
        self._events.append("stop")


class TestTheFinalizeOrder:
    """A workspace not on this host yet is kept after `stop()`; any other before it."""

    async def test_a_workspace_captured_on_stop_is_preserved(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        store = RunStore(tmp_path / "run", redactor=Redactor())
        env = _CapturedOnStop(store.artifacts_dir(KEY_A))
        with caplog.at_level(logging.ERROR):
            await finalize(
                cast(Environment, env), KEY_A, store=store, preservation=PreservationMode.DIRECT_WRITE, keep=frozenset()
            )
        assert "could not be preserved" not in caplog.text
        assert (store.artifacts_dir(KEY_A) / "proof.txt").read_text(encoding="utf-8") == "captured"
        assert not (store.artifacts_dir(KEY_A) / "__pycache__").exists()

    async def test_a_kept_workspace_logs_its_path(self, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        store = RunStore(tmp_path / "run", redactor=Redactor())
        env = _CapturedOnStop(store.artifacts_dir(KEY_A))
        with caplog.at_level(logging.INFO, logger="coder_eval.pipeline.execute"):
            await finalize(
                cast(Environment, env), KEY_A, store=store, preservation=PreservationMode.DIRECT_WRITE, keep=frozenset()
            )
        kept = [record.getMessage() for record in caplog.records if "is kept at" in record.getMessage()]
        assert kept == [f"the workspace is kept at {store.artifacts_dir(KEY_A)}"]

    async def test_no_preservation_logs_no_path(self, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        store = RunStore(tmp_path / "run", redactor=Redactor())
        env = _CapturedOnStop(store.artifacts_dir(KEY_A))
        with caplog.at_level(logging.INFO, logger="coder_eval.pipeline.execute"):
            await finalize(cast(Environment, env), KEY_A, store=store, preservation=PreservationMode.NONE, keep=None)
        assert "is kept at" not in caplog.text

    async def test_a_failed_capture_is_logged_with_its_reason_and_never_raises(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        store = RunStore(tmp_path / "run", redactor=Redactor())
        env = _CapturedOnStop(store.artifacts_dir(KEY_A), capture_fails=True)
        with caplog.at_level(logging.ERROR):
            await finalize(
                cast(Environment, env), KEY_A, store=store, preservation=PreservationMode.DIRECT_WRITE, keep=None
            )
        assert [record.getMessage().split(" of ")[0] for record in caplog.records] == [
            "stopping the environment",
            "the workspace",
        ]
        assert "nothing to preserve: docker cp failed" in caplog.text

    async def test_a_host_workspace_is_preserved_before_the_stop(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from coder_eval.pipeline import execute as execute_module

        events: list[str] = []

        async def recording(env: Environment, *, keep: frozenset[str] | None, **_: Any) -> None:
            events.append(f"preserve keep={sorted(keep or ())}")

        monkeypatch.setattr(execute_module, "preserve", recording)
        env = _OnTheHost(tmp_path / "work", events)
        await finalize(
            cast(Environment, env),
            KEY_A,
            store=RunStore(tmp_path / "run", redactor=Redactor()),
            preservation=PreservationMode.MOVE_ON_WRITE,
            keep=frozenset({".venv"}),
        )
        assert events == ["preserve keep=['.venv']", "stop"]

    async def test_a_failed_preserve_still_stops_and_never_raises(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        from coder_eval.pipeline import execute as execute_module

        async def broken(*_args: Any, **_kwargs: Any) -> None:
            raise BuildError("the move failed")

        monkeypatch.setattr(execute_module, "preserve", broken)
        events: list[str] = []
        with caplog.at_level(logging.ERROR):
            await finalize(
                cast(Environment, _OnTheHost(tmp_path / "work", events)),
                KEY_A,
                store=RunStore(tmp_path / "run", redactor=Redactor()),
                preservation=PreservationMode.MOVE_ON_WRITE,
                keep=None,
            )
        assert events == ["stop"]
        assert "could not be preserved" in caplog.text

    async def test_no_preservation_only_stops(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        from coder_eval.pipeline import execute as execute_module

        preserved: list[Environment] = []

        async def recording(env: Environment, **_: Any) -> None:
            preserved.append(env)

        monkeypatch.setattr(execute_module, "preserve", recording)
        store = RunStore(tmp_path / "run", redactor=Redactor())
        env = _CapturedOnStop(store.artifacts_dir(KEY_A))
        await finalize(cast(Environment, env), KEY_A, store=store, preservation=None, keep=None)
        assert env.host_workspace == store.artifacts_dir(KEY_A)
        assert preserved == []


def test_the_requested_stops_are_the_stops_that_are_not_budgets() -> None:
    """Derived from the two aliases, not typed out."""
    assert {Outcome.TOOL_CALL_CAP, Outcome.MODEL_TURN_CAP, Outcome.STOPPED_EARLY} == REQUESTED_STOPS


class TestGradedAndFinalized:
    """One finalize after a grade, whatever the grade did (arch#pipeline)."""

    GRADE = cast(Grade, object())
    KEEP = frozenset({".venv"})

    @staticmethod
    def _spy(monkeypatch: pytest.MonkeyPatch, *, release: asyncio.Event | None = None) -> list[tuple[object, ...]]:
        calls: list[tuple[object, ...]] = []

        async def spying(env: Environment, key: Any, *, store: RunStore, preservation: Any, keep: Any) -> None:
            if release is not None:
                await release.wait()
            calls.append((preservation, keep))

        monkeypatch.setattr(execute_module, "finalize", spying)
        return calls

    def _kept(self, graded: Grade | None) -> tuple[PreservationMode | None, frozenset[str] | None]:
        return (PreservationMode.MOVE_ON_WRITE, self.KEEP) if graded is not None else (None, None)

    async def _finalized(self, grading: Any, tmp_path: Path) -> Grade | None:
        store = RunStore(tmp_path / "run", redactor=Redactor())
        return await graded_and_finalized(grading, cast(Environment, object()), KEY_A, store=store, kept=self._kept)

    async def test_a_grade_is_returned_and_finalized_with_its_keep(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        calls = self._spy(monkeypatch)

        async def grading() -> Grade | None:
            return self.GRADE

        assert await self._finalized(grading(), tmp_path) is self.GRADE
        assert calls == [(PreservationMode.MOVE_ON_WRITE, self.KEEP)]

    async def test_a_grade_that_raised_is_finalized_with_none_then_re_raised(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        calls = self._spy(monkeypatch)

        async def grading() -> Grade | None:
            raise RuntimeError("the grade broke")

        with pytest.raises(RuntimeError, match="the grade broke"):
            await self._finalized(grading(), tmp_path)
        assert calls == [(None, None)]

    async def test_a_cancel_waits_for_the_finalize_then_propagates(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        release = asyncio.Event()
        calls = self._spy(monkeypatch, release=release)
        grading_started = asyncio.Event()

        async def grading() -> Grade | None:
            grading_started.set()
            await asyncio.Event().wait()
            return None

        caller = asyncio.create_task(self._finalized(grading(), tmp_path))
        await grading_started.wait()
        caller.cancel()
        await asyncio.sleep(0)
        caller.cancel()
        await asyncio.sleep(0)
        assert not caller.done(), "the cancel reached the caller while the finalize still ran"
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await caller
        assert calls == [(None, None)]


@pytest.mark.parametrize(("model", "copied"), [(RESOLVED_MODEL, ()), ("fake/other", (RESOLVED_HOME_FILE,))])
async def test_the_home_copies_follow_the_plans_contract(
    tmp_path: Path,
    fake_dir: Path,
    fake_kind: Callable[[str], None],
    monkeypatch: pytest.MonkeyPatch,
    model: str,
    copied: tuple[str, ...],
) -> None:
    """Execute copies the HOME files of the contract `plan` resolved, not of the class constant."""
    fake_kind("ResolvingHarness")
    install_fake(fake_dir, "clean")
    seen: list[tuple[str, ...]] = []
    real = execute_module.build_workspace

    async def spy(*args: Any, **kwargs: Any) -> Any:
        seen.append(kwargs["home_files"])
        return await real(*args, **kwargs)

    monkeypatch.setattr(execute_module, "build_workspace", spy)
    await _execute(tmp_path, fake_dir, _plan(tmp_path, agent={"type": FAKE_KIND, "model": model}))
    assert seen == [copied]


async def test_the_execution_records_the_plans_contract(
    tmp_path: Path, fake_dir: Path, fake_kind: Callable[[str], None]
) -> None:
    """The execution record and the runner read the contract `plan` resolved, not the class constant."""
    fake_kind("ResolvingHarness")
    install_fake(fake_dir, "clean")
    plan = _plan(tmp_path, agent={"type": FAKE_KIND, "model": RESOLVED_MODEL})
    _, executed = await _execute(tmp_path, fake_dir, plan)
    recorded = extension_of(executed.trajectory.extra, TrajectoryExtension)
    assert recorded is not None
    assert executed.execution.harness.contract == plan.tasks[0].harness.contract != ResolvingHarness.contract
    assert recorded.harness.contract == plan.tasks[0].harness.contract
