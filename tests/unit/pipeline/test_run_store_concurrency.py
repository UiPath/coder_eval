"""N writers, one index, no torn file. One process writes a run, so there is no multi-process
variant (arch#rule-policy-host-processes)."""

from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from coder_eval.pipeline import run_layout as run_layout_module
from coder_eval.pipeline.redact import Redactor
from coder_eval.pipeline.run_layout import GRADES_JSONL, ROWS_JSONL, RUN_JSON, RunStoreError, write_text_atomic
from coder_eval.pipeline.run_store import RunStore
from coder_eval.schema.records.common import ReplicateKey
from coder_eval.schema.records.execution import Identity, PlanRef
from coder_eval.schema.records.grade import Grade
from coder_eval.schema.records.index import RowSummary
from coder_eval.schema.status import FinalStatus
from tests import factories


WRITERS = 16


def _keys() -> list[ReplicateKey]:
    return [ReplicateKey(variant_id="default", task_id=f"task-{index:02d}", replicate=0) for index in range(WRITERS)]


def _execution(key: ReplicateKey):
    identity = Identity(run_id="r", task_id=key.task_id, variant_id=key.variant_id, replicate=key.replicate)
    return factories.execution(identity=identity, plan_ref=PlanRef(task_key=key, plan_digest="0" * 64))


@pytest.fixture
def concurrent_run(tmp_path: Path) -> RunStore:
    """Sixteen threads each write their own key while a seventeenth re-indexes in a loop."""
    keys = _keys()
    store = RunStore(tmp_path / "run", redactor=Redactor())
    store.write_plan(factories.plan(tasks=[factories.task_plan(key=key) for key in keys]))
    done = False

    def write(key: ReplicateKey) -> None:
        store.write_execution(key, _execution(key))
        store.append_grade(key, factories.grade())

    def reindex_until_done() -> None:
        while not done:
            store.reindex()

    with ThreadPoolExecutor(max_workers=WRITERS + 1) as pool:
        indexer = pool.submit(reindex_until_done)
        for future in [pool.submit(write, key) for key in keys]:
            future.result()
        done = True
        indexer.result()
    return store


def test_every_row_line_is_whole_and_parses(concurrent_run: RunStore) -> None:
    lines = (concurrent_run.run_dir / ROWS_JSONL).read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2 * WRITERS
    for line in lines:
        RowSummary.model_validate_json(line)


def test_every_grade_file_is_whole(concurrent_run: RunStore) -> None:
    for key in _keys():
        lines = (concurrent_run.replicate_dir(key) / GRADES_JSONL).read_text(encoding="utf-8").splitlines()
        assert len(lines) == 1
        Grade.model_validate_json(lines[0])


def test_the_index_written_during_the_race_parses(concurrent_run: RunStore) -> None:
    json.loads((concurrent_run.run_dir / RUN_JSON).read_text(encoding="utf-8"))


def test_a_final_reindex_has_one_graded_row_per_key(concurrent_run: RunStore) -> None:
    index = concurrent_run.reindex()
    assert len(index.rows) == WRITERS
    assert {row.key for row in index.rows} == set(_keys())
    assert all(row.status is FinalStatus.SUCCESS for row in index.rows)
    assert index.tallies.run.succeeded == WRITERS


class TestTheExclusivePlanWrite:
    """Two stores racing to create ``plan.json``: one creates it, the other compares (the backlog row
    "Two runs started in the same second share one run directory")."""

    def test_two_stores_writing_the_same_plan_leave_one_file_and_no_error(self, tmp_path: Path) -> None:
        plan = factories.plan()
        stores = [RunStore(tmp_path / "run", redactor=Redactor()) for _ in range(8)]
        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(lambda store: store.write_plan(plan), stores))
        assert sorted(path.name for path in (tmp_path / "run").iterdir()) == ["plan.json"]

    def test_two_stores_writing_different_plans_refuse_one(self, tmp_path: Path) -> None:
        plans = [factories.plan(experiment_id=f"e{index}") for index in range(8)]
        stores = [RunStore(tmp_path / "run", redactor=Redactor()) for _ in plans]

        def write(pair: tuple[RunStore, object]) -> str:
            store, plan = pair
            try:
                store.write_plan(plan)  # type: ignore[arg-type]
            except RunStoreError:
                return "refused"
            return "written"

        with ThreadPoolExecutor(max_workers=8) as pool:
            outcomes = list(pool.map(write, zip(stores, plans, strict=True)))
        assert outcomes.count("written") == 1

    def test_an_exclusive_write_over_an_existing_file_leaves_it_and_no_temp_file(self, tmp_path: Path) -> None:
        path = tmp_path / "plan.json"
        path.write_text("first", encoding="utf-8")
        with pytest.raises(FileExistsError):
            write_text_atomic(path, "second", exclusive=True)
        assert path.read_text(encoding="utf-8") == "first"
        assert sorted(entry.name for entry in tmp_path.iterdir()) == ["plan.json"]

    def test_a_filesystem_without_hard_links_still_writes_exclusively(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def no_links(*_: object) -> None:
            raise PermissionError("hard links are not supported here")

        monkeypatch.setattr(run_layout_module.os, "link", no_links)
        path = tmp_path / "plan.json"
        write_text_atomic(path, "first", exclusive=True)
        assert path.read_text(encoding="utf-8") == "first"
        with pytest.raises(FileExistsError):
            write_text_atomic(path, "second", exclusive=True)
        assert sorted(entry.name for entry in tmp_path.iterdir()) == ["plan.json"]
