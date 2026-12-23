"""`evaluate TASK DIR` installs the task's `env_packages` again over a directory that has none.

Live: the install reaches PyPI. No model runs. ``cowsay`` is not in this project's environment,
so an import that works proves the grade installed it.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from coder_eval.pipeline.compile import compile_tasks
from coder_eval.pipeline.evaluate import Adopt, Copy, grade_path
from coder_eval.pipeline.session import Session
from coder_eval.resolve.options import PlanOptions
from coder_eval.schema.settings import Settings


pytestmark = pytest.mark.live

LOCAL_TASK = """\
task_id: path_grade_reinstall
description: A local task whose run_command needs an env_packages install.
agent:
  type: none
sandbox:
  driver: tempdir
  python:
    env_packages: ["cowsay==6.1"]
success_criteria:
  - type: run_command
    command: "python -c 'import cowsay; print(cowsay.__name__)'"
    timeout: 60
    description: The env_packages install is importable at grade time.
"""


async def _graded(tmp_path: Path, *, in_place: bool) -> str | None:
    task_file = tmp_path / "task.yaml"
    task_file.write_text(LOCAL_TASK, encoding="utf-8")
    directory = tmp_path / "work"
    directory.mkdir()
    (directory / "readme.txt").write_text("no venv here\n", encoding="utf-8")
    settings = Settings(runs_dir=tmp_path / "runs")
    environ = {name: os.environ[name] for name in ("PATH", "HOME") if name in os.environ}
    plan = compile_tasks(
        [task_file], experiment=None, options=PlanOptions(environ=environ, cwd=Path.cwd()), settings=settings
    )
    session = Session.from_environ(environ, settings=settings, host_home=tmp_path / "home")
    store = session.store(tmp_path / "run")
    store.write_plan(plan)
    graded = await grade_path(
        session, store, plan, directory, environ=environ, mode=Adopt() if in_place else Copy(keep=False)
    )
    return graded.verdict if graded is not None else None


async def test_a_copy_grade_installs_the_packages(tmp_path: Path) -> None:
    assert await _graded(tmp_path, in_place=False) == "PASS"
    assert not (tmp_path / "work" / ".venv").exists(), "a copy grade leaves the directory alone"


async def test_an_in_place_grade_installs_the_packages(tmp_path: Path) -> None:
    assert await _graded(tmp_path, in_place=True) == "PASS"
    assert (tmp_path / "work" / ".venv").is_dir(), "in place, the venv is written into the directory (ADR 0011)"
