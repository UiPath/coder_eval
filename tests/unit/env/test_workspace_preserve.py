"""`preserve`'s move onto ``artifacts/``: a link planted there is unlinked, never followed, a
link that points outside the kept tree is dropped, and on Windows a held tree is retried, then
copied, and kept whole when the copy misses a file."""

from __future__ import annotations

import logging
import os
import shutil
from pathlib import Path
from typing import Any

import pytest

from coder_eval.env import host, workspace
from coder_eval.env.local import LocalEnvironment
from coder_eval.env.workspace import _move_and_grant, _move_held, _remove_on_host, preserve
from coder_eval.schema.inputs.enums import PreservationMode
from tests.factories import env_spec


def test_a_link_at_artifacts_leaves_its_target_untouched(tmp_path: Path) -> None:
    source = tmp_path / "workspace"
    source.mkdir()
    (source / "made.txt").write_text("agent", encoding="utf-8")
    target = tmp_path / "elsewhere"
    target.mkdir()
    (target / "kept.txt").write_text("host", encoding="utf-8")
    artifacts = tmp_path / "run" / "artifacts"
    artifacts.parent.mkdir()
    artifacts.symlink_to(target, target_is_directory=True)
    _move_and_grant(source, artifacts)
    assert not artifacts.is_symlink()
    assert (artifacts / "made.txt").read_text(encoding="utf-8") == "agent"
    assert sorted(path.name for path in target.iterdir()) == ["kept.txt"]


def test_an_existing_artifacts_tree_is_replaced(tmp_path: Path) -> None:
    source = tmp_path / "workspace"
    source.mkdir()
    (source / "new.txt").write_text("n", encoding="utf-8")
    artifacts = tmp_path / "artifacts"
    artifacts.mkdir()
    (artifacts / "stale.txt").write_text("s", encoding="utf-8")
    _move_and_grant(source, artifacts)
    assert sorted(path.name for path in artifacts.iterdir()) == ["new.txt"]


@pytest.mark.skipif(os.name == "nt" or os.geteuid() == 0, reason="root and Windows ignore the mode bits")
def test_the_prune_removes_a_read_only_dependency_tree(tmp_path: Path) -> None:
    """A uid agent can leave a tree its owner may not write; the prune opens it and removes it."""
    tree = tmp_path / "node_modules"
    (tree / "pkg").mkdir(parents=True)
    (tree / "pkg" / "index.js").write_text("x", encoding="utf-8")
    tree.chmod(0o500)
    try:
        assert _remove_on_host(tmp_path, frozenset()) == []
        assert not tree.exists()
    finally:
        if tree.exists():
            tree.chmod(0o700)


def test_a_tree_the_host_cannot_remove_is_returned_without_a_warning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The caller removes it through the environment and warns only if that fails too."""
    tree = tmp_path / "node_modules"
    tree.mkdir()
    monkeypatch.setattr(host.shutil, "rmtree", lambda *_args, **_kwargs: None)
    with caplog.at_level(logging.WARNING, logger="coder_eval.env.host"):
        assert _remove_on_host(tmp_path, frozenset()) == [tree]
    assert [record.getMessage() for record in caplog.records] == []


ESCAPING = {
    "x": "/etc/hostname",
    "y": "../../outside",
    "z": "a/../../x",
    "venv": "/etc",
    "d": "/usr",
    "w": "node_modules/evil/etc/hosts",
    "sub/deep": "/etc/hostname",
}
"""Each link that resolves outside the tree: absolute, climbing, through ``..``, named like a
dependency tree at the root, a directory, a chain through a link inside a dependency tree, and
one below the root."""

INSIDE = {
    "keep": "sub/file",
    "gone": "missing.txt",
    "node_modules/evil": "/",
    ".venv/bin/python": "/usr/bin/python3",
}
"""Each link that stays: in-tree, dangling in-tree, and two inside a dependency tree."""


@pytest.mark.skipif(os.name == "nt", reason="a normal Windows user has no right to make a symlink")
async def test_a_link_that_resolves_outside_the_kept_tree_is_dropped(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """``keep=None`` prunes no dependency tree, and the drop still runs; it is not lexical."""
    artifacts = tmp_path / "artifacts"
    (artifacts / "sub").mkdir(parents=True)
    (artifacts / "sub" / "file").write_text("f", encoding="utf-8")
    (artifacts / "node_modules").mkdir()
    (artifacts / ".venv" / "bin").mkdir(parents=True)
    for link, target in {**INSIDE, **ESCAPING}.items():
        (artifacts / link).symlink_to(target)
    env = LocalEnvironment(env_spec(tmp_path, workspace=artifacts, preservation=PreservationMode.DIRECT_WRITE))
    await env.start()
    try:
        with caplog.at_level(logging.WARNING, logger="coder_eval.env.workspace"):
            await preserve(env, mode=PreservationMode.DIRECT_WRITE, artifacts=artifacts, keep=None)
    finally:
        await env.stop()
    assert sorted(link for link in {**INSIDE, **ESCAPING} if (artifacts / link).is_symlink()) == sorted(INSIDE)
    assert (artifacts / "sub" / "file").read_text(encoding="utf-8") == "f"
    warnings = [record.getMessage() for record in caplog.records if record.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert f"{artifacts} dropped {len(ESCAPING)} symlink(s)" in warnings[0]


@pytest.mark.skipif(os.name == "nt" or os.geteuid() == 0, reason="root and Windows ignore the mode bits")
async def test_a_directory_the_host_cannot_traverse_hides_no_escaping_link(tmp_path: Path) -> None:
    """An agent can ``chmod`` a directory to 0600 or 0000; the drop opens it to its owner first."""
    artifacts = tmp_path / "artifacts"
    hidden = {"d600": 0o600, "d000": 0o000}
    for name, mode in hidden.items():
        (artifacts / name).mkdir(parents=True)
        (artifacts / name / "x").symlink_to("/etc/hosts")
        (artifacts / name).chmod(mode)
    env = LocalEnvironment(env_spec(tmp_path, workspace=artifacts, preservation=PreservationMode.DIRECT_WRITE))
    await env.start()
    try:
        await preserve(env, mode=PreservationMode.DIRECT_WRITE, artifacts=artifacts, keep=None)
    finally:
        await env.stop()
        for name in hidden:
            (artifacts / name).chmod(0o700)
    assert [name for name in hidden if host.still_there(artifacts / name / "x")] == []


TREE = {"a.txt": "a", "sub/b.txt": "b", "sub/deep/c.txt": "c"}


def _tree(root: Path) -> Path:
    for name, text in TREE.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(text, encoding="utf-8")
    return root


def _files(root: Path) -> dict[str, str]:
    return {path.relative_to(root).as_posix(): path.read_text(encoding="utf-8") for path in root.rglob("*.txt")}


def _warnings(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [record.getMessage() for record in caplog.records if record.levelno == logging.WARNING]


@pytest.fixture
def no_release_pause(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(host, "RELEASE_PAUSE_SECONDS", 0)


@pytest.fixture
def held(monkeypatch: pytest.MonkeyPatch) -> list[PermissionError]:
    """Every rename is refused, as Windows refuses one while a process holds a file in the tree;
    returns the errors raised."""
    raised: list[PermissionError] = []

    def refused(source: object, target: object) -> None:
        raised.append(PermissionError(13, "held", str(source)))
        raise raised[-1]

    monkeypatch.setattr(workspace.os, "rename", refused)
    return raised


@pytest.mark.usefixtures("no_release_pause")
def test_a_rename_refused_for_a_moment_is_retried_not_copied(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The spike's case: the handles of the ended processes close a moment after the job ends."""
    source, artifacts = _tree(tmp_path / "workspace"), tmp_path / "artifacts"
    real_rename, renames, copies = os.rename, [], []

    def released_on_the_third(src: str | Path, dst: str | Path) -> None:
        renames.append(src)
        if len(renames) < 3:
            raise PermissionError(13, "held", str(src))
        real_rename(src, dst)

    monkeypatch.setattr(workspace.os, "rename", released_on_the_third)
    monkeypatch.setattr(workspace, "copy_tree", lambda *args, **_kwargs: copies.append(args))
    with caplog.at_level(logging.WARNING, logger="coder_eval.env.workspace"):
        _move_held(source, artifacts)
    assert (len(renames), copies, _warnings(caplog)) == (3, [], [])
    assert _files(artifacts) == TREE
    assert not source.exists()


@pytest.mark.usefixtures("no_release_pause")
def test_a_tree_that_cannot_be_renamed_is_copied_then_removed(
    tmp_path: Path, held: list[PermissionError], caplog: pytest.LogCaptureFixture
) -> None:
    source, artifacts = _tree(tmp_path / "workspace"), tmp_path / "artifacts"
    with caplog.at_level(logging.WARNING, logger="coder_eval.env"):
        _move_held(source, artifacts)
    assert _files(artifacts) == TREE
    assert not source.exists()
    assert [message for message in _warnings(caplog) if "could not be moved" in message] == [
        f"the workspace {source} could not be moved ({held[-1]}); it is copied"
    ]


@pytest.mark.usefixtures("no_release_pause")
def test_a_rename_to_another_drive_is_copied_without_a_retry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    source, artifacts = _tree(tmp_path / "workspace"), tmp_path / "artifacts"
    renames: list[object] = []

    def cross_device(src: object, _dst: object) -> None:
        renames.append(src)
        raise OSError(18, "cross-device link", str(src))

    monkeypatch.setattr(workspace.os, "rename", cross_device)
    _move_held(source, artifacts)
    assert len(renames) == 1
    assert _files(artifacts) == TREE
    assert not source.exists()


@pytest.mark.usefixtures("no_release_pause", "held")
def test_a_file_the_copy_misses_keeps_the_whole_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A removal after a partial copy deletes the only copy of the missed file."""
    source, artifacts = _tree(tmp_path / "workspace"), tmp_path / "artifacts"
    missed = source / "sub" / "b.txt"

    def copy_all_but_one(src: str, dst: str) -> str:
        if Path(src) == missed:
            raise PermissionError(13, "locked", src)
        return shutil.copy2(src, dst)

    monkeypatch.setattr(
        workspace,
        "copy_tree",
        lambda s, d: shutil.copytree(s, d, symlinks=True, dirs_exist_ok=True, copy_function=copy_all_but_one),
    )
    with caplog.at_level(logging.WARNING, logger="coder_eval.env.workspace"):
        _move_held(source, artifacts)
    assert _files(source) == TREE
    assert _files(artifacts) == {name: text for name, text in TREE.items() if name != "sub/b.txt"}
    partial = [message for message in _warnings(caplog) if "partial copy" in message]
    assert partial == [
        f"the preserved workspace {artifacts} is a partial copy that lacks 1 file(s); "
        f"the whole workspace stays at {source}: {missed}"
    ]


@pytest.mark.usefixtures("no_release_pause", "held")
def test_a_copy_that_cannot_start_keeps_the_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    source, artifacts = _tree(tmp_path / "workspace"), tmp_path / "artifacts"
    error = NotADirectoryError(20, "Not a directory", str(artifacts))

    def cannot_start(*_args: object, **_kwargs: object) -> None:
        raise error

    monkeypatch.setattr(workspace, "copy_tree", cannot_start)
    with caplog.at_level(logging.WARNING, logger="coder_eval.env.workspace"):
        _move_held(source, artifacts)
    assert _files(source) == TREE
    assert [message for message in _warnings(caplog) if "could not be copied" in message] == [
        f"the workspace {source} could not be copied to {artifacts} ({error}); it stays where it is"
    ]


@pytest.mark.skipif(os.name == "nt", reason="a normal Windows user has no right to make a symlink")
@pytest.mark.usefixtures("no_release_pause", "held")
def test_a_complete_copy_whose_source_cannot_be_removed_still_drops_escaping_links(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The nightly's second failure shape: the copy is whole, the removal of the held source fails."""
    source, artifacts, outside = _tree(tmp_path / "workspace"), tmp_path / "run" / "artifacts", tmp_path / "outside"
    outside.mkdir()
    (source / "out").symlink_to(outside, target_is_directory=True)
    real_rmtree = shutil.rmtree

    def held_source(path: str | Path, *args: Any, **kwargs: Any) -> None:
        if Path(path) == source:
            raise PermissionError(13, "held", str(path))
        real_rmtree(path, *args, **kwargs)

    monkeypatch.setattr(host, "POSIX", False)
    monkeypatch.setattr(workspace, "extended_length", lambda absolute: absolute)
    monkeypatch.setattr(workspace.shutil, "rmtree", held_source)
    monkeypatch.setattr(workspace, "remove_tree", lambda *_args, **_kwargs: None)
    _move_and_grant(source, artifacts)
    assert _files(artifacts) == TREE
    assert not (artifacts / "out").is_symlink()


def test_posix_keeps_shutil_move(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    source, artifacts = _tree(tmp_path / "workspace"), tmp_path / "artifacts"
    real_move, moves, held_moves = shutil.move, [], []

    def spy(src: str, dst: str) -> object:
        moves.append((src, dst))
        return real_move(src, dst)

    monkeypatch.setattr(host, "POSIX", True)
    monkeypatch.setattr(workspace.shutil, "move", spy)
    monkeypatch.setattr(workspace, "_move_held", lambda *args: held_moves.append(args))
    _move_and_grant(source, artifacts)
    assert (moves, held_moves) == ([(str(source), str(artifacts))], [])
    assert _files(artifacts) == TREE


def test_windows_moves_and_walks_through_the_extended_length_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Pinned on every host: one whose long-path setting is on would not fail without the prefix."""
    source, artifacts = _tree(tmp_path / "workspace"), tmp_path / "run" / "artifacts"
    (artifacts / "stale.txt").parent.mkdir(parents=True)
    (artifacts / "stale.txt").write_text("s", encoding="utf-8")
    held_moves: list[tuple[Path, Path]] = []
    walked: list[tuple[str, Path]] = []
    removed: list[str | Path] = []
    monkeypatch.setattr(host, "POSIX", False)
    monkeypatch.setattr(workspace.shutil, "rmtree", lambda path, **_kwargs: removed.append(path))
    monkeypatch.setattr(workspace, "_move_held", lambda src, dst: held_moves.append((src, dst)))
    monkeypatch.setattr(workspace, "_drop_escaping_links", lambda root: walked.append(("drop", root)) or [])
    monkeypatch.setattr(workspace, "_grant_read_traverse", lambda root: walked.append(("grant", root)))
    _move_and_grant(source, artifacts)
    [(moved_from, moved_to)] = held_moves
    assert str(moved_from).startswith("\\\\?\\")
    assert str(moved_to).startswith("\\\\?\\")
    assert walked == [("drop", moved_to), ("grant", moved_to)]
    assert removed == [moved_to]


@pytest.mark.skipif(os.name != "nt", reason="a path past MAX_PATH is a Windows limit")
@pytest.mark.usefixtures("no_release_pause", "held")
def test_windows_copy_keeps_a_path_past_max_path(tmp_path: Path) -> None:
    """The nightly's WinError 3: the destination under the run directory passes 260 characters."""
    source = tmp_path / "workspace"
    artifacts = tmp_path / "runs" / ("r" * 20) / "variant" / ("t" * 20) / "00" / "artifacts"
    deep_dir = Path(*(["d" * 30] * 6))
    assert len(str(artifacts / deep_dir / "deep.txt")) > 300
    _extended(source / deep_dir).mkdir(parents=True)
    (_extended(source / deep_dir) / "deep.txt").write_text("deep", encoding="utf-8")
    outside = tmp_path / "outside"
    outside.mkdir()
    links = _deep_links(_extended(source / deep_dir), outside)
    _move_and_grant(source, artifacts)
    kept = _extended(artifacts / deep_dir)
    assert (kept / "deep.txt").read_text(encoding="utf-8") == "deep"
    if links:
        assert not (kept / "out").is_symlink()
        assert (kept / "sibling").is_symlink()


def _extended(path: Path) -> Path:
    """``path`` (absolute, under ``tmp_path``) in its extended-length form."""
    return Path(host.extended_length(str(path)))


def _deep_links(directory: Path, outside: Path) -> bool:
    """A link out of the tree and one to a sibling inside it, when the host allows a symlink."""
    try:
        (directory / "out").symlink_to(outside, target_is_directory=True)
        (directory / "sibling").symlink_to("deep.txt")
    except OSError:
        return False
    return True
