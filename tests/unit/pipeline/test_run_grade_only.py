"""`run()` with the grade-only phase set: `evaluate` of a stored run through the one scheduler."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest
import typer
from defusedxml.ElementTree import fromstring

from coder_eval.cli.summary import finish
from coder_eval.pipeline import run as run_module
from coder_eval.pipeline.admit import admit
from coder_eval.pipeline.evaluate import GradeRequest, OperatorTrust, RecordedTrust
from coder_eval.pipeline.options import EXECUTE_AND_GRADE, EXECUTE_ONLY, GRADE_ONLY, RunOptions, RunPhase
from coder_eval.pipeline.redact import Redactor
from coder_eval.pipeline.run import NOTHING_GRADED, RunResult, run
from coder_eval.pipeline.run_layout import EXECUTION_JSON, LATEST_LINK, PLAN_JSON, RUN_JSON, RunStoreError
from coder_eval.pipeline.run_store import RunStore
from coder_eval.pipeline.session import Session
from coder_eval.reports.junit import render_junit
from coder_eval.schema.inputs.routing import LiteLLMRoute
from coder_eval.schema.records.common import ReplicateKey
from coder_eval.schema.records.index import RunIndex
from coder_eval.schema.records.plan import Plan, Routes
from coder_eval.schema.records.suite import SuiteVerdict
from coder_eval.schema.settings import Settings
from tests import factories
from tests.unit.harness.conftest import install_fake
from tests.unit.pipeline.conftest import FAKE_CRITERIA, compile_fake, fake_environ, fake_task


pytestmark = pytest.mark.usefixtures("fake_kind")

RECORDED = GradeRequest(RecordedTrust(allow_commands=True))


def _session(tmp_path: Path, *, runs_dir: Path | None = None, proxy: str | None = None) -> Session:
    return Session.from_environ(
        fake_environ(tmp_path / "fake-bin", tmp_path / "home"),
        settings=Settings(runs_dir=runs_dir or tmp_path / "elsewhere", litellm_base_url=proxy),
        host_home=tmp_path / "home",
    )


async def _executed(tmp_path: Path, *task_ids: str, max_parallel: int = 1, **fields: Any) -> tuple[Plan, RunStore]:
    install_fake(tmp_path / "fake-bin", "clean")
    tasks = [fake_task(tmp_path / "tasks", task_id, **fields) for task_id in task_ids]
    plan = compile_fake(tasks, max_parallel=max_parallel)
    store = RunStore(tmp_path / "runs" / plan.run_id, redactor=Redactor())
    session = _session(tmp_path)
    await run(admit(plan, RunOptions(phases=EXECUTE_ONLY), store, session), session)
    return plan, store


async def _grade(
    tmp_path: Path, store: RunStore, requests: Mapping[ReplicateKey, GradeRequest], session: Session | None = None
) -> RunResult:
    session = session or _session(tmp_path)
    admission = admit(store.read_plan(), RunOptions(phases=GRADE_ONLY), store, session, requests=requests)
    return await run(admission, session)


async def test_it_grades_executed_and_graded_keys_and_skips_a_pending_one(tmp_path: Path) -> None:
    plan, store = await _executed(tmp_path, "a", "b", "c")
    a, b, c = (entry.key for entry in plan.tasks)
    store.append_grade(b, factories.grade(verdict="FAIL"))
    (store.replicate_dir(c) / EXECUTION_JSON).unlink()
    outcome = await _grade(tmp_path, store, dict.fromkeys((a, b, c), RECORDED))
    assert [graded.key for graded in outcome.graded] == [a, b]
    assert [row.key for row in outcome.reported.rows] == [a, b], "the epilogue reports the keys it tried"
    assert [row.key for row in outcome.index.rows] == [a, b, c], "publish still writes the whole run"
    assert len(store.load(b).grades) == 2
    assert not (store.replicate_dir(c) / EXECUTION_JSON).exists(), "a pending key is never executed"
    assert outcome.exit_code() == 0


async def test_a_key_with_no_request_is_skipped(tmp_path: Path) -> None:
    plan, store = await _executed(tmp_path, "a", "b")
    a, b = (entry.key for entry in plan.tasks)
    outcome = await _grade(tmp_path, store, {a: RECORDED})
    assert [graded.key for graded in outcome.graded] == [a]
    assert store.load(b).grades == ()


async def test_a_requested_key_the_store_cannot_read_is_a_refusal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    plan, store = await _executed(tmp_path, "a", "b")
    a, b = (entry.key for entry in plan.tasks)
    real_status, real_load = RunStore.status, RunStore.load

    def refused(self: RunStore, key: ReplicateKey) -> Any:
        if key == b:
            raise RunStoreError("addresses a path outside the run directory")
        return real_status(self, key)

    def refused_load(self: RunStore, key: ReplicateKey) -> Any:
        if key == b:
            raise RunStoreError("addresses a path outside the run directory")
        return real_load(self, key)

    monkeypatch.setattr(RunStore, "status", refused)
    monkeypatch.setattr(RunStore, "load", refused_load)
    outcome = await _grade(tmp_path, store, dict.fromkeys((a, b), RECORDED))
    assert [(graded.key, graded.refusal) for graded in outcome.graded][1] == (
        b,
        "addresses a path outside the run directory",
    )
    assert outcome.exit_reasons() == ("1 grade(s) did not finish",)


async def test_it_reads_no_row_of_a_key_it_does_not_grade(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    plan, store = await _executed(tmp_path, "a", "b", "c")
    a, b, c = (entry.key for entry in plan.tasks)
    read: list[ReplicateKey] = []
    real_row = RunStore.row

    def counted(self: RunStore, key: ReplicateKey, **kwargs: Any) -> Any:
        read.append(key)
        return real_row(self, key, **kwargs)

    monkeypatch.setattr(RunStore, "row", counted)
    outcome = await _grade(tmp_path, store, {a: RECORDED})
    assert outcome.graded[0].grade is not None
    assert not {b, c} & set(read)


async def test_a_grade_only_run_reports_and_reads_only_the_keys_it_grades(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    plan, store = await _executed(tmp_path, "a", "b")
    a, b = (entry.key for entry in plan.tasks)
    read: list[ReplicateKey] = []
    heard: list[ReplicateKey] = []
    real_row = RunStore.row

    def counted(self: RunStore, key: ReplicateKey, **kwargs: Any) -> Any:
        read.append(key)
        return real_row(self, key, **kwargs)

    monkeypatch.setattr(RunStore, "row", counted)
    session = _session(tmp_path)
    admission = admit(store.read_plan(), RunOptions(phases=GRADE_ONLY), store, session, requests={a: RECORDED})
    await run(admission, session, on_finished=lambda key, _row: heard.append(key))
    assert heard == [a]
    assert b not in read


async def test_a_grade_only_run_reports_no_key_whose_grade_was_refused(tmp_path: Path) -> None:
    """A refused key appended no grade, so its stored row is not news."""
    plan, store = await _executed(tmp_path, "a", "b")
    a, b = (entry.key for entry in plan.tasks)
    heard: list[ReplicateKey] = []
    missing = GradeRequest(RecordedTrust(allow_commands=True), workspace=tmp_path / "typo")
    session = _session(tmp_path)
    admission = admit(
        store.read_plan(), RunOptions(phases=GRADE_ONLY), store, session, requests={a: missing, b: RECORDED}
    )
    outcome = await run(admission, session, on_finished=lambda key, _row: heard.append(key))
    assert {graded.key: graded.refusal is not None for graded in outcome.graded} == {a: True, b: False}
    assert heard == [b]


async def test_nothing_requested_is_nothing_graded_and_exits_1(tmp_path: Path) -> None:
    _, store = await _executed(tmp_path, "a")
    outcome = await _grade(tmp_path, store, {})
    assert (outcome.graded, outcome.reported.rows) == ((), [])
    assert outcome.exit_reasons() == (NOTHING_GRADED,)
    assert outcome.exit_code() == 1


async def test_a_failed_regrade_over_an_older_pass_did_not_finish(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    plan, store = await _executed(tmp_path, "a")
    (key,) = (entry.key for entry in plan.tasks)
    store.append_grade(key, factories.grade(verdict="PASS"))

    async def failing(*_: Any, **__: Any) -> None:
        return None

    monkeypatch.setattr(run_module, "grade_stored", failing)
    outcome = await _grade(tmp_path, store, {key: RECORDED})
    assert outcome.reported.rows[0].status.value == "SUCCESS", "the stored row still reads the older PASS"
    assert outcome.exit_reasons() == ("1 grade(s) did not finish",)
    assert outcome.exit_code() == 1


async def test_a_build_failure_is_a_refusal_and_its_row_is_an_error(tmp_path: Path) -> None:
    plan, store = await _executed(tmp_path, "a", pre_run=[{"command": "exit 3"}])
    (key,) = (entry.key for entry in plan.tasks)
    outcome = await _grade(tmp_path, store, {key: RECORDED})
    (graded,) = outcome.graded
    assert graded.grade is None
    assert graded.refusal is not None
    assert "failed its build" in graded.refusal
    assert outcome.exit_reasons() == ("1 row(s) error", "1 grade(s) did not finish")


async def test_a_refusal_over_an_older_pass_exits_1(tmp_path: Path) -> None:
    plan, store = await _executed(tmp_path, "a")
    (key,) = (entry.key for entry in plan.tasks)
    store.append_grade(key, factories.grade(verdict="PASS"))
    missing = GradeRequest(RecordedTrust(allow_commands=True), workspace=tmp_path / "typo")
    outcome = await _grade(tmp_path, store, {key: missing})
    (graded,) = outcome.graded
    assert graded.refusal is not None
    assert outcome.reported.rows[0].status.value == "SUCCESS", "the stored row still reads the older PASS"
    assert outcome.exit_reasons() == ("1 grade(s) did not finish",)


async def test_an_unexpected_error_is_a_grade_that_did_not_finish(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    plan, store = await _executed(tmp_path, "a")
    (key,) = (entry.key for entry in plan.tasks)

    async def broken(*_: Any, **__: Any) -> None:
        raise RuntimeError("the checker broke")

    monkeypatch.setattr(run_module, "grade_stored", broken)
    outcome = await _grade(tmp_path, store, {key: RECORDED})
    assert [(graded.grade, graded.refusal) for graded in outcome.graded] == [(None, None)]
    assert outcome.exit_reasons() == ("1 grade(s) did not finish",)
    assert "the checker broke" in store.grade_log_path(key).read_text(encoding="utf-8")


async def test_it_writes_no_plan_probes_no_proxy_and_leaves_the_latest_link(tmp_path: Path) -> None:
    plan, store = await _executed(tmp_path, "a")
    (key,) = (entry.key for entry in plan.tasks)
    edited = compile_fake([fake_task(tmp_path / "edited", "a", initial_prompt="something else")])
    on_litellm = edited.model_copy(
        update={"tasks": [edited.tasks[0].model_copy(update={"routes": Routes(agent=LiteLLMRoute(model="m"))})]}
    )
    before = (store.run_dir / PLAN_JSON).read_bytes()
    dead = _session(tmp_path, runs_dir=store.run_dir.parent, proxy="http://127.0.0.1:9")
    requests = {key: GradeRequest(OperatorTrust(edited.tasks[0]))}
    outcome = await run(admit(on_litellm, RunOptions(phases=GRADE_ONLY), store, dead, requests=requests), dead)
    assert (store.run_dir / PLAN_JSON).read_bytes() == before, "an edited task's compile does not replace the plan"
    assert not (store.run_dir.parent / LATEST_LINK).exists()
    assert [graded.grade is not None for graded in outcome.graded] == [True]


async def test_a_cancelled_grade_only_run_is_interrupted_and_reindexed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    plan, store = await _executed(tmp_path, "a", "b", max_parallel=2)
    started = asyncio.Event()
    calls: list[None] = []

    async def hanging(*_: Any, **__: Any) -> None:
        calls.append(None)
        started.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(run_module, "grade_stored", hanging)
    (store.run_dir / RUN_JSON).unlink()
    running = asyncio.create_task(_grade(tmp_path, store, {entry.key: RECORDED for entry in plan.tasks}))
    async with asyncio.timeout(30):
        await started.wait()
    running.cancel()
    outcome = await running
    assert outcome.interrupted
    assert outcome.exit_code() == 2
    assert (store.run_dir / RUN_JSON).exists(), "the interrupted run is reindexed"
    assert outcome.graded == (), "a cancelled grade is not recorded"
    assert len(calls) == 1, "a grade-only run grades one key at a time: the second key never started"


DATASET = {"rows": [{"id": "r1"}, {"id": "r2"}]}
GATED = {**FAKE_CRITERIA[0], "suite_thresholds": {"mean": 0.5}}
SECOND = {"type": "file_exists", "path": "proof.txt", "description": "second", "suite_thresholds": {"mean": 0.5}}
UNREACHABLE = {**FAKE_CRITERIA[0], "suite_thresholds": {"mean": 1.5}}


async def _regraded(
    tmp_path: Path, edited: list[dict[str, Any]], *, phases: frozenset[RunPhase] = EXECUTE_ONLY, rows: int = 2
) -> tuple[Plan, RunStore, RunResult]:
    """The dataset suite run with ``GATED`` under ``phases``, then its first ``rows`` rows graded with ``edited``."""
    install_fake(tmp_path / "fake-bin", "clean")
    plan = compile_fake([fake_task(tmp_path / "tasks", "ds", dataset=DATASET, success_criteria=[GATED])])
    store = RunStore(tmp_path / "runs" / plan.run_id, redactor=Redactor())
    session = _session(tmp_path)
    await run(admit(plan, RunOptions(phases=phases), store, session), session)
    changed = compile_fake([fake_task(tmp_path / "edited", "ds", dataset=DATASET, success_criteria=edited)])
    requests = {
        stored.key: GradeRequest(OperatorTrust(given))
        for stored, given in list(zip(plan.tasks, changed.tasks, strict=True))[:rows]
    }
    return plan, store, await _grade(tmp_path, store, requests, session)


def _suite(index: RunIndex) -> SuiteVerdict:
    verdict = index.tallies.by_variant_suite["default/ds"].suite
    assert verdict is not None
    return verdict


def _gate_failures(store: RunStore, plan: Plan, index: RunIndex) -> list[str | None]:
    """The failure messages of the JUnit ``suite-gates`` cases."""
    grades = {row.key: grade for row in index.rows if (grade := store.load(row.key).last_grade) is not None}
    root = fromstring(render_junit(index, plan, grades))
    (suite,) = [suite for suite in root.iter("testsuite") if suite.get("name") == "suite-gates"]
    return [failure.get("message") for failure in suite.iter("failure")]


async def test_an_edited_regrade_that_adds_a_criterion_gates_the_suite_by_it(tmp_path: Path) -> None:
    plan, store, outcome = await _regraded(tmp_path, [GATED, SECOND])
    verdict = _suite(outcome.index)
    assert [agg.description for agg in verdict.criterion_aggregates] == ["pre_run wrote its proof", "second"]
    assert [agg.rows_excluded for agg in verdict.criterion_aggregates] == [0, 0]
    assert [
        (c.metric, c.min_value, c.passed) for agg in verdict.criterion_aggregates for c in agg.threshold_checks
    ] == [("mean", 0.5, True), ("mean", 0.5, True)]
    assert verdict.passed
    assert _gate_failures(store, plan, outcome.index) == []


async def test_an_edited_regrade_that_raises_a_threshold_fails_the_suite(tmp_path: Path) -> None:
    plan, store, outcome = await _regraded(tmp_path, [UNREACHABLE])
    verdict = _suite(outcome.index)
    assert [
        (c.metric, c.min_value, c.passed) for agg in verdict.criterion_aggregates for c in agg.threshold_checks
    ] == [("mean", 1.5, False)]
    assert not verdict.passed
    assert _gate_failures(store, plan, outcome.index) == ["suite gate FAILED"]


async def test_report_and_aggregate_read_the_verdict_evaluate_wrote(tmp_path: Path) -> None:
    _, store, outcome = await _regraded(tmp_path, [UNREACHABLE])
    assert _suite(store.index()) == _suite(outcome.index)
    assert _suite(store.reindex()) == _suite(outcome.index)


async def test_evaluate_of_one_row_with_an_edited_task_prints_the_mixed_suite(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Both rows were graded by the run, so the edited one disagrees with the other."""
    plan, store, outcome = await _regraded(tmp_path, [GATED, SECOND], phases=EXECUTE_AND_GRADE, rows=1)
    reason = _suite(outcome.index).not_evaluated_reason
    assert reason == (
        "the graded rows of default/ds ran different criteria; re-grade every row of the suite with one task file"
    )
    assert len(outcome.reported.rows) == 1
    with pytest.raises(typer.Exit) as exited:
        finish(outcome, store, plan=plan)
    assert exited.value.exit_code == 0
    assert f"suite default/ds: gate not evaluated ({reason})" in capsys.readouterr().err.splitlines()
    stored = json.loads((store.run_dir / RUN_JSON).read_text(encoding="utf-8"))
    assert stored["tallies"]["by_variant_suite"]["default/ds"]["suite"]["not_evaluated_reason"] == reason
    assert _gate_failures(store, plan, outcome.index) == [f"suite gate not evaluated ({reason})"]


async def test_a_resumed_grading_run_after_an_edited_regrade_of_one_row_exits_1(tmp_path: Path) -> None:
    """ADR 0015#suite-criteria-come-from-grades: a later grading run exits 1 for the mixed suite."""
    plan, store, _ = await _regraded(tmp_path, [GATED, SECOND], phases=EXECUTE_AND_GRADE, rows=1)
    session = _session(tmp_path)
    options = RunOptions(phases=EXECUTE_AND_GRADE, resume=True, run_dir=store.run_dir)
    resumed = await run(admit(plan, options, store, session), session)
    assert _suite(resumed.reported).not_evaluated_reason is not None
    assert resumed.exit_reasons() == ("1 suite gate(s) not evaluated",)
    assert resumed.exit_code() == 1
