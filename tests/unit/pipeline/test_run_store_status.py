"""``status(key)`` over every combination of files a replicate directory can hold."""

from __future__ import annotations

from pathlib import Path

import pytest

from coder_eval.pipeline.run_layout import EXECUTION_JSON, GRADES_JSONL, ROWS_JSONL, TRAJECTORY_JSON
from coder_eval.pipeline.run_store import RunStore
from coder_eval.pipeline.store_status import Executed, Graded, Pending
from coder_eval.schema.records.index import RowSummary
from tests import factories
from tests.unit.pipeline.conftest import KEY_A, execution_for


def test_nothing_written_is_pending(store: RunStore) -> None:
    assert store.status(KEY_A) == Pending()


def test_a_stream_line_alone_is_still_pending(store: RunStore) -> None:
    """The stream is written during the turn, long before the record exists."""
    from coder_eval.schema.records.stream import HarnessLine

    store.append_stream_line(KEY_A, HarnessLine(t=factories.T0, turn=1, attempt=1, src="stdout", line="{}"))
    assert store.status(KEY_A) == Pending()
    assert store.stream_path(KEY_A).is_file()


def test_an_execution_alone_is_executed(store: RunStore) -> None:
    store.write_execution(KEY_A, execution_for(KEY_A))
    assert store.status(KEY_A) == Executed()


def test_a_trajectory_without_an_execution_is_still_pending(store: RunStore) -> None:
    store.write_trajectory(KEY_A, factories.trajectory())
    assert store.status(KEY_A) == Pending()


def test_two_grades_make_it_graded_twice(store: RunStore) -> None:
    store.write_execution(KEY_A, execution_for(KEY_A))
    store.append_grade(KEY_A, factories.grade())
    store.append_grade(KEY_A, factories.grade(verdict="FAIL"))
    assert store.status(KEY_A) == Graded(n=2)


def test_a_torn_execution_reads_as_pending(store: RunStore) -> None:
    """A half-written record must not read as complete: a resume would then skip the task."""
    store.write_execution(KEY_A, execution_for(KEY_A))
    path = store.replicate_dir(KEY_A) / EXECUTION_JSON
    path.write_text(path.read_text(encoding="utf-8")[:40], encoding="utf-8")
    assert store.status(KEY_A) == Pending()


def test_a_torn_last_grade_line_is_not_counted(store: RunStore) -> None:
    store.write_execution(KEY_A, execution_for(KEY_A))
    store.append_grade(KEY_A, factories.grade())
    path = store.replicate_dir(KEY_A) / GRADES_JSONL
    with path.open("a", encoding="utf-8") as handle:
        handle.write('{"schema_version": "1", "gra\n')
    assert store.status(KEY_A) == Graded(n=1)


def test_a_torn_grade_line_is_reported_on_the_next_row(store: RunStore) -> None:
    """A crash during ``append_grade`` leaves the torn line; the next write records it."""
    store.write_execution(KEY_A, execution_for(KEY_A))
    _tear_a_grade_line(store)
    store.append_row(KEY_A)
    row = next(row for row in store.reindex().rows if row.key == KEY_A)
    assert row.quarantine is not None
    assert GRADES_JSONL in row.quarantine


def test_the_fast_path_keeps_the_last_row_the_store_wrote(store: RunStore) -> None:
    """A file corrupted after its row was appended is invisible until something re-derives."""
    store.write_execution(KEY_A, execution_for(KEY_A))
    _tear_a_grade_line(store)
    assert next(row for row in store.reindex().rows if row.key == KEY_A).quarantine is None


def test_rederive_finds_a_corruption_the_fast_path_cannot_see(store: RunStore) -> None:
    store.write_execution(KEY_A, execution_for(KEY_A))
    _tear_a_grade_line(store)
    row = next(row for row in store.reindex(rederive=True).rows if row.key == KEY_A)
    assert row.quarantine is not None


def _tear_a_grade_line(store: RunStore) -> None:
    path = store.replicate_dir(KEY_A) / GRADES_JSONL
    with path.open("a", encoding="utf-8") as handle:
        handle.write('{"schema_version": "1", "gra\n')


def test_a_torn_execution_is_reported_through_the_index(store: RunStore) -> None:
    store.write_execution(KEY_A, execution_for(KEY_A))
    path = store.replicate_dir(KEY_A) / EXECUTION_JSON
    path.write_text("{ not json", encoding="utf-8")
    row = next(row for row in store.reindex(rederive=True).rows if row.key == KEY_A)
    assert row.quarantine is not None
    assert EXECUTION_JSON in row.quarantine


def test_a_healthy_replicate_is_not_quarantined(store: RunStore) -> None:
    store.write_execution(KEY_A, execution_for(KEY_A))
    store.append_grade(KEY_A, factories.grade())
    row = next(row for row in store.reindex().rows if row.key == KEY_A)
    assert row.quarantine is None


def test_a_record_cut_mid_character_reads_as_pending_not_a_crash(store: RunStore) -> None:
    """A truncation that lands inside a multi-byte character is the same torn file as any
    other. ``UnicodeDecodeError`` is a ``ValueError``, so an ``except OSError`` misses it."""
    store.write_execution(KEY_A, execution_for(KEY_A))
    path = store.replicate_dir(KEY_A) / EXECUTION_JSON
    path.write_bytes(b'{"message": "caf\xc3')

    assert store.status(KEY_A) == Pending()
    assert store.load(KEY_A).execution is None
    assert len(store.reindex(rederive=True).rows) == 2


def test_stray_bytes_in_the_rows_file_do_not_break_the_index(store: RunStore) -> None:
    store.write_execution(KEY_A, execution_for(KEY_A))
    with (store.run_dir / "rows.jsonl").open("ab") as handle:
        handle.write(b"\xff\xfe\n")
    assert len(store.reindex().rows) == 2


def test_the_quarantine_says_which_file_and_why(store: RunStore) -> None:
    """An operator has to tell a wrong schema version from a permission error: ``status`` calls
    both Pending, so the reason has to reach the row."""
    store.write_execution(KEY_A, execution_for(KEY_A))
    path = store.replicate_dir(KEY_A) / EXECUTION_JSON
    path.write_text(path.read_text(encoding="utf-8").replace('"schema_version": "1"', '"schema_version": "2"'))

    row = next(row for row in store.reindex(rederive=True).rows if row.key == KEY_A)
    assert row.quarantine is not None
    assert row.quarantine.startswith(f"{EXECUTION_JSON}: ")
    assert "validation error" in row.quarantine.lower()


def test_a_row_reads_each_record_file_once(store: RunStore, monkeypatch: pytest.MonkeyPatch) -> None:
    """Building a row used to re-read and re-parse every file to work out the quarantine."""
    store.write_execution(KEY_A, execution_for(KEY_A))
    store.write_trajectory(KEY_A, factories.trajectory())
    reads: list[str] = []
    original = Path.read_text

    def counting_read_text(self: Path, *args: object, **kwargs: object) -> str:
        reads.append(self.name)
        return original(self, *args, **kwargs)  # pyright: ignore[reportArgumentType]

    monkeypatch.setattr(Path, "read_text", counting_read_text)
    store.append_row(KEY_A)

    assert reads.count(EXECUTION_JSON) == 1
    assert reads.count(TRAJECTORY_JSON) == 1
    assert reads.count(GRADES_JSONL) <= 1


def test_row_is_the_row_append_row_writes_and_writes_nothing(store: RunStore) -> None:
    store.write_execution(KEY_A, execution_for(KEY_A))
    store.append_row(KEY_A)
    rows = store.run_dir / ROWS_JSONL
    written = rows.read_text(encoding="utf-8").splitlines()
    assert store.row(KEY_A) == RowSummary.model_validate_json(written[-1])
    assert rows.read_text(encoding="utf-8").splitlines() == written
