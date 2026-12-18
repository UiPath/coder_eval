"""The `Environment` contract, asserted once and run against every driver.

Nothing here names a driver: a case that needs one asks `env.capabilities`. That is what makes
the suite the definition of the protocol rather than a description of `LocalEnvironment`.
"""

from __future__ import annotations

import asyncio
import os
from collections.abc import AsyncIterator, Callable
from pathlib import Path

import pytest

from coder_eval.env.docker import DockerEnvironment
from coder_eval.env.plugins import skill_trees
from coder_eval.env.protocol import EnvError, Environment, EnvSpec, interrupt_then_reap
from coder_eval.harness.replay import ScriptedClock
from coder_eval.schema.inputs.container_paths import CONTAINER_SKILLS_DIR
from coder_eval.schema.inputs.enums import PreservationMode
from coder_eval.schema.records.execution import CommandResult
from tests.contract.env.conftest import (
    build_environment,
    docker_is_usable,
    plant,
    python_command,
    run_python,
    shim,
    symlink,
)
from tests.hermetic import host_shell


class TestTheProtocolItself:
    async def test_the_driver_satisfies_the_environment_protocol(self, env: Environment) -> None:
        """An `async` implementation of an `async` `runtime_checkable` protocol answers this."""
        assert isinstance(env, Environment)

    async def test_a_driver_missing_a_method_is_not_an_environment(self) -> None:
        class Partial:
            async def start(self) -> None:
                return

        assert not isinstance(Partial(), Environment)


class TestHealth:
    """`healthy()` is what the pipeline asks after a crash."""

    async def test_a_started_environment_is_healthy(self, env: Environment) -> None:
        assert await env.healthy()

    async def test_a_killed_container_is_not(self, env: Environment) -> None:
        if env.capabilities.isolation != "container":
            pytest.skip("only a container can die under the run")
        assert isinstance(env, DockerEnvironment)
        killed = await asyncio.create_subprocess_exec(
            "docker",
            "kill",
            env.container,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        assert await killed.wait() == 0
        assert await env.healthy() is False


class TestAProcessThatIsAlreadyGone:
    """A command can finish before the driver has learned its pid, and that is not a failure.

    Under docker the pid arrives on the wrapper's stderr. A short command on a loaded daemon can
    exit before that line is read, and `pgrep` then finds nothing either. The pid exists only to
    signal and reap, so a process that is already gone needs neither -- failing here discards the
    result of a command that ran correctly.
    """

    async def test_reaping_it_reports_its_code_rather_than_raising(self, env: Environment) -> None:
        """`inner_pid` is cleared by hand: the race that loses it cannot be timed on demand.

        The state is what matters -- a handle with no pid and a returncode -- and it is the state
        a lost handshake leaves behind.
        """
        proc = await env.exec_stream(["true"])
        assert await proc.wait() == 0
        proc.inner_pid = None
        assert await interrupt_then_reap(env, proc, interrupt_seconds=1, reap_seconds=1) == 0

    async def test_it_is_not_alive(self, env: Environment) -> None:
        proc = await env.exec_stream(["true"])
        await proc.wait()
        proc.inner_pid = None
        assert await env.is_alive(proc) is False

    async def test_a_running_process_with_no_pid_is_still_refused(self, env: Environment) -> None:
        """The guard that stays: no pid and still running means signalling the container itself.

        Only a container has an inner pid to lose; the local driver signals the process it
        spawned, so there is no such state to refuse.
        """
        if env.capabilities.isolation == "none":
            pytest.skip("no in-container pid exists for a host process")
        proc = await env.exec_stream(["sleep", "30"])
        proc.inner_pid = None
        try:
            with pytest.raises(EnvError, match="refusing to signal"):
                await env.kill(proc)
        finally:
            proc.proc.kill()


class TestTheFileContracts:
    """What `read` and `download` promise, asked of both drivers so they cannot diverge."""

    async def test_read_returns_the_bytes_not_a_decoding_of_them(self, env: Environment, tmp_path: Path) -> None:
        """`read` is typed `bytes`. Under docker the client's stdout is text, so a naive `cat`
        came back as U+FFFD and re-encoded to something the file never held."""
        raw = bytes([0x00, 0x89, 0x50, 0x4E, 0x47, 0xFF, 0xFE, 0x41])
        source = tmp_path / "binary.bin"
        source.write_bytes(raw)
        await env.upload(source, f"{env.workspace_root}/binary.bin")
        assert await env.read(f"{env.workspace_root}/binary.bin") == raw

    async def test_read_returns_latin1_bytes_unchanged(self, env: Environment, tmp_path: Path) -> None:
        raw = "caf\u00e9".encode("latin-1")
        source = tmp_path / "latin.txt"
        source.write_bytes(raw)
        await env.upload(source, f"{env.workspace_root}/latin.txt")
        assert await env.read(f"{env.workspace_root}/latin.txt") == raw

    async def test_download_brings_back_a_single_file(self, env: Environment, tmp_path: Path) -> None:
        """The protocol says "a file or directory"; the docker driver only handled a directory."""
        source = tmp_path / "one.txt"
        source.write_text("just this one", encoding="utf-8")
        await env.upload(source, f"{env.workspace_root}/one.txt")
        target = tmp_path / "back" / "one.txt"
        await env.download(f"{env.workspace_root}/one.txt", target)
        assert target.read_text(encoding="utf-8") == "just this one"

    async def test_download_brings_back_a_directory_s_contents(self, env: Environment, tmp_path: Path) -> None:
        tree = tmp_path / "tree"
        (tree / "nested").mkdir(parents=True)
        (tree / "nested" / "a.txt").write_text("a", encoding="utf-8")
        await env.upload(tree, f"{env.workspace_root}/tree")
        target = tmp_path / "back"
        await env.download(f"{env.workspace_root}/tree", target)
        assert (target / "nested" / "a.txt").read_text(encoding="utf-8") == "a"


class TestExec:
    async def test_a_command_comes_back_as_a_record(self, env: Environment) -> None:
        result = await env.exec(["echo", "hello"])
        assert isinstance(result, CommandResult)
        assert result.command == "echo hello"
        assert result.exit_code == 0
        assert result.stdout.strip() == "hello"
        assert result.stderr == ""
        assert result.duration_ms is not None

    async def test_a_shell_string_runs_through_a_shell(self, env: Environment) -> None:
        zeroed = python_command(env, "import sys; print(sys.stdin.read().strip().replace('o', '0'))")
        result = await env.exec(f"echo one | {zeroed}")
        assert result.exit_code == 0
        assert result.stdout.strip() == "0ne"

    async def test_a_failing_command_reports_its_code_and_stderr(self, env: Environment) -> None:
        result = await env.exec(host_shell("echo bad >&2; exit 3", "echo bad 1>&2 & exit /b 3"))
        assert result.exit_code == 3
        assert result.stderr.strip() == "bad"
        assert result.error is None

    async def test_a_timeout_is_a_result_and_leaves_no_survivor(self, env: Environment) -> None:
        result = await env.exec(["sleep", "30"], timeout_seconds=0.5)
        assert result.exit_code is None
        assert result.error is not None
        assert "timed out" in result.error
        assert result.duration_ms is not None
        assert (await env.sweep()).count == 0

    async def test_a_command_that_cannot_start_is_a_result_too(self, env: Environment) -> None:
        result = await env.exec(["coder-eval-no-such-binary"])
        assert result.exit_code in (None, 127)
        assert result.error is not None or result.stderr

    async def test_a_path_overlay_is_refused(self, env: Environment) -> None:
        with pytest.raises(ValueError, match="path_prepend"):
            await env.exec(["true"], env={"PATH": "/usr/bin"})

    async def test_path_prepend_puts_a_directory_ahead_of_the_environments_own(self, env: Environment) -> None:
        directory = f"{env.scratch_root}/bin"
        await shim(env, f"{directory}/marker", "shimmed")
        result = await env.exec(["marker"], path_prepend=[directory])
        assert result.stdout.strip() == "shimmed"

    async def test_an_overlay_does_not_survive_into_a_sibling_call(self, env: Environment) -> None:
        once = python_command(env, "import os; print(os.environ.get('ONCE'))")
        assert (await env.exec(once, env={"ONCE": "yes"})).stdout.strip() == "yes"
        assert (await env.exec(once)).stdout.strip() == "None"

    async def test_the_duration_comes_from_the_environments_own_clock(
        self, spec: Callable[..., EnvSpec], driver: str, clock: ScriptedClock
    ) -> None:
        """`duration_ms` is `elapsed_ms` over a `kernel.timing.Clock`, so a test can drive it."""
        environment = build_environment(driver, spec(), clock=clock)
        await environment.start()
        try:
            clock.set_ms(0)
            result = await environment.exec(["true"])
            assert result.duration_ms == 0.0
            clock.set_ms(0)
            timed_out = await environment.exec(["sleep", "30"], timeout_seconds=0.3)
            assert timed_out.duration_ms == 0.0
            assert timed_out.exit_code is None
        finally:
            await environment.stop()

    async def test_the_default_cwd_is_the_workspace(self, env: Environment) -> None:
        result = await run_python(env, "import os; print(os.getcwd())")
        assert await env.realpath(result.stdout.strip()) == await env.realpath(str(env.workspace_root))


class TestStreaming:
    async def test_a_streamed_command_reports_a_pid_and_is_alive(self, env: Environment) -> None:
        proc = await env.exec_stream(["sleep", "30"])
        try:
            assert proc.inner_pid is not None
            assert await env.is_alive(proc)
        finally:
            await interrupt_then_reap(env, proc, interrupt_seconds=1, reap_seconds=5)

    async def test_stdin_is_explicit_so_a_reader_sees_eof(self, env: Environment) -> None:
        """A CLI that reads fd 0 must not hang: the spawn names its stdin (R06)."""
        proc = await env.exec_stream(["cat"])
        code = await asyncio.wait_for(proc.wait(), 10)
        assert code == 0

    @pytest.mark.skipif(
        os.name == "nt", reason="the count runs pgrep and the child is backgrounded by sh; Windows has neither"
    )
    async def test_the_reap_leaves_no_backgrounded_child(self, env: Environment) -> None:
        """A ``&`` child ignores SIGINT and outlives its leader; the group SIGKILL is what ends it.

        The process count is the assertion, not the handle's exit code: a leader can die while
        the child it forked keeps running, and only counting sees that.
        """
        seconds = _unique_sleep_seconds()
        proc = await env.exec_stream(["sh", "-c", f"sleep {seconds} & sleep {seconds}"])
        await asyncio.sleep(0.5)
        assert await _sleepers(env, seconds) >= 2, "expected the leader and its background child"
        await asyncio.wait_for(
            interrupt_then_reap(env, proc, interrupt_seconds=2, reap_seconds=5),
            timeout=2 + 5 + 1,
        )
        assert not await env.is_alive(proc)
        assert await _sleepers(env, seconds) == 0, "the group SIGKILL left a survivor"
        assert (await env.sweep()).count == 0

    async def test_reaping_a_process_that_already_ended_returns_its_code(self, env: Environment) -> None:
        proc = await env.exec_stream(["true"])
        await asyncio.wait_for(proc.wait(), 10)
        assert await interrupt_then_reap(env, proc, interrupt_seconds=1, reap_seconds=1) == 0

    async def test_a_sweep_kills_what_the_reap_never_saw(self, env: Environment) -> None:
        await env.exec_stream(["sleep", "120"])
        assert (await env.sweep()).count == 1
        assert (await env.sweep()).count == 0


class TestFiles:
    async def test_upload_and_download_round_trip_a_tree_with_a_symlink(self, env: Environment, tmp_path: Path) -> None:
        source = tmp_path / "tree"
        (source / "sub").mkdir(parents=True)
        (source / "sub" / "a.txt").write_text("alpha", encoding="utf-8")
        (source / "link.txt").symlink_to("sub/a.txt")

        remote = f"{env.scratch_root}/tree"
        await env.upload(source, remote)
        assert sorted(await env.walk(remote)) == ["link.txt", "sub/a.txt"]
        assert await env.read(f"{remote}/sub/a.txt") == b"alpha"

        back = tmp_path / "back"
        await env.download(remote, back)
        assert (back / "sub" / "a.txt").read_text(encoding="utf-8") == "alpha"

    async def test_upload_applies_a_mode_to_files_only(self, env: Environment, tmp_path: Path) -> None:
        source = tmp_path / "tree"
        source.mkdir()
        (source / "script.sh").write_text("#!/bin/sh\necho ok\n", encoding="utf-8")
        remote = f"{env.scratch_root}/moded"
        await env.upload(source, remote, mode=0o755)
        assert (await env.exec(["test", "-x", f"{remote}/script.sh"])).exit_code == 0

    async def test_exists_answers_for_a_file_and_a_directory(self, env: Environment) -> None:
        await env.exec(["mkdir", "-p", f"{env.workspace_root}/d"])
        await env.exec(f"echo x > {env.workspace_root}/d/f")
        assert await env.exists(f"{env.workspace_root}/d")
        assert await env.exists(f"{env.workspace_root}/d/f")
        assert not await env.exists(f"{env.workspace_root}/d/nope")

    async def test_walk_lists_a_dangling_symlink_and_read_raises_on_it(self, env: Environment) -> None:
        await symlink(env, "nowhere", "dangling")
        assert "dangling" in await env.walk(str(env.workspace_root))
        with pytest.raises(FileNotFoundError):
            await env.read(f"{env.workspace_root}/dangling")

    async def test_walk_does_not_follow_a_symlinked_directory(self, env: Environment) -> None:
        await plant(env, {"real/f": "x"})
        await symlink(env, "real", "alias", directory=True)
        listing = await env.walk(str(env.workspace_root))
        assert "alias" in listing
        assert "alias/f" not in listing
        assert "real/f" in listing

    async def test_reading_a_directory_raises(self, env: Environment) -> None:
        await env.exec(["mkdir", "-p", f"{env.workspace_root}/d"])
        with pytest.raises(IsADirectoryError):
            await env.read(f"{env.workspace_root}/d")

    async def test_realpath_resolves_a_link(self, env: Environment) -> None:
        await plant(env, {"target": "x"})
        await symlink(env, "target", "alias")
        resolved = await env.realpath(f"{env.workspace_root}/alias")
        assert resolved.endswith("/target")

    async def test_remove_drops_a_tree_and_forgives_an_absent_path(self, env: Environment) -> None:
        await env.exec(["mkdir", "-p", f"{env.scratch_root}/gone/deep"])
        await env.remove(f"{env.scratch_root}/gone")
        assert not await env.exists(f"{env.scratch_root}/gone")
        await env.remove(f"{env.scratch_root}/never-existed")


class TestLifecycle:
    async def test_the_scratch_directory_is_outside_the_workspace(self, env: Environment) -> None:
        """arch#rule-grading-material-never: nothing the framework stages may be mistaken for the agent's own files."""
        assert not str(env.scratch_root).startswith(f"{env.workspace_root}/")
        assert env.scratch_root != env.workspace_root

    async def test_the_capabilities_describe_the_driver(self, env: Environment) -> None:
        caps = env.capabilities
        assert caps.isolation in ("none", "container")
        assert caps.user

    async def test_a_running_environment_reports_no_capture_error(self, env: Environment) -> None:
        assert env.capture_error is None

    async def test_diff_is_none_without_a_grader_layer(self, env: Environment) -> None:
        if env.capabilities.grader_layer:
            pytest.skip("a grader-layer driver reports a real diff")
        assert await env.diff() is None

    async def test_a_restored_host_environment_is_refused(self, env: Environment) -> None:
        """A host grade is `same`: only a driver with isolation restores a copy to grade in."""
        if env.capabilities.isolation != "none":
            pytest.skip("a container restores from a commit")
        with pytest.raises(EnvError, match="host grade is 'same'"):
            await env.restored()

    async def test_stopping_twice_is_safe(self, spec: Callable[..., EnvSpec], driver: str) -> None:
        environment = build_environment(driver, spec())
        await environment.start()
        await environment.stop()
        await environment.stop()

    async def test_a_direct_write_workspace_is_never_removed(self, spec: Callable[..., EnvSpec], driver: str) -> None:
        built = spec(preservation=PreservationMode.DIRECT_WRITE)
        environment = build_environment(driver, built)
        await environment.start()
        await environment.exec(f"echo kept > {environment.workspace_root}/f")
        await environment.stop()
        assert built.workspace.exists()
        assert (built.workspace / "f").read_text(encoding="utf-8").strip() == "kept"

    async def test_the_base_environment_is_frozen_at_start(
        self, spec: Callable[..., EnvSpec], driver: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """R06: nothing a command sees comes from the caller's ``os.environ`` (arch#environment)."""
        environment = build_environment(driver, spec(environ={**os.environ}))
        await environment.start()
        try:
            monkeypatch.setenv("CODER_EVAL_LEAK", "1")
            leak = python_command(environment, "import os; print(os.environ.get('CODER_EVAL_LEAK'))")
            assert (await environment.exec(leak)).stdout.strip() == "None"
        finally:
            await environment.stop()

    async def test_an_explicit_value_wins_over_the_base(self, spec: Callable[..., EnvSpec], driver: str) -> None:
        """Each driver's base is its own — the host's mapping locally, the image's under docker.

        What the protocol promises is not what the base holds but that an explicit overlay beats
        it, so the marker is put into the base by the route each driver actually has: the spec's
        mapping locally, a forwarded passthrough name under docker.
        """
        built = spec(environ={"PATH": os.environ["PATH"], "MARKER": "base"}, env_passthrough_extra=["MARKER"])
        environment = build_environment(driver, built)
        await environment.start()
        try:
            marker = python_command(environment, "import os; print(os.environ['MARKER'])")
            assert (await environment.exec(marker)).stdout.strip() == "base"
            assert (await environment.exec(marker, env={"MARKER": "explicit"})).stdout.strip() == "explicit"
        finally:
            await environment.stop()


def _unique_sleep_seconds() -> int:
    """A duration no other test process is sleeping for, so a count cannot see a stranger.

    The duration is the marker because a shell `exec`s its last simple command: anything put in
    a comment, or in the wrapper's own argv, is gone from the process table by the time the
    count runs.
    """
    return 30_000 + os.getpid() % 10_000


async def _sleepers(env: Environment, seconds: int) -> int:
    """How many of this test's own sleepers the process table still holds.

    One pid per line rather than ``pgrep -c``, which BSD's `pgrep` does not have. Nothing
    matching is exit 1 and no output, which counts as zero.
    """
    result = await env.exec(["pgrep", "-f", f"sleep {seconds}"])
    return len([line for line in result.stdout.split("\n") if line.strip()])


@pytest.mark.docker
class TestTheReadOnlySkillTree:
    """A path docker cannot change is an `EnvError`, never a silent no-op."""

    @pytest.fixture
    async def ro_env(self, spec: Callable[..., EnvSpec]) -> AsyncIterator[Environment]:
        if (why := docker_is_usable()) is not None:
            pytest.skip(why)
        with skill_trees() as trees:
            (trees / "held.txt").write_text("x", encoding="utf-8")
            environment = build_environment("docker", spec(skill_trees=trees))
            await environment.start()
            try:
                yield environment
            finally:
                await environment.stop()

    async def test_removing_a_read_only_file_is_an_env_error(self, ro_env: Environment) -> None:
        with pytest.raises(EnvError, match=f"remove {CONTAINER_SKILLS_DIR}/held.txt"):
            await ro_env.remove(f"{CONTAINER_SKILLS_DIR}/held.txt")
        assert await ro_env.exists(f"{CONTAINER_SKILLS_DIR}/held.txt")

    async def test_an_upload_under_a_read_only_tree_names_the_mkdir(self, ro_env: Environment, tmp_path: Path) -> None:
        local = tmp_path / "x"
        local.write_text("x", encoding="utf-8")
        with pytest.raises(EnvError, match=f"create {CONTAINER_SKILLS_DIR}/new"):
            await ro_env.upload(local, f"{CONTAINER_SKILLS_DIR}/new/x")
