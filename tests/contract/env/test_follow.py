"""`Follower` over every driver: a followed file read forward in bytes, and a pattern under an agent folder.

Under docker the read is `base64` from the grader layer and the walk is `find`, so these cases
prove that what the container holds is what the follower hands on.
"""

from __future__ import annotations

import os

import pytest

from coder_eval.env.build import WorkspaceBuild
from coder_eval.env.ignore import effective_ignore_patterns
from coder_eval.env.protocol import Environment
from coder_eval.harness.follow import Follower
from coder_eval.harness.launch import FollowedFile
from coder_eval.harness.lines import LineWriter
from coder_eval.schema.records.stream import FollowedFileRewritten, HarnessLine, RunnerLine
from tests.contract.env.conftest import plant, python_of, run_python, symlink


_APPEND = "import sys\nwith open(sys.argv[1], 'ab') as handle:\n    handle.write(bytes.fromhex(sys.argv[2]))\n"

_WRITE_AS_AGENT = (
    "import os, sys\n"
    "for path in sys.argv[1:]:\n"
    "    os.makedirs(os.path.dirname(path), exist_ok=True)\n"
    "    with open(path, 'ab') as handle:\n"
    "        handle.write((path + '\\n').encode())\n"
)

_MKFIFO = "import os, sys\nos.makedirs(os.path.dirname(sys.argv[1]), exist_ok=True)\nos.mkfifo(sys.argv[1])\n"


class _Read:
    """One follower over ``env``, what it handed on, and the runner lines it wrote."""

    def __init__(self, env: Environment) -> None:
        self.lines: list[HarnessLine | RunnerLine] = []
        writer = LineWriter(self.lines.append)
        writer.open_attempt(1, 1)
        self.follower = Follower(env, writer)
        self.handed: list[tuple[str, str]] = []

    async def __call__(self, follow: tuple[FollowedFile, ...], *, final: bool = False) -> list[str]:
        await self.follower.read(follow, lambda stream, text: self.handed.append((stream, text)), final=final)
        return [text for _, text in self.handed]


async def test_a_followed_file_is_read_forward_in_bytes(env: Environment) -> None:
    path = f"{env.workspace_root}/follow/journal.jsonl"
    follow = (FollowedFile("journal", path),)
    read = _Read(env)
    await plant(env, {"follow/journal.jsonl": b'{"n": 1}\n\xff\n'})
    assert await read(follow) == ['{"n": 1}', "\ufffd"]
    await run_python(env, _APPEND, path, b'{"n": 2}\r\n{"n": 3'.hex())
    assert await read(follow) == ['{"n": 1}', "\ufffd", '{"n": 2}']
    assert await read(follow, final=True) == ['{"n": 1}', "\ufffd", '{"n": 2}', '{"n": 3']
    assert {stream for stream, _ in read.handed} == {"journal"}
    assert not [line for line in read.lines if isinstance(line, FollowedFileRewritten)]


async def test_a_pattern_under_an_agent_folder_follows_each_match(env: Environment) -> None:
    sessions = f"{env.workspace_root}/agent/sessions"
    matched = [f"{sessions}/s1/log/journal.jsonl", f"{sessions}/s2/log/journal.jsonl"]
    others = [f"{sessions}/s1/journal.jsonl", f"{sessions}/s1/log/deep/log/journal.jsonl"]
    await env.hand_over(
        WorkspaceBuild(root=env.workspace_root, scratch=env.scratch_root, ignore=effective_ignore_patterns(()))
    )
    written = await env.exec([python_of(env), "-c", _WRITE_AS_AGENT, *matched, *others], as_agent=True)
    assert written.exit_code == 0, written.error or written.stderr
    read = _Read(env)
    assert await read((FollowedFile("journal", f"{sessions}/*/log/journal.jsonl"),)) == matched


@pytest.mark.skipif(os.name == "nt", reason="a FIFO is POSIX only")
async def test_a_fifo_at_a_followed_path_reads_as_missing_and_blocks_no_read(env: Environment) -> None:
    """A read of a FIFO waits for a writer, and after the reap there is none: the final read would never end."""
    fifo = f"{env.workspace_root}/follow/journal.jsonl"
    await run_python(env, _MKFIFO, fifo)
    await symlink(env, "journal.jsonl", f"{env.workspace_root}/follow/link.jsonl")
    for path in (fifo, f"{env.workspace_root}/follow/link.jsonl"):
        with pytest.raises(FileNotFoundError):
            await env.read(path)
    read = _Read(env)
    follow = (FollowedFile("journal", f"{env.workspace_root}/follow/*.jsonl"),)
    assert await read(follow) == []
    assert await read(follow, final=True) == []
    assert not [line for line in read.lines if isinstance(line, FollowedFileRewritten)]
