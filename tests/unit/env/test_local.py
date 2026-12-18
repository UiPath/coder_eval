"""What is true of `LocalEnvironment` alone: the workspace it chooses, and the Windows kill path.

Everything the protocol promises is asserted once in `tests/contract/env/test_environment.py`
and is not repeated here.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import signal
import sys
import tempfile
from collections.abc import AsyncIterator, Iterator, Mapping
from pathlib import Path

import psutil
import pytest

from coder_eval.env import host, local
from coder_eval.env.host import signal_group
from coder_eval.env.local import LocalEnvironment
from coder_eval.env.protocol import DEVNULL, EnvError, EnvSpec, Process
from coder_eval.schema.inputs.enums import PreservationMode
from coder_eval_adapter.spawn import taskkill_argv
from tests.factories import env_spec
from tests.process import gone


def _spec(
    tmp_path: Path,
    *,
    preservation: PreservationMode = PreservationMode.NONE,
    task_id: str = "t",
    environ: dict[str, str] | None = None,
) -> EnvSpec:
    return env_spec(
        tmp_path,
        workspace=tmp_path / "artifacts" / "task",
        preservation=preservation,
        task_id=task_id,
        environ={"PATH": os.environ["PATH"], **(environ or {})},
    )


class TestTheBaseEnvironment:
    async def test_the_hosts_zdotdir_reaches_a_command_and_claudecode_does_not(self, tmp_path: Path) -> None:
        """The user's shell reads the user's zsh files; a nested Claude refuses to start."""
        env = LocalEnvironment(_spec(tmp_path, environ={"ZDOTDIR": str(tmp_path), "CLAUDECODE": "1"}))
        await env.start()
        try:
            result = await env.exec(["sh", "-c", 'printf %s "${ZDOTDIR-unset} ${CLAUDECODE-unset}"'])
        finally:
            await env.stop()
        assert result.stdout == f"{tmp_path} unset"


def _read_only_tree(root: Path) -> Path:
    """A module cache as `go` leaves it: every directory 0555, every file 0444."""
    leaf = root / "go" / "pkg" / "mod" / "x@v1"
    leaf.mkdir(parents=True)
    (leaf / "f.go").write_text("package x", encoding="utf-8")
    (leaf / "f.go").chmod(0o444)
    for directory in (leaf, *leaf.relative_to(root).parents):
        (root / directory).chmod(0o555)
    return leaf


def _unlock(root: Path) -> None:
    """Give back `u+rwx` on every directory under ``root`` that is not a link."""
    if root.is_symlink() or not root.is_dir():
        return
    root.chmod(0o700)
    for dirpath, dirnames, _files in os.walk(root):
        for name in dirnames:
            if not (Path(dirpath) / name).is_symlink():
                (Path(dirpath) / name).chmod(0o700)


@pytest.fixture
def unlocked(tmp_path: Path) -> Iterator[None]:
    """A case that fails must not leave a read-only tree for pytest's next basetemp clean-up."""
    yield
    _unlock(tmp_path)
    _unlock(Path(tempfile.gettempdir()))


@pytest.mark.skipif(os.name == "nt" or os.geteuid() == 0, reason="root and Windows ignore the mode bits")
@pytest.mark.usefixtures("unlocked")
class TestReadOnlyRemoval:
    async def test_stop_removes_a_scratch_home_holding_a_read_only_cache(self, tmp_path: Path) -> None:
        env = LocalEnvironment(_spec(tmp_path))
        await env.start()
        scratch = Path(str(env.scratch_root))
        await asyncio.to_thread(_read_only_tree, scratch / "home")
        await env.stop()
        assert not await asyncio.to_thread(scratch.exists)

    async def test_stop_removes_an_owned_workspace_holding_a_read_only_tree(self, tmp_path: Path) -> None:
        env = LocalEnvironment(_spec(tmp_path))
        await env.start()
        workspace = Path(str(env.workspace_root))
        await asyncio.to_thread(_read_only_tree, workspace)
        await env.stop()
        assert not await asyncio.to_thread(workspace.exists)

    def test_removal_never_changes_the_mode_of_a_linked_directory(self, tmp_path: Path) -> None:
        outside = tmp_path / "outside"
        (outside / "inner").mkdir(parents=True)
        (outside / "inner").chmod(0o750)
        root = tmp_path / "root"
        (root / "sub").mkdir(parents=True)
        (root / "sub" / "link").symlink_to(outside / "inner")
        (root / "sub").chmod(0o555)
        host.remove_tree(root)
        assert not root.exists()
        assert (outside / "inner").stat().st_mode & 0o777 == 0o750

    def test_a_symlinked_root_is_unlinked_not_walked(self, tmp_path: Path) -> None:
        outside = tmp_path / "outside"
        (outside / "inner").mkdir(parents=True)
        (outside / "inner").chmod(0o750)
        root = tmp_path / "root"
        root.symlink_to(outside)
        host.remove_tree(root)
        assert not root.is_symlink()
        assert (outside / "inner").stat().st_mode & 0o777 == 0o750

    async def test_a_removal_that_leaves_the_path_is_an_env_error(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A stale copy must not stay behind unreported."""
        env = LocalEnvironment(_spec(tmp_path))
        await env.start()
        kept = Path(str(env.workspace_root)) / "kept"
        try:
            kept.mkdir()
            monkeypatch.setattr(host, "remove_tree", lambda _target: None)
            with pytest.raises(EnvError, match="could not remove"):
                await env.remove(str(kept))
        finally:
            monkeypatch.undo()
            await env.stop()

    async def test_removing_an_absent_path_is_no_error(self, tmp_path: Path) -> None:
        env = LocalEnvironment(_spec(tmp_path))
        await env.start()
        try:
            await env.remove(f"{env.workspace_root}/never-there")
        finally:
            await env.stop()

    async def test_remove_through_the_environment_removes_a_read_only_tree(self, tmp_path: Path) -> None:
        env = LocalEnvironment(_spec(tmp_path))
        await env.start()
        cache = Path(str(env.workspace_root)) / "cache"
        try:
            await asyncio.to_thread(_read_only_tree, cache)
            await env.remove(str(cache))
            assert not await asyncio.to_thread(cache.exists)
        finally:
            await env.stop()

    @pytest.mark.parametrize("closed", ["root", "root/closed"])
    def test_a_000_directory_is_removed(self, tmp_path: Path, closed: str) -> None:
        root = tmp_path / "root"
        (root / "closed" / "deep").mkdir(parents=True)
        (tmp_path / closed).chmod(0o000)
        host.remove_tree(root)
        assert not root.exists()

    def test_a_target_whose_parent_cannot_be_searched_is_named_not_raised(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        root = tmp_path / "parent" / "root"
        root.mkdir(parents=True)
        root.parent.chmod(0o000)
        with caplog.at_level(logging.WARNING, logger="coder_eval.env.host"):
            host.remove_tree(root)
        assert [record.getMessage() for record in caplog.records] == [f"{root} could not be removed completely"]

    def test_a_read_only_directory_keeps_its_other_mode_bits(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        root = tmp_path / "root"
        (root / "sub").mkdir(parents=True)
        (root / "sub" / "f").write_text("x", encoding="utf-8")
        (root / "sub").chmod(0o555)
        chmods: list[int] = []
        real_chmod = Path.chmod

        def spy(path: Path, mode: int, *, follow_symlinks: bool = True) -> None:
            chmods.append(mode)
            real_chmod(path, mode, follow_symlinks=follow_symlinks)

        monkeypatch.setattr(Path, "chmod", spy)
        host.remove_tree(root)
        monkeypatch.undo()
        assert not root.exists()
        assert chmods == [0o755]

    def test_what_is_left_is_named_in_a_warning(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        root = tmp_path / "root"
        root.mkdir()
        monkeypatch.setattr(host.shutil, "rmtree", lambda *_args, **_kwargs: None)
        with caplog.at_level(logging.WARNING, logger="coder_eval.env.host"):
            host.remove_tree(root)
        assert [record.getMessage() for record in caplog.records] == [f"{root} could not be removed completely"]

    def test_a_missing_path_and_a_file_are_removed_quietly(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        (tmp_path / "file").write_text("x", encoding="utf-8")
        with caplog.at_level(logging.WARNING, logger="coder_eval.env.host"):
            host.remove_tree(tmp_path / "missing")
            host.remove_tree(tmp_path / "file")
        assert not (tmp_path / "file").exists()
        assert caplog.records == []


class TestWorkspaceChoice:
    async def test_the_workspace_name_holds_no_task_id(self, tmp_path: Path) -> None:
        """An activation row's id ends with the expected skill; the agent reads its working directory."""
        env = LocalEnvironment(_spec(tmp_path, task_id="skill-activation/uipath-governance-033"))
        await env.start()
        try:
            root = Path(str(env.workspace_root))
            assert root.name.startswith("coder_eval_ws_")
            assert "governance" not in str(root)
            assert "skill-activation" not in str(root)
        finally:
            await env.stop()

    async def test_direct_write_uses_the_directory_it_was_given(self, tmp_path: Path) -> None:
        spec = _spec(tmp_path, preservation=PreservationMode.DIRECT_WRITE)
        env = LocalEnvironment(spec)
        await env.start()
        try:
            assert Path(str(env.workspace_root)) == spec.workspace
        finally:
            await env.stop()

    async def test_a_relative_direct_write_directory_is_made_absolute(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A command runs in the workspace, so a relative root would name a path inside itself."""
        monkeypatch.chdir(tmp_path)
        spec = env_spec(
            tmp_path,
            workspace=Path("graded"),
            preservation=PreservationMode.DIRECT_WRITE,
            environ={"PATH": os.environ["PATH"]},
        )
        env = LocalEnvironment(spec)
        await env.start()
        try:
            assert (Path(str(env.workspace_root)), env.host_workspace) == (tmp_path / "graded", tmp_path / "graded")
        finally:
            await env.stop()

    async def test_direct_write_survives_a_failed_build(self, tmp_path: Path) -> None:
        """The caller owns that directory; a failure must not take its contents with it."""
        spec = _spec(tmp_path, preservation=PreservationMode.DIRECT_WRITE)
        env = LocalEnvironment(spec)
        await env.start()
        await env.exec(f"echo keep > {env.workspace_root}/authored.txt")
        await env.stop()
        assert (
            await asyncio.to_thread((spec.workspace / "authored.txt").read_text, encoding="utf-8")
        ).strip() == "keep"

    async def test_move_on_write_keeps_its_temporary_workspace_for_the_caller(self, tmp_path: Path) -> None:
        """`preserve` moves it into the run directory after `stop()`, so `stop()` may not delete it."""
        env = LocalEnvironment(_spec(tmp_path, preservation=PreservationMode.MOVE_ON_WRITE))
        await env.start()
        workspace = Path(str(env.workspace_root))
        await env.stop()
        assert await asyncio.to_thread(workspace.exists)
        await asyncio.to_thread(workspace.rmdir)

    async def test_none_removes_the_workspace_it_created(self, tmp_path: Path) -> None:
        env = LocalEnvironment(_spec(tmp_path, preservation=PreservationMode.NONE))
        await env.start()
        workspace = Path(str(env.workspace_root))
        scratch = Path(str(env.scratch_root))
        await env.stop()
        assert not await asyncio.to_thread(workspace.exists)
        assert not await asyncio.to_thread(scratch.exists)

    async def test_a_reader_before_start_says_so(self, tmp_path: Path) -> None:
        env = LocalEnvironment(_spec(tmp_path))
        with pytest.raises(EnvError, match="start"):
            _ = env.workspace_root


class TestSpawnFailure:
    async def test_a_missing_binary_registers_no_group(self, tmp_path: Path) -> None:
        env = LocalEnvironment(_spec(tmp_path))
        await env.start()
        try:
            with pytest.raises(EnvError, match="could not start"):
                await env.exec_stream(["coder-eval-no-such-binary"])
            assert (await env.sweep()).count == 0
        finally:
            await env.stop()


class TestSweepOwnership:
    async def test_a_finished_process_is_not_swept_by_its_stale_group_id(self, tmp_path: Path) -> None:
        """A released pgid can be recycled, so only an unreaped handle proves the group is ours."""
        env = LocalEnvironment(_spec(tmp_path))
        await env.start()
        try:
            result = await env.exec(["true"])
            assert result.exit_code == 0
            assert (await env.sweep()).count == 0
        finally:
            await env.stop()

    async def test_the_module_net_forgets_a_stopped_environment(self, tmp_path: Path) -> None:
        env = LocalEnvironment(_spec(tmp_path))
        await env.start()
        proc = await env.exec_stream(["sleep", "60"])
        assert proc.proc in host._SPAWNED
        await env.stop()
        assert proc.proc not in host._SPAWNED


class TestUploadShapes:
    async def test_a_single_file_upload_creates_its_parent_and_takes_a_mode(self, tmp_path: Path) -> None:
        env = LocalEnvironment(_spec(tmp_path))
        await env.start()
        try:
            source = tmp_path / "one.sh"
            await asyncio.to_thread(source.write_text, "#!/bin/sh\necho ok\n", encoding="utf-8")
            remote = f"{env.scratch_root}/deep/nested/one.sh"
            await env.upload(source, remote, mode=0o755)
            assert await env.exists(remote)
            assert (await env.exec(["test", "-x", remote])).exit_code == 0
        finally:
            await env.stop()

    @pytest.mark.skipif(os.name == "nt", reason="Windows keeps only the read-only bit of a mode")
    async def test_an_int_mode_reaches_the_uploaded_file(self, tmp_path: Path) -> None:
        env = LocalEnvironment(_spec(tmp_path))
        await env.start()
        try:
            source = tmp_path / "one.txt"
            await asyncio.to_thread(source.write_text, "x", encoding="utf-8")
            await asyncio.to_thread(source.chmod, 0o644)
            remote = f"{env.scratch_root}/one.txt"
            await env.upload(source, remote, mode=0o755)
            assert (await asyncio.to_thread(Path(remote).stat)).st_mode & 0o777 == 0o755
        finally:
            await env.stop()

    async def test_downloading_a_single_file_creates_its_parent(self, tmp_path: Path) -> None:
        env = LocalEnvironment(_spec(tmp_path))
        await env.start()
        try:
            await env.exec(f"echo payload > {env.scratch_root}/one.txt")
            target = tmp_path / "out" / "one.txt"
            await env.download(f"{env.scratch_root}/one.txt", target)
            assert (await asyncio.to_thread(target.read_text, encoding="utf-8")).strip() == "payload"
        finally:
            await env.stop()


class TestProcessHandle:
    async def test_the_pipes_are_reachable_and_a_missing_one_says_so(self, tmp_path: Path) -> None:
        env = LocalEnvironment(_spec(tmp_path))
        await env.start()
        try:
            proc = await env.exec_stream(["echo", "hi"])
            assert (await asyncio.wait_for(proc.stdout.readline(), 5)).strip() == b"hi"
            assert proc.stderr is not None
            assert proc.stdin is None
            assert proc.pid > 0
            await asyncio.wait_for(proc.wait(), 5)
        finally:
            await env.stop()

    async def test_a_handle_without_pipes_names_what_is_missing(self, tmp_path: Path) -> None:
        raw = await asyncio.create_subprocess_exec("true", stdin=DEVNULL)
        await raw.wait()
        handle = Process(proc=raw)
        with pytest.raises(EnvError, match="stdout"):
            _ = handle.stdout
        with pytest.raises(EnvError, match="stderr"):
            _ = handle.stderr


@pytest.mark.skipif(os.name == "nt", reason="it stubs the Windows branch on a POSIX host")
class TestWindowsKillPath:
    """No process groups, so a group kill is ``taskkill /T /F``.

    The spawn is stubbed rather than run: this host is not Windows, and the branch is a
    statement about which argv is built, not about what the OS then does.
    """

    @pytest.fixture
    def windows(self, monkeypatch: pytest.MonkeyPatch) -> list[tuple[str | list[str], int]]:
        monkeypatch.setattr(host, "POSIX", False)
        seen: list[tuple[str | list[str], int]] = []

        async def fake_spawn(cmd: str | list[str], *, cwd: str | None, env: object, stdin: int) -> _Taskkill:
            seen.append((cmd, stdin))
            return _Taskkill()

        monkeypatch.setattr(host, "spawn", fake_spawn)
        return seen

    @pytest.fixture
    def windows_passthrough(self, monkeypatch: pytest.MonkeyPatch) -> list[tuple[list[str], int]]:
        """A `taskkill` is recorded and does its job on this host; anything else really spawns."""
        monkeypatch.setattr(host, "POSIX", False)
        real_spawn = host.spawn
        seen: list[tuple[list[str], int]] = []

        async def fake_spawn(
            cmd: str | list[str], *, cwd: str | None, env: Mapping[str, str], stdin: int
        ) -> asyncio.subprocess.Process | _Taskkill:
            if _is_taskkill(cmd):
                seen.append((cmd, stdin))
                with contextlib.suppress(ProcessLookupError):
                    os.kill(int(cmd[-1]), signal.SIGKILL)
                return _Taskkill()
            return await real_spawn(cmd, cwd=cwd, env=env, stdin=stdin)

        monkeypatch.setattr(host, "spawn", fake_spawn)
        return seen

    @pytest.fixture
    async def passthrough_env(
        self, tmp_path: Path, windows_passthrough: list[tuple[list[str], int]]
    ) -> AsyncIterator[LocalEnvironment]:
        _ = windows_passthrough
        environment = LocalEnvironment(_spec(tmp_path))
        await environment.start()
        try:
            yield environment
        finally:
            await environment.stop()

    @pytest.fixture
    def jobs(self, monkeypatch: pytest.MonkeyPatch) -> list[_Job]:
        """Every `ProcessJob` an environment builds, as a recorder."""
        built: list[_Job] = []

        def build() -> _Job:
            built.append(_Job())
            return built[-1]

        monkeypatch.setattr(local, "ProcessJob", build)
        return built

    @pytest.fixture
    async def job_env(
        self, tmp_path: Path, jobs: list[_Job], windows_passthrough: list[tuple[list[str], int]]
    ) -> AsyncIterator[LocalEnvironment]:
        _ = jobs, windows_passthrough
        environment = LocalEnvironment(_spec(tmp_path))
        await environment.start()
        try:
            yield environment
        finally:
            await environment.stop()

    @pytest.fixture
    async def env(self, tmp_path: Path, windows: list[tuple[str | list[str], int]]) -> AsyncIterator[LocalEnvironment]:
        _ = windows
        environment = LocalEnvironment(_spec(tmp_path))
        await environment.start()
        try:
            yield environment
        finally:
            await environment.stop()

    async def _handle(self) -> Process:
        proc = await asyncio.create_subprocess_exec(
            "true", stdin=DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
        )
        await proc.wait()
        return Process(proc=proc, inner_pid=proc.pid)

    async def _live_handle(self) -> Process:
        proc = await asyncio.create_subprocess_exec(
            "sleep", "30", stdin=DEVNULL, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL
        )
        return Process(proc=proc, inner_pid=proc.pid)

    async def test_a_group_kill_runs_taskkill_with_an_explicit_stdin(
        self, env: LocalEnvironment, windows: list[tuple[str | list[str], int]]
    ) -> None:
        handle = await self._live_handle()
        try:
            await env.kill(handle)
            assert windows[-1] == (taskkill_argv(handle.pid), DEVNULL)
        finally:
            handle.proc.kill()
            await handle.wait()

    async def test_an_interrupt_kills_the_live_tree(
        self, env: LocalEnvironment, windows: list[tuple[str | list[str], int]]
    ) -> None:
        handle = await self._live_handle()
        try:
            await env.interrupt(handle)
            assert windows[-1] == (taskkill_argv(handle.pid), DEVNULL)
        finally:
            handle.proc.kill()
            await handle.wait()

    async def test_an_interrupt_then_a_kill_runs_one_taskkill(
        self, passthrough_env: LocalEnvironment, windows_passthrough: list[tuple[list[str], int]]
    ) -> None:
        live = await passthrough_env.exec_stream(["sleep", "30"])
        try:
            await passthrough_env.interrupt(live)
            await asyncio.wait_for(live.wait(), 5)
            await passthrough_env.kill(live)
            assert windows_passthrough == [(taskkill_argv(live.pid), DEVNULL)]
        finally:
            await _reaped(live)

    async def test_a_dead_leader_is_not_signalled_on_windows(
        self, env: LocalEnvironment, windows: list[tuple[str | list[str], int]]
    ) -> None:
        """`taskkill /T /F` has no group guard, so a pid that is gone may name a stranger."""
        handle = await self._handle()
        await env.kill(handle)
        await env.interrupt(handle)
        assert windows == []

    async def test_a_timed_out_exec_kills_its_tree(
        self, passthrough_env: LocalEnvironment, windows_passthrough: list[tuple[list[str], int]]
    ) -> None:
        try:
            result = await passthrough_env.exec(["sleep", "30"], timeout_seconds=0.2)
            assert result.error == "timed out after 0.2s"
            ((argv, stdin),) = windows_passthrough
            assert (argv, stdin) == (taskkill_argv(int(argv[-1])), DEVNULL)
        finally:
            for argv, _ in windows_passthrough:
                with contextlib.suppress(ProcessLookupError):
                    os.kill(int(argv[-1]), signal.SIGKILL)

    async def test_a_sweep_kills_each_unreaped_tree(
        self, passthrough_env: LocalEnvironment, windows_passthrough: list[tuple[list[str], int]]
    ) -> None:
        live = await passthrough_env.exec_stream(["sleep", "30"])
        done = await passthrough_env.exec_stream(["true"])
        await done.wait()
        try:
            assert (await passthrough_env.sweep()).pids == (live.pid,)
            assert windows_passthrough == [(taskkill_argv(live.pid), DEVNULL)]
            assert live.proc not in host._SPAWNED
        finally:
            await _reaped(live)

    async def test_a_taskkill_that_cannot_start_is_logged(
        self, passthrough_env: LocalEnvironment, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        through = host.spawn

        async def no_taskkill(
            cmd: str | list[str], *, cwd: str | None, env: Mapping[str, str], stdin: int
        ) -> asyncio.subprocess.Process | _Taskkill:
            if _is_taskkill(cmd):
                raise EnvError("could not start 'taskkill': not found")
            return await through(cmd, cwd=cwd, env=env, stdin=stdin)

        monkeypatch.setattr(host, "spawn", no_taskkill)
        with caplog.at_level(logging.WARNING, logger="coder_eval.env.local"):
            timed_out = await passthrough_env.exec(["sleep", "0.5"], timeout_seconds=0.2)
            live = await passthrough_env.exec_stream(["sleep", "30"])
            try:
                assert (await passthrough_env.sweep()).count == 0
            finally:
                await _reaped(live)
        assert timed_out.error == "timed out after 0.2s"
        assert caplog.text.count("not found") == 2

    async def test_a_taskkill_that_fails_is_logged_and_not_reported(
        self, passthrough_env: LocalEnvironment, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        async def denied(cmd: str | list[str], *, cwd: str | None, env: Mapping[str, str], stdin: int) -> _Taskkill:
            return _Taskkill(returncode=128, stderr=b"ERROR: Access is denied.")

        live = await passthrough_env.exec_stream(["sleep", "30"])
        monkeypatch.setattr(host, "spawn", denied)
        try:
            with caplog.at_level(logging.WARNING, logger="coder_eval.env.local"):
                assert (await passthrough_env.sweep()).count == 0
        finally:
            await _reaped(live)
        assert "128" in caplog.text
        assert "Access is denied" in caplog.text

    async def test_a_taskkill_that_never_answers_is_bounded_and_killed(
        self, passthrough_env: LocalEnvironment, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        hung = _Taskkill(returncode=None)

        async def never_answers(
            cmd: str | list[str], *, cwd: str | None, env: Mapping[str, str], stdin: int
        ) -> _Taskkill:
            return hung

        live = await passthrough_env.exec_stream(["sleep", "30"])
        monkeypatch.setattr(host, "spawn", never_answers)
        monkeypatch.setattr(local, "TASKKILL_TIMEOUT_SECONDS", 0.1)
        try:
            with caplog.at_level(logging.WARNING, logger="coder_eval.env.local"):
                assert (await asyncio.wait_for(passthrough_env.sweep(), 5)).count == 0
        finally:
            await _reaped(live)
        assert hung.killed
        assert "did not answer" in caplog.text

    async def test_a_sweep_keeps_a_live_process_whose_taskkill_failed_in_the_exit_net(
        self, passthrough_env: LocalEnvironment, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Only an exited process, or one whose tree was killed, leaves the net."""

        async def denied(cmd: str | list[str], *, cwd: str | None, env: Mapping[str, str], stdin: int) -> _Taskkill:
            return _Taskkill(returncode=128, stderr=b"ERROR: Access is denied.")

        live = await passthrough_env.exec_stream(["sleep", "30"])
        done = await passthrough_env.exec_stream(["true"])
        await done.wait()
        monkeypatch.setattr(host, "spawn", denied)
        try:
            assert (await passthrough_env.sweep()).count == 0
            assert live.proc in host._SPAWNED
            assert done.proc not in host._SPAWNED
        finally:
            await _reaped(live)
            host.forget([live.proc])

    @pytest.mark.parametrize("stubborn", [False, True], ids=["exits-at-its-kill", "outlives-its-kill"])
    async def test_a_killer_that_does_not_answer_leaves_the_exit_net_only_once_it_exited(
        self, monkeypatch: pytest.MonkeyPatch, stubborn: bool
    ) -> None:
        hung = _Taskkill(returncode=None, stubborn=stubborn)

        async def never_answers(
            cmd: str | list[str], *, cwd: str | None, env: Mapping[str, str], stdin: int
        ) -> _Taskkill:
            host._SPAWNED.add(hung)
            return hung

        monkeypatch.setattr(host, "spawn", never_answers)
        monkeypatch.setattr(local, "TASKKILL_TIMEOUT_SECONDS", 0.1)
        handle = await self._live_handle()
        try:
            assert await asyncio.wait_for(local._taskkill(handle.proc, {}), 5) is False
            assert hung.killed
            assert (hung in host._SPAWNED) is stubborn
        finally:
            host._SPAWNED.discard(hung)
            await _reaped(handle)

    def test_a_group_signal_never_reaches_the_host(self, windows: list[tuple[str | list[str], int]]) -> None:
        """There are no process groups here, so `signal_group` must decline rather than guess."""
        assert signal_group(os.getpid(), signal.SIGKILL) is False

    async def test_give_back_ends_the_job_on_windows_only(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, job_env: LocalEnvironment, jobs: list[_Job]
    ) -> None:
        result = await job_env.exec([sys.executable, "-c", "import os; print(os.getpid())"])
        await job_env.give_back()
        await job_env.stop()
        assert [job.calls for job in jobs] == [[("add", int(result.stdout)), "end", "end", "close"]]
        monkeypatch.setattr(host, "POSIX", True)
        posix = LocalEnvironment(_spec(tmp_path))
        await posix.start()
        try:
            assert (await posix.exec(["true"])).exit_code == 0
            await posix.give_back()
        finally:
            await posix.stop()
        assert len(jobs) == 1

    async def test_the_job_is_not_ended_while_a_process_is_spared(
        self, job_env: LocalEnvironment, jobs: list[_Job]
    ) -> None:
        live = await job_env.exec_stream(["sleep", "30"])
        try:
            job_env.spare(live)
            await job_env.give_back()
            assert [job.calls for job in jobs] == [[("add", live.pid)]]
        finally:
            await _reaped(live)

    async def test_stop_clears_the_spare_and_ends_the_job_before_it_removes_anything(
        self, monkeypatch: pytest.MonkeyPatch, job_env: LocalEnvironment, jobs: list[_Job]
    ) -> None:
        real_remove_tree = host.remove_tree

        def recorded_remove_tree(path: Path) -> None:
            jobs[0].calls.append("remove")
            real_remove_tree(path)

        monkeypatch.setattr(host, "remove_tree", recorded_remove_tree)
        live = await job_env.exec_stream(["sleep", "30"])
        try:
            job_env.spare(live)
            await job_env.stop()
        finally:
            await _reaped(live)
        assert jobs[0].calls[:3] == [("add", live.pid), "end", "close"]
        assert "remove" in jobs[0].calls[3:]

    async def test_a_job_that_cannot_be_made_leaves_the_driver_working(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        windows_passthrough: list[tuple[list[str], int]],
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        def no_job() -> _Job:
            raise OSError("no Job Object here")

        monkeypatch.setattr(local, "ProcessJob", no_job)
        environment = LocalEnvironment(_spec(tmp_path))
        with caplog.at_level(logging.WARNING, logger="coder_eval.env.local"):
            await environment.start()
            try:
                result = await environment.exec(["true"])
                await environment.give_back()
            finally:
                await environment.stop()
        assert [record.getMessage() for record in caplog.records if record.levelno >= logging.WARNING] == [
            "no Job Object; a process that outlives its leader is not killed: no Job Object here"
        ]
        assert result.exit_code == 0


@pytest.mark.skipif(os.name == "nt", reason="process groups are POSIX")
async def test_a_timeout_kills_the_group_after_its_leader_exited(tmp_path: Path) -> None:
    """A backgrounded child holds stdout open after its shell exits; the timeout kills it too."""
    pid_file = tmp_path / "child.pid"
    environment = LocalEnvironment(_spec(tmp_path))
    await environment.start()
    try:
        result = await environment.exec(["sh", "-c", f"sleep 60 & echo $! > {pid_file}"], timeout_seconds=1)
        assert result.error == "timed out after 1s"
        child = int(pid_file.read_text(encoding="utf-8"))
        for _ in range(50):
            if gone(child):
                break
            await asyncio.sleep(0.1)
        assert gone(child)
    finally:
        if pid_file.exists():
            with contextlib.suppress(ProcessLookupError):
                os.kill(int(pid_file.read_text(encoding="utf-8")), signal.SIGKILL)
        await environment.stop()


@pytest.mark.skipif(os.name == "nt", reason="process groups are POSIX")
class TestAnAgentExec:
    """A grade command leaves no process; a framework command's background child is its own."""

    @staticmethod
    async def _backgrounded(tmp_path: Path, *, as_agent: bool) -> int:
        pid_file = tmp_path / "child.pid"
        environment = LocalEnvironment(_spec(tmp_path))
        await environment.start()
        try:
            result = await environment.exec(f"sleep 30 >/dev/null 2>&1 & echo $! > {pid_file}", as_agent=as_agent)
            assert result.exit_code == 0, result.stderr
            return int(pid_file.read_text(encoding="utf-8"))
        finally:
            await environment.stop()

    async def test_an_agent_exec_kills_the_child_it_backgrounded(self, tmp_path: Path) -> None:
        child = await self._backgrounded(tmp_path, as_agent=True)
        try:
            for _ in range(50):
                if gone(child):
                    break
                await asyncio.sleep(0.1)
            assert gone(child)
        finally:
            with contextlib.suppress(ProcessLookupError):
                os.kill(child, signal.SIGKILL)

    async def test_a_framework_exec_leaves_the_child_it_backgrounded(self, tmp_path: Path) -> None:
        child = await self._backgrounded(tmp_path, as_agent=False)
        try:
            assert not gone(child)
        finally:
            with contextlib.suppress(ProcessLookupError):
                os.kill(child, signal.SIGKILL)


@pytest.mark.skipif(os.name != "nt", reason="a real taskkill runs on Windows only")
async def test_windows_timeout_kills_the_child(tmp_path: Path) -> None:
    """The spec holds ``SYSTEMROOT``, as a Windows host's environment does; ``taskkill`` needs it."""
    pid_file = tmp_path / "child.pid"
    parent = (
        "import subprocess, sys, time; "
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)']); "
        f"open({str(pid_file)!r}, 'w').write(str(child.pid)); time.sleep(60)"
    )
    environment = LocalEnvironment(_spec(tmp_path, environ={"SYSTEMROOT": os.environ["SYSTEMROOT"]}))
    await environment.start()
    try:
        result = await environment.exec([sys.executable, "-c", parent], timeout_seconds=10)
        assert result.error == "timed out after 10s"
        child = int(pid_file.read_text(encoding="utf-8"))
        for _ in range(50):
            if not psutil.pid_exists(child):
                break
            await asyncio.sleep(0.1)
        assert not psutil.pid_exists(child)
    finally:
        await environment.stop()


async def _a_detached_holder(environment: LocalEnvironment, pid_file: Path) -> int:
    """The pid of a grandchild that left its leader's tree, as Helm does: the leader exits, and the
    grandchild, detached, has its working directory and an open file in the workspace.

    The leader is the base interpreter, because a venv's ``python.exe`` is a launcher whose child
    can start before the job holds it.
    """
    grandchild = (
        "import os, time; "
        f"os.chdir({str(environment.workspace_root)!r}); held = open('held.txt', 'w'); "
        f"open({str(pid_file)!r}, 'w').write(str(os.getpid())); time.sleep(60)"
    )
    leader = (
        "import subprocess, sys, time; time.sleep(1); "
        f"subprocess.Popen([sys.executable, '-c', {grandchild!r}], "
        "creationflags=subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP, "
        "stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)"
    )
    python = getattr(sys, "_base_executable", sys.executable)
    result = await environment.exec([python, "-c", leader], timeout_seconds=30)
    assert result.exit_code == 0, result.stderr
    for _ in range(100):
        if written := await asyncio.to_thread(_written, pid_file):
            return int(written)
        await asyncio.sleep(0.1)
    return int(await asyncio.to_thread(_written, pid_file))


def _written(pid_file: Path) -> str:
    return pid_file.read_text(encoding="utf-8").strip() if pid_file.exists() else ""


async def _ended(pid: int) -> bool:
    for _ in range(50):
        if not psutil.pid_exists(pid):
            return True
        await asyncio.sleep(0.1)
    return not psutil.pid_exists(pid)


def _kill_if_alive(pid: int | None) -> None:
    if pid is not None:
        with contextlib.suppress(psutil.NoSuchProcess):
            psutil.Process(pid).kill()


@pytest.mark.skipif(os.name != "nt", reason="a real Job Object runs on Windows only")
async def test_windows_give_back_ends_a_grandchild_that_left_the_tree(tmp_path: Path) -> None:
    environment = LocalEnvironment(_spec(tmp_path, environ={"SYSTEMROOT": os.environ["SYSTEMROOT"]}))
    await environment.start()
    grandchild: int | None = None
    try:
        grandchild = await _a_detached_holder(environment, tmp_path / "grandchild.pid")
        assert psutil.pid_exists(grandchild)
        await environment.give_back()
        assert await _ended(grandchild)
    finally:
        _kill_if_alive(grandchild)
        await environment.stop()


@pytest.mark.skipif(os.name != "nt", reason="a real Job Object runs on Windows only")
async def test_windows_stop_ends_a_grandchild_that_left_the_tree(tmp_path: Path) -> None:
    """The workspace removal after the end is best effort, so the test does not assert it."""
    environment = LocalEnvironment(
        _spec(tmp_path, preservation=PreservationMode.NONE, environ={"SYSTEMROOT": os.environ["SYSTEMROOT"]})
    )
    await environment.start()
    grandchild: int | None = None
    try:
        grandchild = await _a_detached_holder(environment, tmp_path / "grandchild.pid")
        assert psutil.pid_exists(grandchild)
        await environment.stop()
        assert await _ended(grandchild)
    finally:
        _kill_if_alive(grandchild)
        await environment.stop()


class _Taskkill:
    """A `taskkill` that ran and exited with ``returncode``, or one that never answers.

    One that never answers exits at its kill, unless it is ``stubborn``.
    """

    def __init__(self, *, returncode: int | None = 0, stderr: bytes = b"", stubborn: bool = False) -> None:
        self.returncode = returncode
        self._stderr = stderr
        self._stubborn = stubborn
        self._exited = asyncio.Event()
        self.killed = False

    async def communicate(self) -> tuple[bytes, bytes]:
        await self.wait()
        return b"", self._stderr

    def kill(self) -> None:
        self.killed = True
        if not self._stubborn:
            self.returncode = 1
            self._exited.set()

    async def wait(self) -> int | None:
        if self.returncode is None:
            await self._exited.wait()
        return self.returncode


class _Job:
    """A `ProcessJob` that records what the environment asks of it, in order."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, int] | str] = []

    def add(self, pid: int) -> bool:
        self.calls.append(("add", pid))
        return True

    def end(self) -> None:
        self.calls.append("end")

    def close(self) -> None:
        self.calls.append("close")


def _is_taskkill(cmd: str | list[str]) -> bool:
    return isinstance(cmd, list) and cmd[:-1] == taskkill_argv(0)[:-1]


async def _reaped(handle: Process) -> None:
    with contextlib.suppress(ProcessLookupError):
        handle.proc.kill()
    await handle.wait()


@pytest.mark.skipif(os.name == "nt", reason="the exit sweep sends SIGKILL to a group, and Windows has neither")
class TestAtExitNet:
    def test_the_exit_sweep_kills_a_live_process_and_forgets_it(self, monkeypatch: pytest.MonkeyPatch) -> None:
        killed: list[tuple[int, signal.Signals]] = []
        monkeypatch.setattr(host, "signal_group", lambda pgid, sig: killed.append((pgid, sig)) or True)

        class _Live:
            pid = 4242
            returncode = None

        class _Done:
            pid = 4243
            returncode = 0

        monkeypatch.setattr(host, "_SPAWNED", {_Live(), _Done()})
        host._sweep_at_exit()
        assert killed == [(4242, signal.SIGKILL)]
        assert not host._SPAWNED


@pytest.mark.skipif(os.name == "nt", reason="sh backgrounds the child, and SIGKILL ends it; Windows has neither")
class TestExited:
    async def test_exited_resolves_while_a_child_holds_the_pipe(self, tmp_path: Path) -> None:
        env = LocalEnvironment(_spec(tmp_path))
        await env.start()
        proc = await env.exec_stream(["sh", "-c", "sleep 30 & exit 0"])
        try:
            assert await asyncio.wait_for(proc.exited(), 1.0) == 0
            assert not proc.stdout.at_eof()
        finally:
            signal_group(proc.pid, signal.SIGKILL)
            await env.stop()


@pytest.mark.skipif(os.name == "nt", reason="POSIX process groups and SIGKILL")
class TestKillGroup:
    """One group kill, two rules: a timeout kills an exited leader's group, the sweep does not."""

    def test_signalling_a_group_that_is_gone_is_not_an_error(self) -> None:
        assert signal_group(999_999, signal.SIGKILL) is False

    @staticmethod
    async def _exited() -> asyncio.subprocess.Process:
        proc = await asyncio.create_subprocess_exec("true", stdin=asyncio.subprocess.DEVNULL)
        await proc.wait()
        return proc

    async def test_live_only_sends_nothing_to_an_exited_leader(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sent: list[tuple[int, signal.Signals]] = []
        monkeypatch.setattr(host, "signal_group", lambda pgid, sig: sent.append((pgid, sig)) or True)
        killed = await LocalEnvironment(_spec(tmp_path))._kill_group(await self._exited(), live_only=True)
        assert (killed, sent) == (False, [])

    async def test_a_timeout_kills_the_group_of_an_exited_leader(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sent: list[tuple[int, signal.Signals]] = []
        monkeypatch.setattr(host, "signal_group", lambda pgid, sig: sent.append((pgid, sig)) or True)
        proc = await self._exited()
        assert await LocalEnvironment(_spec(tmp_path))._kill_group(proc, live_only=False) is True
        assert sent == [(proc.pid, signal.SIGKILL)]
