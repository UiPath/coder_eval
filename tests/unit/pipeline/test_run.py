"""`run()` over the fake CLI kind: the phase-level behaviours.

The turn-level cases (crash retry arithmetic, the cap and budget latches, the stall watchdog)
live in ``tests/unit/harness/``. What is here is what only the run loop decides: which outcome a
failing phase becomes, that one replicate cannot stop another, what survives a cancellation, and
what is kept of the workspace.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import shutil
import socket
import sys
import threading
import urllib.error
import urllib.request
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from coder_eval.env.local import LocalEnvironment
from coder_eval.env.protocol import BuildError, EnvError, SweepReport
from coder_eval.env.steps import PythonEnvStep
from coder_eval.harness.launch import LaunchSpec, launch_spec, overlay
from coder_eval.kernel.errors import JudgeInfrastructureError, error_tip
from coder_eval.pipeline import admit as admit_module
from coder_eval.pipeline import execute as execute_module
from coder_eval.pipeline import run as run_module
from coder_eval.pipeline.admit import (
    RunRefusedError,
    admit,
    refuse_dead_proxy,
    refuse_keyless_direct_routes,
    refuse_ungradable,
)
from coder_eval.pipeline.execute_records import failed_execution
from coder_eval.pipeline.options import EXECUTE_AND_GRADE, EXECUTE_ONLY, GRADE_ONLY, RunOptions, RunPhase
from coder_eval.pipeline.redact import Redactor
from coder_eval.pipeline.run import RunResult, run
from coder_eval.pipeline.run_layout import (
    ARTIFACTS_DIR,
    EXECUTION_JSON,
    GRADES_JSONL,
    LATEST_LINK,
    PLAN_JSON,
    RUN_JSON,
    RunStoreError,
)
from coder_eval.pipeline.run_store import RunStore, current_replicate
from coder_eval.pipeline.session import Session
from coder_eval.reports.publish import publish
from coder_eval.schema.inputs.enums import ApiBackend, PreservationMode
from coder_eval.schema.inputs.routing import DirectRoute, LiteLLMRoute
from coder_eval.schema.inputs.sandbox import DockerDriverConfig
from coder_eval.schema.inputs.templates import TemplateDirSource
from coder_eval.schema.records.common import ErrorCategory, FailureBoundary, Outcome, ReplicateKey, score_value
from coder_eval.schema.records.execution import ExecutionRecord
from coder_eval.schema.records.index import RowSummary
from coder_eval.schema.records.plan import Plan, Routes, TaskPlan
from coder_eval.schema.records.views import turn_entries
from coder_eval.schema.settings import Settings
from coder_eval.schema.status import FinalStatus
from coder_eval.testing.conformance import write_fake_cli
from tests import factories
from tests.hermetic import shell_python
from tests.unit.harness.conftest import install_fake
from tests.unit.harness.fake_harness import FAKE_EXECUTABLE, FAKE_VERSION
from tests.unit.pipeline.conftest import (
    PROOF_IS_THERE,
    SIMULATION,
    WRITE_PROOF,
    compile_fake,
    fake_environ,
    fake_task,
    make_dirs,
    touch,
)


pytestmark = pytest.mark.usefixtures("fake_kind")

CRASH_WHEN_ASKED = """
    if os.path.exists("crash.me"):
        exit(3)
    write(json.dumps({"ev": "turn_started", "id": "t1"}))
    write(json.dumps({"ev": "gen_start"}))
    write(json.dumps({"ev": "gen_end", "id": "m1"}))
    write(json.dumps({"ev": "turn_end"}))
    exit(0)
"""
"""A child that crashes in a workspace whose `pre_run` left ``crash.me``, and runs clean elsewhere."""

REMOVE_PROOF = shell_python("import os; os.remove('proof.txt')")
"""A `post_run` cleanup: remove the proof that the default `pre_run` wrote."""

AGENT_TREE = [{"command": WRITE_PROOF}, {"command": make_dirs("web/node_modules/pkg")}]
"""A `pre_run` that leaves a nested tree the task did not declare, as an agent's `npm install` would."""


def _patched(plan: Plan, **updates: Any) -> Plan:
    """Every entry's resolved task with ``updates`` applied past the load-time checks."""
    entries = []
    for entry in plan.tasks:
        assert entry.task is not None
        task = entry.task
        if "run_limits" in updates:
            assert task.run_limits is not None
            task = task.model_copy(update={"run_limits": task.run_limits.model_copy(update=updates["run_limits"])})
        if "sandbox" in updates:
            task = task.model_copy(update={"sandbox": task.sandbox.model_copy(update=updates["sandbox"])})
        entries.append(entry.model_copy(update={"task": task}))
    return plan.model_copy(update={"tasks": entries})


async def _run(
    tmp_path: Path,
    plan: Plan,
    *,
    phases: frozenset[RunPhase] = EXECUTE_AND_GRADE,
    runs_dir: Path | None = None,
    run_dir: Path | None = None,
    environ: Mapping[str, str] | None = None,
    on_finished: Callable[[ReplicateKey, RowSummary | None], None] | None = None,
) -> tuple[RunStore, RunResult]:
    store = RunStore(run_dir or tmp_path / "runs" / plan.run_id, redactor=Redactor())
    session = _session(tmp_path, runs_dir=runs_dir, environ=environ)
    outcome = await run(admit(plan, RunOptions(phases=phases), store, session), session, on_finished=on_finished)
    return store, outcome


def _session(tmp_path: Path, *, runs_dir: Path | None = None, environ: Mapping[str, str] | None = None) -> Session:
    """The fake agent's environ (plus ``environ``), runs under ``runs_dir``, a fake home."""
    return Session.from_environ(
        fake_environ(tmp_path / "fake-bin", tmp_path / "home") | dict(environ or {}),
        settings=Settings(runs_dir=runs_dir or tmp_path / "elsewhere"),
        host_home=tmp_path / "home",
    )


def _outcomes(outcome: RunResult) -> list[str]:
    return [row.outcome or "not_started" for row in outcome.index.rows]


def _one(tmp_path: Path, **fields: Any) -> Plan:
    return compile_fake([fake_task(tmp_path / "tasks", **fields)])


class TestAPhaseFailureIsAnOutcome:
    async def test_a_template_that_is_not_there_is_a_build_failure(self, tmp_path: Path) -> None:
        install_fake(tmp_path / "fake-bin", "clean")
        plan = _patched(
            _one(tmp_path), sandbox={"template_sources": [TemplateDirSource(path=str(tmp_path / "nowhere"))]}
        )
        store, outcome = await _run(tmp_path, plan)
        assert _outcomes(outcome) == ["BUILD_FAILED"]
        assert not (store.replicate_dir(plan.tasks[0].key) / GRADES_JSONL).exists(), "no workspace, no grade"
        assert outcome.exit_code() == 1

    async def test_a_failing_pre_run_with_fail_on_error_is_a_build_failure(self, tmp_path: Path) -> None:
        install_fake(tmp_path / "fake-bin", "clean")
        _, outcome = await _run(tmp_path, _one(tmp_path, pre_run=[{"command": "exit 7", "fail_on_error": True}]))
        assert _outcomes(outcome) == ["BUILD_FAILED"]

    async def test_a_failing_pre_run_without_fail_on_error_runs_on(self, tmp_path: Path) -> None:
        install_fake(tmp_path / "fake-bin", "clean")
        pre_run = [{"command": "exit 7", "fail_on_error": False}, {"command": WRITE_PROOF}]
        _, outcome = await _run(tmp_path, _one(tmp_path, pre_run=pre_run))
        assert _outcomes(outcome) == ["COMPLETED"]
        assert outcome.exit_code() == 0

    async def test_a_hung_turn_is_a_timeout(self, tmp_path: Path) -> None:
        install_fake(tmp_path / "fake-bin", "hang")
        _, outcome = await _run(tmp_path, _patched(_one(tmp_path), run_limits={"turn_timeout": 1}))
        assert _outcomes(outcome) == ["TIMEOUT"]

    async def test_a_token_budget_stop_fails_the_run(self, tmp_path: Path) -> None:
        install_fake(tmp_path / "fake-bin", "clean")
        _, outcome = await _run(tmp_path, _one(tmp_path, run_limits={"max_total_tokens": 1}))
        assert _outcomes(outcome) == ["TOKEN_BUDGET"]
        assert outcome.exit_code() == 1

    async def test_the_tool_call_cap_is_graded_normally(self, tmp_path: Path) -> None:
        install_fake(tmp_path / "fake-bin", "two_tools")
        store, outcome = await _run(tmp_path, _one(tmp_path, run_limits={"max_tool_calls": 1}))
        assert _outcomes(outcome) == ["TOOL_CALL_CAP"]
        grades = store.load(outcome.index.rows[0].key).grades
        assert grades
        assert grades[-1].criteria, "a capped run is not a terminal failure: its criteria are scored"

    async def test_an_armed_criterion_stops_the_run_early_and_gates_it(self, tmp_path: Path) -> None:
        """Undecided past its ``decide_within`` budget, the armed criterion fires the stop."""
        install_fake(tmp_path / "fake-bin", "two_tools")
        armed = [
            {
                "type": "command_executed",
                "command_pattern": "never-run",
                "require_success": True,
                "description": "a command the fake never runs",
                "stop_early": {"on_pass": "stop", "decide_within": 1},
            }
        ]
        store, outcome = await _run(tmp_path, _one(tmp_path, success_criteria=armed))
        assert _outcomes(outcome) == ["STOPPED_EARLY"]
        grades = store.load(outcome.index.rows[0].key).grades
        assert grades
        assert grades[-1].gate.kind == "armed"

    async def test_a_crash_is_retried_and_a_crash_after_a_tool_is_not(self, tmp_path: Path) -> None:
        install_fake(tmp_path / "fake-bin", "crash")
        store, outcome = await _run(tmp_path, _one(tmp_path / "a"), run_dir=tmp_path / "a" / "run")
        crashed = store.load(outcome.index.rows[0].key)
        assert crashed.execution is not None
        assert crashed.trajectory is not None
        assert (crashed.execution.outcome, len(turn_entries(crashed.trajectory)) > 1) == (Outcome.CRASHED, True)
        install_fake(tmp_path / "fake-bin", "crash_after_tool")
        store, outcome = await _run(tmp_path, _one(tmp_path / "b"), run_dir=tmp_path / "b" / "run")
        after_tool = store.load(outcome.index.rows[0].key)
        assert after_tool.execution is not None
        assert after_tool.trajectory is not None
        assert (after_tool.execution.outcome, len(turn_entries(after_tool.trajectory))) == (Outcome.CRASHED, 1)

    async def test_a_failing_post_run_leaves_the_outcome_alone(self, tmp_path: Path) -> None:
        install_fake(tmp_path / "fake-bin", "clean")
        store, outcome = await _run(tmp_path, _one(tmp_path, post_run=[{"command": "exit 9"}]))
        assert _outcomes(outcome) == ["COMPLETED"]
        execution = store.load(outcome.index.rows[0].key).execution
        assert execution is not None
        assert (execution.post_run[0].command, execution.post_run[0].exit_code) == ("exit 9", 9)

    async def test_the_grade_reads_the_tree_before_post_run_changes_it(self, tmp_path: Path) -> None:
        install_fake(tmp_path / "fake-bin", "clean")
        plan = _one(
            tmp_path,
            post_run=[{"command": REMOVE_PROOF}],
            success_criteria=[{"type": "run_command", "command": PROOF_IS_THERE, "description": "the proof is there"}],
        )
        store, outcome = await _run(tmp_path, plan)
        key = plan.tasks[0].key
        assert [row.status for row in outcome.index.rows] == [FinalStatus.SUCCESS]
        assert not (store.artifacts_dir(key) / "proof.txt").exists()
        assert [(c.command, c.exit_code) for c in store.load(key).executed().post_run] == [(REMOVE_PROOF, 0)]

    async def test_an_absence_check_does_not_pass_on_post_run_s_work(self, tmp_path: Path) -> None:
        install_fake(tmp_path / "fake-bin", "clean")
        plan = _one(
            tmp_path,
            post_run=[{"command": REMOVE_PROOF}],
            success_criteria=[
                {
                    "type": "run_command",
                    "command": shell_python("import os,sys; sys.exit(os.path.exists('proof.txt'))"),
                    "description": "the agent removed its proof",
                    "pass_threshold": 0,
                }
            ],
        )
        store, _ = await _run(tmp_path, plan)
        (graded,) = store.load(plan.tasks[0].key).grades
        assert [score_value(c.score) for c in graded.criteria] == [0.0]

    async def test_post_run_runs_after_a_grade_that_raised(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        async def broken(*_args: Any, **_kwargs: Any) -> None:
            raise RuntimeError("the grade broke")

        install_fake(tmp_path / "fake-bin", "clean")
        monkeypatch.setattr(run_module, "grade", broken)
        plan = _one(tmp_path, post_run=[{"command": REMOVE_PROOF}])
        store, _ = await _run(tmp_path, plan)
        key = plan.tasks[0].key
        assert [(c.command, c.exit_code) for c in store.load(key).executed().post_run] == [(REMOVE_PROOF, 0)]
        assert not (store.artifacts_dir(key) / "proof.txt").exists()

    async def test_a_cancel_during_the_grade_skips_post_run_and_still_finalizes(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        grading = asyncio.Event()

        async def hung(*_args: Any, **_kwargs: Any) -> None:
            grading.set()
            await asyncio.Event().wait()

        install_fake(tmp_path / "fake-bin", "clean")
        monkeypatch.setattr(run_module, "grade", hung)
        plan = _one(tmp_path, post_run=[{"command": REMOVE_PROOF}])
        store = RunStore(tmp_path / "run", redactor=Redactor())
        session = _session(tmp_path)
        running = asyncio.create_task(run(admit(plan, RunOptions(), store, session), session))
        async with asyncio.timeout(30):
            await grading.wait()
        running.cancel()
        outcome = await running
        key = plan.tasks[0].key
        assert outcome.interrupted
        assert store.load(key).executed().post_run == []
        assert (store.artifacts_dir(key) / "proof.txt").is_file(), "finalize preserved the workspace"

    async def test_a_sweep_that_did_not_run_keeps_the_records_and_skips_the_grade(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        """No `SweepReport` stands for a sweep that did not run, so no grade runs on it."""
        real = LocalEnvironment.sweep
        calls: list[int] = []

        async def first_one_fails(self: LocalEnvironment) -> SweepReport:
            calls.append(1)
            if len(calls) == 1:
                raise EnvError("could not sweep the container: No such container")
            return await real(self)

        install_fake(tmp_path / "fake-bin", "clean")
        monkeypatch.setattr(LocalEnvironment, "sweep", first_one_fails)
        plan = _one(tmp_path)
        with caplog.at_level(logging.WARNING, logger="coder_eval.pipeline.execute"):
            store, outcome = await _run(tmp_path, plan)
        stored = store.load(plan.tasks[0].key)
        assert stored.execution is not None
        assert stored.execution.outcome is Outcome.COMPLETED
        assert stored.execution.cost is not None
        assert stored.trajectory is not None
        assert stored.grades == ()
        assert not (store.replicate_dir(plan.tasks[0].key) / GRADES_JSONL).exists()
        assert "the sweep did not run" in caplog.text
        assert _outcomes(outcome) == ["COMPLETED"]
        assert outcome.exit_code() == 1, "an ungraded row must not pass a CI gate"


class TestSiblingsAndCancellation:
    async def test_a_failing_task_does_not_stop_its_siblings(self, tmp_path: Path) -> None:
        write_fake_cli(tmp_path / "fake-bin", FAKE_EXECUTABLE, body=CRASH_WHEN_ASKED, version=FAKE_VERSION)
        files = [
            fake_task(tmp_path / "tasks", "first"),
            fake_task(tmp_path / "tasks", "crashes", pre_run=[{"command": touch("crash.me")}]),
            fake_task(tmp_path / "tasks", "third"),
        ]
        plan = compile_fake(files, max_parallel=2)
        _, outcome = await _run(tmp_path, plan)
        by_task = {row.key.task_id: row.outcome for row in outcome.index.rows}
        assert by_task == {"first": "COMPLETED", "crashes": "CRASHED", "third": "COMPLETED"}

    async def test_a_replicate_that_raises_gets_a_crashed_record_and_its_siblings_run(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        install_fake(tmp_path / "fake-bin", "clean")
        real = run_module.execute

        async def exploding(task_plan: Any, **kwargs: Any) -> Any:
            if task_plan.key.task_id == "explodes":
                raise RuntimeError("the pipeline itself broke")
            return await real(task_plan, **kwargs)

        monkeypatch.setattr(run_module, "execute", exploding)
        files = [fake_task(tmp_path / "tasks", "explodes"), fake_task(tmp_path / "tasks", "fine")]
        store, outcome = await _run(tmp_path, compile_fake(files))
        by_task = {row.key.task_id: row.outcome for row in outcome.index.rows}
        assert by_task == {"explodes": "CRASHED", "fine": "COMPLETED"}
        crashed = store.load(outcome.index.rows[0].key).execution
        assert crashed is not None
        assert crashed.error is not None
        assert crashed.error.message == "the pipeline itself broke"

    async def test_a_failure_that_cannot_be_recorded_does_not_stop_the_run(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        install_fake(tmp_path / "fake-bin", "clean")
        real_execute = run_module.execute
        real_write = RunStore.write_execution

        async def exploding(task_plan: Any, **kwargs: Any) -> Any:
            if task_plan.key.task_id == "explodes":
                raise RuntimeError("the pipeline itself broke")
            return await real_execute(task_plan, **kwargs)

        def unwritable(store: RunStore, key: Any, record: Any) -> None:
            if key.task_id == "explodes":
                raise OSError("the disk is full")
            real_write(store, key, record)

        monkeypatch.setattr(run_module, "execute", exploding)
        monkeypatch.setattr(RunStore, "write_execution", unwritable)
        files = [fake_task(tmp_path / "tasks", "explodes"), fake_task(tmp_path / "tasks", "fine")]
        with caplog.at_level("ERROR", logger=run_module.__name__):
            _, outcome = await _run(tmp_path, compile_fake(files))
        by_task = {row.key.task_id: row.outcome for row in outcome.index.rows}
        assert by_task == {"explodes": None, "fine": "COMPLETED"}
        assert "its failure could not be recorded either" in caplog.text

    def test_a_failed_execution_keeps_the_row_and_suite_it_belongs_to(self, tmp_path: Path) -> None:
        plan = _one(tmp_path)
        entry = plan.tasks[0]
        assert entry.task is not None
        entry = entry.model_copy(update={"task": entry.task.model_copy(update={"row_id": "r1", "suite_id": "s"})})
        record = failed_execution(entry, run_id="r", plan_digest="0" * 64, exc=RuntimeError("boom"))
        assert (record.identity.row_id, record.identity.suite_id, record.outcome) == ("r1", "s", Outcome.CRASHED)
        built = failed_execution(entry, run_id="r", plan_digest="0" * 64, exc=BuildError("no image"))
        assert built.outcome is Outcome.BUILD_FAILED

    def test_a_judge_infrastructure_error_is_an_agent_config_error_on_the_framework(self, tmp_path: Path) -> None:
        entry = _one(tmp_path).tasks[0]
        record = failed_execution(entry, run_id="r", plan_digest="0" * 64, exc=JudgeInfrastructureError("x"))
        crashed = failed_execution(entry, run_id="r", plan_digest="0" * 64, exc=RuntimeError("boom"))
        assert record.error is not None
        assert crashed.error is not None
        assert (record.outcome, record.error.category, record.error.boundary, record.error.error_tip) == (
            Outcome.CRASHED,
            ErrorCategory.AGENT_CONFIG_ERROR,
            FailureBoundary.FRAMEWORK,
            error_tip(ErrorCategory.AGENT_CONFIG_ERROR),
        )
        assert crashed.error.category is ErrorCategory.AGENT_CRASH

    def test_a_failed_execution_names_the_boundary_of_what_raised(self, tmp_path: Path) -> None:
        """A stray exception is coder-eval's own fault; a `BuildError` keeps the boundary it was raised with."""
        entry = _one(tmp_path).tasks[0]
        crashed = failed_execution(entry, run_id="r", plan_digest="0" * 64, exc=RuntimeError("boom"))
        built = failed_execution(entry, run_id="r", plan_digest="0" * 64, exc=BuildError("no image"))
        task = failed_execution(
            entry, run_id="r", plan_digest="0" * 64, exc=BuildError("bad yaml", boundary=FailureBoundary.TASK)
        )
        assert crashed.error is not None
        assert built.error is not None
        assert task.error is not None
        assert (crashed.outcome, crashed.error.boundary) == (Outcome.CRASHED, FailureBoundary.FRAMEWORK)
        assert (built.outcome, built.error.boundary) == (Outcome.BUILD_FAILED, FailureBoundary.SANDBOX)
        assert task.error.boundary is FailureBoundary.TASK

    async def test_a_store_that_cannot_answer_for_one_key_does_not_stop_the_others(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        install_fake(tmp_path / "fake-bin", "clean")
        real = RunStore.status

        def refusing(self: RunStore, key: Any) -> Any:
            if key.task_id == "unreadable":
                raise RunStoreError("this key addresses nothing readable")
            return real(self, key)

        monkeypatch.setattr(RunStore, "status", refusing)
        files = [fake_task(tmp_path / "tasks", "unreadable"), fake_task(tmp_path / "tasks", "fine")]
        store = RunStore(tmp_path / "run", redactor=Redactor())
        plan = compile_fake(files)
        outcome = await run(
            admit(plan, RunOptions(), store, _session(tmp_path)),
            _session(tmp_path),
        )
        by_task = {row.key.task_id: row.outcome for row in outcome.index.rows}
        assert by_task == {"unreadable": None, "fine": "COMPLETED"}

    async def test_one_decision_per_key(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        """`run` acts on the admitted decision; only a key whose status was unreadable is read again."""
        install_fake(tmp_path / "fake-bin", "clean")
        real_status, real_decide = RunStore.status, run_module.decide
        reads: list[str] = []
        decided: list[str] = []

        def counting(self: RunStore, key: Any) -> Any:
            reads.append(key.task_id)
            if key.task_id == "unreadable":
                raise RunStoreError("this key addresses nothing readable")
            return real_status(self, key)

        def deciding(status: Any, phases: Any) -> Any:
            decided.append(type(status).__name__)
            return real_decide(status, phases)

        monkeypatch.setattr(RunStore, "status", counting)
        monkeypatch.setattr(admit_module, "decide", deciding)
        monkeypatch.setattr(run_module, "decide", deciding)
        monkeypatch.setattr(run_module, "start_order", lambda plan: list(plan.tasks))
        files = [fake_task(tmp_path / "tasks", "unreadable"), fake_task(tmp_path / "tasks", "fine")]
        admission = admit(
            compile_fake(files),
            RunOptions(),
            RunStore(tmp_path / "run", redactor=Redactor()),
            _session(tmp_path),
        )
        decisions = {key.task_id: decision for key, decision in admission.decisions.items()}
        assert decisions == {"unreadable": None, "fine": "execute"}
        assert reads == ["unreadable", "fine"]
        with caplog.at_level(logging.ERROR, logger=run_module.__name__):
            await run(
                admission,
                _session(tmp_path),
            )
        assert decided == ["Pending"], "the readable key is decided once, at admit"
        assert reads[2] == "unreadable", "the unreadable key is read again when its replicate starts"
        assert any("could not be run at all" in record.getMessage() for record in caplog.records)

    async def test_the_semaphore_bounds_concurrency(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        install_fake(tmp_path / "fake-bin", "clean")
        running = 0
        peak = 0
        real = run_module.execute

        async def counted(*args: Any, **kwargs: Any) -> Any:
            nonlocal running, peak
            running += 1
            peak = max(peak, running)
            try:
                return await real(*args, **kwargs)
            finally:
                running -= 1

        monkeypatch.setattr(run_module, "execute", counted)
        files = [fake_task(tmp_path / "tasks", f"t{n}") for n in range(4)]
        _, outcome = await _run(tmp_path, compile_fake(files, max_parallel=2))
        assert _outcomes(outcome) == ["COMPLETED"] * 4
        assert peak == 2

    async def test_a_run_passes_one_trees_root_to_every_replicate_and_removes_it(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The skill trees are the run's: one host root, gone when `run` returns."""
        install_fake(tmp_path / "fake-bin", "clean")
        roots: list[Path] = []
        real = run_module.execute

        async def spied(*args: Any, **kwargs: Any) -> Any:
            roots.append(kwargs["skill_trees"])
            assert kwargs["skill_trees"].is_dir()
            return await real(*args, **kwargs)

        monkeypatch.setattr(run_module, "execute", spied)
        files = [fake_task(tmp_path / "tasks", f"t{n}") for n in range(3)]
        _, outcome = await _run(tmp_path, compile_fake(files, max_parallel=2))
        assert _outcomes(outcome) == ["COMPLETED"] * 3
        assert len(roots) == 3
        assert len(set(roots)) == 1
        assert not roots[0].exists()

    async def test_a_cancelled_run_stops_what_it_started_and_starts_nothing_else(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        install_fake(tmp_path / "fake-bin", "hang")
        stops: list[str] = []
        real_stop = LocalEnvironment.stop

        workspaces: list[Path] = []

        async def counted(self: LocalEnvironment) -> None:
            stops.append("stop")
            if self.host_workspace is not None:
                workspaces.append(self.host_workspace)
            await real_stop(self)

        monkeypatch.setattr(LocalEnvironment, "stop", counted)
        plan = compile_fake([fake_task(tmp_path / "tasks", "a"), fake_task(tmp_path / "tasks", "b")])
        store = RunStore(tmp_path / "run", redactor=Redactor())
        running = asyncio.create_task(
            run(
                admit(plan, RunOptions(), store, _session(tmp_path)),
                _session(tmp_path),
            )
        )
        started = store.stream_path(plan.tasks[0].key)
        async with asyncio.timeout(30):
            while not started.exists():  # noqa: ASYNC110 — the store gives no event to wait on
                await asyncio.sleep(0.05)
        await asyncio.sleep(0.3)
        running.cancel()
        outcome = await running
        assert outcome.interrupted
        assert outcome.exit_code() == 2
        assert stops, "the started replicate's environment was stopped"
        assert workspaces
        assert not any(path.exists() for path in workspaces), "no temp workspace survives the cancel"
        assert not store.stream_path(plan.tasks[1].key).exists(), "the waiting replicate never started"
        assert (store.run_dir / RUN_JSON).exists()
        assert _outcomes(outcome) == ["not_started", "not_started"]


def _labels(entries: Sequence[TaskPlan]) -> list[str]:
    return [entry.key.label for entry in entries]


class TestTheStartOrder:
    """By replicate, then by ``sha256(run_id NUL task_id)``, then in plan order (ADR 0015#run-start-order-seeded)."""

    @staticmethod
    def _plan(tmp_path: Path) -> Plan:
        """5 task ids in 2 replicates, and ``t2`` also in the variant ``z``: 12 entries in plan order."""
        plan = compile_fake([fake_task(tmp_path / "tasks", f"t{n}") for n in range(5)], repeats=2)
        entries = []
        for entry in plan.tasks:
            entries.append(entry)
            if entry.key.task_id == "t2":
                entries.append(entry.model_copy(update={"key": entry.key.model_copy(update={"variant_id": "z"})}))
        return plan.model_copy(update={"tasks": entries})

    def test_the_order_is_by_replicate_then_by_the_hash(self, tmp_path: Path) -> None:
        plan = self._plan(tmp_path)
        by_hash = sorted(
            {entry.key.task_id for entry in plan.tasks},
            key=lambda task_id: hashlib.sha256(f"{plan.run_id}\0{task_id}".encode()).digest(),
        )
        expected = [
            entry.key.label
            for replicate in (0, 1)
            for task_id in by_hash
            for entry in plan.tasks
            if (entry.key.replicate, entry.key.task_id) == (replicate, task_id)
        ]
        order = _labels(run_module.start_order(plan))
        assert len(order) == 12
        assert order != _labels(plan.tasks), "the fixture must not hide a sort that does nothing"
        assert order == expected
        assert [label[-2:] for label in order] == ["00"] * 6 + ["01"] * 6
        for replicate in ("00", "01"):
            first = order.index(f"default/t2/{replicate}")
            assert order[first + 1] == f"z/t2/{replicate}", "the variants of one task stay together in plan order"

    def test_another_run_id_gives_another_order(self, tmp_path: Path) -> None:
        plan = self._plan(tmp_path)
        other = plan.model_copy(update={"run_id": "2026-03-06_10-00-00"})
        assert _labels(run_module.start_order(plan)) == _labels(run_module.start_order(plan))
        assert _labels(run_module.start_order(other)) != _labels(run_module.start_order(plan))

    async def test_the_run_starts_the_tasks_in_the_start_order(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        install_fake(tmp_path / "fake-bin", "clean")
        started: list[str] = []
        real = run_module.execute

        async def recorded(task_plan: Any, **kwargs: Any) -> Any:
            started.append(task_plan.key.task_id)
            return await real(task_plan, **kwargs)

        monkeypatch.setattr(run_module, "execute", recorded)
        plan = compile_fake([fake_task(tmp_path / "tasks", f"t{n}") for n in range(4)], max_parallel=1)
        planned = [entry.key.task_id for entry in plan.tasks]
        _, outcome = await _run(tmp_path, plan)
        assert started == [entry.key.task_id for entry in run_module.start_order(plan)]
        assert started != planned, "the fixed run id must give an order that is not the plan's"
        assert [row.key.task_id for row in outcome.index.rows] == planned, "run.json keeps the plan order"


class TestTheRunDirectory:
    async def test_run_json_and_the_latest_link_under_the_runs_directory(self, tmp_path: Path) -> None:
        install_fake(tmp_path / "fake-bin", "clean")
        runs = tmp_path / "runs"
        store, outcome = await _run(tmp_path, _one(tmp_path), runs_dir=runs)
        assert (store.run_dir / RUN_JSON).exists()
        assert (runs / LATEST_LINK).resolve() == store.run_dir.resolve()
        grader = store.load(outcome.index.rows[0].key).grades[-1].grader
        assert (grader.trigger, grader.workspace, grader.where, grader.image_digest) == ("run", "adopted", "host", None)
        assert outcome.index.tallies.run.rows == 1

    async def test_no_latest_link_for_a_run_directory_elsewhere(self, tmp_path: Path) -> None:
        install_fake(tmp_path / "fake-bin", "clean")
        await _run(tmp_path, _one(tmp_path), run_dir=tmp_path / "mine" / "run")
        assert not (tmp_path / "mine" / LATEST_LINK).exists()

    @pytest.mark.parametrize(
        ("mode", "kept"),
        [(PreservationMode.MOVE_ON_WRITE, True), (PreservationMode.DIRECT_WRITE, True), (PreservationMode.NONE, False)],
    )
    async def test_the_workspace_is_kept_as_the_plan_asks(
        self, tmp_path: Path, mode: PreservationMode, kept: bool
    ) -> None:
        install_fake(tmp_path / "fake-bin", "clean")
        plan = compile_fake([fake_task(tmp_path / "tasks")], preservation_mode=mode)
        store, _ = await _run(tmp_path, plan)
        artifacts = store.replicate_dir(plan.tasks[0].key) / ARTIFACTS_DIR
        assert (artifacts / "proof.txt").exists() is kept

    async def test_the_run_spares_the_declared_root_tree(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """`finalize` is told which root trees were built for the task."""
        install_fake(tmp_path / "fake-bin", "clean")
        kept: list[frozenset[str] | None] = []
        real_finalize = execute_module.finalize

        async def recording(*args: Any, keep: frozenset[str] | None, **kwargs: Any) -> None:
            kept.append(keep)
            await real_finalize(*args, keep=keep, **kwargs)

        async def no_install(*_args: Any) -> None:
            return None

        monkeypatch.setattr(execute_module, "finalize", recording)
        monkeypatch.setattr(PythonEnvStep, "apply", no_install)
        plan = _one(tmp_path, sandbox={"driver": "tempdir", "python": {"env_packages": ["requests"]}})
        await _run(tmp_path, plan)
        assert kept == [frozenset({".venv"})]

    async def test_execute_only_grades_nothing_and_still_exits_zero(self, tmp_path: Path) -> None:
        install_fake(tmp_path / "fake-bin", "clean")
        store, outcome = await _run(tmp_path, _one(tmp_path), phases=EXECUTE_ONLY)
        assert not (store.replicate_dir(outcome.index.rows[0].key) / GRADES_JSONL).exists()
        assert outcome.index.tallies.run.ungraded == 1
        assert outcome.exit_code() == 0

    async def test_a_resume_reads_a_grade_whose_row_line_never_landed(self, tmp_path: Path) -> None:
        """The crash window between the grade line and its row line: the stored grade is not lost."""
        install_fake(tmp_path / "fake-bin", "clean")
        plan, run_dir = _one(tmp_path), tmp_path / "run"
        store, _ = await _run(tmp_path, plan, phases=EXECUTE_ONLY, run_dir=run_dir)
        store._append_record(plan.tasks[0].key, GRADES_JSONL, factories.grade().model_dump_json())
        options = RunOptions(phases=EXECUTE_AND_GRADE, resume=True, run_dir=run_dir)
        session = _session(tmp_path)
        outcome = await run(admit(plan, options, RunStore(run_dir, redactor=Redactor()), session), session)
        assert [row.status for row in outcome.index.rows] == [FinalStatus.SUCCESS]
        assert outcome.exit_reasons() == ()


class TestTheOwnerSweep:
    """A run with a docker task removes a dead owner's containers once, before any replicate."""

    @staticmethod
    def _recorded(monkeypatch: pytest.MonkeyPatch, store: RunStore) -> list[str]:
        events: list[str] = []

        def sweep(docker: str) -> list[str]:
            assert (store.run_dir / PLAN_JSON).exists(), "the plan is written before the sweep"
            events.append(f"sweep {docker}")
            return []

        async def replicate(_self: object, task_plan: Any, _semaphore: object) -> None:
            events.append(f"replicate {task_plan.driver}")

        monkeypatch.setattr(run_module, "remove_orphaned_containers", sweep)
        monkeypatch.setattr(run_module._Replicate, "run", replicate)
        return events

    async def test_a_docker_plan_sweeps_dead_owners_once(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        plan = compile_fake([fake_task(tmp_path / "tasks", "a"), fake_task(tmp_path / "tasks", "b")])
        docker_entry = factories.with_driver(plan.tasks[1], "docker")
        plan = plan.model_copy(update={"tasks": [plan.tasks[0], docker_entry]})
        store = RunStore(tmp_path / "runs" / plan.run_id, redactor=Redactor())
        events = self._recorded(monkeypatch, store)
        await _run(tmp_path, plan, run_dir=store.run_dir)
        assert events == [f"sweep {run_module.DOCKER}", "replicate tempdir", "replicate docker"]

    async def test_a_cancel_during_the_sweep_is_an_interrupted_run(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        entered, release = threading.Event(), threading.Event()

        def slow_sweep(_docker: str) -> list[str]:
            entered.set()
            release.wait(timeout=30)
            return []

        monkeypatch.setattr(run_module, "remove_orphaned_containers", slow_sweep)
        plan = _one(tmp_path)
        plan = plan.model_copy(update={"tasks": [factories.with_driver(plan.tasks[0], "docker")]})
        running = asyncio.create_task(_run(tmp_path, plan))
        try:
            async with asyncio.timeout(30):
                await asyncio.to_thread(entered.wait, 30)
            running.cancel()
            _, outcome = await running
        finally:
            release.set()
        assert outcome.interrupted
        assert _outcomes(outcome) == ["not_started"]

    async def test_a_tempdir_plan_does_not_sweep(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        plan = _one(tmp_path)
        store = RunStore(tmp_path / "runs" / plan.run_id, redactor=Redactor())
        events = self._recorded(monkeypatch, store)
        await _run(tmp_path, plan, run_dir=store.run_dir)
        assert events == ["replicate tempdir"]


async def test_the_in_run_grade_sees_the_dependency_tree_the_run_built(tmp_path: Path) -> None:
    """The tree that `pre_run` built is there when the in-run grade reads it."""
    install_fake(tmp_path / "fake-bin", "clean")
    plan = _one(
        tmp_path,
        pre_run=[{"command": make_dirs("node_modules/pkg")}],
        success_criteria=[
            {
                "type": "run_command",
                "command": shell_python("import os,sys; sys.exit(not os.path.isdir('node_modules/pkg'))"),
                "description": "the dependency tree is there",
            }
        ],
    )
    _, outcome = await _run(tmp_path, plan)
    assert [row.status for row in outcome.index.rows] == [FinalStatus.SUCCESS]
    assert plan.tasks[0].task is not None
    assert plan.tasks[0].task.post_run == []


class TestThePruneFollowsARecordedGrade:
    """A tree the agent made survives until a grade has seen the workspace.

    The tree is nested, so the case also shows that the prune matches a tree at any depth.
    """

    def _tree(self, store: RunStore, plan: Plan) -> Path:
        return store.replicate_dir(plan.tasks[0].key) / ARTIFACTS_DIR / "web" / "node_modules" / "pkg"

    async def test_execute_only_keeps_the_tree_for_the_later_grade(self, tmp_path: Path) -> None:
        install_fake(tmp_path / "fake-bin", "clean")
        plan = _one(tmp_path, pre_run=AGENT_TREE)
        store, _ = await _run(tmp_path, plan, phases=EXECUTE_ONLY)
        assert self._tree(store, plan).is_dir()

    async def test_a_grade_that_failed_keeps_the_tree_for_the_resume(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        async def broken(*_args: Any, **_kwargs: Any) -> None:
            raise RuntimeError("the checker broke")

        install_fake(tmp_path / "fake-bin", "clean")
        monkeypatch.setattr("coder_eval.pipeline.grade.check_all", broken)
        plan = _one(tmp_path, pre_run=AGENT_TREE)
        store, _ = await _run(tmp_path, plan)
        assert not (store.replicate_dir(plan.tasks[0].key) / GRADES_JSONL).exists()
        assert self._tree(store, plan).is_dir()

    async def test_a_recorded_grade_prunes_the_tree(self, tmp_path: Path) -> None:
        install_fake(tmp_path / "fake-bin", "clean")
        plan = _one(tmp_path, pre_run=AGENT_TREE)
        store, _ = await _run(tmp_path, plan)
        assert (store.replicate_dir(plan.tasks[0].key) / GRADES_JSONL).exists()
        assert not self._tree(store, plan).parent.exists()
        assert self._tree(store, plan).parent.parent.is_dir()


class TestRefusals:
    def test_execute_refuses_a_dialog_task_it_could_not_grade(
        self, tmp_path: Path, fake_kind: Callable[[str], None]
    ) -> None:
        fake_kind("ResumingHarness")
        plan = _one(tmp_path, simulation=SIMULATION)
        with pytest.raises(RunRefusedError, match="fake_task"):
            refuse_ungradable(plan, EXECUTE_ONLY)
        refuse_ungradable(plan, EXECUTE_AND_GRADE)

    def test_admit_probes_the_proxy_first_and_writes_nothing(
        self, tmp_path: Path, fake_kind: Callable[[str], None]
    ) -> None:
        """A dead proxy and an ungradable dialog both apply: the proxy refusal wins, and no run dir."""
        fake_kind("ResumingHarness")
        plan = _on_litellm(_one(tmp_path, simulation=SIMULATION))
        store = RunStore(tmp_path / "run", redactor=Redactor())
        with pytest.raises(RunRefusedError, match="does not answer"):
            admit(plan, RunOptions(phases=EXECUTE_ONLY), store, _proxy(f"http://127.0.0.1:{_closed_port()}"))
        assert not store.run_dir.exists()

    async def test_workspace_dir_takes_exactly_one_local_task(self, tmp_path: Path) -> None:
        files = [fake_task(tmp_path / "tasks", "a"), fake_task(tmp_path / "tasks", "b")]
        store = RunStore(tmp_path / "run", redactor=Redactor())
        with pytest.raises(RunRefusedError, match="exactly one resolved task; got 2"):
            admit(
                compile_fake(files),
                RunOptions(workspace_dir=tmp_path / "ws"),
                store,
                _session(tmp_path),
            )
        assert not store.run_dir.exists()

    def test_admit_refuses_a_keyless_direct_simulator_and_writes_nothing(
        self, tmp_path: Path, fake_kind: Callable[[str], None]
    ) -> None:
        fake_kind("ResumingHarness")
        plan = _routed(_one(tmp_path, simulation=SIMULATION), Routes(simulator=DirectRoute()))
        store = RunStore(tmp_path / "run", redactor=Redactor())
        with pytest.raises(RunRefusedError) as refused:
            admit(plan, RunOptions(), store, _keyed(None))
        assert str(refused.value) == (
            "the simulator route of fake_task is direct (API_BACKEND=direct) and this host has no "
            + "ANTHROPIC_API_KEY. Set ANTHROPIC_API_KEY, or set EVALUATION_BACKEND=bedrock with "
            + "AWS_BEARER_TOKEN_BEDROCK, AWS_REGION and BEDROCK_MODEL."
        )
        assert not store.run_dir.exists()

    def test_admit_accepts_a_direct_simulator_when_the_key_is_set(
        self, tmp_path: Path, fake_kind: Callable[[str], None]
    ) -> None:
        fake_kind("ResumingHarness")
        plan = _routed(_one(tmp_path, simulation=SIMULATION), Routes(simulator=DirectRoute()))
        store = RunStore(tmp_path / "run", redactor=Redactor())
        admit(plan, RunOptions(), store, _keyed("k"))
        assert store.read_plan() == plan

    def test_execute_only_does_not_refuse_a_direct_judge(self, tmp_path: Path) -> None:
        judge = {"type": "llm_judge", "description": "j", "prompt": "Is it good?"}
        plan = _routed(_one(tmp_path, success_criteria=[judge]), Routes(judge=DirectRoute()))
        admit(plan, RunOptions(phases=EXECUTE_ONLY), RunStore(tmp_path / "x", redactor=Redactor()), _keyed(None))
        with pytest.raises(RunRefusedError, match=r"^the judge route of fake_task is direct"):
            admit(plan, RunOptions(), RunStore(tmp_path / "y", redactor=Redactor()), _keyed(None))

    def test_the_refusal_names_at_most_five_tasks(self, tmp_path: Path, fake_kind: Callable[[str], None]) -> None:
        fake_kind("ResumingHarness")
        files = [fake_task(tmp_path / "tasks", f"t{n}", simulation=SIMULATION) for n in range(7)]
        plan = _routed(compile_fake(files), Routes(simulator=DirectRoute()))
        with pytest.raises(RunRefusedError, match=r"^the simulator route of t0, t1, t2, t3, t4 and 2 more is direct"):
            admit(plan, RunOptions(), RunStore(tmp_path / "run", redactor=Redactor()), _keyed(None))

    def test_a_direct_variant_is_refused_whatever_a_later_variant_of_the_task_routes(
        self, tmp_path: Path, fake_kind: Callable[[str], None]
    ) -> None:
        fake_kind("ResumingHarness")
        (direct,) = _routed(_one(tmp_path, simulation=SIMULATION), Routes(simulator=DirectRoute())).tasks
        other = direct.model_copy(update={"key": direct.key.model_copy(update={"variant_id": "z"}), "routes": Routes()})
        plan = _one(tmp_path).model_copy(update={"tasks": [direct, other]})
        with pytest.raises(RunRefusedError, match=r"^the simulator route of fake_task is direct"):
            admit(plan, RunOptions(), RunStore(tmp_path / "run", redactor=Redactor()), _keyed(None))

    def test_a_litellm_run_is_told_to_set_the_bedrock_credentials(
        self, tmp_path: Path, fake_kind: Callable[[str], None]
    ) -> None:
        fake_kind("ResumingHarness")
        judge = {"type": "llm_judge", "description": "j", "prompt": "Is it good?"}
        plan = _routed(
            _one(tmp_path, simulation=SIMULATION, success_criteria=[judge]),
            Routes(judge=DirectRoute(), simulator=DirectRoute()),
        )
        session = Session.from_environ({}, settings=Settings(api_backend=ApiBackend.LITELLM, anthropic_api_key=None))
        with pytest.raises(RunRefusedError) as refused:
            admit(plan, RunOptions(), RunStore(tmp_path / "run", redactor=Redactor()), session)
        assert str(refused.value) == (
            "the judge and simulator route of fake_task is direct (API_BACKEND=litellm) and this host has no "
            + "ANTHROPIC_API_KEY. Set ANTHROPIC_API_KEY, or set AWS_BEARER_TOKEN_BEDROCK and AWS_REGION, so "
            + "the evaluation calls go to Bedrock."
        )

    def test_a_direct_evaluation_backend_is_named_in_the_refusal(
        self, tmp_path: Path, fake_kind: Callable[[str], None]
    ) -> None:
        fake_kind("ResumingHarness")
        judge = {"type": "llm_judge", "description": "j", "prompt": "Is it good?"}
        plan = _routed(_one(tmp_path, success_criteria=[judge]), Routes(judge=DirectRoute()))
        settings = Settings(
            api_backend=ApiBackend.BEDROCK, evaluation_backend=ApiBackend.DIRECT, anthropic_api_key=None
        )
        with pytest.raises(RunRefusedError) as refused:
            admit(
                plan,
                RunOptions(),
                RunStore(tmp_path / "run", redactor=Redactor()),
                Session.from_environ({}, settings=settings),
            )
        assert str(refused.value) == (
            "the judge route of fake_task is direct (EVALUATION_BACKEND=direct) and this host has no "
            + "ANTHROPIC_API_KEY. Set ANTHROPIC_API_KEY, or set EVALUATION_BACKEND=bedrock with "
            + "AWS_BEARER_TOKEN_BEDROCK, AWS_REGION and BEDROCK_MODEL."
        )

    def test_a_direct_evaluation_backend_beside_litellm_gets_the_evaluation_backend_hint(
        self, tmp_path: Path, fake_kind: Callable[[str], None]
    ) -> None:
        fake_kind("ResumingHarness")
        plan = _routed(_one(tmp_path, simulation=SIMULATION), Routes(simulator=DirectRoute()))
        settings = Settings(
            api_backend=ApiBackend.LITELLM, evaluation_backend=ApiBackend.DIRECT, anthropic_api_key=None
        )
        with pytest.raises(RunRefusedError) as refused:
            admit(
                plan,
                RunOptions(),
                RunStore(tmp_path / "run", redactor=Redactor()),
                Session.from_environ({}, settings=settings),
            )
        assert str(refused.value).endswith(
            "(EVALUATION_BACKEND=direct) and this host has no ANTHROPIC_API_KEY. Set ANTHROPIC_API_KEY, or set "
            + "EVALUATION_BACKEND=bedrock with AWS_BEARER_TOKEN_BEDROCK, AWS_REGION and BEDROCK_MODEL."
        )

    def test_a_grade_only_admission_is_not_checked(self, tmp_path: Path, fake_kind: Callable[[str], None]) -> None:
        fake_kind("ResumingHarness")
        plan = _routed(_one(tmp_path, simulation=SIMULATION), Routes(simulator=DirectRoute()))
        refuse_keyless_direct_routes(plan, _keyed(None), GRADE_ONLY)


def _keyed(key: str | None) -> Session:
    return Session.from_environ({}, settings=Settings(anthropic_api_key=key))


def _routed(plan: Plan, routes: Routes) -> Plan:
    return plan.model_copy(update={"tasks": [entry.model_copy(update={"routes": routes}) for entry in plan.tasks]})


def _proxy(url: str | None) -> Session:
    return Session.from_environ({}, settings=Settings(litellm_base_url=url))


def _on_litellm(plan: Plan) -> Plan:
    return plan.model_copy(
        update={"tasks": [plan.tasks[0].model_copy(update={"routes": Routes(agent=LiteLLMRoute(model="m"))})]}
    )


class _NotFound(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        self.send_error(404)

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 — the base signature
        return


def _redirect_to(location: str) -> type[BaseHTTPRequestHandler]:
    class _Redirect(_NotFound):
        def do_GET(self) -> None:
            self.send_response(302)
            self.send_header("Location", location)
            self.end_headers()

    return _Redirect


@contextmanager
def _proxy_that_answers_404(handler: type[BaseHTTPRequestHandler] = _NotFound) -> Iterator[str]:
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()


@contextmanager
def _port_that_answers_garbage() -> Iterator[int]:
    listener = socket.create_server(("127.0.0.1", 0))

    def answer() -> None:
        connection, _ = listener.accept()
        with connection:
            connection.recv(1024)
            connection.sendall(b"not http\r\n\r\n")

    thread = threading.Thread(target=answer, daemon=True)
    thread.start()
    try:
        yield listener.getsockname()[1]
    finally:
        listener.close()
        thread.join(timeout=5)


def _closed_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


class TestRetryErrors:
    """`--resume --retry-errors` executes again exactly the rows in an error bucket."""

    async def _resumed(self, tmp_path: Path, plan: Plan, run_dir: Path) -> tuple[RunStore, RunResult]:
        store = RunStore(run_dir, redactor=Redactor())
        session = _session(tmp_path)
        options = RunOptions(resume=True, retry_errors=True, run_dir=run_dir)
        return store, await run(admit(plan, options, store, session), session)

    async def test_resume_with_retry_errors_runs_a_crashed_row_again(self, tmp_path: Path) -> None:
        """A row whose new execution errors again is retried again by the next --retry-errors."""
        install_fake(tmp_path / "fake-bin", "crash")
        plan, run_dir = _one(tmp_path), tmp_path / "run"
        await _run(tmp_path, plan, run_dir=run_dir)
        store, outcome = await self._resumed(tmp_path, plan, run_dir)
        assert _outcomes(outcome) == ["CRASHED"]
        install_fake(tmp_path / "fake-bin", "clean")
        store, outcome = await self._resumed(tmp_path, plan, run_dir)
        key = plan.tasks[0].key
        assert [row.status for row in outcome.index.rows] == [FinalStatus.SUCCESS]
        for n in (1, 2):
            kept = ExecutionRecord.model_validate_json(
                store.replicate_dir(key).with_name(f"00.retried-{n}").joinpath(EXECUTION_JSON).read_text()
            )
            assert kept.outcome is Outcome.CRASHED
        assert not store.replicate_dir(key).with_name("00.retried-3").exists()

    async def test_a_grade_that_does_not_read_refuses_before_any_row_is_retired(self, tmp_path: Path) -> None:
        install_fake(tmp_path / "fake-bin", "crash")
        plan = compile_fake([fake_task(tmp_path / "tasks", name) for name in ("first", "second")])
        run_dir = tmp_path / "run"
        store, _ = await _run(tmp_path, plan, run_dir=run_dir)
        grades = store.replicate_dir(plan.tasks[-1].key) / GRADES_JSONL
        grades.write_text('{"not": "a grade"}\n', encoding="utf-8")
        with pytest.raises(RunStoreError, match="holds a grade that does not read"):
            await self._resumed(tmp_path, plan, run_dir)
        assert not list(run_dir.rglob("*.retried-*"))

    async def test_a_retire_the_host_refuses_leaves_the_row_undecided(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        install_fake(tmp_path / "fake-bin", "crash")
        plan, run_dir = _one(tmp_path), tmp_path / "run"
        await _run(tmp_path, plan, run_dir=run_dir)

        def refused(_self: Path, _target: Path) -> None:
            raise PermissionError("held open")

        monkeypatch.setattr(Path, "rename", refused)
        store = RunStore(run_dir, redactor=Redactor())
        options = RunOptions(resume=True, retry_errors=True, run_dir=run_dir)
        with caplog.at_level(logging.WARNING, logger=admit_module.__name__):
            admission = admit(plan, options, store, _session(tmp_path))
        key = plan.tasks[0].key
        assert admission.decisions == {key: None}
        assert store.replicate_dir(key).is_dir()
        assert [r.getMessage() for r in caplog.records if r.name == admit_module.__name__] == [
            f"{key} ended in error and is not run again: {store.replicate_dir(key)} could not be retired: held open"
        ]

    async def test_retry_errors_leaves_a_failed_and_a_passed_row(self, tmp_path: Path) -> None:
        install_fake(tmp_path / "fake-bin", "clean")
        missing = [{"type": "file_exists", "path": "missing.txt", "description": "never written"}]
        files = [
            fake_task(tmp_path / "tasks", "passes"),
            fake_task(tmp_path / "tasks", "fails", success_criteria=missing),
        ]
        plan, run_dir = compile_fake(files), tmp_path / "run"
        store, first = await _run(tmp_path, plan, run_dir=run_dir)
        keys = [entry.key for entry in plan.tasks]
        written = {key: (store.replicate_dir(key) / EXECUTION_JSON).stat().st_mtime_ns for key in keys}
        store, again = await self._resumed(tmp_path, plan, run_dir)
        assert {row.key.task_id: row.status for row in again.index.rows} == {
            "passes": FinalStatus.SUCCESS,
            "fails": FinalStatus.FAILURE,
        }
        assert again.index.rows == first.index.rows
        assert {key: (store.replicate_dir(key) / EXECUTION_JSON).stat().st_mtime_ns for key in written} == written
        assert not list(run_dir.rglob("*.retried-*"))

    async def test_retry_errors_retries_a_build_failed_row(self, tmp_path: Path) -> None:
        install_fake(tmp_path / "fake-bin", "clean")
        ready = tmp_path / "ready"
        gate = shell_python(f"import os,sys; sys.exit(not os.path.exists({ready.as_posix()!r}))")
        plan, run_dir = _one(tmp_path, pre_run=[{"command": gate}, {"command": WRITE_PROOF}]), tmp_path / "run"
        _, first = await _run(tmp_path, plan, run_dir=run_dir)
        assert _outcomes(first) == ["BUILD_FAILED"]
        ready.touch()
        store, again = await self._resumed(tmp_path, plan, run_dir)
        assert [row.status for row in again.index.rows] == [FinalStatus.SUCCESS]
        assert store.replicate_dir(plan.tasks[0].key).with_name("00.retried-1").is_dir()


class TestARefusedTaskFile:
    """A task file the plan refuses is one `REFUSED` error row; the run starts nothing for it."""

    @staticmethod
    def _plan(tmp_path: Path, *good: str) -> Plan:
        """``schema_bad`` (an unknown key, so the plan refuses it) first, then each ``good`` task."""
        tasks = tmp_path / "tasks"
        files = [fake_task(tasks, "schema_bad", agnet={}), *(fake_task(tasks, name) for name in good)]
        plan = compile_fake(files, refusals_as_rows=True)
        assert plan.tasks[0].task is None, "the refused entry sorts first, with its file"
        return plan

    @staticmethod
    def _by_path(outcome: RunResult) -> dict[str, RowSummary]:
        return {row.task_path or "": row for row in outcome.index.rows}

    async def test_a_refused_file_is_an_error_row_and_its_siblings_run(self, tmp_path: Path) -> None:
        install_fake(tmp_path / "fake-bin", "clean")
        plan = self._plan(tmp_path, "good", "good2")
        _, outcome = await _run(tmp_path, plan)
        tasks = (tmp_path / "tasks").resolve()
        rows = self._by_path(outcome)
        assert {path: row.outcome for path, row in rows.items()} == {
            str(tasks / "schema_bad.yaml"): Outcome.REFUSED,
            str(tasks / "good.yaml"): Outcome.COMPLETED,
            str(tasks / "good2.yaml"): Outcome.COMPLETED,
        }
        refused = rows[str(tasks / "schema_bad.yaml")]
        assert (refused.status, refused.category, refused.error_category) == (
            FinalStatus.ERROR,
            "error",
            ErrorCategory.TASK_INVALID,
        )
        assert (refused.error_message or "").startswith(str(tasks / "schema_bad.yaml"))
        assert outcome.index.tallies.run.error == 1
        assert outcome.exit_code() == 1

    async def test_a_refused_row_starts_nothing_and_logs_no_traceback(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        install_fake(tmp_path / "fake-bin", "clean")
        plan = self._plan(tmp_path, "good")
        key = plan.tasks[0].key
        with caplog.at_level(logging.INFO, logger=run_module.__name__):
            store, _ = await _run(tmp_path, plan)
        assert [path.name for path in store.replicate_dir(key).iterdir()] == [EXECUTION_JSON]
        execution = store.load(key).execution
        assert execution is not None
        assert execution.error is not None
        assert (execution.outcome, execution.error.boundary, execution.error.exception_type) == (
            Outcome.REFUSED,
            FailureBoundary.TASK,
            None,
        )
        assert "failed outside its own outcome" not in caplog.text
        (end,) = [record for record in _end_lines(caplog) if record.replicate == key]
        assert end.levelno == logging.WARNING
        assert f"; {ErrorCategory.TASK_INVALID.value}: " in end.getMessage()

    async def test_a_resume_does_not_grade_a_refused_row(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        install_fake(tmp_path / "fake-bin", "clean")
        plan, run_dir = self._plan(tmp_path, "good"), tmp_path / "run"
        key = plan.tasks[0].key
        await _run(tmp_path, plan, phases=EXECUTE_ONLY, run_dir=run_dir)
        store = RunStore(run_dir, redactor=Redactor())
        options = RunOptions(phases=EXECUTE_AND_GRADE, resume=True, run_dir=run_dir)
        with caplog.at_level(logging.INFO, logger=run_module.__name__):
            outcome = await run(admit(plan, options, store, _session(tmp_path)), _session(tmp_path))
        assert [(row.outcome, row.status) for row in outcome.index.rows if row.key == key] == [
            (Outcome.REFUSED, FinalStatus.ERROR)
        ]
        assert not (store.replicate_dir(key) / GRADES_JSONL).exists()
        assert f"{key} is not graded on resume: {key} was refused at plan" in caplog.text

    async def test_workspace_dir_counts_a_refused_entry(self, tmp_path: Path) -> None:
        store = RunStore(tmp_path / "run", redactor=Redactor())
        with pytest.raises(RunRefusedError, match="exactly one resolved task; got 2"):
            admit(self._plan(tmp_path, "good"), RunOptions(workspace_dir=tmp_path / "ws"), store, _session(tmp_path))
        assert not store.run_dir.exists()

    async def test_retry_errors_records_a_refused_row_again(self, tmp_path: Path) -> None:
        install_fake(tmp_path / "fake-bin", "clean")
        plan, run_dir = self._plan(tmp_path, "good"), tmp_path / "run"
        refused, good = (entry.key for entry in plan.tasks)
        await _run(tmp_path, plan, run_dir=run_dir)
        store = RunStore(run_dir, redactor=Redactor())
        options = RunOptions(resume=True, retry_errors=True, run_dir=run_dir)
        again = await run(admit(plan, options, store, _session(tmp_path)), _session(tmp_path))
        assert {row.key: (row.outcome, row.status) for row in again.index.rows} == {
            refused: (Outcome.REFUSED, FinalStatus.ERROR),
            good: (Outcome.COMPLETED, FinalStatus.SUCCESS),
        }
        kept = ExecutionRecord.model_validate_json(
            store.replicate_dir(refused).with_name("00.retried-1").joinpath(EXECUTION_JSON).read_text()
        )
        assert kept.outcome is Outcome.REFUSED
        assert not store.replicate_dir(good).with_name("00.retried-1").exists()

    async def test_publish_shows_the_refused_row_as_error_with_the_run_versions(self, tmp_path: Path) -> None:
        install_fake(tmp_path / "fake-bin", "clean")
        plan = self._plan(tmp_path, "good")
        store, outcome = await _run(tmp_path, plan)
        published = publish(store, outcome.index)
        assert published.failures == ()
        written = json.loads((store.run_dir / RUN_JSON).read_text(encoding="utf-8"))
        statuses = {result["task_id"]: result["status"] for result in written["task_results"]}
        assert statuses[plan.tasks[0].key.task_id] == "ERROR"
        assert written["framework_version"] is not None


class TestTheGradeEnviron:
    async def test_a_resumed_grade_reads_the_host_environ(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A resume grades its own run, so it gets the host's credentials, as the in-run grade does."""
        key = "sk-ant-api03-" + "r" * 30
        seen: list[dict[str, str]] = []
        real = run_module.grade_stored

        async def recording(*args: Any, **kwargs: Any) -> Any:
            seen.append(dict(kwargs["environ"]))
            return await real(*args, **kwargs)

        monkeypatch.setattr(run_module, "grade_stored", recording)
        install_fake(tmp_path / "fake-bin", "clean")
        plan, run_dir = _one(tmp_path), tmp_path / "run"
        await _run(tmp_path, plan, phases=EXECUTE_ONLY, run_dir=run_dir)
        session = _session(tmp_path, environ={"ANTHROPIC_API_KEY": key})
        options = RunOptions(phases=EXECUTE_AND_GRADE, resume=True, run_dir=run_dir)
        await run(admit(plan, options, RunStore(run_dir, redactor=Redactor()), session), session)
        assert [environ.get("ANTHROPIC_API_KEY") for environ in seen] == [key]


class TestTheProxyRefusal:
    def test_a_proxy_that_answers_any_status_is_up(self, tmp_path: Path) -> None:
        with _proxy_that_answers_404() as url:
            refuse_dead_proxy(_on_litellm(_one(tmp_path)), _proxy(url))

    def test_a_redirect_is_an_answer_and_is_not_followed(self, tmp_path: Path) -> None:
        with _proxy_that_answers_404(_redirect_to(f"http://127.0.0.1:{_closed_port()}/")) as url:
            refuse_dead_proxy(_on_litellm(_one(tmp_path)), _proxy(url))

    def test_the_probe_drops_the_query_and_the_fragment(self, tmp_path: Path) -> None:
        base = f"http://127.0.0.1:{_closed_port()}/v1"
        with pytest.raises(RunRefusedError, match="does not answer") as refused:
            refuse_dead_proxy(
                _on_litellm(_one(tmp_path)),
                _proxy(f"{base}?token=sekret#frag"),
            )
        assert f"{base}/health/liveliness:" in str(refused.value)
        assert "sekret" not in str(refused.value)
        assert "frag" not in str(refused.value)

    def test_a_proxy_that_does_not_answer_is_refused_naming_the_probe(self, tmp_path: Path) -> None:
        base = f"http://127.0.0.1:{_closed_port()}"
        with pytest.raises(RunRefusedError, match="does not answer") as refused:
            refuse_dead_proxy(_on_litellm(_one(tmp_path)), _proxy(f"{base}/"))
        assert f"{base}/health/liveliness" in str(refused.value)
        assert "container URL automatically" not in str(refused.value)

    def test_a_malformed_port_is_refused(self, tmp_path: Path) -> None:
        with pytest.raises(RunRefusedError, match="nonnumeric port"):
            refuse_dead_proxy(
                _on_litellm(_one(tmp_path)),
                _proxy("http://localhost:abc"),
            )

    def test_a_port_that_answers_non_http_is_refused(self, tmp_path: Path) -> None:
        with _port_that_answers_garbage() as port, pytest.raises(RunRefusedError, match="does not answer"):
            refuse_dead_proxy(
                _on_litellm(_one(tmp_path)),
                _proxy(f"http://127.0.0.1:{port}"),
            )

    def test_the_refusal_does_not_repeat_the_userinfo(self, tmp_path: Path) -> None:
        base = f"http://user:sekret@127.0.0.1:{_closed_port()}"
        with pytest.raises(RunRefusedError, match="does not answer") as refused:
            refuse_dead_proxy(_on_litellm(_one(tmp_path)), _proxy(base))
        assert "sekret" not in str(refused.value)
        assert "user" not in str(refused.value)

    def test_a_docker_host_alias_base_names_the_host_url(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        def refused(*_: object, **__: object) -> None:
            raise urllib.error.URLError("refused")

        monkeypatch.setattr(urllib.request.OpenerDirector, "open", refused)
        with pytest.raises(RunRefusedError, match="container URL automatically") as refusal:
            refuse_dead_proxy(
                _on_litellm(_one(tmp_path)),
                _proxy("http://host.docker.internal:4000"),
            )
        assert "http://localhost:4000;" in str(refusal.value)

    def test_the_host_url_keeps_the_scheme_port_and_path(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        def refused(*_: object, **__: object) -> None:
            raise urllib.error.URLError("refused")

        monkeypatch.setattr(urllib.request.OpenerDirector, "open", refused)
        with pytest.raises(RunRefusedError, match="container URL automatically") as refusal:
            refuse_dead_proxy(
                _on_litellm(_one(tmp_path)),
                _proxy("https://Host.Docker.Internal:4000/v1"),
            )
        assert "use https://localhost:4000/v1;" in str(refusal.value)

    def test_the_probe_ignores_the_http_proxy_environment(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("HTTP_PROXY", f"http://127.0.0.1:{_closed_port()}")
        monkeypatch.setenv("http_proxy", f"http://127.0.0.1:{_closed_port()}")
        with _proxy_that_answers_404() as url:
            refuse_dead_proxy(_on_litellm(_one(tmp_path)), _proxy(url))

    def test_a_plan_without_a_litellm_agent_route_probes_nothing(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def fail(*_: object, **__: object) -> None:
            pytest.fail("the proxy was probed")

        monkeypatch.setattr(urllib.request.OpenerDirector, "open", fail)
        refuse_dead_proxy(_one(tmp_path), _proxy(f"http://127.0.0.1:{_closed_port()}"))
        refuse_dead_proxy(_on_litellm(_one(tmp_path)), _proxy(None))


class TestTheShadowedCredentialLine:
    """One INFO line per kind and set of names, before the first replicate."""

    BOTH: Mapping[str, str] = {"FAKE_PRIMARY_KEY": "a", "FAKE_SECONDARY_TOKEN": "b"}

    @staticmethod
    def _lines(caplog: pytest.LogCaptureFixture) -> list[str]:
        shadowed = [r for r in caplog.records if " are set; " in r.getMessage()]
        assert all(r.levelno == logging.INFO for r in shadowed), "the order is policy, not a warning"
        return [r.getMessage() for r in shadowed]

    async def test_two_set_variables_log_once_for_two_replicates(
        self, tmp_path: Path, fake_kind: Callable[[str], None], caplog: pytest.LogCaptureFixture
    ) -> None:
        fake_kind("CredentialedHarness")
        install_fake(tmp_path / "fake-bin", "clean")
        plan = compile_fake([fake_task(tmp_path / "tasks")], repeats=2)
        assert len(plan.tasks) == 2
        with caplog.at_level(logging.INFO, logger="coder_eval.pipeline.run"):
            await _run(tmp_path, plan, environ=self.BOTH)
        kind = plan.tasks[0].harness.kind
        assert self._lines(caplog) == [
            f"FAKE_PRIMARY_KEY and FAKE_SECONDARY_TOKEN are set; {kind} authenticates with FAKE_PRIMARY_KEY; "
            + "the agent does not see FAKE_SECONDARY_TOKEN"
        ]

    async def test_the_agent_launch_blanks_the_withheld_variable(
        self, tmp_path: Path, fake_kind: Callable[[str], None], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The second credential reaches the launch as ``""``; the first is not in the overlay."""
        fake_kind("CredentialedHarness")
        install_fake(tmp_path / "fake-bin", "clean")
        specs: list[LaunchSpec] = []

        def recording(*args: Any, **kwargs: Any) -> LaunchSpec:
            spec = launch_spec(*args, **kwargs)
            specs.append(spec)
            return spec

        monkeypatch.setattr(execute_module, "launch_spec", recording)
        _, outcome = await _run(tmp_path, _one(tmp_path), environ=self.BOTH)
        assert _outcomes(outcome) == [Outcome.COMPLETED]
        merged = [overlay(spec, {}) for spec in specs]
        assert [env.get("FAKE_SECONDARY_TOKEN") for env in merged] == [""]
        assert "FAKE_PRIMARY_KEY" not in merged[0]

    async def test_a_resume_that_runs_no_agent_does_not_log(
        self, tmp_path: Path, fake_kind: Callable[[str], None], caplog: pytest.LogCaptureFixture
    ) -> None:
        fake_kind("CredentialedHarness")
        install_fake(tmp_path / "fake-bin", "clean")
        plan = _one(tmp_path)
        run_dir = tmp_path / "run"
        await _run(tmp_path, plan, run_dir=run_dir, phases=EXECUTE_ONLY)
        with caplog.at_level(logging.INFO, logger="coder_eval.pipeline.run"):
            await _run(tmp_path, plan, run_dir=run_dir, environ=self.BOTH)
            await _run(tmp_path, plan, run_dir=run_dir, environ=self.BOTH)
        assert self._lines(caplog) == [], "the first resume only grades, the second skips"

    def test_a_docker_and_a_local_entry_of_one_kind_log_once(
        self, tmp_path: Path, fake_kind: Callable[[str], None], caplog: pytest.LogCaptureFixture
    ) -> None:
        """A docker entry inherits every declared name the host sets, as a local one does."""
        fake_kind("CredentialedHarness")
        local = _one(tmp_path).tasks[0]
        assert local.task is not None
        docker = DockerDriverConfig(image="img:1", env_passthrough=["FAKE_SECONDARY_TOKEN", "FAKE_TERTIARY_TOKEN"])
        sandbox = local.task.sandbox.model_copy(update={"driver": "docker", "docker": docker})
        on_docker = local.model_copy(update={"task": local.task.model_copy(update={"sandbox": sandbox})})
        environ = {"FAKE_PRIMARY_KEY": "a", "FAKE_SECONDARY_TOKEN": "b", "FAKE_TERTIARY_TOKEN": "c"}
        with caplog.at_level(logging.INFO, logger="coder_eval.pipeline.run"):
            run_module._log_shadowed_credentials([local, on_docker, local], environ)
        kind = local.harness.kind
        assert self._lines(caplog) == [
            f"FAKE_PRIMARY_KEY and FAKE_SECONDARY_TOKEN and FAKE_TERTIARY_TOKEN are set; {kind} authenticates with "
            + "FAKE_PRIMARY_KEY; the agent does not see FAKE_SECONDARY_TOKEN, FAKE_TERTIARY_TOKEN",
        ]

    async def test_one_set_variable_does_not_log(
        self, tmp_path: Path, fake_kind: Callable[[str], None], caplog: pytest.LogCaptureFixture
    ) -> None:
        fake_kind("CredentialedHarness")
        install_fake(tmp_path / "fake-bin", "clean")
        with caplog.at_level(logging.INFO, logger="coder_eval.pipeline.run"):
            await _run(tmp_path, _one(tmp_path), environ={"FAKE_PRIMARY_KEY": "a"})
        assert self._lines(caplog) == []


class TestTheFinishedHook:
    """The progress bar hears of every replicate, run, graded or skipped."""

    async def test_each_entry_is_reported_once_with_its_row_and_again_when_skipped(self, tmp_path: Path) -> None:
        install_fake(tmp_path / "fake-bin", "clean")
        files = [fake_task(tmp_path / "tasks", task_id=name) for name in ("a", "b")]
        plan = compile_fake(files, max_parallel=2)
        heard: list[tuple[ReplicateKey, RowSummary | None]] = []

        def record(key: ReplicateKey, row: RowSummary | None) -> None:
            heard.append((key, row))

        run_dir = tmp_path / "run"
        await _run(tmp_path, plan, run_dir=run_dir, on_finished=record)
        assert sorted(key.label for key, _ in heard) == sorted(entry.key.label for entry in plan.tasks)
        assert all(row is not None and row.key == key and row.status is FinalStatus.SUCCESS for key, row in heard)
        heard.clear()
        await _run(tmp_path, plan, run_dir=run_dir, on_finished=record)
        assert sorted(key.label for key, _ in heard) == sorted(entry.key.label for entry in plan.tasks)

    async def test_a_raising_hook_is_logged_and_the_run_still_ends(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        install_fake(tmp_path / "fake-bin", "clean")

        def broken(_key: ReplicateKey, _row: RowSummary | None) -> None:
            raise RuntimeError("the bar broke")

        with caplog.at_level(logging.ERROR, logger="coder_eval.pipeline.run"):
            _, outcome = await _run(tmp_path, _one(tmp_path), on_finished=broken)
        assert outcome.index.rows[0].status is FinalStatus.SUCCESS
        (failure,) = [r for r in caplog.records if r.exc_info is not None and "the bar broke" in str(r.exc_info[1])]
        assert failure.levelno == logging.ERROR

    async def test_a_replicate_that_could_not_run_is_reported_too(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        install_fake(tmp_path / "fake-bin", "clean")

        async def undecidable(*_: object) -> None:
            raise RuntimeError("no decision")

        monkeypatch.setattr(run_module._Replicate, "_decided", undecidable)
        heard: list[ReplicateKey] = []
        await _run(tmp_path, _one(tmp_path), on_finished=lambda key, _row: heard.append(key))
        assert len(heard) == 1


class TestTheEndLine:
    async def test_a_clean_replicate_logs_one_info_end_line(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        install_fake(tmp_path / "fake-bin", "clean")
        with caplog.at_level(logging.INFO, logger="coder_eval.pipeline.run"):
            _, outcome = await _run(tmp_path, _one(tmp_path))
        (record,) = _end_lines(caplog)
        row = outcome.index.rows[0]
        assert record.levelno == logging.INFO
        assert record.getMessage().startswith(f"finished: {row.status.value} ({row.category}) in ")
        assert record.replicate == row.key
        assert "Tip:" not in record.getMessage()

    async def test_a_crashed_replicate_logs_a_warning_with_its_category_and_no_tip(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        install_fake(tmp_path / "fake-bin", "crash")
        with caplog.at_level(logging.INFO, logger="coder_eval.pipeline.run"):
            _, outcome = await _run(tmp_path, _one(tmp_path))
        (record,) = _end_lines(caplog)
        row = outcome.index.rows[0]
        assert record.levelno == logging.WARNING
        assert record.getMessage().startswith(f"finished: {row.status.value} ({row.category}) in ")
        assert record.replicate == row.key
        assert f"; {ErrorCategory.AGENT_CRASH.value}: " in record.getMessage()
        assert "Tip:" not in record.getMessage()

    async def test_a_skipped_replicate_logs_no_end_line(self, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        install_fake(tmp_path / "fake-bin", "clean")
        plan = _one(tmp_path)
        run_dir = tmp_path / "run"
        await _run(tmp_path, plan, run_dir=run_dir)
        caplog.clear()
        with caplog.at_level(logging.INFO, logger="coder_eval.pipeline.run"):
            await run(
                admit(
                    plan,
                    RunOptions(phases=EXECUTE_AND_GRADE, resume=True, run_dir=run_dir),
                    RunStore(run_dir, redactor=Redactor()),
                    _session(tmp_path),
                ),
                _session(tmp_path),
            )
        assert any("is already done; skipped" in record.getMessage() for record in caplog.records)
        assert _end_lines(caplog) == []

    async def test_a_row_that_cannot_be_read_logs_one_error_and_the_run_goes_on(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        install_fake(tmp_path / "fake-bin", "clean")

        real = RunStore.row

        def unreadable(self: RunStore, key: ReplicateKey, **fields: Any) -> RowSummary:
            if sys._getframe(1).f_code.co_name == "_row":
                raise RunStoreError("the row is gone")
            return real(self, key, **fields)

        monkeypatch.setattr(RunStore, "row", unreadable)
        with caplog.at_level(logging.INFO, logger="coder_eval.pipeline.run"):
            await _run(tmp_path, _one(tmp_path))
        (record,) = _end_lines(caplog)
        assert record.levelno == logging.ERROR
        assert record.getMessage() == "finished, and its row could not be read"
        assert not any("could not be run at all" in line.getMessage() for line in caplog.records)


def _end_lines(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [record for record in caplog.records if record.getMessage().startswith("finished")]


@pytest.fixture(autouse=True)
def _replicate_on_records(caplog: pytest.LogCaptureFixture) -> None:
    """Note on each captured record which replicate it was logged as, as the CLI tag reads it."""

    def note(record: logging.LogRecord) -> bool:
        record.replicate = current_replicate.get()
        return True

    caplog.handler.addFilter(note)


class TestTheRunWideWarning:
    """A billing or auth error warns once while replicates are still to run."""

    @staticmethod
    def _run_wide(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
        return [record for record in caplog.records if " is run-wide: " in record.getMessage()]

    async def test_three_auth_errors_in_series_warn_once_after_the_first_end_line(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        install_fake(tmp_path / "fake-bin", "auth_error")
        plan = compile_fake([fake_task(tmp_path / "tasks")], repeats=3, max_parallel=1)
        with caplog.at_level(logging.INFO, logger="coder_eval.pipeline.run"):
            _, outcome = await _run(tmp_path, plan)
        assert {row.error_category for row in outcome.index.rows} == {ErrorCategory.AGENT_AUTH_ERROR}
        (record,) = self._run_wide(caplog)
        kind = plan.tasks[0].harness.kind
        assert record.levelno == logging.WARNING
        assert record.getMessage() == (
            f"agent_auth_error is run-wide: the 2 replicate(s) still to run on {kind} will likely fail the same way; "
            + "press Ctrl-C to stop"
        )
        first_end = next(i for i, r in enumerate(caplog.records) if r.getMessage().startswith("finished: "))
        assert caplog.records.index(record) == first_end + 1
        assert record.replicate == outcome.index.rows[0].key

    async def test_one_replicate_does_not_warn(self, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        install_fake(tmp_path / "fake-bin", "auth_error")
        with caplog.at_level(logging.INFO, logger="coder_eval.pipeline.run"):
            await _run(tmp_path, _one(tmp_path))
        assert self._run_wide(caplog) == []

    async def test_no_run_wide_error_does_not_warn(self, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        install_fake(tmp_path / "fake-bin", "clean")
        plan = compile_fake([fake_task(tmp_path / "tasks")], repeats=3, max_parallel=1)
        with caplog.at_level(logging.INFO, logger="coder_eval.pipeline.run"):
            await _run(tmp_path, plan)
        assert self._run_wide(caplog) == []

    async def test_a_stored_error_that_a_resume_skips_does_not_warn(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Only a replicate that executed in this run warns; a skipped row's error is old news."""
        install_fake(tmp_path / "fake-bin", "auth_error")
        plan = compile_fake([fake_task(tmp_path / "tasks")], repeats=2, max_parallel=1)
        run_dir = tmp_path / "run"
        store, _ = await _run(tmp_path, plan, run_dir=run_dir, phases=EXECUTE_ONLY)
        shutil.rmtree(store.replicate_dir(plan.tasks[1].key))
        caplog.clear()
        with caplog.at_level(logging.INFO, logger="coder_eval.pipeline.run"):
            _, outcome = await _run(tmp_path, plan, run_dir=run_dir, phases=EXECUTE_ONLY)
        assert len(outcome.index.rows) == 2
        assert self._run_wide(caplog) == [], "r1 is skipped with its stored error; r2 is the last to run"
