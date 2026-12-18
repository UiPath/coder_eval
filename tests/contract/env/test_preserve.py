"""What survives the run, and who can read it."""

from __future__ import annotations

import logging
import os
import shutil
from collections.abc import Callable
from pathlib import Path

import pytest

import coder_eval.env.workspace as workspace_module
from coder_eval.env.build import WorkspaceBuild
from coder_eval.env.docker import DockerEnvironment
from coder_eval.env.host import still_there
from coder_eval.env.ignore import effective_ignore_patterns
from coder_eval.env.protocol import Environment, EnvSpec
from coder_eval.env.workspace import preserve
from coder_eval.schema.inputs.enums import PreservationMode
from coder_eval.schema.inputs.sandbox import DockerDriverConfig, SandboxConfig
from tests.contract.env.conftest import FRAMEWORK_IMAGE, build_environment, docker_is_usable, plant, symlink


async def _started(driver: str, spec: EnvSpec) -> Environment:
    environment = build_environment(driver, spec)
    await environment.start()
    return environment


async def _as_the_agent(env: Environment, script: str) -> None:
    """Run ``script`` as the agent, after the hand-over gave it the workspace, as a run does."""
    await env.hand_over(
        WorkspaceBuild(root=env.workspace_root, scratch=env.scratch_root, ignore=effective_ignore_patterns(()))
    )
    done = await env.exec(script, as_agent=True)
    assert done.exit_code == 0, done.stderr


class TestPreserve:
    async def test_nothing_is_kept_under_none(self, spec: Callable[..., EnvSpec], driver: str, tmp_path: Path) -> None:
        env = await _started(driver, spec(preservation=PreservationMode.NONE))
        try:
            await env.exec(f"echo work > {env.workspace_root}/out.txt")
            assert (
                await preserve(env, mode=PreservationMode.NONE, artifacts=tmp_path / "artifacts", keep=frozenset())
                is None
            )
            assert not (tmp_path / "artifacts").exists()
        finally:
            await env.stop()

    async def test_move_on_write_moves_rather_than_copies(
        self, spec: Callable[..., EnvSpec], driver: str, tmp_path: Path
    ) -> None:
        env = await _started(driver, spec(preservation=PreservationMode.MOVE_ON_WRITE))
        source = env.host_workspace
        assert source is not None
        try:
            await env.exec(f"echo work > {env.workspace_root}/out.txt")
            artifacts = tmp_path / "artifacts" / "task"
            assert (
                await preserve(env, mode=PreservationMode.MOVE_ON_WRITE, artifacts=artifacts, keep=frozenset())
                == artifacts
            )
            assert (artifacts / "out.txt").read_text(encoding="utf-8").strip() == "work"
            assert not source.exists()
        finally:
            await env.stop()

    async def test_the_parents_of_a_slashed_task_id_are_created(
        self, spec: Callable[..., EnvSpec], driver: str, tmp_path: Path
    ) -> None:
        env = await _started(driver, spec(preservation=PreservationMode.MOVE_ON_WRITE, task_id="suite/row"))
        try:
            await env.exec(f"echo work > {env.workspace_root}/out.txt")
            artifacts = tmp_path / "artifacts" / "suite" / "row"
            assert (
                await preserve(env, mode=PreservationMode.MOVE_ON_WRITE, artifacts=artifacts, keep=frozenset())
                == artifacts
            )
            assert (artifacts / "out.txt").exists()
        finally:
            await env.stop()

    async def test_the_tree_becomes_group_and_other_readable(
        self, spec: Callable[..., EnvSpec], driver: str, tmp_path: Path
    ) -> None:
        """A container writes as root under a 0700 root; without this the host sees nothing."""
        env = await _started(driver, spec(preservation=PreservationMode.MOVE_ON_WRITE))
        try:
            await plant(env, {"deep/out.txt": "w"})
            artifacts = tmp_path / "artifacts" / "task"
            await preserve(env, mode=PreservationMode.MOVE_ON_WRITE, artifacts=artifacts, keep=frozenset())
            assert artifacts.stat().st_mode & 0o055 == 0o055
            assert (artifacts / "deep").stat().st_mode & 0o055 == 0o055
            assert (artifacts / "deep" / "out.txt").stat().st_mode & 0o044 == 0o044
        finally:
            await env.stop()

    @pytest.mark.skipif(os.name == "nt", reason="Windows has no execute bit for the a+rX grant to keep or withhold")
    async def test_an_executable_keeps_its_bit_and_a_plain_file_gains_none(
        self, spec: Callable[..., EnvSpec], driver: str, tmp_path: Path
    ) -> None:
        """``a+rX``: execute is granted only where the owner already had it."""
        env = await _started(driver, spec(preservation=PreservationMode.MOVE_ON_WRITE))
        try:
            root = env.workspace_root
            await _as_the_agent(env, f"printf x > {root}/plain && printf x > {root}/runner && chmod 700 {root}/runner")
            await env.exec(["chmod", "600", f"{root}/plain"], as_agent=True)
            artifacts = tmp_path / "artifacts" / "task"
            await preserve(env, mode=PreservationMode.MOVE_ON_WRITE, artifacts=artifacts, keep=frozenset())
            assert (artifacts / "runner").stat().st_mode & 0o011 == 0o011
            assert (artifacts / "plain").stat().st_mode & 0o011 == 0
        finally:
            await env.stop()

    @pytest.mark.skipif(os.name == "nt", reason="the owner is a POSIX uid, and the agent's script is a sh script")
    async def test_the_host_user_owns_what_the_agent_made_once_given_back(
        self, spec: Callable[..., EnvSpec], driver: str
    ) -> None:
        """On a Linux daemon the agent's files keep its uid until `stop()` (ADR 0010#preserve-gives-workspace-back)."""
        env = await _started(driver, spec(preservation=PreservationMode.NONE))
        try:
            root = env.workspace_root
            await _as_the_agent(env, f"mkdir {root}/d && printf x > {root}/d/plain && chmod 600 {root}/d/plain")
            await env.exec(["chmod", "700", f"{root}/d"], as_agent=True)
            await env.give_back()
            assert env.host_workspace is not None
            made = env.host_workspace / "d" / "plain"
            assert (made.stat().st_uid, made.read_text(encoding="utf-8")) == (os.getuid(), "x")
        finally:
            await env.stop()

    async def test_an_existing_target_is_replaced(
        self, spec: Callable[..., EnvSpec], driver: str, tmp_path: Path
    ) -> None:
        artifacts = tmp_path / "artifacts" / "task"
        artifacts.mkdir(parents=True)
        (artifacts / "stale.txt").write_text("old", encoding="utf-8")
        env = await _started(driver, spec(preservation=PreservationMode.MOVE_ON_WRITE))
        try:
            await env.exec(f"echo new > {env.workspace_root}/fresh.txt")
            await preserve(env, mode=PreservationMode.MOVE_ON_WRITE, artifacts=artifacts, keep=frozenset())
            assert (artifacts / "fresh.txt").exists()
            assert not (artifacts / "stale.txt").exists()
        finally:
            await env.stop()

    async def test_preserving_onto_itself_is_a_no_op_that_still_grants_read(
        self, spec: Callable[..., EnvSpec], driver: str, tmp_path: Path
    ) -> None:
        """The self-referential guard: `shutil.move` onto itself would destroy the tree."""
        artifacts = tmp_path / "artifacts" / "task"
        env = await _started(driver, spec(preservation=PreservationMode.DIRECT_WRITE))
        try:
            target = env.host_workspace
            assert target is not None
            await env.exec(f"echo work > {env.workspace_root}/out.txt")
            assert await preserve(env, mode=PreservationMode.DIRECT_WRITE, artifacts=target, keep=frozenset()) == target
            assert (target / "out.txt").read_text(encoding="utf-8").strip() == "work"
            assert target.stat().st_mode & 0o055 == 0o055
        finally:
            await env.stop()
        assert not artifacts.exists()

    async def test_direct_write_keeps_the_directory_it_was_given(
        self, spec: Callable[..., EnvSpec], driver: str
    ) -> None:
        built = spec(preservation=PreservationMode.DIRECT_WRITE)
        env = await _started(driver, built)
        try:
            await env.exec(f"echo work > {env.workspace_root}/out.txt")
            assert (
                await preserve(env, mode=PreservationMode.DIRECT_WRITE, artifacts=built.workspace, keep=frozenset())
                == built.workspace
            )
        finally:
            await env.stop()
        assert (built.workspace / "out.txt").exists()

    async def test_the_full_flow_leaves_one_readable_tree(
        self, spec: Callable[..., EnvSpec], driver: str, tmp_path: Path
    ) -> None:
        env = await _started(driver, spec(preservation=PreservationMode.MOVE_ON_WRITE))
        artifacts = tmp_path / "artifacts" / "task"
        try:
            await plant(env, {"src/app.py": "hi"})
            await preserve(env, mode=PreservationMode.MOVE_ON_WRITE, artifacts=artifacts, keep=frozenset())
        finally:
            await env.stop()
        assert (artifacts / "src" / "app.py").read_text(encoding="utf-8").strip() == "hi"

    @pytest.mark.skipif(
        os.name == "nt", reason="the target's mode is a POSIX mode, and the agent's script is a sh script"
    )
    async def test_a_symlink_is_not_chmodded_through(
        self, spec: Callable[..., EnvSpec], driver: str, tmp_path: Path
    ) -> None:
        """`chmod` on a link alters the target, so links are skipped."""
        env = await _started(driver, spec(preservation=PreservationMode.MOVE_ON_WRITE))
        try:
            root = env.workspace_root
            await _as_the_agent(
                env, f"printf x > {root}/target && chmod 600 {root}/target && ln -s target {root}/alias"
            )
            artifacts = tmp_path / "artifacts" / "task"
            await preserve(env, mode=PreservationMode.MOVE_ON_WRITE, artifacts=artifacts, keep=frozenset())
            assert (artifacts / "target").stat().st_mode & 0o044 == 0o044
        finally:
            await env.stop()


@pytest.mark.docker
async def test_a_working_dir_capture_keeps_no_escaping_link(spec: Callable[..., EnvSpec], tmp_path: Path) -> None:
    """`finalize` stops the container, which captures the tree, and then preserves the capture."""
    if (why := docker_is_usable()) is not None:
        pytest.skip(why)
    sandbox = SandboxConfig(driver="docker", docker=DockerDriverConfig(image=FRAMEWORK_IMAGE, working_dir="/root"))
    env = DockerEnvironment(spec(preservation=PreservationMode.MOVE_ON_WRITE, sandbox=sandbox))
    await env.start()
    try:
        done = await env.exec("echo kept > /root/kept.txt && ln -s /etc/hostname /root/abs")
        assert done.exit_code == 0, done.stderr
    finally:
        await env.stop()
    artifacts = tmp_path / "artifacts" / "task"
    await preserve(env, mode=PreservationMode.MOVE_ON_WRITE, artifacts=artifacts, keep=None)
    assert (artifacts / "kept.txt").read_text(encoding="utf-8").strip() == "kept"
    assert not still_there(artifacts / "abs")


async def _make(env: Environment, *paths: str) -> None:
    """Create each file, with its parents, inside the workspace."""
    await plant(env, dict.fromkeys(paths, "x"))


def _files(root: Path) -> list[str]:
    return sorted(path.relative_to(root).as_posix() for path in root.rglob("*") if not path.is_dir())


class TestDependencyTreePrune:
    """Dependency and cache trees are dropped, except the root trees built for the task."""

    async def test_dependency_trees_are_dropped_everywhere(
        self, spec: Callable[..., EnvSpec], driver: str, tmp_path: Path
    ) -> None:
        env = await _started(driver, spec(preservation=PreservationMode.MOVE_ON_WRITE))
        artifacts = tmp_path / "artifacts" / "task"
        try:
            await _make(env, ".venv/bin/python", "sub/node_modules/x/index.js", "src/__pycache__/a.pyc")
            await _make(env, ".git/HEAD", "keep.txt")
            await preserve(env, mode=PreservationMode.MOVE_ON_WRITE, artifacts=artifacts, keep=frozenset())
        finally:
            await env.stop()
        assert _files(artifacts) == [".git/HEAD", "keep.txt"]

    async def test_a_declared_root_tree_is_kept(
        self, spec: Callable[..., EnvSpec], driver: str, tmp_path: Path
    ) -> None:
        env = await _started(driver, spec(preservation=PreservationMode.MOVE_ON_WRITE))
        artifacts = tmp_path / "artifacts" / "task"
        try:
            await _make(env, ".venv/bin/python", "sub/.venv/bin/python")
            await preserve(env, mode=PreservationMode.MOVE_ON_WRITE, artifacts=artifacts, keep=frozenset({".venv"}))
        finally:
            await env.stop()
        assert _files(artifacts) == [".venv/bin/python"]

    async def test_the_npm_prefix_is_dropped_beside_a_declared_node_modules(
        self, spec: Callable[..., EnvSpec], driver: str, tmp_path: Path
    ) -> None:
        """The prune, not a default `post_run`, removes the criteria's npm prefix."""
        env = await _started(driver, spec(preservation=PreservationMode.MOVE_ON_WRITE))
        artifacts = tmp_path / "artifacts" / "task"
        try:
            await _make(env, ".npm-prefix/lib/x.js", "node_modules/x/index.js", "keep.txt")
            await preserve(
                env, mode=PreservationMode.MOVE_ON_WRITE, artifacts=artifacts, keep=frozenset({"node_modules"})
            )
        finally:
            await env.stop()
        assert _files(artifacts) == ["keep.txt", "node_modules/x/index.js"]

    async def test_an_ungraded_workspace_is_moved_whole(
        self, spec: Callable[..., EnvSpec], driver: str, tmp_path: Path
    ) -> None:
        """``keep=None``: no grade has seen the workspace, so a later one finds every tree."""
        env = await _started(driver, spec(preservation=PreservationMode.MOVE_ON_WRITE))
        artifacts = tmp_path / "artifacts" / "task"
        try:
            await _make(env, "node_modules/x/index.js", "src/__pycache__/a.pyc", "keep.txt")
            await preserve(env, mode=PreservationMode.MOVE_ON_WRITE, artifacts=artifacts, keep=None)
        finally:
            await env.stop()
        assert _files(artifacts) == ["keep.txt", "node_modules/x/index.js", "src/__pycache__/a.pyc"]

    async def test_direct_write_is_pruned_in_place(self, spec: Callable[..., EnvSpec], driver: str) -> None:
        built = spec(preservation=PreservationMode.DIRECT_WRITE)
        env = await _started(driver, built)
        try:
            await _make(env, "node_modules/x/index.js", "out.txt")
            await preserve(env, mode=PreservationMode.DIRECT_WRITE, artifacts=built.workspace, keep=frozenset())
        finally:
            await env.stop()
        assert _files(built.workspace) == ["out.txt"]

    async def test_none_prunes_nothing(self, spec: Callable[..., EnvSpec], driver: str, tmp_path: Path) -> None:
        env = await _started(driver, spec(preservation=PreservationMode.DIRECT_WRITE))
        source = env.host_workspace
        assert source is not None
        try:
            await _make(env, ".venv/bin/python")
            assert await preserve(env, mode=PreservationMode.NONE, artifacts=tmp_path / "a", keep=frozenset()) is None
            assert (source / ".venv" / "bin" / "python").exists()
        finally:
            await env.stop()

    async def test_a_file_named_like_a_tree_is_kept(
        self, spec: Callable[..., EnvSpec], driver: str, tmp_path: Path
    ) -> None:
        env = await _started(driver, spec(preservation=PreservationMode.MOVE_ON_WRITE))
        artifacts = tmp_path / "artifacts" / "task"
        try:
            await _make(env, "venv", ".cache")
            await preserve(env, mode=PreservationMode.MOVE_ON_WRITE, artifacts=artifacts, keep=frozenset())
        finally:
            await env.stop()
        assert _files(artifacts) == [".cache", "venv"]

    async def test_a_symlinked_tree_is_unlinked_and_its_target_is_kept(
        self, spec: Callable[..., EnvSpec], driver: str, tmp_path: Path
    ) -> None:
        outside = tmp_path / "outside"
        (outside / "lib").mkdir(parents=True)
        (outside / "lib" / "keep.js").write_text("x", encoding="utf-8")
        env = await _started(driver, spec(preservation=PreservationMode.MOVE_ON_WRITE))
        artifacts = tmp_path / "artifacts" / "task"
        try:
            await _make(env, "out.txt")
            await symlink(env, str(outside), "node_modules", directory=True)
            await preserve(env, mode=PreservationMode.MOVE_ON_WRITE, artifacts=artifacts, keep=frozenset())
        finally:
            await env.stop()
        assert not (artifacts / "node_modules").is_symlink()
        assert not (artifacts / "node_modules").exists()
        assert (outside / "lib" / "keep.js").exists()


LOCKED = "sub/node_modules/x"
"""A directory the host user cannot empty once its write bit is gone, so `rmtree` leaves it."""


@pytest.mark.skipif(os.name == "nt" or os.geteuid() == 0, reason="POSIX modes that bind a non-root user")
class TestAPruneThatFails:
    """The prune falls back to the environment, and a tree nobody can delete is kept, never lost."""

    @staticmethod
    async def _lock(env: Environment) -> None:
        await _make(env, "keep.txt", f"{LOCKED}/index.js")
        await env.exec(["chmod", "500", f"{env.workspace_root}/{LOCKED}"])

    @staticmethod
    def _host_cannot_remove(_tree: Path, *, warn: bool = True) -> None:
        """A host that may not delete the tree (`remove_tree` already opens a read-only one)."""

    @staticmethod
    def _unlock(*roots: Path | None) -> None:
        for root in roots:
            if root is not None and (root / LOCKED).exists():
                (root / LOCKED).chmod(0o700)

    async def test_a_tree_the_host_cannot_delete_goes_through_the_environment(
        self, spec: Callable[..., EnvSpec], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        env = await _started("local", spec(preservation=PreservationMode.MOVE_ON_WRITE))
        source = env.host_workspace
        artifacts = tmp_path / "artifacts" / "task"
        removed: list[str] = []

        async def privileged_remove(path: str) -> None:
            removed.append(path)
            self._unlock(source)
            shutil.rmtree(path)

        monkeypatch.setattr(env, "remove", privileged_remove)
        monkeypatch.setattr(workspace_module, "remove_tree", self._host_cannot_remove)
        try:
            await self._lock(env)
            await preserve(env, mode=PreservationMode.MOVE_ON_WRITE, artifacts=artifacts, keep=frozenset())
        finally:
            self._unlock(source, artifacts)
            await env.stop()
        assert removed == [f"{env.workspace_root}/sub/node_modules"]
        assert _files(artifacts) == ["keep.txt"]

    async def test_a_tree_nobody_can_delete_is_kept_with_a_warning(
        self,
        spec: Callable[..., EnvSpec],
        tmp_path: Path,
        caplog: pytest.LogCaptureFixture,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """The local `remove` clears a read-only tree (arch#environment), so only a `remove` that fails keeps one."""
        env = await _started("local", spec(preservation=PreservationMode.MOVE_ON_WRITE))
        source = env.host_workspace
        artifacts = tmp_path / "artifacts" / "task"

        async def powerless_remove(_path: str) -> None:
            return None

        monkeypatch.setattr(env, "remove", powerless_remove)
        monkeypatch.setattr(workspace_module, "remove_tree", self._host_cannot_remove)
        try:
            await self._lock(env)
            with caplog.at_level(logging.WARNING, logger="coder_eval.env.workspace"):
                kept = await preserve(env, mode=PreservationMode.MOVE_ON_WRITE, artifacts=artifacts, keep=frozenset())
        finally:
            self._unlock(source, artifacts)
            await env.stop()
        assert kept == artifacts
        assert (artifacts / "keep.txt").exists()
        assert (artifacts / "sub" / "node_modules").is_dir()
        warnings = [record.getMessage() for record in caplog.records if record.levelno == logging.WARNING]
        assert len(warnings) == 1
        assert "sub/node_modules" in warnings[0]

    async def test_a_tree_under_a_directory_the_host_cannot_traverse_never_stops_the_move(
        self, spec: Callable[..., EnvSpec], tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        env = await _started("local", spec(preservation=PreservationMode.MOVE_ON_WRITE))
        source = env.host_workspace
        assert source is not None
        artifacts = tmp_path / "artifacts" / "task"
        try:
            await _make(env, "keep.txt", "locked/node_modules/x/index.js")
            (source / "locked").chmod(0o400)
            with caplog.at_level(logging.WARNING, logger="coder_eval.env.workspace"):
                kept = await preserve(env, mode=PreservationMode.MOVE_ON_WRITE, artifacts=artifacts, keep=frozenset())
        finally:
            for root in (source, artifacts):
                if (root / "locked").exists():
                    (root / "locked").chmod(0o700)
            await env.stop()
        assert kept == artifacts
        assert (artifacts / "keep.txt").exists()
        warnings = [record.getMessage() for record in caplog.records if record.levelno == logging.WARNING]
        assert any("locked/node_modules" in warning for warning in warnings)
