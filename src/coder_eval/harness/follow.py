"""The runner's reader of the files that a `CliLaunch` follows (ADR 0026).

`Follower` reads each followed file through `Environment.read`, and expands a pattern through
`Environment.walk`, on one code path for every driver. It keeps the bytes it read of each matched
path for the whole replicate, so a later attempt or turn does not hand a line on again. Each
complete line goes to the sink; a line with no newline waits for its newline, except at the final
read. A read that fails for another reason than a missing file is a WARNING, and the bytes read
do not move.

A rewritten file is not read again from its start, and its path is still read.

Rationale: docs/adr/0026-followed-files.md#followed-file-rewrite-refused
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import PurePosixPath

from coder_eval.env.protocol import Environment
from coder_eval.harness.launch import FollowedFile
from coder_eval.harness.lines import LineWriter
from coder_eval.schema.records.stream import FollowedFileRewritten, FollowedFileSilent


logger = logging.getLogger(__name__)

POLL_SECONDS = 0.5
"""What the runner waits between two reads of the followed files while the child runs."""

type FollowSink = Callable[[str, str], None]
"""Where one followed line goes: ``(stream, text)``. Synchronous, so a cancel never cuts a hand-on."""

_SILENT_WARNING = (
    "the followed file stream %s stored no line in an attempt that opened a generation; "
    + "mid-turn limits and the stall watchdog read nothing from it"
)


@dataclass
class _Tail:
    """One matched path: its stream, the bytes the follower treats as read, and whether it is gone."""

    stream: str
    consumed: bytes = b""
    gone: bool = False


class Follower:
    """The followed files of one replicate, read forward. `TurnRunner` owns one."""

    def __init__(self, env: Environment, writer: LineWriter) -> None:
        self._env = env
        self._writer = writer
        self._tails: dict[str, _Tail] = {}

    async def poll(self, follow: tuple[FollowedFile, ...], sink: FollowSink) -> None:
        """Read ``follow`` now and again every `POLL_SECONDS`, until the caller cancels it."""
        while True:
            await self.read(follow, sink)
            await asyncio.sleep(POLL_SECONDS)

    async def read(self, follow: tuple[FollowedFile, ...], sink: FollowSink, *, final: bool = False) -> None:
        """Hand on the new lines of every match of ``follow``, in the order of the sorted paths: a retry of a
        first turn can start a second session in the same folder.

        A path read before and gone now is read too, so its disappearance is seen. Each path is
        read once per call, also when two entries match it. With ``final``, a torn last line goes
        on as it is.
        """
        streams = {entry.stream for entry in follow}
        paths = {path: tail.stream for path, tail in self._tails.items() if tail.stream in streams}
        for entry in follow:
            for path in await self._matches(entry):
                paths.setdefault(path, entry.stream)
        for path in sorted(paths):
            await self._read_one(paths[path], path, sink, final=final)

    async def _matches(self, entry: FollowedFile) -> list[str]:
        """The paths that ``entry`` names now: itself with no pattern, else the matches of a walk."""
        root, rest = entry.split()
        if rest is None:
            return [root]
        try:
            listing = await self._env.walk(root)
        except Exception:
            logger.warning("the followed folder %s could not be walked; the next read tries again", root, exc_info=True)
            return []
        return [f"{root}/{relative}" for relative in listing if _full_match(relative, rest)]

    async def _read_one(self, stream: str, path: str, sink: FollowSink, *, final: bool) -> None:
        tail = self._tails.get(path)
        try:
            data = await self._env.read(path)
        except (FileNotFoundError, IsADirectoryError):
            if tail is not None and tail.consumed and not tail.gone:
                self._rewritten(path, tail, size=None)
                tail.gone = True
            return
        except Exception:
            logger.warning("the followed file %s could not be read; the next read tries again", path, exc_info=True)
            return
        if tail is None:
            tail = self._tails[path] = _Tail(stream)
        if tail.gone:
            tail.gone = False
            if not data.startswith(tail.consumed):
                tail.consumed = b""
        if not data.startswith(tail.consumed):
            self._rewritten(path, tail, size=len(data))
            tail.consumed = data[: data.rfind(b"\n") + 1]
        chunk = data[len(tail.consumed) :]
        end = len(chunk) if final else chunk.rfind(b"\n") + 1
        for raw in chunk[:end].split(b"\n"):
            if text := raw.decode("utf-8", errors="replace").removesuffix("\r"):
                sink(tail.stream, text)
        tail.consumed = data[: len(tail.consumed) + end]

    def report_silent(self, streams: Iterable[str]) -> None:
        """One `FollowedFileSilent` and one WARNING for each of ``streams``, which stored no line in an attempt
        that opened a generation. The attempt's activity clock does not move."""
        for stream in streams:
            self._writer.emit(FollowedFileSilent, stream=stream)
            logger.warning(_SILENT_WARNING, stream)

    def _rewritten(self, path: str, tail: _Tail, *, size: int | None) -> None:
        self._writer.emit(FollowedFileRewritten, stream=tail.stream, path=path, offset=len(tail.consumed), size=size)
        logger.warning(
            "the followed file %s shrank, changed what was read or is gone; what was read is not read again", path
        )


def _full_match(relative: str, pattern: str) -> bool:
    """The rule of `env/paths.py::resolve_files`: a component pattern matches one component, ``**`` any."""
    return PurePosixPath(relative).full_match(pattern)
