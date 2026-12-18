"""`run()` under docker: the agentless smoke task in a container, graded inside it.

The container half of the 7.1 exit: the execute environment is a `DockerEnvironment`, the grade
runs in it after the reap on the grader layer, and the workspace is the run's own ``artifacts/``
from the start (``DIRECT_WRITE``, the docker default).
"""

from __future__ import annotations

import os
from datetime import UTC, datetime
from pathlib import Path

import pytest

from coder_eval.cli.task_files import expand_task_files
from coder_eval.pipeline.admit import admit
from coder_eval.pipeline.options import RunOptions
from coder_eval.pipeline.redact import Redactor
from coder_eval.pipeline.run import run
from coder_eval.pipeline.run_layout import ARTIFACTS_DIR, EXECUTION_JSON, GRADES_JSONL, STREAM_JSONL, TRAJECTORY_JSON
from coder_eval.pipeline.run_store import RunStore
from coder_eval.pipeline.session import Session
from coder_eval.reports.publish import publish
from coder_eval.resolve.load import load_experiments
from coder_eval.resolve.options import PlanOptions
from coder_eval.resolve.overrides import build_overrides
from coder_eval.resolve.plan import Plan, compile_plan
from coder_eval.schema.settings import Settings
from tests.contract.env.conftest import docker_is_usable
from tests.contract.env.test_corpus_builds import SMOKE_TASK
from tests.unit.resolve.conftest import REPO


pytestmark = pytest.mark.docker


@pytest.mark.parametrize("set_overrides", [[], ["sandbox.docker.integrity=true"]], ids=["default", "integrity"])
async def test_the_smoke_task_runs_and_grades_inside_its_container(tmp_path: Path, set_overrides: list[str]) -> None:
    """The docker CLI reads its own PATH and HOME from the run's host mapping, as the CLI hands it.

    The integrity record is there only when the task asks for it.
    """
    if (why := docker_is_usable()) is not None:
        pytest.skip(why)
    experiment, default_experiment = load_experiments(None, environ={})
    plan = compile_plan(
        expand_task_files([REPO / "tasks" / f"{SMOKE_TASK}.yaml"]),
        experiment=experiment,
        default_experiment=default_experiment,
        options=PlanOptions(
            environ={}, cwd=REPO, overrides=build_overrides(driver="docker", set_overrides=set_overrides)
        ),
        settings=Settings(),
        run_id="docker-run",
        created_at=datetime(2026, 3, 5, 12, 0, tzinfo=UTC),
    )
    assert isinstance(plan, Plan), plan
    store = RunStore(tmp_path / "run", redactor=Redactor())
    session = Session.from_environ(
        {name: os.environ[name] for name in ("PATH", "HOME") if name in os.environ},
        settings=Settings(runs_dir=tmp_path / "runs"),
        host_home=tmp_path / "home",
    )
    outcome = await run(
        admit(plan, RunOptions(), store, session),
        session,
    )
    key = plan.tasks[0].key
    replicate = store.replicate_dir(key)
    assert {EXECUTION_JSON, TRAJECTORY_JSON, STREAM_JSONL, GRADES_JSONL} <= {path.name for path in replicate.iterdir()}
    grades = store.load(key).grades
    assert grades
    if set_overrides:
        assert grades[-1].integrity is not None
        assert grades[-1].integrity.toolset == "grader_layer"
    else:
        assert grades[-1].integrity is None
    assert grades[-1].grader.where == "environment"
    proof = (replicate / ARTIFACTS_DIR / "proof.txt").read_text(encoding="utf-8")
    assert proof.rstrip() == "coder-eval-ran-without-a-coder"
    assert outcome.exit_code() == 0
    publish(store, outcome.index)
    execution = store.load(key).execution
    assert execution is not None
    page = (store.run_dir / store.task_report_href(key)).read_text(encoding="utf-8")
    assert "<h2>Environment</h2>" in page
    assert execution.environment.kind == "docker"
    assert execution.environment.image_digest
    environment = page.split("<h2>Environment</h2>", 1)[1].split("<h2>", 1)[0]
    assert execution.environment.image_digest in environment
