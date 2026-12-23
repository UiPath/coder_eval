"""The run's skill trees: one per distinct `StagedPlugins`, built once, removed with the run (ADR 0028)."""

from __future__ import annotations

import asyncio
import os
import stat
import threading
from pathlib import Path

import pytest

from coder_eval.env import plugins
from coder_eval.env.plugins import _build_tree, _ensure_tree, skill_trees, tree_key
from coder_eval.env.protocol import BuildError
from coder_eval.schema.records.common import FailureBoundary
from coder_eval.schema.records.plan import StagedPlugins


def _staged(digest: str = "sha256:a") -> StagedPlugins:
    return StagedPlugins(sources=["/skills/plugin"], digests={"alpha": digest})


class TestTheKey:
    def test_equal_staged_plugins_share_a_key(self) -> None:
        assert tree_key(_staged()) == tree_key(_staged())

    def test_one_other_digest_is_another_key(self) -> None:
        assert tree_key(_staged("sha256:a")) != tree_key(_staged("sha256:b"))


POSIX_MODES = pytest.mark.skipif(
    os.name == "nt", reason="Windows reports 0o777 for every directory: it has no mode bits"
)


class TestTheTreesDirectory:
    @POSIX_MODES
    def test_it_is_0755_and_removed_at_the_end(self) -> None:
        with skill_trees() as root:
            assert stat.S_IMODE(root.stat().st_mode) == 0o755
        assert not root.exists()

    def test_it_is_removed_on_an_exception_read_only_trees_included(self) -> None:
        made: list[Path] = []

        def fail_the_run() -> None:
            with skill_trees() as root:
                made.append(root)
                (root / "k" / "skills").mkdir(parents=True)
                (root / "k").chmod(0o555)
                raise RuntimeError("the run failed")

        with pytest.raises(RuntimeError, match="the run failed"):
            fail_the_run()
        assert not made[0].exists()


class TestTheBuild:
    async def test_concurrent_replicates_on_one_key_build_once(self, monkeypatch: pytest.MonkeyPatch) -> None:
        built: list[Path] = []

        def counted(_staged: StagedPlugins, tree: Path) -> None:
            built.append(tree)
            tree.mkdir()

        monkeypatch.setattr(plugins, "_build_tree", counted)
        with skill_trees() as root:
            keys = await asyncio.gather(*(_ensure_tree(_staged(), root) for _ in range(5)))
        assert keys == [tree_key(_staged())] * 5
        assert built == [root / tree_key(_staged())]

    async def test_a_failed_build_is_tried_again(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """A failed build removed its directory, so the next replicate fails the same way, not silently."""
        attempts: list[Path] = []

        def failing(_staged: StagedPlugins, tree: Path) -> None:
            attempts.append(tree)
            raise OSError("no space left")

        monkeypatch.setattr(plugins, "_build_tree", failing)
        with skill_trees() as root:
            for _ in range(2):
                with pytest.raises(OSError, match="no space left"):
                    await _ensure_tree(_staged(), root)
        assert len(attempts) == 2

    async def test_a_cancelled_build_is_waited_for(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """A build thread that outlived its caller would write into a trees root already removed."""
        started, release = threading.Event(), threading.Event()

        def slow(_staged: StagedPlugins, tree: Path) -> None:
            started.set()
            release.wait(5)
            tree.mkdir()

        monkeypatch.setattr(plugins, "_build_tree", slow)
        with skill_trees() as root:
            building = asyncio.create_task(_ensure_tree(_staged(), root))
            await asyncio.to_thread(started.wait, 5)
            building.cancel()
            await asyncio.sleep(0)
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await building
            assert (root / tree_key(_staged())).is_dir()
        assert not root.exists()

    async def test_a_second_cancel_still_waits_for_the_build(self, monkeypatch: pytest.MonkeyPatch) -> None:
        started, release = threading.Event(), threading.Event()

        def slow(_staged: StagedPlugins, tree: Path) -> None:
            started.set()
            release.wait(5)
            tree.mkdir()

        monkeypatch.setattr(plugins, "_build_tree", slow)
        with skill_trees() as root:
            building = asyncio.create_task(_ensure_tree(_staged(), root))
            await asyncio.to_thread(started.wait, 5)
            for _ in range(2):
                building.cancel()
                await asyncio.sleep(0)
            assert not building.done()
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await building
            assert (root / tree_key(_staged())).is_dir()
        assert not root.exists()


def _plugin(parent: Path) -> StagedPlugins:
    skill = parent / "plugin" / "skills" / "alpha"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text("---\nname: alpha\ndescription: d\n---\n", encoding="utf-8")
    return StagedPlugins(sources=[str(parent / "plugin")])


class TestTheBuiltTree:
    @POSIX_MODES
    def test_a_uid_can_read_what_the_build_made_whatever_the_umask(self, tmp_path: Path) -> None:
        """A Linux bind mount shows host modes, and a uid agent reads through the "other" bits."""
        staged = _plugin(tmp_path)
        with skill_trees() as root:
            tree = root / "k"
            previous = os.umask(0o077)
            try:
                _build_tree(staged, tree)
            finally:
                os.umask(previous)
            made = [tree, *(path for path in tree.rglob("*") if path.is_dir())]
            assert {oct(stat.S_IMODE(path.stat().st_mode)) for path in made} == {oct(0o755)}
            manifest = tree / "plugins" / "plugin" / ".claude-plugin" / "plugin.json"
            assert stat.S_IMODE(manifest.stat().st_mode) == 0o644

    def test_a_tree_appears_only_when_it_is_whole(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """A build that stops midway leaves no tree under its key, so no replicate trusts it."""
        staged = _plugin(tmp_path)
        seen: list[bool] = []

        def interrupted(_source: Path, _target: Path) -> None:
            seen.append((root / "k").exists())
            raise KeyboardInterrupt

        monkeypatch.setattr(plugins, "_copy_skill", interrupted)
        with skill_trees() as root:
            with pytest.raises(KeyboardInterrupt):
                _build_tree(staged, root / "k")
            assert seen == [False]
            assert list(root.iterdir()) == []

    @pytest.mark.parametrize("where", ["plugin", "skill"])
    def test_a_name_that_is_not_one_segment_is_refused(self, tmp_path: Path, where: str) -> None:
        """`plan` checked the names; a manifest or frontmatter edited since must not write outside the tree."""
        staged = _plugin(tmp_path)
        if where == "plugin":
            manifest = tmp_path / "plugin" / ".claude-plugin" / "plugin.json"
            manifest.parent.mkdir()
            manifest.write_text('{"name": "../../escaped"}', encoding="utf-8")
        else:
            skill = tmp_path / "plugin" / "skills" / "alpha" / "SKILL.md"
            skill.write_text("---\nname: ../../../escaped\ndescription: d\n---\n", encoding="utf-8")
        with skill_trees() as root:
            with pytest.raises(BuildError, match="not one path segment") as raised:
                _build_tree(staged, root / "k")
            assert raised.value.boundary is FailureBoundary.TASK
            assert list(root.iterdir()) == []
        assert not (root.parent / "escaped").exists()
