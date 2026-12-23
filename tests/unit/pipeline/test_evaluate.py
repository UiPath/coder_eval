"""Detached grading and resume over the fake CLI: `grade_stored`, `grade_path`, `run --resume`."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
from pathlib import Path
from typing import Any

import pytest

from coder_eval.env import grade_env as grade_env_module
from coder_eval.env import workspace as workspace_module
from coder_eval.env.build import RESERVED_OVERLAY_NAMES
from coder_eval.env.local import LocalEnvironment
from coder_eval.env.protocol import BuildError, EnvError
from coder_eval.env.steps import MockPathStep, NodeEnvStep, ReinstallStep
from coder_eval.env.workspace import REGRADE_DIR_PREFIX
from coder_eval.grading.live_cases import ToolCallSpec, trajectory_of
from coder_eval.kernel.digests import digest_tree
from coder_eval.pipeline import evaluate as evaluate_module
from coder_eval.pipeline import run as run_module
from coder_eval.pipeline.admit import RunRefusedError, admit, refuse_ungradable
from coder_eval.pipeline.evaluate import Adopt, Copy, OperatorTrust, RecordedTrust, grade_path, grade_stored
from coder_eval.pipeline.options import EXECUTE_AND_GRADE, EXECUTE_ONLY, RunOptions, RunPhase
from coder_eval.pipeline.recorded_gate import DetachedGradeError, RecordedCommandsRefusedError
from coder_eval.pipeline.redact import REDACTED, Redactor
from coder_eval.pipeline.run import RunResult, run
from coder_eval.pipeline.run_layout import ARTIFACTS_DIR, GRADES_JSONL, RUN_MD, TRAJECTORY_JSON
from coder_eval.pipeline.run_store import RunStore
from coder_eval.pipeline.session import Session
from coder_eval.pipeline.store_status import Executed, Graded
from coder_eval.schema.inputs.enums import PreservationMode
from coder_eval.schema.inputs.recorded_cli import RECORD_CLI_DIR, RECORD_CLI_LOG
from coder_eval.schema.inputs.routing import LiteLLMRoute
from coder_eval.schema.records.common import FailureBoundary, Measured, Outcome
from coder_eval.schema.records.grade import Grade
from coder_eval.schema.records.plan import Plan, Routes, TaskPlan
from coder_eval.schema.settings import Settings
from coder_eval.schema.status import FinalStatus
from coder_eval.testing.conformance import write_fake_cli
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


pytestmark = pytest.mark.usefixtures("fake_kind", "in_checkout")

HANG_WHILE_ASKED = """
    flag = os.path.join(os.path.dirname(os.path.abspath(__file__)), "hang-on")
    if os.path.exists("hang.me") and os.path.exists(flag):
        write(json.dumps({"ev": "turn_started", "id": "t1"}))
        while True:
            time.sleep(0.05)
    write(json.dumps({"ev": "turn_started", "id": "t1"}))
    write(json.dumps({"ev": "gen_start"}))
    write(json.dumps({"ev": "gen_end", "id": "m1"}))
    write(json.dumps({"ev": "turn_end"}))
    exit(0)
"""
"""A child that hangs in a workspace whose `pre_run` asked it to, while the test's flag is up."""

COUNT_PRE_RUN = [{"command": WRITE_PROOF}, {"command": "echo ran>> pre_runs.txt"}]
"""A `pre_run` that leaves a line per run, so a second run of it would show; no space before ``>>``,
so ``cmd.exe`` writes none."""

COUNT_POST_RUN = [{"command": "echo post>> post_runs.txt"}]
"""A `post_run` that leaves a line per run, written as `COUNT_PRE_RUN`'s."""


def _session(tmp_path: Path, fake_dir: Path | None = None, **environ: str) -> Session:
    """The fake agent's environ (plus ``environ``), settings that keep runs under ``tmp_path``, a fake home."""
    host = fake_environ(fake_dir or tmp_path / "fake-bin", tmp_path / "home") | environ
    return Session.from_environ(host, settings=Settings(runs_dir=tmp_path / "runs"), host_home=tmp_path / "home")


def _plan(tmp_path: Path, **fields: Any) -> Plan:
    return compile_fake([fake_task(tmp_path / "tasks", **fields)])


async def _run(
    tmp_path: Path, plan: Plan, *, phases: frozenset[RunPhase] = EXECUTE_AND_GRADE, resume: bool = False
) -> tuple[RunStore, RunResult]:
    install_fake(tmp_path / "fake-bin", "clean")
    store = RunStore(tmp_path / "run", redactor=Redactor())
    options = RunOptions(phases=phases, resume=resume, run_dir=store.run_dir if resume else None)
    session = _session(tmp_path)
    outcome = await run(admit(plan, options, store, session), session)
    return store, outcome


async def _evaluate(
    tmp_path: Path,
    store: RunStore,
    plan: Plan,
    *,
    allow_recorded_commands: bool = False,
    task: TaskPlan | None = None,
    **kwargs: Any,
) -> Grade | None:
    trust = OperatorTrust(task) if task is not None else RecordedTrust(allow_recorded_commands)
    options: dict[str, Any] = {"allow_host_grading": False, "trust": trust, "trigger": "evaluate"}
    session = _session(tmp_path)
    return await grade_stored(session, store, plan.tasks[0].key, environ=session.host_environ, **options | kwargs)


async def _timed_out(tmp_path: Path, routes: Routes) -> tuple[RunStore, Plan]:
    """An executed, ungraded replicate whose one turn hung past its one-second timeout."""
    base = _plan(tmp_path)
    entry = base.tasks[0]
    assert entry.task is not None
    assert entry.task.run_limits is not None
    limits = entry.task.run_limits.model_copy(update={"turn_timeout": 1})
    task = entry.task.model_copy(update={"run_limits": limits})
    plan = base.model_copy(update={"tasks": [entry.model_copy(update={"task": task, "routes": routes})]})
    install_fake(tmp_path / "fake-bin", "hang")
    store = RunStore(tmp_path / "run", redactor=Redactor())
    session = _session(tmp_path)
    await run(admit(plan, RunOptions(phases=EXECUTE_ONLY), store, session), session)
    execution = store.load(plan.tasks[0].key).execution
    assert execution is not None
    assert (execution.outcome, execution.cost.complete) == (Outcome.TIMEOUT, False)
    return store, plan


async def _grade_path(
    session: Session, plan: Plan, directory: Path, *, run_dir: Path | None = None, **kwargs: Any
) -> tuple[RunStore, Grade | None]:
    """`grade_path` into the store `admit_evaluate` would open: ``run_dir``, else ``<runs_dir>/<run_id>``."""
    store = session.store(run_dir or session.settings.runs_dir / plan.run_id)
    store.write_plan(plan)
    return store, await grade_path(session, store, plan, directory, **kwargs)


def _grades(store: RunStore, plan: Plan) -> list[Grade]:
    return store.load(plan.tasks[0].key).grades


class TestExecuteThenEvaluate:
    async def test_execute_then_evaluate_reaches_the_same_verdict_as_run(self, tmp_path: Path) -> None:
        ran_store, _ = await _run(tmp_path / "a", _plan(tmp_path / "a"))
        plan = _plan(tmp_path / "b")
        store, _ = await _run(tmp_path / "b", plan, phases=EXECUTE_ONLY)
        graded = await _evaluate(tmp_path / "b", store, plan)
        assert graded is not None
        ran = ran_store.load(ran_store.read_plan().tasks[0].key).grades[-1]
        assert (graded.verdict, graded.weighted_score) == (ran.verdict, ran.weighted_score)

    async def test_evaluate_upgrades_the_row_in_place_and_keeps_the_original(self, tmp_path: Path) -> None:
        plan = _plan(tmp_path)
        store, _ = await _run(tmp_path, plan)
        await _evaluate(tmp_path, store, plan)
        assert [grade.grader.trigger for grade in _grades(store, plan)] == ["run", "evaluate"]
        assert isinstance(store.status(plan.tasks[0].key), Graded)

    async def test_re_grade_carries_the_trajectory_not_an_empty_one(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        plan = _plan(tmp_path)
        store, _ = await _run(tmp_path, plan, phases=EXECUTE_ONLY)
        seen: list[object] = []
        real = evaluate_module.grade

        async def watching(*args: Any, **kwargs: Any) -> Any:
            seen.append(args[2])
            return await real(*args, **kwargs)

        monkeypatch.setattr(evaluate_module, "grade", watching)
        await _evaluate(tmp_path, store, plan)
        assert seen
        assert seen[0] == store.load(plan.tasks[0].key).trajectory

    async def test_evaluate_does_not_move_or_delete_the_graded_workspace(self, tmp_path: Path) -> None:
        plan = _plan(tmp_path)
        store, _ = await _run(tmp_path, plan)
        artifacts = store.replicate_dir(plan.tasks[0].key) / ARTIFACTS_DIR
        await _evaluate(tmp_path, store, plan)
        assert (artifacts / "proof.txt").read_text(encoding="utf-8") == "hello"

    @pytest.mark.parametrize("grade_fails", [False, True])
    async def test_a_stored_workspace_is_pruned_only_after_a_recorded_grade(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, grade_fails: bool
    ) -> None:
        """The detached grade prunes ``artifacts/`` as the in-run preserve does."""

        async def broken(*_args: Any, **_kwargs: Any) -> None:
            raise RuntimeError("the checker broke")

        plan = _plan(tmp_path)
        store, _ = await _run(tmp_path, plan, phases=EXECUTE_ONLY)
        artifacts = store.replicate_dir(plan.tasks[0].key) / ARTIFACTS_DIR
        (artifacts / "node_modules" / "pkg").mkdir(parents=True)
        (artifacts / ".npm-prefix" / "x").mkdir(parents=True)
        if grade_fails:
            monkeypatch.setattr("coder_eval.pipeline.grade.check_all", broken)
        graded = await _evaluate(tmp_path, store, plan)
        assert (graded is None) is grade_fails
        assert (artifacts / "node_modules" / "pkg").is_dir() is grade_fails
        assert (artifacts / ".npm-prefix" / "x").is_dir() is grade_fails
        assert (artifacts / "proof.txt").read_text(encoding="utf-8") == "hello"

    async def test_a_re_grade_with_a_task_file_keeps_the_trees_the_executed_task_declared(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The prune keeps the union, so a later grade of the stored plan installs nothing."""

        async def no_install(*_args: Any) -> None:
            return None

        monkeypatch.setattr(NodeEnvStep, "apply", no_install)
        plan = _plan(tmp_path, sandbox={"driver": "tempdir", "python": None, "node": {"env_packages": ["left-pad"]}})
        store, _ = await _run(tmp_path, plan, phases=EXECUTE_ONLY)
        artifacts = store.replicate_dir(plan.tasks[0].key) / ARTIFACTS_DIR
        (artifacts / "node_modules" / "left-pad").mkdir(parents=True)
        (artifacts / ".npm-prefix" / "x").mkdir(parents=True)
        operator = _plan(tmp_path / "edited")
        graded = await _evaluate(tmp_path, store, plan, task=operator.tasks[0])
        assert graded is not None
        assert (artifacts / "node_modules" / "left-pad").is_dir(), "the executed task declared node_modules"
        assert not (artifacts / ".npm-prefix").exists(), "neither task declared .npm-prefix"

    async def test_a_workspace_named_by_the_operator_is_never_pruned(self, tmp_path: Path) -> None:
        plan = _plan(tmp_path)
        store, _ = await _run(tmp_path, plan, phases=EXECUTE_ONLY)
        elsewhere = tmp_path / "elsewhere"
        (elsewhere / "node_modules" / "pkg").mkdir(parents=True)
        graded = await _evaluate(tmp_path, store, plan, workspace=elsewhere)
        assert graded is not None
        assert (elsewhere / "node_modules" / "pkg").is_dir()

    async def test_grading_the_same_run_twice_reaches_the_same_verdict(self, tmp_path: Path) -> None:
        plan = _plan(tmp_path)
        store, _ = await _run(tmp_path, plan, phases=EXECUTE_ONLY)
        first = await _evaluate(tmp_path, store, plan)
        second = await _evaluate(tmp_path, store, plan)
        assert first is not None
        assert second is not None
        assert first.verdict == second.verdict
        assert [(one.score, one.passed) for one in first.criteria] == [
            (one.score, one.passed) for one in second.criteria
        ]

    async def test_evaluate_grades_the_directory_named_by_workspace(self, tmp_path: Path) -> None:
        plan = _plan(tmp_path)
        store, _ = await _run(tmp_path, plan, phases=EXECUTE_ONLY)
        elsewhere = tmp_path / "elsewhere"
        elsewhere.mkdir()
        graded = await _evaluate(tmp_path, store, plan, workspace=elsewhere)
        assert graded is not None
        assert (graded.grader.workspace, graded.verdict) == ("path", "FAIL"), "no proof.txt there"

    async def test_an_explicit_task_file_over_a_run_dir_grades_with_the_given_criteria(self, tmp_path: Path) -> None:
        plan = _plan(tmp_path)
        store, _ = await _run(tmp_path, plan)
        edited = _plan(
            tmp_path / "edited",
            success_criteria=[{"type": "file_exists", "path": "never.txt", "description": "a file nobody wrote"}],
        )
        graded = await _evaluate(tmp_path, store, plan, task=edited.tasks[0])
        assert graded is not None
        assert graded.verdict == "FAIL"
        assert edited.tasks[0].task is not None
        assert graded.grader.success_criteria == edited.tasks[0].task.success_criteria
        assert _grades(store, plan)[0].grader.success_criteria is None

    async def test_a_task_file_with_the_stored_criteria_records_none(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Only the criteria decide: another prompt is named in the warning, and the grade reads the plan's."""
        plan = _plan(tmp_path)
        store, _ = await _run(tmp_path, plan)
        reworded = _plan(tmp_path / "reworded", initial_prompt="something else")
        with caplog.at_level(logging.WARNING):
            graded = await _evaluate(tmp_path, store, plan, task=reworded.tasks[0])
        assert graded is not None
        assert graded.grader.success_criteria is None
        assert "differs from the task the run executed (criteria the same)" in caplog.text

    async def test_a_key_with_no_execution_record_is_refused_with_the_reason(self, tmp_path: Path) -> None:
        plan = _plan(tmp_path)
        store = RunStore(tmp_path / "run", redactor=Redactor())
        store.write_plan(plan)
        with pytest.raises(DetachedGradeError, match="holds no readable execution record"):
            await _evaluate(tmp_path, store, plan)

    async def test_a_failed_build_is_refused_with_the_reason(self, tmp_path: Path) -> None:
        """As `run` writes no grade line for it (arch#pipeline): no agent ran, nothing is graded."""
        plan = _plan(tmp_path, pre_run=[{"command": "exit 7", "fail_on_error": True}])
        store, _ = await _run(tmp_path, plan, phases=EXECUTE_ONLY)
        with pytest.raises(DetachedGradeError, match="failed its build"):
            await _evaluate(tmp_path, store, plan)

    async def test_a_task_file_refused_at_plan_is_refused_with_the_reason(self, tmp_path: Path) -> None:
        files = [fake_task(tmp_path / "tasks", "schema_bad", agnet={}), fake_task(tmp_path / "tasks")]
        plan = compile_fake(files, refusals_as_rows=True)
        assert plan.tasks[0].task is None
        store, _ = await _run(tmp_path, plan, phases=EXECUTE_ONLY)
        with pytest.raises(DetachedGradeError, match="refused at plan: nothing ran"):
            await _evaluate(tmp_path, store, plan)
        assert not (store.replicate_dir(plan.tasks[0].key) / GRADES_JSONL).exists()

    async def test_a_row_that_kept_no_workspace_is_refused_with_the_reason(self, tmp_path: Path) -> None:
        plan = compile_fake([fake_task(tmp_path / "tasks")], preservation_mode=PreservationMode.NONE)
        store, _ = await _run(tmp_path, plan, phases=EXECUTE_ONLY)
        with pytest.raises(DetachedGradeError, match="kept no workspace"):
            await _evaluate(tmp_path, store, plan)

    async def test_an_explicit_task_file_that_differs_is_named_in_a_warning(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        plan = _plan(tmp_path)
        store, _ = await _run(tmp_path, plan)
        edited = _plan(
            tmp_path / "edited",
            success_criteria=[{"type": "file_exists", "path": "never.txt", "description": "a file nobody wrote"}],
        )
        with caplog.at_level(logging.WARNING):
            await _evaluate(tmp_path, store, plan, task=edited.tasks[0])
        assert "differs from the task the run executed (criteria different: the grade records them)" in caplog.text

    async def test_a_re_grade_does_not_truncate_the_runs_own_task_log(self, tmp_path: Path) -> None:
        plan = _plan(tmp_path)
        store, _ = await _run(tmp_path, plan)
        log = store.task_log_path(plan.tasks[0].key)
        before = log.read_text(encoding="utf-8") if log.exists() else None
        await _evaluate(tmp_path, store, plan)
        assert (log.read_text(encoding="utf-8") if log.exists() else None) == before


WRITES = [
    {"type": "file_exists", "path": "out.txt", "description": "out"},
    {"type": "run_command", "command": touch("out.txt"), "description": "touch"},
]
"""A read that a second grade would pass if the first grade's write stayed, and that write."""


class TestADetachedGradeReadsACopy:
    """No criterion of a detached grade writes into `artifacts/` (ADR 0011#detached-grade-reads-copy)."""

    async def test_a_detached_grade_writes_nothing_into_artifacts(self, tmp_path: Path) -> None:
        plan = _plan(tmp_path, success_criteria=WRITES)
        store, _ = await _run(tmp_path, plan, phases=EXECUTE_ONLY)
        artifacts = store.replicate_dir(plan.tasks[0].key) / ARTIFACTS_DIR
        before = digest_tree(artifacts)
        first = await _evaluate(tmp_path, store, plan, allow_recorded_commands=True)
        second = await _evaluate(tmp_path, store, plan, allow_recorded_commands=True)
        assert first is not None
        assert second is not None
        assert [c.score for c in first.criteria] == [c.score for c in second.criteria]
        assert first.criteria[0].score == Measured(value=0.0)
        assert (first.grader.workspace, second.grader.workspace) == ("snapshot", "snapshot")
        assert not (artifacts / "out.txt").exists()
        assert digest_tree(artifacts) == before

    async def test_a_link_into_artifacts_is_not_written_through(self, tmp_path: Path) -> None:
        criteria = [{"type": "run_command", "command": touch("out_link/written"), "description": "w"}]
        plan = _plan(tmp_path, success_criteria=criteria)
        store, _ = await _run(tmp_path, plan, phases=EXECUTE_ONLY)
        artifacts = store.replicate_dir(plan.tasks[0].key) / ARTIFACTS_DIR
        (artifacts / "real_dir").mkdir()
        (artifacts / "out_link").symlink_to(artifacts / "real_dir")
        graded = await _evaluate(tmp_path, store, plan, allow_recorded_commands=True)
        assert graded is not None
        assert not (artifacts / "real_dir" / "written").exists()

    @pytest.mark.parametrize("grade_fails", [False, True], ids=["recorded", "grade_failed"])
    async def test_the_copy_outlives_the_grade_environment_and_is_removed_after_it(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, grade_fails: bool
    ) -> None:
        """The environment stops first (a docker uid image gives its files back there), then the copy goes."""
        at_stop: list[tuple[Path, bool]] = []
        real_stop = LocalEnvironment.stop

        async def recording(env: LocalEnvironment) -> None:
            root = Path(str(env.workspace_root))
            at_stop.append((root, await asyncio.to_thread(root.is_dir)))
            await real_stop(env)

        async def broken(*_args: Any, **_kwargs: Any) -> None:
            raise RuntimeError("the checker broke")

        plan = _plan(tmp_path)
        store, _ = await _run(tmp_path, plan, phases=EXECUTE_ONLY)
        monkeypatch.setattr(LocalEnvironment, "stop", recording)
        if grade_fails:
            monkeypatch.setattr("coder_eval.pipeline.grade.check_all", broken)
        graded = await _evaluate(tmp_path, store, plan)
        assert (graded is None) is grade_fails
        [(copy, existed)] = at_stop
        assert copy.parent.name.startswith(REGRADE_DIR_PREFIX)
        assert existed
        assert not await asyncio.to_thread(copy.parent.exists)

    async def test_an_operator_workspace_is_graded_in_place(self, tmp_path: Path) -> None:
        plan = _plan(tmp_path, success_criteria=WRITES)
        store, _ = await _run(tmp_path, plan, phases=EXECUTE_ONLY)
        elsewhere = tmp_path / "elsewhere"
        elsewhere.mkdir()
        graded = await _evaluate(tmp_path, store, plan, allow_recorded_commands=True, workspace=elsewhere)
        assert graded is not None
        assert graded.grader.workspace == "path"
        assert (elsewhere / "out.txt").exists()


class TestTheHandOver:
    """ADR 0012#grade-commands-run-as-agent: a uid grade command must own the copy it grades."""

    @pytest.mark.parametrize("grade_raises", [False, True], ids=["graded", "grade_raised"])
    async def test_the_grade_runs_between_the_hand_over_and_the_give_back(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, grade_raises: bool
    ) -> None:
        events: list[tuple[str, object]] = []
        real_grade = evaluate_module.grade

        async def hand_over(_env: LocalEnvironment, build: object) -> None:
            events.append(("hand_over", build))

        async def give_back(_env: LocalEnvironment) -> None:
            events.append(("give_back", None))

        async def watching(*args: Any, **kwargs: Any) -> Grade | None:
            events.append(("grade", args[4]))
            if grade_raises:
                raise RuntimeError("the grade broke")
            return await real_grade(*args, **kwargs)

        plan = _plan(tmp_path)
        store, _ = await _run(tmp_path, plan, phases=EXECUTE_ONLY)
        monkeypatch.setattr(LocalEnvironment, "hand_over", hand_over)
        monkeypatch.setattr(LocalEnvironment, "give_back", give_back)
        monkeypatch.setattr(evaluate_module, "grade", watching)
        if grade_raises:
            with pytest.raises(RuntimeError, match="the grade broke"):
                await _evaluate(tmp_path, store, plan)
        else:
            assert await _evaluate(tmp_path, store, plan) is not None
        names = [name for name, _ in events]
        assert names[:3] == ["hand_over", "grade", "give_back"], names
        assert events[0][1] is events[1][1], "the build handed over is the one graded"


class TestTheSetupAndTeardownPhases:
    async def test_a_detached_grade_does_not_re_run_pre_run_against_the_workspace(self, tmp_path: Path) -> None:
        plan = _plan(tmp_path, pre_run=COUNT_PRE_RUN)
        store, _ = await _run(tmp_path, plan, phases=EXECUTE_ONLY)
        await _evaluate(tmp_path, store, plan)
        counted = store.replicate_dir(plan.tasks[0].key) / ARTIFACTS_DIR / "pre_runs.txt"
        assert counted.read_text(encoding="utf-8").splitlines() == ["ran"]

    async def test_execute_runs_post_run(self, tmp_path: Path) -> None:
        """``post_run`` runs at the end of `execute`, which grades nothing (ADR 0011#post-run-belongs-execute)."""
        plan = _plan(tmp_path, post_run=COUNT_POST_RUN)
        store, _ = await _run(tmp_path, plan, phases=EXECUTE_ONLY)
        execution = store.load(plan.tasks[0].key).execution
        assert execution is not None
        assert execution.post_run[0].command == COUNT_POST_RUN[0]["command"]

    async def test_a_second_grade_does_not_run_post_run_again(self, tmp_path: Path) -> None:
        plan = _plan(tmp_path, post_run=COUNT_POST_RUN)
        store, _ = await _run(tmp_path, plan)
        await _evaluate(tmp_path, store, plan)
        counted = store.replicate_dir(plan.tasks[0].key) / ARTIFACTS_DIR / "post_runs.txt"
        assert counted.read_text(encoding="utf-8").splitlines() == ["post"]


class TestResume:
    async def test_run_resume_grades_the_ungraded_rows_it_finds(self, tmp_path: Path) -> None:
        plan = _plan(tmp_path)
        store, _ = await _run(tmp_path, plan, phases=EXECUTE_ONLY)
        _, outcome = await _run(tmp_path, plan, resume=True)
        assert [grade.grader.trigger for grade in _grades(store, plan)] == ["resume"]
        assert outcome.exit_code() == 0

    async def test_a_replicate_the_detached_grade_refuses_stays_not_graded(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        plan = compile_fake([fake_task(tmp_path / "tasks")], repeats=2)
        store, _ = await _run(tmp_path, plan, phases=EXECUTE_ONLY)
        refused = plan.tasks[0].key
        real = run_module.grade_stored

        async def refusing(session: Session, store: RunStore, key: Any, **kwargs: Any) -> Grade | None:
            if key == refused:
                raise DetachedGradeError("the stored row cannot be graded")
            return await real(session, store, key, **kwargs)

        monkeypatch.setattr(run_module, "grade_stored", refusing)
        with caplog.at_level(logging.INFO, logger=run_module.__name__):
            _, outcome = await _run(tmp_path, plan, resume=True)
        by_replicate = {row.key.replicate: row.status for row in outcome.index.rows}
        assert by_replicate == {0: FinalStatus.NOT_GRADED, 1: FinalStatus.SUCCESS}
        assert store.load(refused).grades == ()
        assert [grade.grader.trigger for grade in store.load(plan.tasks[1].key).grades] == ["resume"]
        assert f"{refused} is not graded on resume: the stored row cannot be graded" in caplog.text

    async def test_run_resume_does_not_re_execute_the_agent(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        plan = _plan(tmp_path)
        await _run(tmp_path, plan, phases=EXECUTE_ONLY)
        executed: list[object] = []
        real = run_module.execute

        async def counted(*args: Any, **kwargs: Any) -> Any:
            executed.append(args[0])
            return await real(*args, **kwargs)

        monkeypatch.setattr(run_module, "execute", counted)
        await _run(tmp_path, plan, resume=True)
        assert executed == []

    async def test_a_resumed_cancelled_run_re_executes_only_what_did_not_finish(self, tmp_path: Path) -> None:
        """A finished row is graded, an unfinished one executed, nothing twice."""
        files = [fake_task(tmp_path / "tasks", "done"), fake_task(tmp_path / "tasks", "cut")]
        plan = compile_fake(files)
        store, _ = await _run(tmp_path, plan, phases=EXECUTE_ONLY)
        cut = plan.tasks[1].key
        store.replicate_dir(cut).joinpath("execution.json").unlink()
        _, outcome = await _run(tmp_path, plan, resume=True)
        by_task = {row.key.task_id: row.outcome for row in outcome.index.rows}
        assert by_task == {"done": "COMPLETED", "cut": "COMPLETED"}
        assert [grade.grader.trigger for grade in store.load(plan.tasks[0].key).grades] == ["resume"]
        assert [grade.grader.trigger for grade in store.load(cut).grades] == ["run"]
        assert (store.replicate_dir(cut).parent / "00.aborted-1").is_dir(), "the unfinished attempt is kept aside"

    async def test_a_run_cancelled_mid_corpus_resumes_without_re_executing_finished_rows(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """With a real cancellation, the finished row is never executed again."""
        monkeypatch.setattr(run_module, "start_order", lambda plan: list(plan.tasks))
        fake_dir = tmp_path / "fake-bin"
        write_fake_cli(fake_dir, FAKE_EXECUTABLE, body=HANG_WHILE_ASKED, version=FAKE_VERSION)
        (fake_dir / "hang-on").touch()
        files = [
            fake_task(tmp_path / "tasks", "done"),
            fake_task(tmp_path / "tasks", "cut", pre_run=[*COUNT_PRE_RUN[:1], {"command": touch("hang.me")}]),
        ]
        plan = compile_fake(files)
        store = RunStore(tmp_path / "run", redactor=Redactor())
        options = RunOptions(run_dir=store.run_dir, resume=True)
        session = _session(tmp_path, fake_dir)
        running = asyncio.create_task(run(admit(plan, options, store, session), session))
        async with asyncio.timeout(30):
            while not store.stream_path(plan.tasks[1].key).exists():  # noqa: ASYNC110 — no event to wait on
                await asyncio.sleep(0.05)
        await asyncio.sleep(0.3)
        running.cancel()
        assert (await running).interrupted
        executed: list[str] = []
        real = run_module.execute

        async def counted(task_plan: Any, **kwargs: Any) -> Any:
            executed.append(task_plan.key.task_id)
            return await real(task_plan, **kwargs)

        monkeypatch.setattr(run_module, "execute", counted)
        (fake_dir / "hang-on").unlink()
        outcome = await run(admit(plan, options, store, session), session)
        assert executed == ["cut"]
        assert [row.outcome for row in outcome.index.rows] == ["COMPLETED", "COMPLETED"]
        assert outcome.exit_code() == 0

    async def test_execute_resume_treats_an_executed_row_as_done(self, tmp_path: Path) -> None:
        plan = _plan(tmp_path)
        store, _ = await _run(tmp_path, plan, phases=EXECUTE_ONLY)
        await _run(tmp_path, plan, phases=EXECUTE_ONLY, resume=True)
        assert isinstance(store.status(plan.tasks[0].key), Executed)

    async def test_execute_still_exits_zero_with_every_row_ungraded(self, tmp_path: Path) -> None:
        _, outcome = await _run(tmp_path, _plan(tmp_path), phases=EXECUTE_ONLY)
        assert outcome.exit_code() == 0

    async def test_run_resume_exits_non_zero_when_it_cannot_grade(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        plan = _plan(tmp_path)
        await _run(tmp_path, plan, phases=EXECUTE_ONLY)

        async def edited(_prepared: object) -> None:
            raise EnvError("reference modified during grading")

        monkeypatch.setattr("coder_eval.pipeline.grade.verify_reference", edited)
        _, outcome = await _run(tmp_path, plan, resume=True)
        assert outcome.exit_code() == 1

    async def test_run_resume_keeps_the_row_regradeable_when_grading_crashes(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        plan = _plan(tmp_path)
        store, _ = await _run(tmp_path, plan, phases=EXECUTE_ONLY)

        async def edited(_prepared: object) -> None:
            raise EnvError("reference modified during grading")

        with monkeypatch.context() as patched:
            patched.setattr("coder_eval.pipeline.grade.verify_reference", edited)
            await _run(tmp_path, plan, resume=True)
        assert isinstance(store.status(plan.tasks[0].key), Executed)
        _, outcome = await _run(tmp_path, plan, resume=True)
        assert isinstance(store.status(plan.tasks[0].key), Graded)
        assert outcome.exit_code() == 0

    async def test_run_resume_reports_a_failing_verdict_and_exits_non_zero(self, tmp_path: Path) -> None:
        missing = [{"type": "file_exists", "path": "never.txt", "description": "a file nobody wrote"}]
        plan = _plan(tmp_path, success_criteria=missing)
        await _run(tmp_path, plan, phases=EXECUTE_ONLY)
        _, outcome = await _run(tmp_path, plan, resume=True)
        assert outcome.exit_code() == 1


class TestAPlainDirectory:
    async def test_evaluate_still_grades_a_plain_directory(self, tmp_path: Path) -> None:
        directory = tmp_path / "work"
        directory.mkdir()
        (directory / "proof.txt").write_text("hello", encoding="utf-8")
        (directory / "node_modules" / "pkg").mkdir(parents=True)
        task = fake_task(tmp_path / "tasks")
        store, graded = await _grade_path(
            _session(tmp_path),
            compile_fake([task]),
            directory,
            environ=fake_environ(tmp_path / "fake-bin", tmp_path / "home"),
            mode=Adopt(),
        )
        assert graded is not None
        assert (graded.verdict, graded.grader.workspace, graded.grader.trigger) == ("PASS", "path", "evaluate")
        row = store.reindex().rows[0]
        assert row.outcome == "COMPLETED"
        assert row.status == "SUCCESS"
        assert (directory / "node_modules" / "pkg").is_dir(), "an in-place grade never prunes the operator's directory"

    async def test_a_detached_grade_redacts_with_the_sessions_redactor(self, tmp_path: Path) -> None:
        secret = "caller-" + "s" * 12
        directory = tmp_path / "work"
        directory.mkdir()
        (directory / "proof.txt").write_text("hello", encoding="utf-8")
        store, _ = await _grade_path(
            _session(tmp_path, CUSTOM_TOKEN=secret),
            compile_fake([fake_task(tmp_path / "tasks")]),
            directory,
            environ=fake_environ(tmp_path / "fake-bin", tmp_path / "home"),
            mode=Adopt(),
        )
        written = store.write_report(RUN_MD, f"the key is {secret}")
        assert written.read_text(encoding="utf-8") == f"the key is {REDACTED}"

    async def test_a_trajectory_criterion_without_a_trajectory_fails_the_row(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """The file check passes, the guard cannot run, and the row fails with a warning."""
        directory = tmp_path / "work"
        directory.mkdir()
        (directory / "proof.txt").write_text("hello", encoding="utf-8")
        listed = {"type": "command_executed", "command_pattern": "ls", "min_count": 1, "description": "listed ls"}
        proof = {"type": "file_exists", "path": "proof.txt", "description": "proof"}
        task = fake_task(tmp_path / "tasks", success_criteria=[proof, listed])
        with caplog.at_level(logging.WARNING, logger=evaluate_module.__name__):
            store, graded = await _grade_path(
                _session(tmp_path),
                compile_fake([task]),
                directory,
                environ=fake_environ(tmp_path / "fake-bin", tmp_path / "home"),
                mode=Adopt(),
            )
        assert graded is not None
        assert graded.verdict == "FAIL"
        assert store.reindex().rows[0].status == "FAILURE"
        (warning,) = [r.getMessage() for r in caplog.records if r.name == evaluate_module.__name__]
        assert "command_executed (listed ls)" in warning
        assert "--trajectory" in warning

    async def test_a_passing_grade_logs_no_missing_evidence(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        directory = tmp_path / "work"
        directory.mkdir()
        (directory / "proof.txt").write_text("hello", encoding="utf-8")
        with caplog.at_level(logging.WARNING, logger=evaluate_module.__name__):
            await _grade_path(
                _session(tmp_path),
                compile_fake([fake_task(tmp_path / "tasks")]),
                directory,
                environ=fake_environ(tmp_path / "fake-bin", tmp_path / "home"),
                mode=Adopt(),
            )
        assert [r for r in caplog.records if r.name == evaluate_module.__name__ and r.levelno >= logging.WARNING] == []

    async def test_a_given_trajectory_is_stored_and_graded(self, tmp_path: Path) -> None:
        """A given trajectory is stored as the replicate's and graded against; without one, none is stored."""
        directory = tmp_path / "work"
        directory.mkdir()
        (directory / "proof.txt").write_text("hello", encoding="utf-8")
        ran = [{"type": "command_executed", "tool_name": "Bash", "command_pattern": "ls", "description": "listed"}]
        task = fake_task(tmp_path / "tasks", success_criteria=ran)
        common: dict[str, Any] = {
            "environ": fake_environ(tmp_path / "fake-bin", tmp_path / "home"),
            "mode": Adopt(),
        }
        trajectory = trajectory_of([ToolCallSpec(tool="Bash", parameters={"command": "ls"})])
        store, graded = await _grade_path(
            _session(tmp_path),
            compile_fake([task]),
            directory,
            run_dir=tmp_path / "with",
            trajectory=trajectory,
            **common,
        )
        assert graded is not None
        assert graded.verdict == "PASS"
        assert store.load(store.read_plan().tasks[0].key).trajectory == trajectory
        bare, ungraded = await _grade_path(
            _session(tmp_path), compile_fake([task]), directory, run_dir=tmp_path / "without", **common
        )
        assert ungraded is not None
        assert ungraded.verdict == "FAIL"
        assert not (bare.replicate_dir(bare.read_plan().tasks[0].key) / TRAJECTORY_JSON).exists()

    async def test_the_flag_decides_adopt_versus_setup_on_a_work_dir(self, tmp_path: Path) -> None:
        """In place adopts the directory as it is; a copy is built from it and `post_run` runs there."""
        directory = tmp_path / "work"
        directory.mkdir()
        (directory / "proof.txt").write_text("hello", encoding="utf-8")
        task = fake_task(tmp_path / "tasks", post_run=COUNT_POST_RUN)
        common: dict[str, Any] = {"environ": fake_environ(tmp_path / "fake-bin", tmp_path / "home")}
        await _grade_path(
            _session(tmp_path),
            compile_fake([task]),
            directory,
            mode=Adopt(),
            run_dir=tmp_path / "a",
            **common,
        )
        assert not (directory / "post_runs.txt").exists()
        store, _ = await _grade_path(
            _session(tmp_path),
            compile_fake([task]),
            directory,
            mode=Copy(keep=True),
            run_dir=tmp_path / "b",
            **common,
        )
        kept = store.replicate_dir(store.read_plan().tasks[0].key) / ARTIFACTS_DIR
        assert (kept / "post_runs.txt").read_text(encoding="utf-8").splitlines() == ["post"]
        assert not (directory / "post_runs.txt").exists(), "the original is never touched by a copy grade"

    async def test_an_in_place_grade_of_a_record_cli_task_keeps_the_directorys_own_log(self, tmp_path: Path) -> None:
        """No stream, so ADR 0011#final-grade-writes-recorder-log leaves the operator's `cli_mocks/` as it is."""
        directory = tmp_path / "work"
        (directory / RECORD_CLI_DIR).mkdir(parents=True)
        log = directory / RECORD_CLI_LOG
        log.write_text('{"tool": "uip", "argv": ["uip", "x"], "exit": 0}\n', encoding="utf-8")
        before = log.read_bytes()
        reads_the_log = shell_python(f"import sys; sys.exit(not open('{RECORD_CLI_LOG}').read())")
        task = fake_task(
            tmp_path / "tasks",
            sandbox={"driver": "tempdir", "python": None, "record_cli": [{"tool": "uip"}]},
            success_criteria=[{"type": "run_command", "command": reads_the_log, "description": "reads the log"}],
        )
        _, graded = await _grade_path(
            _session(tmp_path),
            compile_fake([task]),
            directory,
            environ=fake_environ(tmp_path / "fake-bin", tmp_path / "home"),
            mode=Adopt(),
        )
        assert graded is not None
        assert graded.verdict == "PASS", graded.criteria
        assert sorted(path.name for path in (directory / RECORD_CLI_DIR).iterdir()) == ["calls.jsonl"]
        assert log.read_bytes() == before

    @pytest.mark.parametrize("grade_fails", [False, True])
    async def test_a_kept_copy_is_pruned_only_after_a_recorded_grade(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, grade_fails: bool
    ) -> None:
        """A copy no grade recorded keeps its trees for the next grade."""

        async def broken(*_args: Any, **_kwargs: Any) -> None:
            raise RuntimeError("the checker broke")

        if grade_fails:
            monkeypatch.setattr("coder_eval.pipeline.grade.check_all", broken)
        directory = tmp_path / "work"
        directory.mkdir()
        (directory / "proof.txt").write_text("hello", encoding="utf-8")
        store, graded = await _grade_path(
            _session(tmp_path),
            compile_fake([fake_task(tmp_path / "tasks", post_run=[{"command": make_dirs("web/node_modules/pkg")}])]),
            directory,
            environ=fake_environ(tmp_path / "fake-bin", tmp_path / "home"),
            mode=Copy(keep=True),
        )
        assert (graded is None) is grade_fails
        kept = store.replicate_dir(store.read_plan().tasks[0].key) / ARTIFACTS_DIR
        assert (kept / "web" / "node_modules" / "pkg").is_dir() is grade_fails

    async def test_a_copy_grade_leaves_the_runs_artifacts_pointer_alone(self, tmp_path: Path) -> None:
        plan = _plan(tmp_path)
        store, _ = await _run(tmp_path, plan)
        artifacts = store.replicate_dir(plan.tasks[0].key) / ARTIFACTS_DIR
        before = sorted(path.name for path in artifacts.iterdir())
        await _grade_path(
            _session(tmp_path),
            compile_fake([fake_task(tmp_path / "tasks")]),
            artifacts,
            environ=fake_environ(tmp_path / "fake-bin", tmp_path / "home"),
            mode=Copy(keep=False),
            run_dir=tmp_path / "copy",
        )
        assert sorted(path.name for path in artifacts.iterdir()) == before
        assert len(_grades(store, plan)) == 1


class TestGradeBuild:
    """Every grade builds its workspace in one place, and installs lost trees there."""

    @staticmethod
    def _recording(monkeypatch: pytest.MonkeyPatch) -> list[tuple[Path, list[str]]]:
        """Replace `ReinstallStep` with a recorder of the workspace it saw and what was in it."""
        seen: list[tuple[Path, list[str]]] = []

        async def recorder(_self: Any, _env: Any, build: Any) -> None:
            root = Path(str(build.root))
            names = await asyncio.to_thread(lambda: sorted(path.name for path in root.iterdir()))
            seen.append((root, names))

        monkeypatch.setattr(ReinstallStep, "apply", recorder)
        return seen

    @staticmethod
    def _directory(tmp_path: Path) -> Path:
        directory = tmp_path / "work"
        directory.mkdir()
        (directory / "proof.txt").write_text("hello", encoding="utf-8")
        return directory

    async def test_a_copy_grade_installs_after_the_copy_and_before_post_run(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        seen = self._recording(monkeypatch)
        directory = self._directory(tmp_path)
        store, graded = await _grade_path(
            _session(tmp_path),
            compile_fake([fake_task(tmp_path / "tasks", post_run=COUNT_POST_RUN)]),
            directory,
            environ=fake_environ(tmp_path / "fake-bin", tmp_path / "home"),
            mode=Copy(keep=True),
        )
        assert graded is not None
        kept = store.replicate_dir(store.read_plan().tasks[0].key) / ARTIFACTS_DIR
        assert [names for _, names in seen] == [["proof.txt"]]
        assert seen[0][0].resolve() != directory.resolve()
        assert (kept / "post_runs.txt").is_file()

    async def test_an_in_place_grade_installs_without_copying(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        seen = self._recording(monkeypatch)
        directory = self._directory(tmp_path)
        await _grade_path(
            _session(tmp_path),
            compile_fake([fake_task(tmp_path / "tasks", post_run=COUNT_POST_RUN)]),
            directory,
            environ=fake_environ(tmp_path / "fake-bin", tmp_path / "home"),
            mode=Adopt(),
        )
        assert [(root.resolve(), names) for root, names in seen] == [(directory.resolve(), ["proof.txt"])]
        assert not (directory / "post_runs.txt").exists()

    async def test_a_stored_grade_goes_through_the_same_build(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """No filtered copy and no `post_run`: the build sees the unfiltered copy of `artifacts/`, and the
        recorded `post_run` ran once, under `execute`."""
        plan = _plan(tmp_path, post_run=COUNT_POST_RUN)
        store, _ = await _run(tmp_path, plan, phases=EXECUTE_ONLY)
        seen = self._recording(monkeypatch)
        assert await _evaluate(tmp_path, store, plan) is not None
        artifacts = store.replicate_dir(plan.tasks[0].key) / ARTIFACTS_DIR
        [root] = [root for root, _ in seen]
        assert root.name == "workspace"
        assert root.parent.name.startswith(REGRADE_DIR_PREFIX)
        assert (artifacts / "post_runs.txt").read_text(encoding="utf-8").splitlines() == ["post"]


MOCK_NAME, MOCK_BODY = ("mockcli.cmd", "@echo MOCK\n") if os.name == "nt" else ("mockcli", "#!/bin/sh\necho MOCK\n")
"""A mock that the host shell runs by the name ``mockcli``: a batch file on Windows, a script on POSIX."""

MOCK_SANDBOX = {
    "driver": "tempdir",
    "python": None,
    "mock_path_dirs": ["mocks"],
    "template_sources": [{"type": "starter_files", "files": [{"path": f"mocks/{MOCK_NAME}", "content": MOCK_BODY}]}],
}
MOCK_CRITERIA = [{"type": "run_command", "command": "mockcli", "expected_stdout": "MOCK", "description": "mock"}]


class TestTheAdoptedPath:
    """A detached grade derives the criterion PATH and the overlay as the run did."""

    async def test_a_stored_grade_puts_the_mock_dirs_on_the_criterion_path(self, tmp_path: Path) -> None:
        fields: dict[str, Any] = {"sandbox": MOCK_SANDBOX, "success_criteria": MOCK_CRITERIA}
        ran_store, _ = await _run(tmp_path / "a", _plan(tmp_path / "a", **fields))
        plan = _plan(tmp_path / "b", **fields)
        store, _ = await _run(tmp_path / "b", plan, phases=EXECUTE_ONLY)
        graded = await _evaluate(tmp_path / "b", store, plan, allow_recorded_commands=True)
        assert graded is not None
        ran = ran_store.load(ran_store.read_plan().tasks[0].key).grades[-1]
        assert (graded.verdict, ran.verdict) == ("PASS", "PASS")

    async def test_a_path_grade_puts_the_mock_dirs_on_the_criterion_path(self, tmp_path: Path) -> None:
        directory = tmp_path / "work"
        (directory / "mocks").mkdir(parents=True)
        (directory / "mocks" / MOCK_NAME).write_text(MOCK_BODY, encoding="utf-8")
        _, graded = await _grade_path(
            _session(tmp_path),
            compile_fake([fake_task(tmp_path / "tasks", sandbox=MOCK_SANDBOX, success_criteria=MOCK_CRITERIA)]),
            directory,
            environ=fake_environ(tmp_path / "fake-bin", tmp_path / "home"),
            mode=Adopt(),
        )
        assert graded is not None
        assert graded.verdict == "PASS"
        assert os.access(directory / "mocks" / MOCK_NAME, os.X_OK)

    async def test_the_steps_run_mock_then_reinstall_then_registered_and_publish_their_overlay(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        order: list[str] = []

        async def reinstall(*_args: Any) -> None:
            order.append("reinstall")

        class Probe:
            async def apply(self, _env: Any, build: Any) -> None:
                order.append("registered")
                build.env_overlay["PROBE"] = "seen"

        real_apply = MockPathStep.apply

        async def mock_apply(self: Any, env: Any, build: Any) -> None:
            order.append("mock")
            await real_apply(self, env, build)

        monkeypatch.setattr(ReinstallStep, "apply", reinstall)
        monkeypatch.setattr(MockPathStep, "apply", mock_apply)
        monkeypatch.setattr(workspace_module, "builder_steps", lambda: (Probe,))
        directory = tmp_path / "work"
        directory.mkdir()
        seen = shell_python("import os,sys; sys.exit(0 if os.environ.get('PROBE') == 'seen' else 1)")
        probe = [{"type": "run_command", "command": seen, "description": "probe"}]
        _, graded = await _grade_path(
            _session(tmp_path),
            compile_fake([fake_task(tmp_path / "tasks", success_criteria=probe)]),
            directory,
            environ=fake_environ(tmp_path / "fake-bin", tmp_path / "home"),
            mode=Adopt(),
        )
        assert order == ["mock", "reinstall", "registered"]
        assert graded is not None
        assert graded.verdict == "PASS"

    @staticmethod
    async def _grade_with(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, step: type, *, in_place: bool, **fields: Any
    ) -> Grade | None:
        monkeypatch.setattr(workspace_module, "builder_steps", lambda: (step,))
        directory = tmp_path / "work"
        directory.mkdir()
        _, graded = await _grade_path(
            _session(tmp_path),
            compile_fake([fake_task(tmp_path / "tasks", **fields)]),
            directory,
            environ=fake_environ(tmp_path / "fake-bin", tmp_path / "home"),
            mode=Adopt() if in_place else Copy(keep=False),
        )
        return graded

    async def test_a_registered_step_that_raises_fails_the_grade_at_the_framework(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        class Broken:
            async def apply(self, _env: Any, _build: Any) -> None:
                raise RuntimeError("no tools")

        with pytest.raises(BuildError, match="no tools") as raised:
            await self._grade_with(tmp_path, monkeypatch, Broken, in_place=True)
        assert raised.value.boundary is FailureBoundary.FRAMEWORK

    async def test_a_registered_step_that_writes_a_reserved_name_is_refused(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        reserved = sorted(RESERVED_OVERLAY_NAMES)[0]

        class Reserved:
            async def apply(self, _env: Any, build: Any) -> None:
                build.env_overlay[reserved] = "planted"

        with pytest.raises(BuildError, match=reserved) as raised:
            await self._grade_with(tmp_path, monkeypatch, Reserved, in_place=True)
        assert raised.value.boundary is FailureBoundary.FRAMEWORK

    async def test_a_copy_grade_runs_post_run_after_the_grade(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        order: list[str] = []
        real_grade = evaluate_module.grade

        class Probe:
            async def apply(self, _env: Any, _build: Any) -> None:
                order.append("registered")

        class PostRun:
            async def apply(self, _env: Any, _build: Any) -> None:
                order.append("post_run")

        async def graded(*args: Any, **kwargs: Any) -> Grade | None:
            order.append("grade")
            return await real_grade(*args, **kwargs)

        monkeypatch.setattr(grade_env_module, "post_run_step", lambda _entry: PostRun())
        monkeypatch.setattr(evaluate_module, "grade", graded)
        await self._grade_with(tmp_path, monkeypatch, Probe, in_place=False, post_run=COUNT_POST_RUN)
        assert order == ["registered", "grade", "post_run"]

    async def test_a_copy_grade_reads_the_copy_before_post_run(self, tmp_path: Path) -> None:
        directory = tmp_path / "work"
        directory.mkdir()
        (directory / "proof.txt").write_text("hello", encoding="utf-8")
        absent = shell_python("import os,sys; sys.exit(os.path.exists('post_runs.txt'))")
        store, graded = await _grade_path(
            _session(tmp_path),
            compile_fake(
                [
                    fake_task(
                        tmp_path / "tasks",
                        post_run=COUNT_POST_RUN,
                        success_criteria=[{"type": "run_command", "command": absent, "description": "no post_run yet"}],
                    )
                ]
            ),
            directory,
            environ=fake_environ(tmp_path / "fake-bin", tmp_path / "home"),
            mode=Copy(keep=True),
        )
        assert graded is not None
        assert graded.verdict == "PASS"
        key = store.read_plan().tasks[0].key
        assert (store.replicate_dir(key) / ARTIFACTS_DIR / "post_runs.txt").read_text(
            encoding="utf-8"
        ).splitlines() == ["post"]
        assert [c.command for c in store.load(key).executed().post_run] == [COUNT_POST_RUN[0]["command"]]

    @pytest.mark.skipif(os.name == "nt" or os.geteuid() == 0, reason="root and Windows ignore the mode bits")
    async def test_a_copy_that_cannot_read_a_file_fails_the_grade_at_the_framework(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        locked = tmp_path / "work" / "locked.txt"
        locked.parent.mkdir()
        locked.write_text("secret", encoding="utf-8")
        locked.chmod(0o000)
        monkeypatch.setattr(workspace_module, "builder_steps", tuple)
        try:
            with pytest.raises(BuildError, match=r"TemplateStep failed: .*locked\.txt") as raised:
                await _grade_path(
                    _session(tmp_path),
                    compile_fake([fake_task(tmp_path / "tasks")]),
                    locked.parent,
                    environ=fake_environ(tmp_path / "fake-bin", tmp_path / "home"),
                    mode=Copy(keep=False),
                )
        finally:
            locked.chmod(0o600)
        assert raised.value.boundary is FailureBoundary.FRAMEWORK

    async def test_a_failed_copy_post_run_is_logged_and_the_grade_stands(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        class PostRun:
            async def apply(self, _env: Any, _build: Any) -> None:
                raise RuntimeError("the task directory stayed")

        class Nothing:
            async def apply(self, _env: Any, _build: Any) -> None:
                return None

        monkeypatch.setattr(grade_env_module, "post_run_step", lambda _entry: PostRun())
        with caplog.at_level(logging.ERROR, logger=grade_env_module.__name__):
            graded = await self._grade_with(tmp_path, monkeypatch, Nothing, in_place=False, post_run=COUNT_POST_RUN)
        assert graded is not None
        assert "post_run failed; the outcome stands" in caplog.text
        assert "the task directory stayed" in caplog.text


class TestTheRecordedCommandsGate:
    async def test_a_recorded_run_command_is_refused_without_consent(self, tmp_path: Path) -> None:
        """Was ``an_in_place_grade_refuses_a_recorded_post_run_without_consent``: coder-eval runs no
        recorded `post_run` on a detached grade, so a `run_command` criterion is what is gated."""
        criteria = [{"type": "run_command", "command": PROOF_IS_THERE, "description": "the proof is there"}]
        plan = _plan(tmp_path, success_criteria=criteria)
        store, _ = await _run(tmp_path, plan, phases=EXECUTE_ONLY)
        with pytest.raises(RecordedCommandsRefusedError, match=re.escape(PROOF_IS_THERE)):
            await _evaluate(tmp_path, store, plan)
        assert not (store.replicate_dir(plan.tasks[0].key) / GRADES_JSONL).exists()
        graded = await _evaluate(tmp_path, store, plan, allow_recorded_commands=True)
        assert graded is not None
        assert graded.verdict == "PASS"

    async def test_file_criteria_alone_do_not_prompt(self, tmp_path: Path) -> None:
        """Was ``the_baseline_post_run_alone_does_not_prompt``: nothing to run, nothing to allow."""
        plan = _plan(tmp_path)
        store, _ = await _run(tmp_path, plan, phases=EXECUTE_ONLY)
        assert await _evaluate(tmp_path, store, plan) is not None


class TestTheDetachedGradingGuards:
    async def test_a_re_grade_re_joins_from_the_recorded_nonce(self, tmp_path: Path) -> None:
        """Inverted from ``the_actual_cost_join_is_skipped_on_a_re_grade``: a log that arrived
        after the run still books the real bill; the grade's criteria are unchanged."""
        base = _plan(tmp_path)
        entry = base.tasks[0].model_copy(update={"routes": Routes(agent=LiteLLMRoute())})
        plan = base.model_copy(update={"tasks": [entry]})
        store, _ = await _run(tmp_path, plan, phases=EXECUTE_ONLY)
        execution = store.load(entry.key).execution
        assert execution is not None
        nonce = execution.identity.execution_nonce
        assert nonce is not None
        log = tmp_path / "costs.jsonl"
        record = {"run_id": plan.run_id, "key": "default/fake_task/0", "nonce": nonce, "turn": 1, "attempt": 1}
        log.write_text(json.dumps(record | {"cost": 0.09}) + "\n", encoding="utf-8")
        graded = await grade_stored(
            Session.from_environ(
                fake_environ(tmp_path / "fake-bin", tmp_path / "home"),
                settings=Settings(litellm_cost_log=str(log)),
                host_home=tmp_path / "home",
            ),
            store,
            entry.key,
            environ=fake_environ(tmp_path / "fake-bin", tmp_path / "home"),
            trigger="evaluate",
            allow_host_grading=False,
            trust=RecordedTrust(False),
        )
        assert graded is not None
        assert graded.verdict == "PASS"
        rejoined = store.load(entry.key).execution
        assert rejoined is not None
        assert (rejoined.cost.source, rejoined.cost.usd) == ("proxy_actual", pytest.approx(0.09))
        assert store.reindex().rows[0].agent_cost_usd == pytest.approx(0.09)

    async def test_a_re_grade_of_a_timed_out_row_keeps_its_floor_and_rewrites_nothing(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        store, plan = await _timed_out(tmp_path, Routes())
        writes: list[str] = []
        monkeypatch.setattr(RunStore, "write_execution", lambda *_: writes.append("execution"))
        monkeypatch.setattr(RunStore, "write_trajectory", lambda *_: writes.append("trajectory"))
        assert await _evaluate(tmp_path, store, plan) is not None
        assert writes == [], "an unchanged cost rewrites no record"
        execution = store.load(plan.tasks[0].key).execution
        assert execution is not None
        assert execution.cost.complete is False
        assert store.reindex().rows[0].cost_complete is False

    async def test_a_proxy_join_on_a_timed_out_row_keeps_the_floor(self, tmp_path: Path) -> None:
        store, plan = await _timed_out(tmp_path, Routes(agent=LiteLLMRoute()))
        key = plan.tasks[0].key
        execution = store.load(key).execution
        assert execution is not None
        log = tmp_path / "costs.jsonl"
        record = {"run_id": plan.run_id, "key": "default/fake_task/0", "nonce": execution.identity.execution_nonce}
        log.write_text(json.dumps(record | {"turn": 1, "attempt": 1, "cost": 0.09}) + "\n", encoding="utf-8")
        await grade_stored(
            Session.from_environ(
                fake_environ(tmp_path / "fake-bin", tmp_path / "home"),
                settings=Settings(litellm_cost_log=str(log)),
                host_home=tmp_path / "home",
            ),
            store,
            key,
            environ=fake_environ(tmp_path / "fake-bin", tmp_path / "home"),
            trigger="evaluate",
            allow_host_grading=False,
            trust=RecordedTrust(False),
        )
        rejoined = store.load(key).execution
        assert rejoined is not None
        assert (rejoined.cost.source, rejoined.cost.usd) == ("proxy_actual", pytest.approx(0.09))
        assert rejoined.cost.complete is False
        assert store.reindex().rows[0].cost_complete is False

    def test_grading_off_on_the_evaluate_only_path_is_refused(self, tmp_path: Path, fake_kind: Any) -> None:
        """A dialog grades between its turns, so `execute` (grading off) refuses it at the start."""
        fake_kind("ResumingHarness")
        with pytest.raises(RunRefusedError):
            refuse_ungradable(_plan(tmp_path, simulation=SIMULATION), EXECUTE_ONLY)
