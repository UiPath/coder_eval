"""`rederive`: the derived records rebuilt from the raw stream, equal to what the run wrote.

A run over the fake CLI writes its records; they are then damaged — the trajectory deleted, the
execution's derived fields tampered with — and `rederive` must restore both field for field. A
torn execution cannot be rebuilt (it names the environment and the identity no line carries),
so it is skipped and counted, as is a key with no stream and a dialog with no stored user steps.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from coder_eval.pipeline.admit import admit
from coder_eval.pipeline.execute import execute, finalize
from coder_eval.pipeline.execute_records import failed_execution
from coder_eval.pipeline.options import RunOptions
from coder_eval.pipeline.redact import Redactor
from coder_eval.pipeline.rederive import rederive
from coder_eval.pipeline.run import run
from coder_eval.pipeline.run_layout import EXECUTION_JSON, STREAM_JSONL, TRAJECTORY_JSON
from coder_eval.pipeline.run_store import RunStore
from coder_eval.pipeline.session import Session
from coder_eval.schema.inputs.harness_contract import UsageGranularity
from coder_eval.schema.inputs.routing import LiteLLMRoute
from coder_eval.schema.records.common import Outcome, ReplicateKey
from coder_eval.schema.records.plan import Plan, Routes
from coder_eval.schema.records.stream import HarnessLine, RunnerLine
from coder_eval.schema.settings import Settings
from tests.unit.harness.conftest import install_fake
from tests.unit.harness.fake_harness import FOLLOWED_USAGE, FakeHarness, fake_contract
from tests.unit.harness.fake_simulator import ScriptedGrader, ScriptedUserSimulator
from tests.unit.pipeline.conftest import SIMULATION, compile_fake, fake_environ, fake_task


_SESSION = Session.from_environ({}, settings=Settings())
"""Rederive reads only the settings: the cost log of a nonce'd replicate."""


pytestmark = pytest.mark.usefixtures("fake_kind")


async def _ran(tmp_path: Path, plan: Plan, *, scenario: str = "clean") -> RunStore:
    install_fake(tmp_path / "fake-bin", scenario)
    store = RunStore(tmp_path / "run", redactor=Redactor())
    session = Session.from_environ(
        fake_environ(tmp_path / "fake-bin", tmp_path / "home"),
        settings=Settings(runs_dir=tmp_path / "runs"),
        host_home=tmp_path / "home",
    )
    await run(
        admit(plan, RunOptions(), store, session),
        session,
    )
    return store


async def test_a_deleted_trajectory_and_a_tampered_execution_are_restored(tmp_path: Path) -> None:
    plan = compile_fake([fake_task(tmp_path / "tasks")])
    store = await _ran(tmp_path, plan)
    key = plan.tasks[0].key
    original = store.load(key)
    assert original.execution is not None
    assert original.trajectory is not None
    (store.replicate_dir(key) / TRAJECTORY_JSON).unlink()
    store.write_execution(key, original.execution.model_copy(update={"outcome": Outcome.CRASHED, "model_turns": None}))
    done = await rederive(store, _SESSION)
    restored = store.load(key)
    assert (done.rebuilt, done.skipped) == (1, 0)
    assert restored.trajectory == original.trajectory
    assert restored.execution == original.execution


async def test_a_run_whose_usage_was_followed_rederives_to_the_same_records(tmp_path: Path, fake_kind: Any) -> None:
    """The usage of this turn is in its followed file only, so a rederive that dropped `follow` lines differs."""
    fake_kind("FollowingHarness")
    plan = compile_fake([fake_task(tmp_path / "tasks")])
    store = await _ran(tmp_path, plan, scenario="follow_usage")
    key = plan.tasks[0].key
    original = store.load(key)
    assert original.trajectory is not None
    assert original.trajectory.final_metrics is not None
    assert original.trajectory.final_metrics.total_completion_tokens == FOLLOWED_USAGE["output"]
    assert [line for line in store.read_stream(key) or [] if isinstance(line, HarnessLine) and line.src == "follow"]
    (store.replicate_dir(key) / TRAJECTORY_JSON).unlink()
    done = await rederive(store, _SESSION)
    restored = store.load(key)
    assert (done.rebuilt, done.skipped) == (1, 0)
    assert restored.trajectory == original.trajectory
    assert restored.execution == original.execution


async def test_a_key_with_no_stream_or_a_torn_execution_is_skipped_and_counted(tmp_path: Path) -> None:
    files = [fake_task(tmp_path / "tasks", "a"), fake_task(tmp_path / "tasks", "b")]
    plan = compile_fake(files)
    store = await _ran(tmp_path, plan)
    (store.replicate_dir(plan.tasks[0].key) / STREAM_JSONL).unlink()
    (store.replicate_dir(plan.tasks[1].key) / EXECUTION_JSON).write_text("{", encoding="utf-8")
    done = await rederive(store, _SESSION)
    assert (done.rebuilt, done.skipped) == (0, 2)


async def test_a_torn_last_stream_line_is_skipped_and_the_key_rebuilt(tmp_path: Path) -> None:
    """A killed run leaves a fragment at the end of the stream; the lines before it still replay."""
    plan = compile_fake([fake_task(tmp_path / "tasks")])
    store = await _ran(tmp_path, plan)
    key = plan.tasks[0].key
    original = store.load(key).trajectory
    with store.stream_path(key).open("a", encoding="utf-8") as stream:
        stream.write('{"src": "stdo')
    done = await rederive(store, _SESSION)
    assert (done.rebuilt, store.load(key).trajectory) == (1, original)


async def test_a_failure_the_pipeline_recorded_is_kept(tmp_path: Path) -> None:
    plan = compile_fake([fake_task(tmp_path / "tasks")])
    store = await _ran(tmp_path, plan)
    key = plan.tasks[0].key
    recorded = failed_execution(plan.tasks[0], run_id=plan.run_id, plan_digest="0" * 64, exc=RuntimeError("boom"))
    store.write_execution(key, recorded.model_copy(update={"plan_ref": store.load(key).execution.plan_ref}))  # type: ignore[union-attr]
    done = await rederive(store, _SESSION)
    assert done.skipped == 1
    execution = store.load(key).execution
    assert execution is not None
    assert execution.error is not None
    assert execution.error.message == "boom"


async def test_a_dialog_is_replayed_with_its_stored_user_steps(tmp_path: Path, fake_kind: Any) -> None:
    fake_kind("ResumingHarness")
    install_fake(tmp_path / "fake-bin", "clean")
    plan = compile_fake([fake_task(tmp_path / "tasks", simulation={**SIMULATION, "check_criteria": "end_of_dialog"})])
    store = RunStore(tmp_path / "run", redactor=Redactor())
    store.write_plan(plan)
    executed = await execute(
        plan.tasks[0],
        session=Session.from_environ(
            fake_environ(tmp_path / "fake-bin", tmp_path / "home"), settings=Settings(), host_home=tmp_path / "home"
        ),
        store=store,
        simulator_factory=lambda _plan, _session: ScriptedUserSimulator(["and again"]),
        grader_for=lambda _env, _build, _snapshot: ScriptedGrader(),
    )
    key = plan.tasks[0].key
    await finalize(executed.env, key, store=store, preservation=plan.tasks[0].preservation, keep=frozenset())
    original = store.load(key)
    assert original.execution is not None
    assert original.execution.dialog is not None
    store.write_execution(key, original.execution.model_copy(update={"model_turns": None}))
    done = await rederive(store, _SESSION)
    assert done.rebuilt == 1
    assert store.load(key).trajectory == original.trajectory
    assert store.load(key).execution == original.execution
    (store.replicate_dir(key) / TRAJECTORY_JSON).unlink()
    assert (await rederive(store, _SESSION)).skipped == 1, "no stored user steps to replay with"


async def _replay_refused(tmp_path: Path, damage: Callable[[list[str]], list[str]]) -> None:
    """The stream damaged by ``damage`` cannot be replayed: the key is skipped and both records keep every byte."""
    plan = compile_fake([fake_task(tmp_path / "tasks")])
    store = await _ran(tmp_path, plan)
    key = plan.tasks[0].key
    replicate = store.replicate_dir(key)
    kept = {name: (replicate / name).read_bytes() for name in (EXECUTION_JSON, TRAJECTORY_JSON)}
    stream = store.stream_path(key)
    stream.write_text("".join(damage(stream.read_text(encoding="utf-8").splitlines(keepends=True))), encoding="utf-8")
    done = await rederive(store, _SESSION)
    assert (done.rebuilt, done.skipped) == (0, 1)
    assert {name: (replicate / name).read_bytes() for name in kept} == kept


def _event(line: str) -> object:
    return json.loads(line).get("event")


async def test_a_truncated_stream_keeps_its_records(tmp_path: Path) -> None:
    """A stream cut in the middle of a line before its first turn holds no turn to replay."""

    def cut(lines: list[str]) -> list[str]:
        at = next(index for index, line in enumerate(lines) if _event(line) == "attempt_started")
        return [*lines[:at], lines[at][: len(lines[at]) // 2]]

    await _replay_refused(tmp_path, cut)


async def test_a_stream_with_no_header_keeps_its_records(tmp_path: Path) -> None:
    await _replay_refused(tmp_path, lambda lines: [line for line in lines if _event(line) != "stream_opened"])


async def test_rederive_marks_a_timed_out_row_a_floor(tmp_path: Path) -> None:
    """A TIMEOUT folded before the timeout floor held a complete cost; the repair corrects it."""
    install_fake(tmp_path / "fake-bin", "hang")
    plan = compile_fake([fake_task(tmp_path / "tasks")])
    entry = plan.tasks[0]
    assert entry.task is not None
    assert entry.task.run_limits is not None
    limits = entry.task.run_limits.model_copy(update={"turn_timeout": 1})
    entry = entry.model_copy(update={"task": entry.task.model_copy(update={"run_limits": limits})})
    plan = plan.model_copy(update={"tasks": [entry]})
    store = RunStore(tmp_path / "run", redactor=Redactor())
    store.write_plan(plan)
    executed = await execute(
        entry,
        session=Session.from_environ(
            fake_environ(tmp_path / "fake-bin", tmp_path / "home"), settings=Settings(), host_home=tmp_path / "home"
        ),
        store=store,
    )
    await finalize(executed.env, entry.key, store=store, preservation=entry.preservation, keep=frozenset())
    original = store.load(entry.key).execution
    assert original is not None
    assert original.outcome is Outcome.TIMEOUT
    store.write_execution(
        entry.key, original.model_copy(update={"cost": original.cost.model_copy(update={"complete": True})})
    )
    assert (await rederive(store, _SESSION)).rebuilt == 1
    restored = store.load(entry.key).execution
    assert restored is not None
    assert restored.cost.complete is False
    assert store.reindex(rederive=True).rows[0].cost_complete is False


async def test_an_unreadable_cost_log_does_not_abort_rederive(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    plan = compile_fake([fake_task(tmp_path / "tasks")])
    entry = plan.tasks[0].model_copy(update={"routes": Routes(agent=LiteLLMRoute())})
    plan = plan.model_copy(update={"tasks": [entry]})
    store = await _ran(tmp_path, plan)
    execution = store.load(entry.key).execution
    assert execution is not None
    assert execution.identity.execution_nonce is not None
    reads: list[object] = []

    def denied(path: object) -> list[object]:
        reads.append(path)
        raise PermissionError("denied")

    monkeypatch.setattr("coder_eval.pipeline.execute_records.load_cost_records", denied)
    done = await rederive(
        store, Session.from_environ({}, settings=Settings(litellm_cost_log=str(tmp_path / "costs.jsonl")))
    )
    assert (done.rebuilt, done.skipped) == (1, 0)
    assert len(reads) == 1


async def test_each_key_reads_its_stream_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    plan = compile_fake([fake_task(tmp_path / "tasks", "a"), fake_task(tmp_path / "tasks", "b")])
    store = await _ran(tmp_path, plan)
    read = RunStore.read_stream
    calls: list[ReplicateKey] = []

    def spy(self: RunStore, key: ReplicateKey) -> list[HarnessLine | RunnerLine] | None:
        calls.append(key)
        return read(self, key)

    monkeypatch.setattr(RunStore, "read_stream", spy)
    done = await rederive(store, _SESSION)
    assert done.rebuilt == 2
    assert calls == [task.key for task in plan.tasks]


async def test_a_key_with_no_execution_reads_no_stream(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    plan = compile_fake([fake_task(tmp_path / "tasks", "a"), fake_task(tmp_path / "tasks", "b")])
    store = await _ran(tmp_path, plan)
    (store.replicate_dir(plan.tasks[0].key) / EXECUTION_JSON).unlink()
    read = RunStore.read_stream
    calls: list[ReplicateKey] = []

    def spy(self: RunStore, key: ReplicateKey) -> list[HarnessLine | RunnerLine] | None:
        calls.append(key)
        return read(self, key)

    monkeypatch.setattr(RunStore, "read_stream", spy)
    done = await rederive(store, _SESSION)
    assert (done.rebuilt, done.skipped) == (1, 1)
    assert calls == [plan.tasks[1].key]


async def test_a_recorded_failure_with_no_stream_is_skipped_without_a_word(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """The common `failed_execution`: the pipeline raised before any stream line."""
    plan = compile_fake([fake_task(tmp_path / "tasks")])
    store = await _ran(tmp_path, plan)
    key = plan.tasks[0].key
    recorded = failed_execution(plan.tasks[0], run_id=plan.run_id, plan_digest="0" * 64, exc=RuntimeError("boom"))
    store.write_execution(key, recorded.model_copy(update={"plan_ref": store.load(key).execution.plan_ref}))  # type: ignore[union-attr]
    (store.replicate_dir(key) / STREAM_JSONL).unlink()
    with caplog.at_level("WARNING"):
        done = await rederive(store, _SESSION)
    assert done.skipped == 1
    assert not [record for record in caplog.records if record.name.startswith("coder_eval.pipeline.rederive")]


async def test_rederive_reads_the_recorded_contract_not_the_installed_class(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A plugin upgrade that changes the class constant does not change a stored run's records."""
    plan = compile_fake([fake_task(tmp_path / "tasks")])
    store = await _ran(tmp_path, plan)
    key = plan.tasks[0].key
    original = store.load(key)
    monkeypatch.setattr(FakeHarness, "contract", fake_contract(granularity=UsageGranularity.TURN))
    (store.replicate_dir(key) / TRAJECTORY_JSON).unlink()
    done = await rederive(store, _SESSION)
    restored = store.load(key)
    assert (done.rebuilt, done.skipped) == (1, 0)
    assert restored.trajectory == original.trajectory
    assert restored.execution == original.execution


async def test_an_entry_that_records_no_contract_keeps_its_records(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Such an entry is not replayed under the installed class: it keeps its records and is counted."""
    plan = compile_fake([fake_task(tmp_path / "tasks")])
    store = await _ran(tmp_path, plan)
    key = plan.tasks[0].key
    original = store.load(key)
    entry = plan.tasks[0]
    uncontracted = plan.model_copy(
        update={"tasks": [entry.model_copy(update={"harness": entry.harness.model_copy(update={"contract": None})})]}
    )
    monkeypatch.setattr(store, "read_plan", lambda: uncontracted)
    done = await rederive(store, _SESSION)
    kept = store.load(key)
    assert (done.rebuilt, done.skipped) == (0, 1)
    assert (kept.trajectory, kept.execution) == (original.trajectory, original.execution)
