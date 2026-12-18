"""`run()` over the corpus with the `none` harness writes every record, and `publish` renders
`run.md` and a JUnit document over it.

Every corpus task outside `tasks/samples` that the corpus build gate can build runs its real
build and `pre_run`, one agentless turn, its grade, and `post_run`; no model is called. ``--type
none`` itself refuses almost the whole corpus at `plan` (a `none` task may carry no prompt and
no kind-only field), so the corpus is compiled under its own kinds and each entry is then
pointed at the `none` harness, with no judge, simulator or agent route. The eight docker tasks
are planned with ``sandbox.driver=tempdir``, as ``-D`` would. A task with an enabled `llm_judge`
stays ungraded and has no `grades.jsonl`, because the run has no judge route: the judge escalates.
The gate asserts the record set and the index, not the verdicts: the `none` kind writes no agent
files, so most tasks fail their criteria by design, and the verdict rules are pinned by
`tests/unit/pipeline/test_grade.py`.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime
from html.parser import HTMLParser
from pathlib import Path

import defusedxml.ElementTree as SafeET

from coder_eval.pipeline.admit import admit
from coder_eval.pipeline.options import RunOptions
from coder_eval.pipeline.redact import Redactor
from coder_eval.pipeline.run import run
from coder_eval.pipeline.run_layout import EXECUTION_JSON, GRADES_JSONL, RUN_HTML, RUN_MD, STREAM_JSONL, TRAJECTORY_JSON
from coder_eval.pipeline.run_store import RunStore
from coder_eval.pipeline.session import Session
from coder_eval.reports.publish import publish
from coder_eval.reports.templating import task_link
from coder_eval.resolve.load import load_experiments
from coder_eval.resolve.options import PlanOptions
from coder_eval.resolve.overrides import build_overrides
from coder_eval.resolve.plan import Plan, compile_plan
from coder_eval.schema.inputs.criteria import LLMJudgeCriterion
from coder_eval.schema.records.extension import HarnessRef
from coder_eval.schema.records.plan import Routes, TaskPlan
from coder_eval.schema.settings import Settings
from coder_eval_none.config import NoneAgentConfig
from coder_eval_none.harness import NoneHarness
from tests.contract.env.test_corpus_builds import BUILD_CONCURRENCY, SMOKE_TASK, buildable
from tests.corpus import own_task_files
from tests.hermetic import hermetic_path
from tests.unit.resolve.conftest import KEYED_HARNESS_SETTINGS, REPO, plugin_root


SAMPLES = REPO / "tasks" / "samples"
"""Out of the gate: the samples are written for a container (``/app`` paths), and the
``tempdir`` override that brings the corpus's docker tasks here would fail their builds."""

SETTINGS = Settings(anthropic_api_key="test-key")


def _corpus(tmp_path: Path) -> Plan:
    environ = {"PLUGIN_PATH": str(plugin_root(tmp_path, "analyze", "check-skill", "ci", "init", "lint-tasks", "task"))}
    experiment, default_experiment = load_experiments(None, environ=environ)
    result = compile_plan(
        [path for path in own_task_files() if SAMPLES not in path.parents],
        experiment=experiment,
        default_experiment=default_experiment,
        options=PlanOptions(
            environ=environ,
            cwd=REPO,
            overrides=build_overrides(driver="tempdir"),
            max_parallel=BUILD_CONCURRENCY,
        ),
        settings=SETTINGS,
        harness_settings=KEYED_HARNESS_SETTINGS,
        run_id="none-corpus",
        created_at=datetime(2026, 3, 5, 12, 0, tzinfo=UTC),
    )
    assert isinstance(result, Plan), f"the corpus must compile: {result}"
    return result.model_copy(update={"tasks": [_agentless(entry) for entry in buildable(result)]})


def _agentless(entry: TaskPlan) -> TaskPlan:
    """The entry with the `none` harness in place of its own, past the checks `plan` would make."""
    assert entry.task is not None
    task = entry.task.model_copy(update={"agent": NoneAgentConfig(type="none"), "simulation": None})
    harness = HarnessRef(kind=NoneHarness.kind, contract=NoneHarness.contract)
    return entry.model_copy(update={"task": task, "harness": harness, "routes": Routes(), "staged_plugins": None})


async def test_the_none_corpus_run_writes_every_record_and_the_index(tmp_path: Path) -> None:
    plan = _corpus(tmp_path)
    assert len(plan.tasks) >= 20, "an empty sweep would pass while proving nothing"
    store = RunStore(tmp_path / "run", redactor=Redactor())
    session = Session.from_environ(
        {"PATH": hermetic_path()},
        settings=SETTINGS.model_copy(update={"runs_dir": tmp_path / "runs"}),
        host_home=tmp_path / "home",
    )
    outcome = await run(
        admit(plan, RunOptions(), store, session),
        session,
    )
    judged = {
        entry.key
        for entry in plan.tasks
        if entry.task is not None
        and any(isinstance(c, LLMJudgeCriterion) and c.enabled for c in entry.task.success_criteria)
    }
    assert judged, "no judged task: the escalation below would prove nothing"
    missing = {
        f"{entry.key.task_id}/{name}"
        for entry in plan.tasks
        for name in (EXECUTION_JSON, TRAJECTORY_JSON, STREAM_JSONL, GRADES_JSONL)
        if not (store.replicate_dir(entry.key) / name).exists()
    }
    assert missing == {f"{entry.key.task_id}/{GRADES_JSONL}" for entry in plan.tasks if entry.key in judged}
    assert {row.category for row in outcome.index.rows if row.key in judged} == {"ungraded"}
    assert outcome.index.tallies.run.rows == len(plan.tasks)
    assert outcome.index.quarantined_keys == []
    smoke = next(row for row in outcome.index.rows if row.key.task_id == SMOKE_TASK)
    assert smoke.status == "SUCCESS"

    published = publish(store, outcome.index, junit_xml=tmp_path / "junit.xml")
    assert published.failures == ()
    run_md = (store.run_dir / RUN_MD).read_text(encoding="utf-8")
    assert run_md == published.run_md
    assert [entry.key.task_id for entry in plan.tasks if f"| {entry.key.task_id} |" not in run_md] == []
    root = SafeET.fromstring((tmp_path / "junit.xml").read_text(encoding="utf-8"))
    variant_cases = [case for suite in root.findall("testsuite") for case in suite.findall("testcase")]
    variant_cases = [case for case in variant_cases if case.get("classname") not in {"skipped", "suite-gates"}]
    assert len(variant_cases) == len(outcome.index.rows)
    every_case = root.findall("testsuite/testcase")
    assert root.get("tests") == str(len(every_case))
    for attribute, tag in (("failures", "failure"), ("errors", "error"), ("skipped", "skipped")):
        assert root.get(attribute) == str(sum(1 for case in every_case if case.find(tag) is not None))
    run_html = (store.run_dir / RUN_HTML).read_text(encoding="utf-8")
    executed = [row for row in outcome.index.rows if row.outcome is not None]
    for row in executed:
        href = store.task_report_href(row.key)
        assert f'href="{task_link(href)}"' in run_html, row.task_id
        page = (store.run_dir / href).read_text(encoding="utf-8")
        HTMLParser().feed(page)
        assert page.rstrip().endswith("</html>"), row.task_id
        assert "<h2>Generation Metrics</h2>" in page, row.task_id
    linked = set(re.findall(r'href="(\./[^"]*/task\.html)"', run_html))
    assert linked == {task_link(store.task_report_href(row.key)) for row in executed}
