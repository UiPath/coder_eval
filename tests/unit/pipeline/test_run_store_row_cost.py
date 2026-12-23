"""ADR 0004's constant-time claim: a row costs the same at the last row as at row 1."""

from __future__ import annotations

import os
import time
from pathlib import Path
from statistics import median

import pytest

from coder_eval.pipeline.redact import Redactor
from coder_eval.pipeline.run_layout import ROWS_JSONL, RUN_JSON
from coder_eval.pipeline.run_store import RunStore
from coder_eval.schema.records.common import ReplicateKey
from coder_eval.schema.records.execution import Identity, PlanRef
from tests import factories


ROWS = 1_000 if os.name == "nt" else 5_000
"""Fewer on Windows: each row's `replicate_dir` checks call `os.path.realpath` 28 times, and a
Windows ``realpath`` opens a handle where POSIX only reads ``lstat``, so a row costs about ten times
what it costs on POSIX. A thousand rows still show an O(N) read."""
_WINDOW = ROWS // 10
_SLOWDOWN_BOUND = 5.0


@pytest.fixture(scope="module")
def big_run(tmp_path_factory: pytest.TempPathFactory) -> tuple[RunStore, list[float], int]:
    """`ROWS` keys, one ``append_row`` each, with every ``reindex`` counted."""
    keys = [ReplicateKey(variant_id="default", task_id=f"task-{index:04d}", replicate=0) for index in range(ROWS)]
    store = RunStore(tmp_path_factory.mktemp("big") / "run", redactor=Redactor())
    store.write_plan(factories.plan(tasks=[factories.task_plan(key=key) for key in keys]))

    indexes = 0
    original = RunStore.reindex

    def counting_reindex(self: RunStore, **kwargs: object):
        nonlocal indexes
        indexes += 1
        return original(self, **kwargs)  # pyright: ignore[reportArgumentType]

    durations: list[float] = []
    RunStore.reindex = counting_reindex  # pyright: ignore[reportAttributeAccessIssue]
    try:
        for key in keys:
            store.write_execution(key, _execution(key))
            start = time.perf_counter()
            store.append_row(key)
            durations.append(time.perf_counter() - start)
    finally:
        RunStore.reindex = original  # pyright: ignore[reportAttributeAccessIssue]
    return store, durations, indexes


def _execution(key: ReplicateKey):
    identity = Identity(run_id="r", task_id=key.task_id, variant_id=key.variant_id, replicate=key.replicate)
    return factories.execution(identity=identity, plan_ref=PlanRef(task_key=key, plan_digest="0" * 64))


def test_no_write_path_builds_the_index(big_run: tuple[RunStore, list[float], int]) -> None:
    store, _, indexes = big_run
    assert indexes == 0
    assert not (store.run_dir / RUN_JSON).exists()


def test_every_append_added_exactly_one_line(big_run: tuple[RunStore, list[float], int]) -> None:
    store, _, _ = big_run
    lines = (store.run_dir / ROWS_JSONL).read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2 * ROWS  # one from write_execution, one from the explicit append_row


def test_append_row_never_reads_the_rows_file(store: RunStore, monkeypatch: pytest.MonkeyPatch) -> None:
    """The structural oracle: reading ``rows.jsonl`` per row is what makes a run quadratic."""
    from tests.unit.pipeline.conftest import KEY_A, execution_for

    store.write_execution(KEY_A, execution_for(KEY_A))
    rows_path = store.run_dir / ROWS_JSONL
    original = Path.read_text

    def refusing_read_text(self: Path, *args: object, **kwargs: object) -> str:
        if self == rows_path:
            raise AssertionError("append_row read rows.jsonl")
        return original(self, *args, **kwargs)  # pyright: ignore[reportArgumentType]

    monkeypatch.setattr(Path, "read_text", refusing_read_text)
    store.append_row(KEY_A)


def test_the_last_appends_are_not_slower_than_the_first(big_run: tuple[RunStore, list[float], int]) -> None:
    """A scaling bound, not a wall-clock one: it catches an accidental O(N) read and nothing
    smaller. Medians, so one scheduling outlier on a loaded box cannot fail it. The structural
    oracles beside it are what actually guard the constant-time claim."""
    _, durations, _ = big_run
    first = median(durations[:_WINDOW])
    last = median(durations[-_WINDOW:])
    assert last <= first * _SLOWDOWN_BOUND, f"appends slowed from {first:.6f}s to {last:.6f}s"


def test_the_index_is_built_once_and_covers_every_row(big_run: tuple[RunStore, list[float], int]) -> None:
    store, _, _ = big_run
    index = store.reindex()
    assert len(index.rows) == ROWS
    assert index.tallies.run.rows == ROWS
