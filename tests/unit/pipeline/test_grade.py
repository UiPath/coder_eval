"""`grade()` over the execute environment the fake CLI ran in: verdicts, stamps and failures.

Each case runs `execute()` first, so the environment, the build and the sweep are the ones the
run loop hands `grade()`; the criteria are the task file's own.
"""

from __future__ import annotations

import asyncio
import importlib.metadata
import json
import logging
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import pytest

import coder_eval.env.recorder as recorder_module
import coder_eval.pipeline.grade as grade_module
from coder_eval.env import host
from coder_eval.env.build import WorkspaceBuild
from coder_eval.env.grade_env import UNSTAGED_MATERIAL_PATH, GradeEnvironment
from coder_eval.env.local import LocalEnvironment
from coder_eval.env.protocol import SPAWN_FAILED, EnvError, HandOverError, command_text
from coder_eval.env.recorder import unreadable_line
from coder_eval.env.workspace import EnvWorkspace, require_task
from coder_eval.grading.checkers import Evidence, JudgeServices
from coder_eval.grading.grade import NOT_POST_FAILURE_REASON
from coder_eval.harness.registry import HARNESS_GROUP, load_harnesses
from coder_eval.kernel.cancel import finishing
from coder_eval.kernel.timing import utc_now
from coder_eval.pipeline.environments import environment_for
from coder_eval.pipeline.execute import ExecutedReplicate, execute, finalize
from coder_eval.pipeline.grade import dialog_grader, grade, grade_isolation, recorder_lines
from coder_eval.pipeline.redact import Redactor
from coder_eval.pipeline.run_layout import GRADES_JSONL
from coder_eval.pipeline.run_store import RunStore
from coder_eval.pipeline.session import Session
from coder_eval.pipeline.store_status import Executed
from coder_eval.schema.inputs.container_paths import REFERENCE_DIR_VAR
from coder_eval.schema.inputs.enums import PreservationMode
from coder_eval.schema.inputs.recorded_cli import RECORD_CLI_DIR, RECORD_CLI_LOG
from coder_eval.schema.records.atif import Trajectory
from coder_eval.schema.records.common import Measured, Outcome, Unmeasured
from coder_eval.schema.records.grade import CriterionResult, Grade, GraderTrigger, JudgeTranscript
from coder_eval.schema.records.plan import Plan
from coder_eval.schema.records.stream import HarnessLine
from coder_eval.schema.settings import HarnessSettings, Settings
from coder_eval.schema.status import FinalStatus
from tests.hermetic import shell_python
from tests.unit.grading.fake_judge_harness import JUDGE_KIND, FakeJudgeHarness, JudgeScript, judge_adapter_files
from tests.unit.harness.conftest import install_fake
from tests.unit.pipeline.conftest import FAKE_CRITERIA, PROOF_IS_THERE, compile_fake, fake_environ, fake_task


pytestmark = pytest.mark.usefixtures("fake_kind")

TRANSCRIPT = JudgeTranscript()

JUDGE_MODULE = "tests.unit.grading.fake_judge_harness"


@asynccontextmanager
async def _executed(
    tmp_path: Path, scenario: str = "clean", *, limits: dict[str, Any] | None = None, **fields: Any
) -> AsyncIterator[tuple[RunStore, Plan, ExecutedReplicate]]:
    """Execute one fake task; ``limits`` patches its run limits past the load-time floors."""
    fake_dir = tmp_path / "fake-bin"
    install_fake(fake_dir, scenario)
    plan = _with_limits(compile_fake([fake_task(tmp_path / "tasks", **fields)]), limits or {})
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
        yield store, plan, executed
    finally:
        await finalize(
            executed.env, plan.tasks[0].key, store=store, preservation=plan.tasks[0].preservation, keep=frozenset()
        )


def _with_limits(plan: Plan, limits: dict[str, Any]) -> Plan:
    entry = plan.tasks[0]
    task = require_task(entry)
    run_limits = task.run_limits
    assert run_limits is not None
    patched = task.model_copy(update={"run_limits": run_limits.model_copy(update=limits)})
    return plan.model_copy(update={"tasks": [entry.model_copy(update={"task": patched})]})


RECORDED_UIP = json.dumps({"ts": 1770210444.987, "tool": "uip", "argv": ["uip", "x"], "exit": 0})

LISTED = {"type": "command_executed", "tool_name": "Bash", "command_pattern": "ls", "min_count": 1, "description": "ls"}


def _snapshot(executed: ExecutedReplicate) -> Callable[[], Trajectory]:
    """What `execute` hands the grader factory: the trajectory so far, here the stored one."""
    trajectory = executed.trajectory
    assert trajectory is not None
    return lambda: trajectory


def _reference(tmp_path: Path) -> Path:
    """The task's ``ref/`` directory, holding what the fake CLI's pre_run writes to ``proof.txt``."""
    reference = tmp_path / "tasks" / "ref"
    reference.mkdir(parents=True)
    (reference / "answer.txt").write_text("hello", encoding="utf-8")
    return reference


def _reference_with_a_helper(tmp_path: Path) -> None:
    """A reference whose checker imports a sibling helper, as `gate_edit/check_gate.py` does."""
    reference = tmp_path / "tasks" / "ref"
    (reference / "_setup").mkdir(parents=True)
    (reference / "gate").mkdir()
    (reference / "_setup" / "helper.py").write_text("ANSWER = 42\n", encoding="utf-8")
    (reference / "gate" / "check.py").write_text(
        "import sys\n"
        "from pathlib import Path\n\n"
        'sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "_setup"))\n'
        "from helper import ANSWER  # noqa: E402\n\n"
        "sys.exit(0 if ANSWER == 42 else 1)\n",
        encoding="utf-8",
    )


HELPER_CRITERIA = [
    {
        "type": "run_command",
        "command": shell_python(
            f"import os,runpy; runpy.run_path(os.path.join(os.environ['{REFERENCE_DIR_VAR}'],'gate','check.py'))"
        ),
        "description": "the checker imports a helper from the reference",
    }
]
"""`sys.executable` (through `shell_python`), not `python3`: Apple's `/usr/bin/python3` writes bytecode to
`sys.pycache_prefix`."""


async def _grade(
    store: RunStore, plan: Plan, executed: ExecutedReplicate, tmp_path: Path, *, trigger: GraderTrigger = "run"
) -> Grade | None:
    assert executed.build is not None
    return await grade(
        plan.tasks[0],
        executed.execution,
        executed.trajectory,
        executed.env,
        executed.build,
        session=Session.from_environ({}, settings=Settings(), host_home=tmp_path / "home"),
        swept=executed.swept,
        store=store,
        trigger=trigger,
        workspace_kind="adopted",
    )


class TestTheVerdict:
    async def test_a_passing_criterion_passes_the_gate(self, tmp_path: Path) -> None:
        async with _executed(tmp_path) as (store, plan, executed):
            graded = await _grade(store, plan, executed, tmp_path)
        assert graded is not None
        assert (graded.verdict, graded.gate.kind, graded.weighted_score) == ("PASS", "all", Measured(value=1.0))

    async def test_a_failing_criterion_fails_it(self, tmp_path: Path) -> None:
        missing = [{"type": "file_exists", "path": "never.txt", "description": "a file nobody wrote"}]
        async with _executed(tmp_path, success_criteria=missing) as (store, plan, executed):
            graded = await _grade(store, plan, executed, tmp_path)
        assert graded is not None
        assert (graded.verdict, graded.weighted_score) == ("FAIL", Measured(value=0.0))

    async def test_a_crashed_run_gets_the_diagnostics_only(self, tmp_path: Path) -> None:
        async with _executed(tmp_path, "crash") as (store, plan, executed):
            assert executed.execution.outcome is Outcome.CRASHED
            graded = await _grade(store, plan, executed, tmp_path)
        assert graded is not None
        assert (graded.criteria, graded.verdict, graded.weighted_score) == ([], "FAIL", Unmeasured())
        assert [result.type for result in graded.diagnostics] == ["file_exists"]

    async def test_a_timed_out_run_runs_a_read_only_command_as_a_diagnostic(self, tmp_path: Path) -> None:
        declared = [{"type": "run_command", "command": PROOF_IS_THERE, "read_only": True, "description": "declared"}]
        async with _executed(tmp_path, "hang", limits={"turn_timeout": 1}, success_criteria=declared) as (
            store,
            plan,
            executed,
        ):
            assert executed.execution.outcome is Outcome.TIMEOUT
            graded = await _grade(store, plan, executed, tmp_path)
        assert graded is not None
        assert (graded.criteria, graded.verdict, graded.weighted_score) == ([], "FAIL", Unmeasured())
        assert [(r.type, r.status, r.passed, r.score) for r in graded.diagnostics] == [
            ("run_command", "evaluated", True, Measured(value=1.0))
        ]

    async def test_a_diagnostic_that_could_not_grade_leaves_the_status_and_no_grade(self, tmp_path: Path) -> None:
        declared = [
            {"type": "run_command", "command": PROOF_IS_THERE, "read_only": True, "description": "declared"},
            {
                "type": "run_command",
                "command": shell_python("import sys; sys.exit(75)"),
                "read_only": True,
                "ungraded_exit_code": 75,
                "description": "its service is down",
            },
        ]
        async with _executed(tmp_path, "hang", limits={"turn_timeout": 1}, success_criteria=declared) as (
            store,
            plan,
            executed,
        ):
            assert await _grade(store, plan, executed, tmp_path) is None
        replicate = store.load(plan.tasks[0].key)
        assert replicate.grades == ()
        assert replicate.status is FinalStatus.TIMEOUT

    async def test_a_timed_out_run_does_not_run_a_command_it_was_not_told_is_read_only(self, tmp_path: Path) -> None:
        undeclared = [{"type": "run_command", "command": PROOF_IS_THERE, "description": "undeclared"}]
        async with _executed(tmp_path, "hang", limits={"turn_timeout": 1}, success_criteria=undeclared) as (
            store,
            plan,
            executed,
        ):
            graded = await _grade(store, plan, executed, tmp_path)
        assert graded is not None
        assert [(r.status, r.passed) for r in graded.diagnostics] == [("not_evaluated", None)]
        assert NOT_POST_FAILURE_REASON in (graded.diagnostics[0].details or "")


class TestTheGradeLine:
    async def test_a_passing_grade_logs_the_criteria_total(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        async with _executed(tmp_path) as (store, plan, executed):
            with caplog.at_level(logging.INFO, logger="coder_eval.pipeline.grade"):
                graded = await _grade(store, plan, executed, tmp_path)
        assert graded is not None
        gating = [result for result in graded.criteria if result.gating]
        expected = (
            f"criteria: {len(gating)} of {len(gating)} gating passed, weighted score 1.000, verdict {graded.verdict}"
        )
        assert _grade_lines(caplog) == [expected]

    async def test_a_failing_criterion_is_in_the_total(self, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        missing = [{"type": "file_exists", "path": "never.txt", "description": "a file nobody wrote"}]
        async with _executed(tmp_path, success_criteria=missing) as (store, plan, executed):
            with caplog.at_level(logging.INFO, logger="coder_eval.pipeline.grade"):
                await _grade(store, plan, executed, tmp_path)
        (line,) = _grade_lines(caplog)
        assert line.startswith("criteria: 0 of 1 gating passed")
        assert line.endswith("verdict FAIL")

    async def test_a_crashed_run_logs_the_diagnostic_line_and_no_total(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        async with _executed(tmp_path, "crash") as (store, plan, executed):
            with caplog.at_level(logging.INFO, logger="coder_eval.pipeline.grade"):
                await _grade(store, plan, executed, tmp_path)
        count = len(require_task(plan.tasks[0]).success_criteria)
        (line,) = _grade_lines(caplog)
        assert "ended CRASHED" in line
        assert f"{count} of {count} criteria run as diagnostics" in line

    async def test_a_crashed_run_calls_each_failing_criterion_diagnostic(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        missing = [{"type": "file_exists", "path": "never.txt", "description": "a file nobody wrote"}]
        async with _executed(tmp_path, "crash", success_criteria=missing) as (store, plan, executed):
            with caplog.at_level(logging.INFO, logger="coder_eval.grading.checkers"):
                await _grade(store, plan, executed, tmp_path)
        (line,) = [r.getMessage() for r in caplog.records if r.getMessage().startswith("Criterion ")]
        assert line.startswith("Criterion 'file_exists' FAILED (diagnostic) (score=0.00")


def _grade_lines(caplog: pytest.LogCaptureFixture) -> list[str]:
    messages = [record.getMessage() for record in caplog.records if record.name == "coder_eval.pipeline.grade"]
    return [message for message in messages if message.startswith(("criteria:", "the agent phase ended"))]


class TestTheGraderStamps:
    async def test_where_when_and_against_what(self, tmp_path: Path) -> None:
        async with _executed(tmp_path) as (store, plan, executed):
            first = await _grade(store, plan, executed, tmp_path)
            second = await _grade(store, plan, executed, tmp_path)
        assert first is not None
        assert second is not None
        stamped = first.grader
        assert (stamped.where, stamped.trigger, stamped.workspace) == ("host", "run", "adopted")
        assert stamped.success_criteria is None, "a grade with the plan's criteria leaves them to plan.json"
        assert second.grader.success_criteria is None
        assert stamped.route == plan.tasks[0].routes.judge

    async def test_a_second_grade_appends_and_names_its_transcripts_by_its_position(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        bound: list[Callable[[int, JudgeTranscript], str]] = []
        real = RunStore.transcript_sink

        def recording(self: RunStore, key: Any, grade_n: int) -> Callable[[int, JudgeTranscript], str]:
            sink = real(self, key, grade_n)
            bound.append(sink)
            return sink

        monkeypatch.setattr(RunStore, "transcript_sink", recording)
        async with _executed(tmp_path) as (store, plan, executed):
            await _grade(store, plan, executed, tmp_path)
            await _grade(store, plan, executed, tmp_path)
            lines = (store.replicate_dir(plan.tasks[0].key) / GRADES_JSONL).read_text(encoding="utf-8").splitlines()
            names = [sink(0, TRANSCRIPT) for sink in bound]
        assert len(lines) == 2
        assert names == ["judge/1-0.yaml", "judge/2-0.yaml"]


class TestTheIsolation:
    """Isolation follows the environment the grade runs in, not the plan's driver: a host grade is `same`."""

    @pytest.mark.parametrize(("driver", "expected"), [("tempdir", "same"), ("docker", "fresh")])
    def test_a_fresh_docker_plan_is_fresh_only_in_a_container(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, driver: str, expected: str
    ) -> None:
        monkeypatch.setattr(host, "POSIX", True)
        sandbox = {"driver": "docker", "docker": {"grade_isolation": "fresh"}}
        task_plan = compile_fake([fake_task(tmp_path / "tasks", sandbox=sandbox)]).tasks[0]
        env = environment_for(
            task_plan,
            environ={},
            workspace=tmp_path / "workspace",
            preservation=PreservationMode.DIRECT_WRITE,
            driver=driver,  # type: ignore[arg-type]
        )
        assert grade_isolation(task_plan, env) == expected


class TestTheIntegritySetting:
    @pytest.mark.parametrize(
        ("sandbox_docker", "trigger", "expected"),
        [
            ({}, "run", False),
            ({"integrity": True}, "run", True),
            ({"integrity": True}, "resume", False),
            ({"integrity": True}, "evaluate", False),
        ],
    )
    async def test_the_tasks_integrity_setting_reaches_an_in_run_grade_only(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        sandbox_docker: dict[str, Any],
        trigger: GraderTrigger,
        expected: bool,
    ) -> None:
        calls: list[bool] = []
        real_prepare = grade_module.prepare_grade

        async def recording(*args: Any, integrity: bool = False, **kwargs: Any) -> Any:
            calls.append(integrity)
            return await real_prepare(*args, integrity=integrity, **kwargs)

        monkeypatch.setattr(grade_module, "prepare_grade", recording)
        sandbox = {"driver": "tempdir", "python": None, "docker": sandbox_docker}
        async with _executed(tmp_path, sandbox=sandbox) as (store, plan, executed):
            graded = await _grade(store, plan, executed, tmp_path, trigger=trigger)
        assert graded is not None
        assert calls == [expected]


class TestTheJudgeImage:
    async def test_the_judge_image_is_the_executed_environments_never_the_restored_ones(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Under `fresh` the grade runs on a commit of the agent's container; a judge never does."""

        class Restored(LocalEnvironment):
            @property
            def image_digest(self) -> str | None:
                return "sha256:commit-of-the-agents-container"

        async def restored_grade(env: LocalEnvironment, build: WorkspaceBuild, *_: Any, **__: Any) -> GradeEnvironment:
            restored = Restored(env.spec)
            return GradeEnvironment(env=restored, workspace=EnvWorkspace(restored, build))

        seen: list[JudgeServices | None] = []

        async def captured(_criteria: Any, ev: Evidence, **_: Any) -> Any:
            seen.append(ev.judge)
            raise RuntimeError("seen")

        async with _executed(tmp_path) as (store, plan, executed):
            monkeypatch.setattr(LocalEnvironment, "image_digest", property(lambda _self: "sha256:base"))
            monkeypatch.setattr(grade_module, "prepare_grade", restored_grade)
            monkeypatch.setattr(grade_module, "check_all", captured)
            assert await _grade(store, plan, executed, tmp_path) is None
        (services,) = seen
        assert services is not None
        assert isinstance(services.env, Restored)
        assert services.judge_image == "sha256:base"


class TestTheJudgeSettings:
    async def test_an_agent_judge_launches_with_the_sessions_settings_of_its_kind(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        point = importlib.metadata.EntryPoint(
            name=JUDGE_KIND, value=f"{JUDGE_MODULE}:FakeJudgeHarness", group=HARNESS_GROUP
        )
        load_harnesses(entry_points=lambda group: [point] if group == HARNESS_GROUP else [])
        monkeypatch.setattr("coder_eval.grading.agent_judge.adapter_files_of", judge_adapter_files)
        script = JudgeScript(verdicts=[{"score": 0.9, "rationale": "solid", "findings": ["a.py:1 — ok"]}])
        monkeypatch.setattr(FakeJudgeHarness, "script", script)
        judged = [{"type": "agent_judge", "description": "judged", "prompt": "grade", "agent": {"type": JUDGE_KIND}}]
        mine = HarnessSettings.model_construct()
        async with _executed(tmp_path, success_criteria=judged) as (store, plan, executed):
            assert executed.build is not None
            await grade(
                plan.tasks[0],
                executed.execution,
                executed.trajectory,
                executed.env,
                executed.build,
                session=Session.from_environ(
                    {},
                    settings=Settings(),
                    host_home=tmp_path / "home",
                    harness_settings={JUDGE_KIND: mine, "another-kind": HarnessSettings.model_construct()},
                ),
                swept=executed.swept,
                store=store,
                trigger="run",
                workspace_kind="adopted",
            )
        (spec,) = script.received
        assert spec.harness_settings is mine


class TestTheRecorderLines:
    def test_a_torn_stream_line_is_skipped_and_a_missing_stream_is_unmeasured(self, tmp_path: Path) -> None:
        plan = compile_fake([fake_task(tmp_path / "tasks")])
        store = RunStore(tmp_path / "run", redactor=Redactor())
        store.write_plan(plan)
        entry = plan.tasks[0]
        assert recorder_lines(store, entry) is None
        recorded = HarnessLine(t=utc_now(), turn=1, attempt=1, src="recorder", line="uip --version")
        store.append_stream_line(entry.key, recorded)
        with store.stream_path(entry.key).open("a", encoding="utf-8") as stream:
            stream.write('{"src": "recor')
        assert recorder_lines(store, entry) == ["uip --version"]


class TestTheMaterial:
    async def test_the_reference_is_staged_and_named_to_a_criterion_command(self, tmp_path: Path) -> None:
        reference = tmp_path / "tasks" / "ref"
        reference.mkdir(parents=True)
        (reference / "answer.txt").write_text("42", encoding="utf-8")
        criteria = [
            {
                "type": "run_command",
                "command": shell_python(
                    f"import os,sys; reference = os.environ['{REFERENCE_DIR_VAR}']; "
                    + "sys.exit(not os.path.isfile(os.path.join(reference,'answer.txt')))"
                ),
                "description": "the reference reached the grade",
            }
        ]
        async with _executed(tmp_path, success_criteria=criteria, reference={"directory": "ref"}) as (
            store,
            plan,
            executed,
        ):
            graded = await _grade(store, plan, executed, tmp_path)
        assert graded is not None
        assert graded.verdict == "PASS", graded.criteria

    async def test_a_checker_that_imports_a_reference_helper_is_graded(self, tmp_path: Path) -> None:
        _reference_with_a_helper(tmp_path)
        async with _executed(tmp_path, success_criteria=HELPER_CRITERIA, reference={"directory": "ref"}) as (
            store,
            plan,
            executed,
        ):
            graded = await _grade(store, plan, executed, tmp_path)
            assert (store.replicate_dir(plan.tasks[0].key) / GRADES_JSONL).exists()
        assert graded is not None
        assert graded.verdict == "PASS", graded.criteria

    async def test_without_checker_env_the_same_grade_is_refused(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The control: if this fails, the case above cannot see the bug on this host."""
        monkeypatch.setattr("coder_eval.env.grade_env.CHECKER_ENV", {})
        _reference_with_a_helper(tmp_path)
        async with _executed(tmp_path, success_criteria=HELPER_CRITERIA, reference={"directory": "ref"}) as (
            store,
            plan,
            executed,
        ):
            graded = await _grade(store, plan, executed, tmp_path)
            key = plan.tasks[0].key
            assert not (store.replicate_dir(key) / GRADES_JSONL).exists()
            logged = store.grade_log_path(key).read_text(encoding="utf-8")
        assert graded is None
        assert "reference modified during grading" in logged

    async def test_a_reference_edited_during_grading_appends_nothing(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        async def edited(_prepared: object) -> None:
            raise EnvError("reference modified during grading")

        monkeypatch.setattr("coder_eval.pipeline.grade.verify_reference", edited)
        async with _executed(tmp_path) as (store, plan, executed):
            with caplog.at_level(logging.ERROR):
                graded = await _grade(store, plan, executed, tmp_path)
            key = plan.tasks[0].key
            assert graded is None
            assert not (store.replicate_dir(key) / GRADES_JSONL).exists()
            logged = store.grade_log_path(key).read_text(encoding="utf-8")
        assert "reference modified during grading" in logged
        assert "Traceback" in logged

    async def test_a_failed_removal_does_not_hide_the_grades_own_error(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The error in flight is the one to report; the removal failure is logged."""

        async def edited(_prepared: object) -> None:
            raise EnvError("reference modified during grading")

        async def stuck(_self: GradeEnvironment) -> None:
            raise EnvError("could not remove the staged reference")

        monkeypatch.setattr("coder_eval.pipeline.grade.verify_reference", edited)
        monkeypatch.setattr(GradeEnvironment, "close", stuck)
        async with _executed(tmp_path) as (store, plan, executed):
            graded = await _grade(store, plan, executed, tmp_path)
            logged = store.grade_log_path(plan.tasks[0].key).read_text(encoding="utf-8")
        assert graded is None
        raised = [line for line in logged.splitlines() if line.startswith("coder_eval.env.protocol.EnvError: ")]
        assert raised[-1].endswith("reference modified during grading")
        assert "could not remove the staged reference" in logged

    async def test_an_environment_that_stopped_during_the_grade_appends_nothing(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A container that expires while the criteria run leaves the row ungraded."""
        order: list[str] = []
        real_check_all = grade_module.check_all
        real_close = GradeEnvironment.close

        async def checked(*args: Any, **kwargs: Any) -> Any:
            order.append("check_all")
            return await real_check_all(*args, **kwargs)

        async def dead(_self: LocalEnvironment) -> bool:
            order.append("healthy")
            return "check_all" not in order

        async def closed(self: GradeEnvironment) -> None:
            order.append("close")
            await real_close(self)

        monkeypatch.setattr(grade_module, "check_all", checked)
        monkeypatch.setattr(LocalEnvironment, "healthy", dead)
        monkeypatch.setattr(GradeEnvironment, "close", closed)
        async with _executed(tmp_path) as (store, plan, executed):
            graded = await _grade(store, plan, executed, tmp_path)
            key = plan.tasks[0].key
            assert graded is None
            assert store.status(key) == Executed()
            logged = store.grade_log_path(key).read_text(encoding="utf-8")
        assert f"{key}: the environment stopped during the grade" in logged
        assert order[:3] == ["check_all", "healthy", "close"]

    async def test_the_close_after_a_failed_grade_runs_as_a_finished_cleanup(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A second Ctrl-C while the grading material is removed waits for the removal."""
        seen: list[bool] = []
        real_close = GradeEnvironment.close

        async def dead(_self: LocalEnvironment) -> bool:
            return False

        async def closed(self: GradeEnvironment) -> None:
            seen.append(finishing())
            await real_close(self)

        monkeypatch.setattr(LocalEnvironment, "healthy", dead)
        monkeypatch.setattr(GradeEnvironment, "close", closed)
        async with _executed(tmp_path) as (store, plan, executed):
            assert await _grade(store, plan, executed, tmp_path) is None
        assert seen[0] is True

    async def test_a_probe_nobody_answered_keeps_the_grade(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A slow daemon is not a stopped container: the finished, paid-for grade is recorded."""

        async def unanswered(_self: LocalEnvironment) -> bool | None:
            return None

        monkeypatch.setattr(LocalEnvironment, "healthy", unanswered)
        async with _executed(tmp_path) as (store, plan, executed):
            with caplog.at_level(logging.WARNING):
                graded = await _grade(store, plan, executed, tmp_path)
            assert graded is not None
            assert store.status(plan.tasks[0].key) != Executed()
        assert "did not answer" in caplog.text


class TestAnUnstartedGradeCommand:
    """A grade command that could not start is an environment fault: the row stays ungraded."""

    async def test_a_grade_command_that_could_not_start_appends_nothing(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        criteria = [
            {"type": "run_command", "command": shell_python("print('coder-eval-unstarted')"), "description": "d"}
        ]
        real_spawn = host.spawn

        async def refuse_the_grade_command(cmd: str | list[str], **kwargs: Any) -> asyncio.subprocess.Process:
            if "coder-eval-unstarted" in command_text(cmd):
                raise EnvError(f"{SPAWN_FAILED} stubbed")
            return await real_spawn(cmd, **kwargs)

        async with _executed(tmp_path, success_criteria=criteria) as (store, plan, executed):
            monkeypatch.setattr("coder_eval.env.host.spawn", refuse_the_grade_command)
            graded = await _grade(store, plan, executed, tmp_path)
            key = plan.tasks[0].key
            assert graded is None
            assert not (store.replicate_dir(key) / GRADES_JSONL).exists()
            assert store.status(key) == Executed()
            logged = store.grade_log_path(key).read_text(encoding="utf-8")
        assert SPAWN_FAILED in logged


class TestTheBetweenTurnsCheck:
    """`dialog_grader`'s check shares the grade's path but stages no material."""

    async def test_a_between_turn_check_sees_no_staged_material(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The agent runs again after the check, in the same environment."""
        _reference(tmp_path)
        uploaded: list[str] = []
        real_upload = LocalEnvironment.upload

        async def recording(self: LocalEnvironment, local: Path, remote: str, **kwargs: Any) -> None:
            uploaded.append(remote)
            await real_upload(self, local, remote, **kwargs)

        criteria = [
            {
                "type": "run_command",
                "command": shell_python(
                    f"import os,sys; named = os.environ['{REFERENCE_DIR_VAR}']; "
                    + f"unstaged = named == '{UNSTAGED_MATERIAL_PATH}' and not os.path.exists(named); "
                    + "sys.exit(0 if unstaged and 'TASK_DIR' not in os.environ else 1)"
                ),
                "description": "the reference variable names a path that does not exist",
            }
        ]
        async with _executed(tmp_path, success_criteria=criteria, reference={"directory": "ref"}) as (
            store,
            plan,
            executed,
        ):
            assert executed.build is not None
            check = dialog_grader(
                plan.tasks[0],
                session=Session.from_environ({}, settings=Settings(), host_home=tmp_path / "home"),
                store=store,
            )
            monkeypatch.setattr(LocalEnvironment, "upload", recording)
            assert await check(executed.env, executed.build, _snapshot(executed)).check() is True
        assert uploaded == []

    async def test_a_check_that_copies_the_material_leaves_nothing_in_the_workspace(self, tmp_path: Path) -> None:
        _reference(tmp_path)
        criteria = [
            {
                "type": "run_command",
                "command": shell_python(
                    f"import os,shutil; shutil.copytree(os.environ['{REFERENCE_DIR_VAR}'],'leak',dirs_exist_ok=True)"
                ),
                "description": "a criterion that would leak the answer into the next turn",
            }
        ]
        async with _executed(tmp_path, success_criteria=criteria, reference={"directory": "ref"}) as (
            store,
            plan,
            executed,
        ):
            assert executed.build is not None
            check = dialog_grader(
                plan.tasks[0],
                session=Session.from_environ({}, settings=Settings(), host_home=tmp_path / "home"),
                store=store,
            )
            await check(executed.env, executed.build, _snapshot(executed)).check()
            assert not await executed.env.exists(f"{executed.env.workspace_root}/leak")

    async def test_reference_comparison_still_scores_between_turns(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An in-process checker reads the host path, which never enters the environment."""
        _reference(tmp_path)
        criteria = [
            {
                "type": "reference_comparison",
                "description": "the workspace against the reference",
                "agent_file": "proof.txt",
                "reference_file": "answer.txt",
                "comparison_method": "token",
            }
        ]
        scored: list[list[CriterionResult]] = []
        real_select = grade_module.select_gate

        def recording(gate: Any, criteria: Any, results: list[CriterionResult]) -> Any:
            scored.append(results)
            return real_select(gate, criteria, results)

        monkeypatch.setattr(grade_module, "select_gate", recording)
        async with _executed(tmp_path, success_criteria=criteria, reference={"directory": "ref"}) as (
            store,
            plan,
            executed,
        ):
            assert executed.build is not None
            check = dialog_grader(
                plan.tasks[0],
                session=Session.from_environ({}, settings=Settings(), host_home=tmp_path / "home"),
                store=store,
            )
            await check(executed.env, executed.build, _snapshot(executed)).check()
        ((compared,),) = scored
        assert isinstance(compared.score, Measured), compared.details
        assert compared.status == "evaluated"

    async def test_it_checks_by_the_tasks_isolation_and_stages_nothing(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        calls: list[tuple[str, bool]] = []
        real_prepare = grade_module.prepare_grade

        async def recording(*args: Any, isolation: str = "same", final: bool = True, **kwargs: Any) -> Any:
            calls.append((isolation, final))
            return await real_prepare(*args, final=final, **kwargs)

        monkeypatch.setattr(grade_module, "grade_isolation", lambda _task_plan, _env: "fresh")
        monkeypatch.setattr(grade_module, "prepare_grade", recording)
        async with _executed(tmp_path) as (store, plan, executed):
            assert executed.build is not None
            check = dialog_grader(
                plan.tasks[0],
                session=Session.from_environ({}, settings=Settings(), host_home=tmp_path / "home"),
                store=store,
            )
            await check(executed.env, executed.build, _snapshot(executed)).check()
        assert calls == [("fresh", False)]

    async def test_an_environment_that_stopped_during_the_check_raises_instead_of_answering(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The raise is not a `HandOverError`, so `DialogDriver` ends the dialog as a grader failure."""

        async def dead(_self: LocalEnvironment) -> bool:
            return False

        monkeypatch.setattr(LocalEnvironment, "healthy", dead)
        async with _executed(tmp_path) as (store, plan, executed):
            assert executed.build is not None
            check = dialog_grader(
                plan.tasks[0],
                session=Session.from_environ({}, settings=Settings(), host_home=tmp_path / "home"),
                store=store,
            )
            with pytest.raises(EnvError, match="stopped during the grade") as raised:
                await check(executed.env, executed.build, _snapshot(executed)).check()
        assert not isinstance(raised.value, HandOverError)

    @pytest.mark.parametrize("fails", [False, True], ids=["passes", "raises"])
    async def test_the_agent_gets_its_files_back_after_the_check(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fails: bool
    ) -> None:
        """The check ran as the framework's user; the next turn is the agent's again."""
        order: list[str] = []
        real_prepare = grade_module.prepare_grade

        async def prepared(*args: Any, **kwargs: Any) -> Any:
            order.append("grade")
            if fails:
                raise EnvError("the grade environment broke")
            return await real_prepare(*args, **kwargs)

        async def handed(_self: LocalEnvironment, _build: object) -> None:
            order.append("hand_over")

        monkeypatch.setattr(grade_module, "prepare_grade", prepared)
        monkeypatch.setattr(LocalEnvironment, "hand_over", handed)
        async with _executed(tmp_path) as (store, plan, executed):
            assert executed.build is not None
            check = dialog_grader(
                plan.tasks[0],
                session=Session.from_environ({}, settings=Settings(), host_home=tmp_path / "home"),
                store=store,
            )
            if fails:
                with pytest.raises(EnvError, match="broke"):
                    await check(executed.env, executed.build, _snapshot(executed)).check()
            else:
                await check(executed.env, executed.build, _snapshot(executed)).check()
        assert order[-2:] == ["grade", "hand_over"]

    async def test_a_trajectory_criterion_is_checked_between_turns(self, tmp_path: Path) -> None:
        """The clean fake makes no tool call, so the guard fails (arch#dialog)."""
        async with _executed(tmp_path, success_criteria=[*FAKE_CRITERIA, LISTED]) as (store, plan, executed):
            assert executed.build is not None
            check = dialog_grader(
                plan.tasks[0],
                session=Session.from_environ({}, settings=Settings(), host_home=tmp_path / "home"),
                store=store,
            )
            assert await check(executed.env, executed.build, _snapshot(executed)).check() is False

    async def test_a_guard_over_the_turns_so_far_passes_between_turns(self, tmp_path: Path) -> None:
        """No call ran ``rm``, and the check can see that only when it has the trajectory."""
        never = {**LISTED, "command_pattern": "rm", "min_count": 0, "max_count": 0, "description": "no rm"}
        async with _executed(tmp_path, success_criteria=[never]) as (store, plan, executed):
            assert executed.build is not None
            check = dialog_grader(
                plan.tasks[0],
                session=Session.from_environ({}, settings=Settings(), host_home=tmp_path / "home"),
                store=store,
            )
            assert await check(executed.env, executed.build, _snapshot(executed)).check() is True

    async def test_the_recorder_lines_of_the_turns_so_far_reach_cli_called(self, tmp_path: Path) -> None:
        criteria = [{"type": "cli_called", "tool": "uip", "min_count": 1, "description": "called uip"}]
        sandbox = {"driver": "tempdir", "python": None, "record_cli": [{"tool": "uip"}]}
        async with _executed(tmp_path, success_criteria=criteria, sandbox=sandbox) as (store, plan, executed):
            assert executed.build is not None
            recorded = HarnessLine(t=utc_now(), turn=1, attempt=1, src="recorder", line=RECORDED_UIP)
            store.append_stream_line(plan.tasks[0].key, recorded)
            check = dialog_grader(
                plan.tasks[0],
                session=Session.from_environ({}, settings=Settings(), host_home=tmp_path / "home"),
                store=store,
            )
            assert await check(executed.env, executed.build, _snapshot(executed)).check() is True


RECORDING = {"driver": "tempdir", "python": None, "record_cli": [{"tool": "uip"}]}

READS_THE_LOG = [
    {
        "type": "run_command",
        "command": shell_python(
            "import json,sys; "
            + f"sys.exit(not [json.loads(line)['argv'] for line in open('{RECORD_CLI_LOG}')] == [['uip','x']])"
        ),
        "description": "a 0.12-format checker reads the recorder log",
    }
]
"""`sys.executable` (through `shell_python`), not a bare `python3`, which the Windows job can lack."""


def _agent_wrote_the_log(workspace: Path) -> None:
    """A `cli_mocks/` the agent wrote itself: a log holding exactly the call the checker wants, and an extra file."""
    log = workspace / RECORD_CLI_LOG
    log.parent.mkdir(parents=True)
    log.write_text(RECORDED_UIP + "\n", encoding="utf-8")
    (log.parent / "x").write_text("x", encoding="utf-8")


def _recorded(store: RunStore, plan: Plan, *lines: str) -> None:
    for line in lines or (RECORDED_UIP,):
        store.append_stream_line(
            plan.tasks[0].key, HarnessLine(t=utc_now(), turn=1, attempt=1, src="recorder", line=line)
        )


AGENT_WROTE = {"calls.jsonl": RECORDED_UIP + "\n", "x": "x"}
"""What `_agent_wrote_the_log` leaves in `cli_mocks/`."""


def _left(workspace: Path) -> dict[str, str] | None:
    """The workspace's `cli_mocks/` as name to text; ``None`` when it is not there."""
    directory = workspace / RECORD_CLI_DIR
    if not directory.exists():
        return None
    return {path.name: path.read_text(encoding="utf-8") for path in sorted(directory.iterdir())}


def _recorder_warnings(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING and "recorder log" in r.getMessage()]


def _workspace(executed: ExecutedReplicate) -> Path:
    return Path(str(executed.env.workspace_root))


class TestTheRecorderLogInTheWorkspace:
    """ADR 0011#final-grade-writes-recorder-log: only a final grade of a `record_cli` task writes it."""

    async def test_a_final_grade_writes_the_log_a_criterion_command_reads(self, tmp_path: Path) -> None:
        async with _executed(tmp_path, success_criteria=READS_THE_LOG, sandbox=RECORDING) as (store, plan, executed):
            _recorded(store, plan)
            graded = await _grade(store, plan, executed, tmp_path)
            written = await executed.env.read(f"{executed.env.workspace_root}/{RECORD_CLI_LOG}")
        assert graded is not None
        assert graded.verdict == "PASS", graded.criteria
        assert written.decode() == RECORDED_UIP + "\n"

    @pytest.mark.parametrize("agent_wrote", [False, True], ids=["no-log", "agent-written-log"])
    async def test_without_a_stream_the_directory_is_left_as_it_is_and_one_warning_names_the_task(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, agent_wrote: bool
    ) -> None:
        """An adopted directory or a migrated run has no stream, and its own `cli_mocks/` is its log."""
        monkeypatch.setattr(grade_module, "recorder_lines", lambda _store, _task_plan: None)
        async with _executed(tmp_path, success_criteria=READS_THE_LOG, sandbox=RECORDING) as (store, plan, executed):
            if agent_wrote:
                _agent_wrote_the_log(_workspace(executed))
            with caplog.at_level(logging.WARNING, logger="coder_eval.pipeline.grade"):
                graded = await _grade(store, plan, executed, tmp_path)
            left = _left(_workspace(executed))
        assert graded is not None
        assert graded.verdict == ("PASS" if agent_wrote else "FAIL"), graded.criteria
        assert left == (AGENT_WROTE if agent_wrote else None)
        warned = _recorder_warnings(caplog)
        assert len(warned) == 1, warned
        assert str(plan.tasks[0].key) in warned[0]
        assert "no stream" in warned[0]

    async def test_an_unrecovered_read_removes_the_agents_directory_and_writes_no_log(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        async with _executed(tmp_path, success_criteria=READS_THE_LOG, sandbox=RECORDING) as (store, plan, executed):
            _agent_wrote_the_log(_workspace(executed))
            _recorded(store, plan, RECORDED_UIP, unreadable_line(OSError("exec failed"), "a"))
            with caplog.at_level(logging.WARNING, logger="coder_eval.pipeline.grade"):
                graded = await _grade(store, plan, executed, tmp_path)
            left = _left(_workspace(executed))
        assert graded is not None
        assert graded.verdict == "FAIL", graded.criteria
        assert left is None
        warned = _recorder_warnings(caplog)
        assert len(warned) == 1, warned
        assert str(plan.tasks[0].key) in warned[0]
        assert "never recovered" in warned[0]

    @pytest.mark.parametrize(
        "error", [EnvError("the hand-off failed"), PermissionError("read-only workspace")], ids=["env", "os"]
    )
    async def test_a_failed_write_leaves_no_log_grades_and_warns_once(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
        error: Exception,
    ) -> None:
        """The agent can make the write fail; the row is then graded, not left ungraded, and a
        write that stopped part way leaves nothing for the checker to read."""

        async def failing(_env: Any, files: list[tuple[str, bytes]]) -> None:
            remote, payload = files[0]
            await asyncio.to_thread(Path(remote).parent.mkdir)
            await asyncio.to_thread(Path(remote).write_bytes, payload[: len(payload) // 2])
            raise error

        monkeypatch.setattr(recorder_module, "stage_config_files", failing)
        async with _executed(tmp_path, success_criteria=READS_THE_LOG, sandbox=RECORDING) as (store, plan, executed):
            _agent_wrote_the_log(_workspace(executed))
            _recorded(store, plan)
            with caplog.at_level(logging.WARNING, logger="coder_eval"):
                graded = await _grade(store, plan, executed, tmp_path)
            left = _left(_workspace(executed))
        assert graded is not None
        assert graded.verdict == "FAIL", graded.criteria
        assert left is None
        warned = _recorder_warnings(caplog)
        assert len(warned) == 1, warned
        assert str(error) in warned[0]

    async def test_a_failed_removal_fails_the_grade(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """Fail closed: a forged log may still be there."""
        real_remove = LocalEnvironment.remove

        async def remove(self: LocalEnvironment, path: str) -> None:
            if path.endswith(RECORD_CLI_DIR):
                raise EnvError(f"could not remove {path}")
            await real_remove(self, path)

        monkeypatch.setattr(LocalEnvironment, "remove", remove)
        async with _executed(tmp_path, success_criteria=READS_THE_LOG, sandbox=RECORDING) as (store, plan, executed):
            _agent_wrote_the_log(_workspace(executed))
            _recorded(store, plan)
            graded = await _grade(store, plan, executed, tmp_path)
        assert graded is None
        assert store.load(plan.tasks[0].key).grades == ()

    async def test_a_between_turns_check_writes_nothing_and_keeps_the_agents_directory(self, tmp_path: Path) -> None:
        async with _executed(tmp_path, success_criteria=READS_THE_LOG, sandbox=RECORDING) as (store, plan, executed):
            assert executed.build is not None
            _agent_wrote_the_log(_workspace(executed))
            _recorded(store, plan)
            check = dialog_grader(
                plan.tasks[0],
                session=Session.from_environ({}, settings=Settings(), host_home=tmp_path / "home"),
                store=store,
            )
            await check(executed.env, executed.build, _snapshot(executed)).check()
            kept = await executed.env.walk(f"{executed.env.workspace_root}/{RECORD_CLI_DIR}")
        assert kept == ["calls.jsonl", "x"]

    async def test_a_task_without_record_cli_gets_no_log(self, tmp_path: Path) -> None:
        async with _executed(tmp_path) as (store, plan, executed):
            _recorded(store, plan)
            graded = await _grade(store, plan, executed, tmp_path)
            written = await executed.env.exists(f"{executed.env.workspace_root}/{RECORD_CLI_DIR}")
        assert graded is not None
        assert not written
