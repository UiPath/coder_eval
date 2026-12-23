"""Each writer produces a file its record parses, and appends exactly one row (ADR 0004)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from coder_eval.pipeline.redact import InlineCredentialError, Redactor
from coder_eval.pipeline.run_layout import (
    EXECUTION_JSON,
    GRADES_JSONL,
    ROWS_JSONL,
    RUN_JSON,
    STREAM_JSONL,
    TRAJECTORY_JSON,
    RunStoreError,
)
from coder_eval.pipeline.run_store import RunStore
from coder_eval.schema.records.atif import Trajectory
from coder_eval.schema.records.execution import ExecutionRecord
from coder_eval.schema.records.grade import Grade
from coder_eval.schema.records.plan import plan_differences
from coder_eval.schema.records.stream import HarnessLine, parse_stream_line
from tests import factories
from tests.unit.pipeline.conftest import KEY_A, KEY_B, execution_for, plan_for


def _rows(store: RunStore) -> list[str]:
    path = store.run_dir / ROWS_JSONL
    return [line for line in path.read_text(encoding="utf-8").splitlines() if line.strip()] if path.exists() else []


def test_an_execution_round_trips_through_its_file(store: RunStore) -> None:
    record = execution_for(KEY_A)
    store.write_execution(KEY_A, record)
    text = (store.replicate_dir(KEY_A) / EXECUTION_JSON).read_text(encoding="utf-8")
    assert ExecutionRecord.model_validate_json(text) == record


def test_a_trajectory_round_trips_through_its_file(store: RunStore) -> None:
    trajectory = factories.trajectory()
    store.write_trajectory(KEY_A, trajectory)
    text = (store.replicate_dir(KEY_A) / TRAJECTORY_JSON).read_text(encoding="utf-8")
    assert Trajectory.model_validate_json(text) == trajectory


def test_an_execution_file_omits_its_null_keys(store: RunStore) -> None:
    record = execution_for(KEY_A)
    assert record.error is None
    store.write_execution(KEY_A, record)
    text = (store.replicate_dir(KEY_A) / EXECUTION_JSON).read_text(encoding="utf-8")
    assert "null" not in text
    assert "error" not in json.loads(text)


def test_a_trajectory_file_omits_its_null_keys(store: RunStore) -> None:
    store.write_trajectory(KEY_A, factories.trajectory())
    assert "null" not in (store.replicate_dir(KEY_A) / TRAJECTORY_JSON).read_text(encoding="utf-8")


def test_a_grade_round_trips_and_history_is_kept(store: RunStore) -> None:
    first, second = factories.grade(), factories.grade(verdict="FAIL")
    store.append_grade(KEY_A, first)
    store.append_grade(KEY_A, second)
    lines = (store.replicate_dir(KEY_A) / GRADES_JSONL).read_text(encoding="utf-8").splitlines()
    assert [Grade.model_validate_json(line) for line in lines] == [first, second]


def test_a_stream_line_round_trips(store: RunStore) -> None:
    line = HarnessLine(t=factories.T0, turn=1, attempt=1, src="stdin", line='{"prompt": "hi"}')
    store.append_stream_line(KEY_A, line)
    stored = (store.replicate_dir(KEY_A) / STREAM_JSONL).read_text(encoding="utf-8").splitlines()
    assert parse_stream_line(stored[0]) == line


def test_a_grade_larger_than_a_pipe_buffer_survives(store: RunStore) -> None:
    """A long line is written under the lock, so it cannot interleave with another writer."""
    grade = factories.grade(criteria=[], diagnostics=[])
    grade = grade.model_copy(update={"grader": grade.grader.model_copy(update={"image_digest": "x" * 100_000})})
    store.append_grade(KEY_A, grade)
    lines = (store.replicate_dir(KEY_A) / GRADES_JSONL).read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    assert Grade.model_validate_json(lines[0]) == grade


def test_writing_the_same_plan_twice_is_a_no_op(store: RunStore) -> None:
    store.write_plan(plan_for(KEY_A, KEY_B))
    assert json.loads((store.run_dir / "plan.json").read_text(encoding="utf-8"))["run_id"] == "2026-03-01_10-00-00"


def test_writing_a_different_plan_into_the_same_run_is_refused(store: RunStore) -> None:
    with pytest.raises(RunStoreError, match=r"already holds a different plan .*; differs at tasks\)"):
        store.write_plan(plan_for(KEY_A))


def test_the_refusal_names_the_differing_field_and_not_the_run_id(store: RunStore) -> None:
    changed = plan_for(KEY_A, KEY_B).model_copy(update={"run_id": "another", "experiment_id": "another"})
    with pytest.raises(RunStoreError, match=r"differs at experiment_id\)") as refused:
        store.write_plan(changed)
    assert "run_id" not in str(refused.value)


def test_a_plan_that_differs_only_in_its_identity_says_so(store: RunStore) -> None:
    with pytest.raises(RunStoreError, match=r"differs at run_id or created_at only\)"):
        store.write_plan(plan_for(KEY_A, KEY_B).model_copy(update={"run_id": "another"}))


class TestPlanDifferences:
    def test_the_run_id_and_the_clock_are_not_differences(self) -> None:
        plan = plan_for(KEY_A)
        moved = plan.model_copy(update={"run_id": "another", "created_at": factories.T0.replace(year=2030)})
        assert plan_differences(plan, moved) == []

    def test_a_nested_field_is_named_by_its_dotted_path(self) -> None:
        plan = plan_for(KEY_A)
        entry = plan.tasks[0].model_copy(update={"source_file": "/elsewhere/t.yaml"})
        assert plan_differences(plan, plan.model_copy(update={"tasks": [entry]})) == ["tasks[0].source_file"]

    def test_a_list_of_another_length_is_one_difference(self) -> None:
        assert plan_differences(plan_for(KEY_A, KEY_B), plan_for(KEY_A)) == ["tasks"]

    def test_at_most_limit_paths_are_named(self) -> None:
        plan = plan_for(KEY_A)
        other = plan.model_copy(update={"experiment_id": "x", "max_parallel": 3, "skipped": []})
        other = other.model_copy(update={"tasks": [plan.tasks[0].model_copy(update={"source_yaml": "y"})]})
        assert plan_differences(plan, other, limit=2) == ["experiment_id", "max_parallel"]


def test_a_plan_that_holds_a_credential_inline_writes_nothing(tmp_path: Path) -> None:
    store = RunStore(tmp_path / "run", redactor=Redactor())
    inline = "sk-ant-" + "i" * 30
    plan = factories.plan(tasks=[factories.task_plan(load_error=f"key {inline}")])
    with pytest.raises(InlineCredentialError) as raised:
        store.write_plan(plan)
    assert "$.tasks[0].load_error" in str(raised.value)
    assert inline not in str(raised.value)
    assert not store.run_dir.exists()


def test_index_writes_no_run_json(store: RunStore) -> None:
    store.write_execution(KEY_A, execution_for(KEY_A))
    index = store.index()
    assert [row.outcome is not None for row in index.rows] == [True, False]
    assert not (store.run_dir / RUN_JSON).exists()


def test_index_with_rederive_writes_nothing(store: RunStore) -> None:
    store.write_execution(KEY_A, execution_for(KEY_A))
    before = {path: path.read_bytes() for path in store.run_dir.rglob("*") if path.is_file()}
    store.index(rederive=True)
    assert {path: path.read_bytes() for path in store.run_dir.rglob("*") if path.is_file()} == before


def test_index_equals_what_reindex_writes(store: RunStore) -> None:
    store.write_execution(KEY_A, execution_for(KEY_A))
    assert store.index() == store.reindex()


def test_reindex_still_writes_run_json(store: RunStore) -> None:
    index = store.reindex()
    written = json.loads((store.run_dir / RUN_JSON).read_text(encoding="utf-8"))
    assert written["run_id"] == index.run_id
    assert "task_results" not in written, "publish writes the bridge keys, not reindex"


@pytest.mark.parametrize("writer", ["execution", "trajectory", "grade"], ids=lambda value: value)
def test_every_record_write_appends_exactly_one_row(store: RunStore, writer: str) -> None:
    before = len(_rows(store))
    if writer == "execution":
        store.write_execution(KEY_A, execution_for(KEY_A))
    elif writer == "trajectory":
        store.write_trajectory(KEY_A, factories.trajectory())
    else:
        store.append_grade(KEY_A, factories.grade())
    assert len(_rows(store)) == before + 1


def test_a_stream_line_appends_no_row(store: RunStore) -> None:
    store.append_stream_line(KEY_A, HarnessLine(t=factories.T0, turn=1, attempt=1, src="stdout", line="{}"))
    assert _rows(store) == []


def test_the_index_does_not_exist_until_reindex_is_called(store: RunStore) -> None:
    """The sensor: a write appends a row and never composes ``run.json``."""
    store.write_execution(KEY_A, execution_for(KEY_A))
    store.append_grade(KEY_A, factories.grade())
    assert not (store.run_dir / RUN_JSON).exists()
    store.reindex()
    assert (store.run_dir / RUN_JSON).is_file()


def test_load_returns_every_record_stored_for_a_key(store: RunStore) -> None:
    record, trajectory, grade = execution_for(KEY_A), factories.trajectory(), factories.grade()
    store.write_execution(KEY_A, record)
    store.write_trajectory(KEY_A, trajectory)
    store.append_grade(KEY_A, grade)
    loaded = store.load(KEY_A)
    assert (loaded.execution, loaded.trajectory, loaded.grades) == (record, trajectory, (grade,))
    assert loaded.task_plan.key == KEY_A


def test_load_of_an_untouched_key_returns_its_plan_entry_and_nothing_else(store: RunStore) -> None:
    loaded = store.load(KEY_B)
    assert loaded.task_plan.key == KEY_B
    assert (loaded.execution, loaded.trajectory, loaded.grades) == (None, None, ())
