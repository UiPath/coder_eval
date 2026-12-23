"""A kill between the temp write and the rename leaves the key ``Pending`` and no debris."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest

from coder_eval.pipeline.run_layout import EXECUTION_JSON, GRADES_JSONL, ROWS_JSONL
from coder_eval.pipeline.run_store import RunStore
from coder_eval.pipeline.store_status import Executed, Graded, Pending
from coder_eval.schema.status import FinalStatus
from tests import factories
from tests.unit.pipeline.conftest import KEY_A, KEY_B, execution_for


def test_a_failed_rename_leaves_the_key_pending(store: RunStore) -> None:
    with patch("os.replace", side_effect=OSError("boom")), pytest.raises(OSError, match="boom"):
        store.write_execution(KEY_A, execution_for(KEY_A))

    assert store.status(KEY_A) == Pending()
    assert not (store.replicate_dir(KEY_A) / EXECUTION_JSON).exists()
    assert not list(store.replicate_dir(KEY_A).glob("*.tmp"))


def test_a_failed_rename_appends_no_row(store: RunStore) -> None:
    with patch("os.replace", side_effect=OSError("boom")), pytest.raises(OSError, match="boom"):
        store.write_execution(KEY_A, execution_for(KEY_A))
    assert not (store.run_dir / ROWS_JSONL).exists()


def test_a_kill_shaped_leftover_does_not_block_the_next_write(store: RunStore) -> None:
    """The SIGKILL shape: the temp file exists, the rename never happened."""
    directory = store.replicate_dir(KEY_A)
    directory.mkdir(parents=True, exist_ok=True)
    (directory / f"{EXECUTION_JSON}.9999.deadbeef.tmp").write_text("half a record", encoding="utf-8")

    assert store.status(KEY_A) == Pending()

    store.write_execution(KEY_A, execution_for(KEY_A))
    assert store.status(KEY_A) == Executed()


def test_a_write_that_fails_does_not_damage_the_record_already_there(store: RunStore) -> None:
    first = execution_for(KEY_A)
    store.write_execution(KEY_A, first)
    with patch("os.replace", side_effect=OSError("boom")), pytest.raises(OSError, match="boom"):
        store.write_execution(KEY_A, execution_for(KEY_A, model_turns=7))

    assert store.load(KEY_A).execution == first
    assert not list(store.replicate_dir(KEY_A).glob("*.tmp"))


def test_a_reindex_after_a_crashed_write_still_produces_every_row(store: RunStore) -> None:
    with patch("os.replace", side_effect=OSError("boom")), pytest.raises(OSError, match="boom"):
        store.write_execution(KEY_A, execution_for(KEY_A))
    assert len(store.reindex().rows) == 2


def test_a_crash_between_the_grade_and_its_row_is_recoverable(store: RunStore) -> None:
    """``append_grade`` writes the line, then the row. A crash between them loses only the row,
    and ``reindex(rederive=True)`` rebuilds it from the record."""
    store.write_execution(KEY_A, execution_for(KEY_A))
    with patch.object(RunStore, "append_row", side_effect=OSError("boom")), pytest.raises(OSError, match="boom"):
        store.append_grade(KEY_A, factories.grade())

    assert store.status(KEY_A) == Graded(n=1)
    row = next(row for row in store.reindex(rederive=True).rows if row.key == KEY_A)
    assert row.status is FinalStatus.SUCCESS


def _append_multibyte_fragment(path: Path) -> None:
    """A crash mid-append that cut a line inside the three bytes of ``“``."""
    payload = '{"schema_version": "1", "note": "“quoted”"}'.encode()
    cut = payload.index("“".encode()) + 1
    with path.open("ab") as handle:
        handle.write(payload[:cut] + b"\n")


def test_a_torn_multibyte_grade_line_hides_only_itself(store: RunStore) -> None:
    store.write_execution(KEY_A, execution_for(KEY_A))
    first, second = factories.grade(verdict="PASS"), factories.grade(verdict="FAIL")
    store.append_grade(KEY_A, first)
    _append_multibyte_fragment(store.replicate_dir(KEY_A) / GRADES_JSONL)
    store.append_grade(KEY_A, second)

    assert store.status(KEY_A) == Graded(n=2)
    assert store.load(KEY_A).grades == (first, second)
    row = next(row for row in store.reindex(rederive=True).rows if row.key == KEY_A)
    assert row.quarantine == f"{GRADES_JSONL}: 1 torn line(s)"


def test_a_torn_multibyte_row_line_keeps_the_rows_on_both_sides(store: RunStore) -> None:
    store.append_row(KEY_A, quarantine="written before the fragment")
    _append_multibyte_fragment(store.run_dir / ROWS_JSONL)
    store.append_row(KEY_B, quarantine="written after the fragment")

    quarantines = {row.key: row.quarantine for row in store.reindex().rows}
    assert quarantines == {KEY_A: "written before the fragment", KEY_B: "written after the fragment"}
