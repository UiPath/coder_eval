"""`regrade_copy` and `prune_on_host`: what a detached grade reads, and what it leaves in `artifacts/`."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import tempfile
import threading
import time
from pathlib import Path

import pytest

from coder_eval.env.protocol import EnvError
from coder_eval.env.workspace import REGRADE_DIR_PREFIX, prune_on_host, regrade_copy


def _source(tmp_path: Path) -> Path:
    source = tmp_path / "artifacts"
    (source / "d").mkdir(parents=True)
    (source / "d" / "f").write_text("x", encoding="utf-8")
    (source / "rel").symlink_to("d")
    (source / "abs_in").symlink_to(source / "d")
    (source / "abs_out").symlink_to(tmp_path)
    return source


def _ups_to_root_of_a_copy() -> int:
    """How many ``..`` lead from a regrade copy's top directory to the root (``<tmp>/<prefix>/workspace``)."""
    return len(Path(tempfile.gettempdir()).resolve().parts) + 1


def _lands(path: Path) -> Path:
    """Where ``path`` leads: a link is resolved, not its ``readlink``, which on Windows keeps ``\\\\?\\``."""
    return path.resolve()


async def test_the_copy_keeps_files_and_links_and_repoints_a_link_into_the_source(tmp_path: Path) -> None:
    async with regrade_copy(_source(tmp_path)) as copy:
        assert copy.parent.name.startswith(REGRADE_DIR_PREFIX)
        assert (copy / "d" / "f").read_text(encoding="utf-8") == "x"
        assert (copy / "rel").readlink() == Path("d")
        assert _lands(copy / "abs_in") == _lands(copy / "d")
        assert _lands(copy / "abs_out") == _lands(tmp_path)


@pytest.mark.parametrize("via", ["alias", "dotdot"])
async def test_an_absolute_link_that_reaches_the_source_another_way_is_repointed(tmp_path: Path, via: str) -> None:
    """The target is resolved first: a second alias of the source, or a ``..`` in it, still lands in the copy."""
    source = _source(tmp_path)
    (tmp_path / "alias").symlink_to(source)
    target = tmp_path / "alias" / "d" if via == "alias" else source / "d" / ".." / "d"
    (source / "other_way").symlink_to(target)
    async with regrade_copy(source) as copy:
        assert _lands(copy / "other_way") == _lands(copy / "d")


async def test_a_relative_link_that_climbs_out_of_the_copy_into_the_source_is_repointed(tmp_path: Path) -> None:
    """The ``..`` reach the root from the copy exactly (Windows cannot follow a climb past the drive root)."""
    source = _source(tmp_path)
    resolved = source.resolve()
    (source / "climb").symlink_to(Path(*[".."] * _ups_to_root_of_a_copy(), resolved.relative_to(resolved.anchor), "d"))
    async with regrade_copy(source) as copy:
        assert _lands(copy / "climb") == _lands(copy / "d")
        assert (copy / "rel").readlink() == Path("d")


async def test_a_link_the_host_cannot_resolve_is_left_as_it_is(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """On Windows ``realpath`` raises for a link it cannot follow (``WinError 4392``); the copy still succeeds."""
    source = _source(tmp_path)
    (source / "broken").symlink_to(source / "d")
    realpath = os.path.realpath

    def refuses(path: str | os.PathLike[str], *, strict: bool = False) -> str:
        if Path(path).name == "broken":
            raise OSError(4392, "The data present in the reparse point buffer is invalid")
        return realpath(path, strict=strict)

    monkeypatch.setattr(os.path, "realpath", refuses)
    async with regrade_copy(source) as copy:
        assert (copy / "broken").readlink() == (source / "broken").readlink()
        assert _lands(copy / "abs_in") == _lands(copy / "d")


@pytest.mark.skipif(os.name == "nt", reason="the special file is a POSIX named pipe (os.mkfifo); Windows has none")
async def test_a_special_file_is_left_out_with_a_warning(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    source = _source(tmp_path)
    os.mkfifo(source / "pipe")
    with caplog.at_level(logging.WARNING, logger="coder_eval.env.workspace"):
        async with regrade_copy(source) as copy:
            assert not (copy / "pipe").exists()
    assert str(source / "pipe") in caplog.text


@pytest.mark.parametrize("raises", [False, True], ids=["returns", "raises"])
async def test_the_temp_directory_is_removed_when_the_block_ends(tmp_path: Path, raises: bool) -> None:
    scratch: Path | None = None
    with pytest.raises(RuntimeError) if raises else contextlib.nullcontext():
        async with regrade_copy(_source(tmp_path)) as copy:
            scratch = copy.parent
            if raises:
                raise RuntimeError("the grade broke")
    assert scratch is not None
    assert not scratch.exists()


def _recorded_scratch(monkeypatch: pytest.MonkeyPatch) -> list[Path]:
    made: list[Path] = []
    real = tempfile.mkdtemp

    def recording(prefix: str) -> str:
        made.append(Path(real(prefix=prefix)))
        return str(made[-1])

    monkeypatch.setattr("coder_eval.env.workspace.tempfile.mkdtemp", recording)
    return made


async def test_a_cancel_during_the_copy_waits_for_it_and_leaves_no_temp_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A thread is not cancelled with its task: the removal must wait for the copy to end."""
    made = _recorded_scratch(monkeypatch)
    started, ended = threading.Event(), threading.Event()

    def slow_copy(_source: Path, copy: Path) -> None:
        started.set()
        time.sleep(0.3)
        copy.mkdir(parents=True)
        (copy / "late").write_text("written after the cancel", encoding="utf-8")
        ended.set()

    monkeypatch.setattr("coder_eval.env.workspace._copy_for_regrade", slow_copy)

    async def grade() -> None:
        async with regrade_copy(tmp_path):
            pytest.fail("a cancelled copy was yielded")

    task = asyncio.create_task(grade())
    await asyncio.to_thread(started.wait)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.to_thread(ended.wait)
    assert not await asyncio.to_thread(made[0].exists)


@pytest.mark.skipif(
    os.name == "nt" or os.geteuid() == 0, reason="root reads anything, and Windows has no mode that refuses a read"
)
async def test_an_unreadable_source_is_an_env_error_and_leaves_no_temp_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    made = _recorded_scratch(monkeypatch)
    source = tmp_path / "a"
    (source / "locked").mkdir(parents=True)
    (source / "locked").chmod(0o000)
    try:
        with pytest.raises(EnvError, match="could not copy"):
            async with regrade_copy(source):
                pytest.fail("the copy of an unreadable tree was yielded")
    finally:
        (source / "locked").chmod(0o755)
    assert [path.name.startswith(REGRADE_DIR_PREFIX) for path in made] == [True]
    assert not await asyncio.to_thread(made[0].exists)


def test_prune_on_host_removes_an_undeclared_tree_and_keeps_a_declared_one(tmp_path: Path) -> None:
    (tmp_path / "node_modules" / "pkg").mkdir(parents=True)
    (tmp_path / ".venv" / "bin").mkdir(parents=True)
    prune_on_host(tmp_path, frozenset({".venv"}))
    assert not (tmp_path / "node_modules").exists()
    assert (tmp_path / ".venv" / "bin").is_dir()
