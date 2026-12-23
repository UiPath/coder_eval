"""`Follower` over a scripted environment: what a read hands on, once, and what a rewrite gives.

The stand-in has `read` and `walk` over a dict of ``/``-joined paths to bytes, so every case runs
the same on POSIX and Windows hosts.
"""

from __future__ import annotations

import logging
from types import SimpleNamespace
from typing import cast

import pytest

from coder_eval.env.protocol import Environment
from coder_eval.harness import follow as follow_module
from coder_eval.harness.follow import POLL_SECONDS, Follower
from coder_eval.harness.launch import FollowedFile
from coder_eval.harness.lines import LineWriter
from coder_eval.schema.records.stream import FollowedFileRewritten, HarnessLine, RunnerLine


JOURNAL = "/env/agent/log/journal.jsonl"
FOLLOW = (FollowedFile("journal", JOURNAL),)


class _Files:
    """An environment stand-in: `read` and `walk` over ``files``, and a queue of read failures."""

    def __init__(self) -> None:
        self.files: dict[str, bytes] = {}
        self.read_failures: list[Exception] = []
        self.walk_failures: list[Exception] = []

    async def read(self, path: str) -> bytes:
        if self.read_failures:
            raise self.read_failures.pop(0)
        if path not in self.files:
            raise FileNotFoundError(path)
        return self.files[path]

    async def walk(self, root: str) -> list[str]:
        if self.walk_failures:
            raise self.walk_failures.pop(0)
        prefix = root.rstrip("/") + "/"
        return sorted(path.removeprefix(prefix) for path in self.files if path.startswith(prefix))

    def append(self, path: str, data: bytes) -> None:
        self.files[path] = self.files.get(path, b"") + data


class _Run:
    """One follower over a `_Files`, what it handed on, and the runner lines it wrote."""

    def __init__(self) -> None:
        self.env = _Files()
        self.lines: list[HarnessLine | RunnerLine] = []
        writer = LineWriter(self.lines.append)
        writer.open_attempt(1, 1)
        self.follower = Follower(cast(Environment, self.env), writer)
        self.handed: list[tuple[str, str]] = []

    def sink(self, stream: str, text: str) -> None:
        self.handed.append((stream, text))

    async def read(self, follow: tuple[FollowedFile, ...] = FOLLOW, *, final: bool = False) -> None:
        await self.follower.read(follow, self.sink, final=final)

    def texts(self) -> list[str]:
        return [text for _, text in self.handed]

    def rewrites(self) -> list[FollowedFileRewritten]:
        return [line for line in self.lines if isinstance(line, FollowedFileRewritten)]


@pytest.fixture
def run() -> _Run:
    return _Run()


async def test_complete_lines_go_on_in_order_each_once(run: _Run) -> None:
    run.env.append(JOURNAL, b"a\n")
    await run.read()
    run.env.append(JOURNAL, b"b\nc\n")
    await run.read()
    await run.read()
    assert run.handed == [("journal", "a"), ("journal", "b"), ("journal", "c")]


async def test_a_torn_line_waits_for_its_newline(run: _Run) -> None:
    run.env.append(JOURNAL, b'a\n{"half": ')
    await run.read()
    assert run.texts() == ["a"]
    run.env.append(JOURNAL, b'"whole"}\n')
    await run.read()
    assert run.texts() == ["a", '{"half": "whole"}']


async def test_the_final_read_stores_the_torn_last_line_once(run: _Run) -> None:
    run.env.append(JOURNAL, b"a\nlast")
    await run.read(final=True)
    await run.read(final=True)
    assert run.texts() == ["a", "last"]


async def test_a_carriage_return_is_removed_and_a_blank_line_is_not_stored(run: _Run) -> None:
    run.env.append(JOURNAL, b"a\r\n\r\n\nb\n")
    await run.read()
    assert run.texts() == ["a", "b"]


async def test_bytes_that_are_not_utf_8_are_replaced(run: _Run) -> None:
    run.env.append(JOURNAL, b"\xff\n")
    await run.read()
    assert run.texts() == ["\ufffd"]


@pytest.mark.parametrize(
    ("now", "size"),
    [
        pytest.param(b"one\n", 4, id="shrunk"),
        pytest.param(b"ONE\ntwo\n", 8, id="same-size-changed"),
        pytest.param(b"uno\ndos\ntres\n", 13, id="longer-changed-prefix"),
        pytest.param(None, None, id="gone"),
    ],
)
async def test_a_rewrite_gives_one_event_and_is_not_read_again(run: _Run, now: bytes | None, size: int | None) -> None:
    run.env.append(JOURNAL, b"one\ntwo\n")
    await run.read()
    if now is None:
        del run.env.files[JOURNAL]
    else:
        run.env.files[JOURNAL] = now
    await run.read()
    await run.read()
    assert [(event.stream, event.path, event.offset, event.size) for event in run.rewrites()] == [
        ("journal", JOURNAL, 8, size)
    ]
    assert run.texts() == ["one", "two"]
    if now is not None:
        run.env.append(JOURNAL, b"three\n")
        await run.read()
        await run.read()
        assert run.texts() == ["one", "two", "three"]


async def test_the_torn_line_after_a_rewrite_goes_on_at_the_final_read(run: _Run) -> None:
    run.env.append(JOURNAL, b"one\ntwo\n")
    await run.read()
    run.env.files[JOURNAL] = b"uno\ndos"
    await run.read(final=True)
    assert len(run.rewrites()) == 1
    assert run.texts() == ["one", "two", "dos"]


@pytest.mark.parametrize(
    ("back", "handed"),
    [
        pytest.param(b"new\n", ["new"], id="new-bytes-read-from-the-start"),
        pytest.param(b"one\ntwo\nthree\n", ["three"], id="old-bytes-continued"),
    ],
)
async def test_a_file_that_comes_back(run: _Run, back: bytes, handed: list[str]) -> None:
    run.env.append(JOURNAL, b"one\ntwo\n")
    await run.read()
    del run.env.files[JOURNAL]
    await run.read()
    run.env.files[JOURNAL] = back
    await run.read()
    await run.read()
    assert run.texts() == ["one", "two", *handed]
    assert [event.size for event in run.rewrites()] == [None]


async def test_a_missing_file_and_a_missing_glob_root_give_nothing(run: _Run) -> None:
    pattern = (FollowedFile("journal", "/env/agent/sessions/*/journal.jsonl"),)
    await run.read(FOLLOW + pattern)
    assert (run.handed, run.lines) == ([], [])
    run.env.append(JOURNAL, b"a\n")
    run.env.append("/env/agent/sessions/s1/journal.jsonl", b"b\n")
    await run.read(FOLLOW + pattern)
    assert run.texts() == ["a", "b"]
    assert run.rewrites() == []


async def test_a_glob_follows_every_match_within_its_components_from_the_start(run: _Run) -> None:
    for path in ("/r/a/log/x.jsonl", "/r/b/log/x.jsonl", "/r/a/x.jsonl", "/r/a/b/log/x.jsonl"):
        run.env.append(path, f"{path}\n".encode())
    await run.read((FollowedFile("journal", "/r/*/log/x.jsonl"),))
    assert run.texts() == ["/r/a/log/x.jsonl", "/r/b/log/x.jsonl"]


async def test_a_deleted_glob_match_gives_one_event_and_a_new_file_there_is_read_from_its_start(run: _Run) -> None:
    pattern = (FollowedFile("journal", "/r/*/log/x.jsonl"),)
    path = "/r/a/log/x.jsonl"
    run.env.append(path, b"one\n")
    await run.read(pattern)
    del run.env.files[path]
    await run.read(pattern)
    await run.read(pattern)
    assert [(event.path, event.offset, event.size) for event in run.rewrites()] == [(path, 4, None)]
    run.env.files[path] = b"new\n"
    await run.read(pattern)
    assert run.texts() == ["one", "new"]


async def test_two_entries_of_one_stream_read_a_shared_match_once(run: _Run) -> None:
    run.env.append(JOURNAL, b"a\n")
    await run.read((*FOLLOW, FollowedFile("journal", "/env/agent/log/*.jsonl")))
    assert run.texts() == ["a"]


async def test_a_read_that_fails_is_a_warning_and_loses_nothing(run: _Run, caplog: pytest.LogCaptureFixture) -> None:
    run.env.append(JOURNAL, b"a\n")
    run.env.read_failures.append(OSError("busy"))
    with caplog.at_level(logging.WARNING, logger=follow_module.__name__):
        await run.read()
    assert run.handed == []
    assert [record.levelno for record in caplog.records] == [logging.WARNING]
    run.env.append(JOURNAL, b"b\n")
    await run.read()
    assert run.texts() == ["a", "b"]
    assert run.rewrites() == []


async def test_a_walk_that_fails_is_a_warning_and_the_next_read_tries_again(
    run: _Run, caplog: pytest.LogCaptureFixture
) -> None:
    pattern = (FollowedFile("journal", "/env/agent/log/*.jsonl"),)
    run.env.append(JOURNAL, b"a\n")
    run.env.walk_failures.append(OSError("busy"))
    with caplog.at_level(logging.WARNING, logger=follow_module.__name__):
        await run.read(pattern)
    assert run.handed == []
    assert [record.levelno for record in caplog.records] == [logging.WARNING]
    await run.read(pattern)
    assert run.texts() == ["a"]


async def test_the_poll_reads_again_every_poll_seconds(run: _Run, monkeypatch: pytest.MonkeyPatch) -> None:
    slept: list[float] = []

    class _StopError(Exception):
        pass

    async def sleep(seconds: float) -> None:
        slept.append(seconds)
        if len(slept) == 2:
            raise _StopError
        run.env.append(JOURNAL, b"b\n")

    monkeypatch.setattr(follow_module, "asyncio", SimpleNamespace(sleep=sleep))
    run.env.append(JOURNAL, b"a\n")
    with pytest.raises(_StopError):
        await run.follower.poll(FOLLOW, run.sink)
    assert POLL_SECONDS == 0.5
    assert slept == [POLL_SECONDS, POLL_SECONDS]
    assert run.texts() == ["a", "b"]
