"""`RunStore.read_stream`: the one tolerant reader of ``stream.jsonl``."""

from __future__ import annotations

from datetime import UTC, datetime

from coder_eval.pipeline.run_store import RunStore
from coder_eval.schema.records.stream import HarnessLine, PhaseStarted, StreamOpened
from tests.unit.pipeline.conftest import KEY_A


T = datetime(2026, 1, 1, tzinfo=UTC)


def test_no_stream_reads_as_none(store: RunStore) -> None:
    assert store.read_stream(KEY_A) is None


def test_the_lines_come_back_in_order_and_a_torn_or_blank_line_is_skipped(store: RunStore) -> None:
    lines = [
        StreamOpened(t=T, turn=0, attempt=0, raw_kind="cli_line", harness_kind="fake"),
        HarnessLine(t=T, turn=1, attempt=1, src="stdout", line="é"),
        PhaseStarted(t=T, turn=0, attempt=0, phase="turns"),
    ]
    for line in lines[:2]:
        store.append_stream_line(KEY_A, line)
    with store.stream_path(KEY_A).open("ab") as stream:
        stream.write(b"\n" + b'{"src": "std\xc3\n')
    store.append_stream_line(KEY_A, lines[2])

    assert store.read_stream(KEY_A) == lines
