"""A docker task with `sandbox.docker.working_dir`: nothing is mounted, and `stop()` captures the tree.

A detached grade of such a row installs its lost `env_packages` again; a bind-mount row kept them.
"""

from __future__ import annotations

import logging
import os
from datetime import UTC, datetime
from pathlib import Path

import pytest

from coder_eval.cli.task_files import expand_task_files
from coder_eval.env.ignore import VENV_DIRNAME
from coder_eval.pipeline.admit import admit
from coder_eval.pipeline.evaluate import RecordedTrust, grade_stored
from coder_eval.pipeline.options import EXECUTE_ONLY, RunOptions
from coder_eval.pipeline.redact import Redactor
from coder_eval.pipeline.run import run
from coder_eval.pipeline.run_store import RunStore
from coder_eval.pipeline.session import Session
from coder_eval.resolve.load import load_experiments
from coder_eval.resolve.options import PlanOptions
from coder_eval.resolve.overrides import build_overrides
from coder_eval.resolve.plan import Plan, compile_plan
from coder_eval.schema.settings import Settings
from tests.contract.env.conftest import docker_is_usable
from tests.unit.resolve.conftest import REPO


pytestmark = pytest.mark.docker

WORKING_DIR_TASK = """\
task_id: working_dir_row
description: A docker row whose workspace is the image's own /app, captured at stop().
agent:
  type: none
sandbox:
  driver: docker
  docker:
    image: coder-eval-agent:latest
    working_dir: /app
"""

SIX = """\
  python:
    env_packages: ["six==1.16.0"]
success_criteria:
  - type: run_command
    command: "python -c 'import six; print(six.__version__)'"
    timeout: 60
    description: The env_packages install is importable at grade time.
"""

WORKING_DIR_SIX_TASK = WORKING_DIR_TASK + SIX

BIND_MOUNT_SIX_TASK = f"""\
task_id: bind_mount_row
description: A docker row whose workspace is a bind mount of artifacts/.
agent:
  type: none
sandbox:
  driver: docker
  docker:
    image: coder-eval-agent:latest
{SIX}"""

MARKER = "marker.txt"

MARKER_TASK = f"""{WORKING_DIR_TASK}pre_run:
  - command: "echo written-in-the-container > /app/{MARKER}"
success_criteria:
  - type: file_exists
    path: {MARKER}
    description: The pre_run file is in the workspace at grade time.
"""


def _plan(task_file: Path) -> Plan:
    experiment, default_experiment = load_experiments(None, environ={})
    plan = compile_plan(
        expand_task_files([task_file]),
        experiment=experiment,
        default_experiment=default_experiment,
        options=PlanOptions(environ={}, cwd=REPO, overrides=build_overrides()),
        settings=Settings(),
        run_id="docker-working-dir",
        created_at=datetime(2026, 3, 7, 12, 0, tzinfo=UTC),
    )
    assert isinstance(plan, Plan), plan
    return plan


async def test_a_working_dir_run_logs_no_preserve_error(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    """`stop()` copies the tree out first, and `preserve` then moves it into `artifacts/`."""
    if (why := docker_is_usable()) is not None:
        pytest.skip(why)
    task_file = tmp_path / "task.yaml"
    task_file.write_text(MARKER_TASK, encoding="utf-8")
    plan = _plan(task_file)
    store = RunStore(tmp_path / "run", redactor=Redactor())
    with caplog.at_level(logging.ERROR):
        session = Session.from_environ(
            {name: os.environ[name] for name in ("PATH", "HOME") if name in os.environ},
            settings=Settings(runs_dir=tmp_path / "runs"),
            host_home=tmp_path / "home",
        )
        outcome = await run(
            admit(plan, RunOptions(), store, session),
            session,
        )
    assert "could not be preserved" not in caplog.text
    marker = store.artifacts_dir(plan.tasks[0].key) / MARKER
    assert marker.read_text(encoding="utf-8") == "written-in-the-container\n"
    assert outcome.exit_code() == 0


async def _executed_then_graded(tmp_path: Path, task: str) -> tuple[bool, str | None, Path]:
    """Execute only, then a detached grade: whether the venv survived, the verdict, the artifacts."""
    if (why := docker_is_usable()) is not None:
        pytest.skip(why)
    task_file = tmp_path / "task.yaml"
    task_file.write_text(task, encoding="utf-8")
    plan = _plan(task_file)
    store = RunStore(tmp_path / "run", redactor=Redactor())
    environ = {name: os.environ[name] for name in ("PATH", "HOME") if name in os.environ}
    settings = Settings(runs_dir=tmp_path / "runs")
    session = Session.from_environ(environ, settings=settings, host_home=tmp_path / "home")
    await run(
        admit(plan, RunOptions(phases=EXECUTE_ONLY), store, session),
        session,
    )
    artifacts = store.artifacts_dir(plan.tasks[0].key)
    kept = (artifacts / VENV_DIRNAME).is_dir()
    graded = await grade_stored(
        Session.from_environ(environ, settings=settings, host_home=tmp_path / "home"),
        store,
        plan.tasks[0].key,
        environ=environ,
        trigger="evaluate",
        allow_host_grading=False,
        trust=RecordedTrust(True),
    )
    return kept, graded.verdict if graded is not None else None, artifacts


async def test_a_bind_mount_row_grades_detached_with_its_packages(tmp_path: Path) -> None:
    kept, verdict, _ = await _executed_then_graded(tmp_path, BIND_MOUNT_SIX_TASK)
    assert (kept, verdict) == (True, "PASS")


async def test_a_working_dir_row_grades_detached_after_a_reinstall(tmp_path: Path) -> None:
    """The capture drops `.venv`; the grade container installs it into the grade's copy, so `artifacts/`
    stays without it."""
    kept, verdict, artifacts = await _executed_then_graded(tmp_path, WORKING_DIR_SIX_TASK)
    assert (kept, verdict) == (False, "PASS")
    assert not (artifacts / VENV_DIRNAME).exists()
