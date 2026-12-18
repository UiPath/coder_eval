"""`execute` then `evaluate` grades exactly as `run` does.

Two stores over one plan, the entries pointed at the agentless harness as the corpus gate does:
`run()` in one; `run(phases={"execute"})` then `grade_stored` in the other. The two last grades
are equal field for field but for when they were made, how long they took and what asked for
them. A directory grade over the first run's `artifacts/` reaches the same verdict and scores.
"""

from __future__ import annotations

import json
import os
import re
from datetime import UTC, datetime
from pathlib import Path

import pytest

from coder_eval.cli.task_files import expand_task_files
from coder_eval.env.workspace import REGRADE_DIR_PREFIX
from coder_eval.pipeline.admit import admit
from coder_eval.pipeline.compile import compile_tasks
from coder_eval.pipeline.evaluate import Adopt, RecordedTrust, grade_path, grade_stored
from coder_eval.pipeline.options import EXECUTE_ONLY, RunOptions
from coder_eval.pipeline.redact import Redactor
from coder_eval.pipeline.run import run
from coder_eval.pipeline.run_layout import ARTIFACTS_DIR
from coder_eval.pipeline.run_store import RunStore
from coder_eval.pipeline.session import Session
from coder_eval.resolve.load import load_experiments
from coder_eval.resolve.options import PlanOptions
from coder_eval.resolve.plan import Plan, compile_plan
from coder_eval.schema.records.grade import Grade
from coder_eval.schema.settings import Settings
from tests.contract.pipeline.test_none_corpus_run import SETTINGS, _agentless
from tests.hermetic import hermetic_path
from tests.unit.resolve.conftest import REPO


TASKS = ["agentless_smoke_test.yaml", "hello_date.yaml"]
MASKED = {
    "graded_at": True,
    "duration_ms": True,
    "grader": {"trigger", "workspace"},
    "criteria": {"__all__": {"duration_ms"}},
}
"""When a grade was made, how long it and each check took, what asked for it, and which workspace it saw."""


def _plan(name: str) -> Plan:
    experiment, default_experiment = load_experiments(None, environ={})
    result = compile_plan(
        expand_task_files([REPO / "tasks" / name]),
        experiment=experiment,
        default_experiment=default_experiment,
        options=PlanOptions(environ={}, cwd=REPO),
        settings=SETTINGS,
        run_id="equivalence",
        created_at=datetime(2026, 3, 5, 12, 0, tzinfo=UTC),
    )
    assert isinstance(result, Plan), result
    return result.model_copy(update={"tasks": [_agentless(entry) for entry in result.tasks]})


def _comparable(grade: Grade, workspace: str) -> str:
    """The grade minus `MASKED`, with the workspace root it saw spelled as a placeholder.

    The run grades its temp workspace and the detached grade a copy of `artifacts/` at a temp
    path, so a command's own output names two different roots for one tree. A root is masked as
    written, with ``/`` separators and as a Python ``repr`` quotes it (Windows' ``python: can't open
    file``), each also JSON-escaped, so a Windows root is masked too.
    """
    text = grade.model_dump_json(exclude=MASKED)
    roots = {workspace, os.path.realpath(workspace)}
    forms = {
        form
        for root in roots
        for spelled in (root, root.replace("\\", "/"), root.replace("\\", "\\\\"))
        for form in (spelled, json.dumps(spelled)[1:-1])
    }
    for form in sorted(forms, key=len, reverse=True):
        text = text.replace(form, "<workspace>")
    return re.sub(rf"[^'\"\s]*{REGRADE_DIR_PREFIX}[^/\\]+(?:/|\\{{1,4}})workspace", "<workspace>", text)


async def _last_grade(plan: Plan, run_dir: Path, *, detached: bool, home: Path) -> tuple[RunStore, Grade]:
    store = RunStore(run_dir, redactor=Redactor())
    settings = Settings(runs_dir=run_dir.parent / "runs")
    session = Session.from_environ({"PATH": hermetic_path()}, settings=settings, host_home=home)
    await run(
        admit(
            plan,
            RunOptions(phases=EXECUTE_ONLY) if detached else RunOptions(),
            store,
            session,
        ),
        session,
    )
    key = plan.tasks[0].key
    if detached:
        await grade_stored(
            Session.from_environ({"PATH": hermetic_path()}, settings=settings, host_home=home),
            store,
            key,
            environ={"PATH": hermetic_path()},
            trigger="evaluate",
            allow_host_grading=False,
            trust=RecordedTrust(True),
        )
    grades = store.load(key).grades
    assert grades, f"{key} was not graded"
    return store, grades[-1]


@pytest.mark.parametrize("name", TASKS)
async def test_execute_then_evaluate_equals_run(name: str, tmp_path: Path) -> None:
    plan = _plan(name)
    ran_store, ran = await _last_grade(plan, tmp_path / "ran", detached=False, home=tmp_path / "home")
    detached_store, detached = await _last_grade(plan, tmp_path / "detached", detached=True, home=tmp_path / "home")
    assert (ran.grader.trigger, detached.grader.trigger) == ("run", "evaluate")
    assert (ran.grader.workspace, detached.grader.workspace) == ("adopted", "snapshot")
    key = plan.tasks[0].key
    ran_execution = ran_store.load(key).execution
    assert ran_execution is not None
    assert ran_execution.workspace is not None
    artifacts = str(detached_store.replicate_dir(key) / ARTIFACTS_DIR)
    assert _comparable(ran, ran_execution.workspace.path) == _comparable(detached, artifacts)

    settings = Settings(runs_dir=tmp_path / "runs")
    environ = {"PATH": hermetic_path()}
    by_path_plan = compile_tasks(
        [REPO / "tasks" / name],
        experiment=None,
        options=PlanOptions(environ=environ, cwd=Path.cwd()),
        settings=settings,
    )
    path_session = Session.from_environ(environ, settings=settings, host_home=tmp_path / "home")
    path_store = path_session.store(tmp_path / "path")
    path_store.write_plan(by_path_plan)
    by_path = await grade_path(
        path_session,
        path_store,
        by_path_plan,
        ran_store.replicate_dir(plan.tasks[0].key) / ARTIFACTS_DIR,
        environ=environ,
        mode=Adopt(),
    )
    assert by_path is not None
    assert by_path.verdict == ran.verdict
    assert [result.score for result in by_path.criteria] == [result.score for result in ran.criteria]
