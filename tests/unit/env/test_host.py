"""The host module: the exit net's bookkeeping, the presence and containment checks, and the probe of a harness CLI."""

from __future__ import annotations

import asyncio
import logging
import os
import signal
import stat
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import cast

import pytest

from coder_eval.env import host
from coder_eval.env.host import collect, host_cli, host_inside, spawn, still_there
from coder_eval.env.protocol import SPAWN_FAILED, EnvError, Process
from coder_eval.testing.conformance import write_program
from coder_eval_adapter import spawn as adapter_spawn
from coder_eval_adapter.spawn import TASKKILL_TIMEOUT_SECONDS, taskkill_argv


class TestForget:
    def test_it_drops_exactly_the_given_processes(self, monkeypatch: pytest.MonkeyPatch) -> None:
        kept, dropped, other = (object.__new__(asyncio.subprocess.Process) for _ in range(3))
        monkeypatch.setattr(host, "_SPAWNED", {kept, dropped, other})
        host.forget([dropped, other])
        assert {kept} == host._SPAWNED

    def test_a_process_the_net_does_not_hold_is_ignored(self, monkeypatch: pytest.MonkeyPatch) -> None:
        held, stranger = (object.__new__(asyncio.subprocess.Process) for _ in range(2))
        monkeypatch.setattr(host, "_SPAWNED", {held})
        host.forget([stranger])
        assert {held} == host._SPAWNED


class _Handle:
    """An unreaped (``returncode`` None) or reaped process, as the exit net holds it."""

    def __init__(self, pid: int, returncode: int | None) -> None:
        self.pid = pid
        self.returncode = returncode


class TestSweepAtExit:
    """The interpreter-exit net on a host with no process groups: a ``taskkill`` per unreaped tree."""

    @pytest.fixture
    def windows(self, monkeypatch: pytest.MonkeyPatch) -> list[tuple[list[str], dict[str, object]]]:
        monkeypatch.setattr(host, "POSIX", False)
        monkeypatch.delattr(signal, "SIGKILL", raising=False)
        runs: list[tuple[list[str], dict[str, object]]] = []

        def run(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[bytes]:
            runs.append((argv, kwargs))
            return subprocess.CompletedProcess(argv, 0)

        monkeypatch.setattr(host.subprocess, "run", run)
        return runs

    def _hold(self, monkeypatch: pytest.MonkeyPatch, *handles: _Handle) -> None:
        monkeypatch.setattr(host, "_SPAWNED", cast("set[asyncio.subprocess.Process]", set(handles)))

    def test_an_unreaped_tree_is_taskkilled_and_a_reaped_one_is_not(
        self, monkeypatch: pytest.MonkeyPatch, windows: list[tuple[list[str], dict[str, object]]]
    ) -> None:
        self._hold(monkeypatch, _Handle(41, None), _Handle(42, 0))
        host._sweep_at_exit()
        ((argv, kwargs),) = windows
        assert argv == taskkill_argv(41)
        assert (kwargs["stdin"], kwargs["timeout"]) == (subprocess.DEVNULL, TASKKILL_TIMEOUT_SECONDS)
        assert set() == host._SPAWNED

    @pytest.mark.parametrize("error", [subprocess.TimeoutExpired("taskkill", 1), FileNotFoundError("taskkill")])
    def test_a_taskkill_that_hangs_or_is_absent_is_ignored(
        self, monkeypatch: pytest.MonkeyPatch, windows: list[tuple[list[str], dict[str, object]]], error: Exception
    ) -> None:
        _ = windows

        tried: list[str] = []

        def failing(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[bytes]:
            tried.append(argv[-1])
            raise error

        monkeypatch.setattr(host.subprocess, "run", failing)
        self._hold(monkeypatch, _Handle(41, None), _Handle(43, None))
        host._sweep_at_exit()
        assert sorted(tried) == ["41", "43"]
        assert set() == host._SPAWNED

    def test_the_host_reads_the_one_posix_flag(self) -> None:
        assert host.POSIX is adapter_spawn.POSIX


class TestSpawnFindsTheProgram:
    """On Windows the argv's program is found on the child's PATH; on POSIX the argv is passed as it is."""

    @pytest.fixture
    def spawned(self, monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, ...]]:
        seen: list[tuple[str, ...]] = []

        async def capture(*argv: str, **_kwargs: object) -> asyncio.subprocess.Process:
            seen.append(argv)
            return object.__new__(asyncio.subprocess.Process)

        monkeypatch.setattr(host.asyncio, "create_subprocess_exec", capture)
        monkeypatch.setattr(host, "_SPAWNED", set())
        return seen

    @pytest.fixture
    def tool(self, tmp_path: Path) -> Path:
        batch = tmp_path / "tool.cmd"
        batch.write_text("", encoding="utf-8")
        batch.chmod(0o755)
        return batch

    async def test_windows_resolves_the_program_on_the_child_path(
        self, tool: Path, monkeypatch: pytest.MonkeyPatch, spawned: list[tuple[str, ...]]
    ) -> None:
        monkeypatch.setattr(host, "POSIX", False)
        await spawn(["tool.cmd", "x"], cwd=None, env={"PATH": str(tool.parent)}, stdin=asyncio.subprocess.DEVNULL)
        assert spawned == [(str(tool), "x")]

    async def test_posix_passes_the_argv_as_given(
        self, tool: Path, monkeypatch: pytest.MonkeyPatch, spawned: list[tuple[str, ...]]
    ) -> None:
        monkeypatch.setattr(host, "POSIX", True)
        await spawn(["tool.cmd", "x"], cwd=None, env={"PATH": str(tool.parent)}, stdin=asyncio.subprocess.DEVNULL)
        assert spawned == [("tool.cmd", "x")]

    async def test_windows_refuses_a_batch_file_with_an_unsafe_argument(
        self, tool: Path, monkeypatch: pytest.MonkeyPatch, spawned: list[tuple[str, ...]]
    ) -> None:
        monkeypatch.setattr(host, "POSIX", False)
        with pytest.raises(EnvError, match=r"argument 1 holds a cmd\.exe metacharacter") as raised:
            await spawn(["tool.cmd", "a&b"], cwd=None, env={"PATH": str(tool.parent)}, stdin=asyncio.subprocess.DEVNULL)
        assert str(raised.value).startswith(SPAWN_FAILED)
        assert spawned == []


class TestSpawnEnvironment:
    """A Windows child gets ``SYSTEMROOT`` (ADR 0010#windows-child-gets-systemroot); a POSIX child gets ``env``."""

    @pytest.fixture
    def envs(self, monkeypatch: pytest.MonkeyPatch) -> list[dict[str, str]]:
        seen: list[dict[str, str]] = []

        async def capture(*_args: str, env: dict[str, str], **_kwargs: object) -> asyncio.subprocess.Process:
            seen.append(env)
            return object.__new__(asyncio.subprocess.Process)

        monkeypatch.setattr(host.asyncio, "create_subprocess_exec", capture)
        monkeypatch.setattr(host.asyncio, "create_subprocess_shell", capture)
        monkeypatch.setattr(host, "_SPAWNED", set())
        monkeypatch.setenv("SYSTEMROOT", r"C:\Windows")
        return seen

    @pytest.mark.parametrize("cmd", [["tool", "x"], "tool x"], ids=["argv", "shell"])
    async def test_a_windows_child_gets_the_system_root(
        self, cmd: str | list[str], monkeypatch: pytest.MonkeyPatch, envs: list[dict[str, str]]
    ) -> None:
        monkeypatch.setattr(host, "POSIX", False)
        await spawn(cmd, cwd=None, env={"PATH": "x"}, stdin=asyncio.subprocess.DEVNULL)
        assert envs == [{"PATH": "x", "SYSTEMROOT": r"C:\Windows"}]

    @pytest.mark.parametrize("cmd", [["tool", "x"], "tool x"], ids=["argv", "shell"])
    async def test_a_posix_child_gets_the_env_as_given(
        self, cmd: str | list[str], monkeypatch: pytest.MonkeyPatch, envs: list[dict[str, str]]
    ) -> None:
        monkeypatch.setattr(host, "POSIX", True)
        await spawn(cmd, cwd=None, env={"PATH": "x"}, stdin=asyncio.subprocess.DEVNULL)
        assert envs == [{"PATH": "x"}]


class TestCollect:
    """The one completion of a host process, whichever driver spawned it."""

    async def test_a_finished_process_leaves_the_exit_net(self) -> None:
        handle = Process(await spawn(["true"], cwd=None, env=dict(os.environ), stdin=asyncio.subprocess.DEVNULL))
        assert handle.proc in host._SPAWNED

        async def spawned() -> Process:
            return handle

        result = await collect(spawned(), ["true"], clock=None, timeout_seconds=10, on_timeout=_never)
        assert (result.exit_code, result.duration_ms) == (0, None)
        assert handle.proc not in host._SPAWNED

    async def test_a_spawn_that_failed_is_a_result(self) -> None:
        async def spawned() -> Process:
            raise EnvError("could not start 'x'")

        result = await collect(spawned(), "x", clock=None, timeout_seconds=1, on_timeout=_never)
        assert (result.exit_code, result.error) == (None, "could not start 'x'")

    async def test_a_process_past_its_timeout_gets_the_drivers_kill(self) -> None:
        handle = Process(await spawn(["sleep", "30"], cwd=None, env=dict(os.environ), stdin=asyncio.subprocess.DEVNULL))
        killed: list[Process] = []

        async def spawned() -> Process:
            return handle

        async def kill(process: Process) -> None:
            killed.append(process)
            process.proc.kill()

        result = await collect(spawned(), ["sleep", "30"], clock=None, timeout_seconds=0.1, on_timeout=kill)
        assert (killed, result.error) == ([handle], "timed out after 0.1s")
        assert handle.proc not in host._SPAWNED

    async def test_a_spawn_that_failed_raises_when_asked(self) -> None:
        error = EnvError("could not start 'x'")

        async def spawned() -> Process:
            raise error

        with pytest.raises(EnvError) as caught:
            await collect(spawned(), "x", clock=None, timeout_seconds=1, on_timeout=_never, raise_unstarted=True)
        assert caught.value is error

    async def test_a_timeout_is_a_result_even_when_unstarted_raises(self) -> None:
        handle = Process(await spawn(["sleep", "30"], cwd=None, env=dict(os.environ), stdin=asyncio.subprocess.DEVNULL))

        async def spawned() -> Process:
            return handle

        async def kill(process: Process) -> None:
            process.proc.kill()

        result = await collect(
            spawned(), ["sleep", "30"], clock=None, timeout_seconds=0.1, on_timeout=kill, raise_unstarted=True
        )
        assert result.error == "timed out after 0.1s"
        assert handle.proc not in host._SPAWNED


async def _never(process: Process) -> None:
    raise AssertionError(f"{process} did not time out")


class TestStillThere:
    def test_a_dangling_link_is_still_there(self, tmp_path: Path) -> None:
        link = tmp_path / "link"
        link.symlink_to(tmp_path / "nowhere")
        assert still_there(link)

    def test_a_missing_path_is_not(self, tmp_path: Path) -> None:
        assert not still_there(tmp_path / "absent")

    def test_a_path_under_a_file_is_not(self, tmp_path: Path) -> None:
        file = tmp_path / "file"
        file.write_text("x", encoding="utf-8")
        assert not still_there(file / "child")


class TestHostInside:
    def test_a_path_under_the_root_is_inside(self, tmp_path: Path) -> None:
        assert host_inside(tmp_path / "a" / "b", tmp_path)

    def test_the_root_itself_is_inside(self, tmp_path: Path) -> None:
        assert host_inside(tmp_path, tmp_path)

    def test_a_sibling_is_outside(self, tmp_path: Path) -> None:
        assert not host_inside(tmp_path.parent / "elsewhere", tmp_path)

    def test_a_climb_out_is_outside(self, tmp_path: Path) -> None:
        assert not host_inside(tmp_path / "a" / ".." / "..", tmp_path)

    def test_a_link_out_is_outside(self, tmp_path: Path) -> None:
        root, outside = tmp_path / "root", tmp_path / "outside"
        root.mkdir()
        outside.mkdir()
        (root / "link").symlink_to(outside)
        assert not host_inside(root / "link", root)


class TestRemoveTreeWarning:
    def test_a_tree_still_there_is_named_unless_the_caller_takes_over(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        tree = tmp_path / "tree"
        tree.mkdir()
        monkeypatch.setattr(host.shutil, "rmtree", lambda *_args, **_kwargs: None)
        with caplog.at_level(logging.WARNING, logger="coder_eval.env.host"):
            host.remove_tree(tree, warn=False)
            assert caplog.records == []
            host.remove_tree(tree)
        assert [record.getMessage() for record in caplog.records] == [f"{tree} could not be removed completely"]


class TestRemoveTreeReadOnlyFile:
    """Windows' rule, played on this host: a regular file without ``u+w`` refuses its unlink."""

    @pytest.fixture
    def windows_unlink(self, monkeypatch: pytest.MonkeyPatch) -> None:
        real = os.unlink

        def refusing(path: str, *, dir_fd: int | None = None) -> None:
            mode = os.lstat(path, dir_fd=dir_fd).st_mode
            if stat.S_ISREG(mode) and not mode & stat.S_IWUSR:
                raise PermissionError(13, "Access is denied", path)
            real(path, dir_fd=dir_fd)

        monkeypatch.setattr(host.os, "unlink", refusing)

    @pytest.mark.usefixtures("windows_unlink")
    def test_a_tree_of_read_only_files_is_removed(self, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        tree = tmp_path / "task_dir"
        (tree / "nested").mkdir(parents=True)
        for name, mode in (("a.txt", 0o444), ("nested/b.sh", 0o555)):
            (tree / name).write_text("x", encoding="utf-8")
            (tree / name).chmod(mode)
        with caplog.at_level(logging.WARNING, logger="coder_eval.env.host"):
            host.remove_tree(tree)
        assert not still_there(tree)
        assert caplog.records == []

    @pytest.mark.usefixtures("windows_unlink")
    def test_a_read_only_file_given_as_the_target_is_removed(self, tmp_path: Path) -> None:
        target = tmp_path / "staged.txt"
        target.write_text("x", encoding="utf-8")
        target.chmod(0o444)
        host.remove_tree(target)
        assert not still_there(target)

    def test_a_file_that_stays_is_reported(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        target = tmp_path / "staged.txt"
        target.write_text("x", encoding="utf-8")

        def refusing(path: str, *, dir_fd: int | None = None) -> None:
            raise PermissionError(13, "Access is denied", path)

        monkeypatch.setattr(host.os, "unlink", refusing)
        with caplog.at_level(logging.WARNING, logger="coder_eval.env.host"):
            host.remove_tree(target)
        assert [record.getMessage() for record in caplog.records] == [f"{target} could not be removed completely"]

    @pytest.mark.skipif(os.name == "nt", reason="a symlink's own mode is POSIX")
    def test_a_link_is_left_alone_and_so_is_its_target(self, tmp_path: Path) -> None:
        target = tmp_path / "target"
        target.write_text("x", encoding="utf-8")
        target.chmod(0o444)
        link = tmp_path / "link"
        link.symlink_to(target)
        host._make_writable(link)
        assert stat.S_IMODE(target.stat().st_mode) == 0o444


class TestRemoveTreeReadOnlyDirectory:
    """Windows' rule, played on this host: a directory without ``u+w`` refuses its own rmdir."""

    @pytest.fixture
    def windows_rmdir(self, monkeypatch: pytest.MonkeyPatch) -> None:
        real = os.rmdir

        def refusing(path: str, *, dir_fd: int | None = None) -> None:
            if not os.lstat(path, dir_fd=dir_fd).st_mode & stat.S_IWUSR:
                raise PermissionError(13, "Access is denied", path)
            real(path, dir_fd=dir_fd)

        monkeypatch.setattr(host.os, "rmdir", refusing)

    @pytest.mark.usefixtures("windows_rmdir")
    @pytest.mark.parametrize("read_only", ["tree", "tree/k"], ids=["the-target", "an-entry"])
    def test_an_empty_read_only_directory_is_removed(self, tmp_path: Path, read_only: str) -> None:
        tree = tmp_path / "tree"
        (tmp_path / read_only).mkdir(parents=True)
        (tmp_path / read_only).chmod(0o500)
        host.remove_tree(tree)
        assert not still_there(tree)


class TestPastSharing:
    """A Windows refusal while another process holds the file, played on this host."""

    @pytest.fixture
    def pauses(self, monkeypatch: pytest.MonkeyPatch) -> list[float]:
        slept: list[float] = []
        monkeypatch.setattr(host.time, "sleep", slept.append)
        return slept

    @staticmethod
    def _failing(*errors: OSError) -> tuple[list[int], Callable[[], str]]:
        calls: list[int] = []

        def operation() -> str:
            calls.append(len(calls))
            if len(calls) <= len(errors):
                raise errors[len(calls) - 1]
            return "done"

        return calls, operation

    def test_the_first_success_returns_without_a_pause(self, pauses: list[float]) -> None:
        calls, operation = self._failing()
        assert host.past_sharing(operation, tries=5, pause_seconds=0.25) == "done"
        assert (len(calls), pauses) == (1, [])

    def test_a_refusal_for_a_moment_is_waited_out(self, pauses: list[float]) -> None:
        calls, operation = self._failing(PermissionError(13, "held"), PermissionError(13, "held"))
        assert host.past_sharing(operation, tries=5, pause_seconds=0.25) == "done"
        assert (len(calls), pauses) == (3, [0.25, 0.25])

    def test_a_refusal_that_lasts_raises_the_last_error(self, pauses: list[float]) -> None:
        calls, operation = self._failing(*(PermissionError(13, f"held {n}") for n in range(4)))
        with pytest.raises(PermissionError, match="held 2"):
            host.past_sharing(operation, tries=3, pause_seconds=0.25)
        assert (len(calls), pauses) == (3, [0.25, 0.25])

    def test_another_os_error_raises_at_once(self, pauses: list[float]) -> None:
        calls, operation = self._failing(FileNotFoundError(2, "gone"))
        with pytest.raises(FileNotFoundError, match="gone"):
            host.past_sharing(operation, tries=5, pause_seconds=0.25)
        assert (len(calls), pauses) == (1, [])


@pytest.mark.parametrize(
    ("absolute", "expected"),
    [
        ("C:\\Users\\a\\ws", "\\\\?\\C:\\Users\\a\\ws"),
        ("\\\\srv\\share\\ws", "\\\\?\\UNC\\srv\\share\\ws"),
        ("\\\\?\\C:\\x", "\\\\?\\C:\\x"),
    ],
    ids=["drive", "unc", "already-extended"],
)
def test_extended_length_prefixes_a_drive_path_and_a_unc_path(absolute: str, expected: str) -> None:
    assert host.extended_length(absolute) == expected


class TestHostCli:
    @pytest.fixture(autouse=True)
    def _clear_cache(self) -> None:
        host_cli.cache_clear()

    def test_it_reads_the_first_line_of_the_version(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        program = write_program(tmp_path, "faketool", 'print("1.2.3 (Fake)")\nprint("second line")\n')
        monkeypatch.setenv("PATH", str(tmp_path))
        found = host_cli("faketool")
        assert found is not None
        assert found.version == "1.2.3 (Fake)"
        assert os.path.normcase(found.path) == os.path.normcase(program)

    def test_a_missing_executable_is_none(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        monkeypatch.setenv("PATH", str(tmp_path))
        assert host_cli("definitely-not-installed") is None

    def test_a_non_zero_exit_has_no_version_but_still_a_path(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        write_program(tmp_path, "faketool", "raise SystemExit(3)\n")
        monkeypatch.setenv("PATH", str(tmp_path))
        found = host_cli("faketool")
        assert found is not None
        assert found.version is None

    def test_a_hang_times_out_without_raising(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """A probe must never hang `plan`."""
        write_program(tmp_path, "faketool", "import time\ntime.sleep(5)\n")
        monkeypatch.setenv("PATH", str(tmp_path))
        found = host_cli("faketool", timeout=0.2)
        assert found is not None
        assert found.version is None

    def test_empty_output_has_no_version(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        write_program(tmp_path, "faketool", "")
        monkeypatch.setenv("PATH", str(tmp_path))
        found = host_cli("faketool")
        assert found is not None
        assert found.version is None
