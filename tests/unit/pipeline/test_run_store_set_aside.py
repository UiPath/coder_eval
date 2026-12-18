"""`RunStore.set_aside` and `RunStore.retire`: a replicate directory is moved beside its replicate, never deleted.

`set_aside` moves an unfinished execution, so the next one is not appended to it; `retire` moves a
finished one that `--retry-errors` runs again.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from coder_eval.pipeline.run_layout import EXECUTION_JSON, STREAM_JSONL, RunStoreError
from coder_eval.pipeline.run_store import RunStore
from coder_eval.schema.records.index import not_started_row
from tests import factories
from tests.unit.pipeline.conftest import KEY_A, execution_for


def _leave_a_stream(store: RunStore) -> None:
    directory = store.replicate_dir(KEY_A)
    directory.mkdir(parents=True)
    (directory / STREAM_JSONL).write_text("{}\n", encoding="utf-8")


def test_a_pending_replicate_with_leftovers_is_moved_aside(store: RunStore) -> None:
    _leave_a_stream(store)
    aside = store.set_aside(KEY_A)
    assert aside is not None
    assert aside.name == "00.aborted-1"
    assert (aside / STREAM_JSONL).exists()
    assert not store.replicate_dir(KEY_A).exists()


def test_a_second_abort_takes_the_next_number(store: RunStore) -> None:
    _leave_a_stream(store)
    store.set_aside(KEY_A)
    _leave_a_stream(store)
    aside = store.set_aside(KEY_A)
    assert aside is not None
    assert aside.name == "00.aborted-2"


def test_nothing_to_move_is_nothing_moved(store: RunStore) -> None:
    assert store.set_aside(KEY_A) is None


def test_an_executed_replicate_is_never_moved(store: RunStore) -> None:
    store.write_execution(KEY_A, execution_for(KEY_A))
    store.append_grade(KEY_A, factories.grade())
    assert store.set_aside(KEY_A) is None
    assert store.replicate_dir(KEY_A).exists()


def test_retire_moves_the_replicate_to_the_next_retried_name(store: RunStore) -> None:
    store.write_execution(KEY_A, execution_for(KEY_A))
    first = store.retire(KEY_A)
    store.write_execution(KEY_A, execution_for(KEY_A))
    second = store.retire(KEY_A)
    assert (first.name, second.name) == ("00.retried-1", "00.retried-2")
    assert (first / EXECUTION_JSON).is_file()
    assert (second / EXECUTION_JSON).is_file()
    assert not store.replicate_dir(KEY_A).exists()


def test_retire_leaves_the_not_started_row_last(store: RunStore) -> None:
    store.write_execution(KEY_A, execution_for(KEY_A))
    store.append_grade(KEY_A, factories.grade())
    store.retire(KEY_A)
    row = next(row for row in store.index().rows if row.key == KEY_A)
    assert row == not_started_row(store.read_plan().tasks[0])


def test_retire_refuses_a_replicate_that_is_not_there(store: RunStore) -> None:
    with pytest.raises(RunStoreError, match="nothing to retire"):
        store.retire(KEY_A)


def test_set_aside_and_retire_number_their_own_names(store: RunStore) -> None:
    _leave_a_stream(store)
    aside = store.set_aside(KEY_A)
    store.write_execution(KEY_A, execution_for(KEY_A))
    retired = store.retire(KEY_A)
    assert aside is not None
    assert (aside.name, retired.name) == ("00.aborted-1", "00.retried-1")


def test_a_move_the_host_refuses_is_a_store_error(store: RunStore, monkeypatch: pytest.MonkeyPatch) -> None:
    def refused(_self: Path, _target: Path) -> None:
        raise PermissionError("the replicate's task.log is open in another process")

    store.write_execution(KEY_A, execution_for(KEY_A))
    monkeypatch.setattr(Path, "rename", refused)
    with pytest.raises(RunStoreError, match=r"could not be retired: the replicate's task\.log is open"):
        store.retire(KEY_A)
    assert store.replicate_dir(KEY_A).is_dir()
