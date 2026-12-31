"""The docker driver's decisions, judged without a daemon.

Everything here is a choice the driver makes — which script it builds, what it does with the
answer — as distinct from what a container then does, which is
`tests/contract/env/test_docker_environment.py`'s subject and needs a daemon to be worth asking.

Recording the `docker` client is what makes the split possible: the driver's whole contact with
the outside world is one call.
"""

from __future__ import annotations

import ast
import asyncio
import base64
import dataclasses
import io
import os
import re
import shlex
import stat
import subprocess
import sys
import tarfile
import threading
import time
from collections.abc import Iterator
from pathlib import Path, PurePosixPath
from typing import Any, Literal

import psutil
import pytest

from coder_eval.env import docker as docker_module
from coder_eval.env import docker_files, docker_image, docker_owner, host
from coder_eval.env.build import WorkspaceBuild
from coder_eval.env.docker import DockerEnvironment
from coder_eval.env.docker_args import (
    GRADER_SH,
    LATE_START_MARK,
    PID_MARK,
    SWEEP_PASSES,
    chown_script,
    extra_mounts,
    sweep_script,
    wrapped,
)
from coder_eval.env.docker_files import capture_tree
from coder_eval.env.docker_image import (
    GRADER_IMAGE,
    GRADER_VOLUME,
    HANDED_OVER_LABEL,
    HANDED_OVER_REPO,
    ensure_grader_volume,
    ensure_handed_over,
    handed_over_tag,
    is_root_user,
)
from coder_eval.env.docker_owner import LIVE_CONTAINERS, UNREMOVED, this_process
from coder_eval.env.docker_proc import (
    DOCKER,
    DOCKER_START_TIMEOUT_SECONDS,
    LATE_START_MARGIN_SECONDS,
    await_exit,
    env_file,
    handshake,
    kill_client,
    read_main_pid,
    require_disk_limit_enforced,
    run_grader,
    run_refusal,
    wrapper_line,
    write_env_file,
)
from coder_eval.env.ignore import WORKSPACE_CAPTURE_IGNORE
from coder_eval.env.protocol import (
    AdapterFiles,
    AdapterRuntime,
    BuildError,
    CommandResult,
    EnvError,
    EnvSpec,
    Process,
)
from coder_eval.harness.registry import harness_home_names
from coder_eval.schema.inputs.container_paths import CONTAINER_GRADER_DIR, CONTAINER_SCRATCH_DIR
from coder_eval.schema.inputs.enums import PreservationMode
from coder_eval.schema.inputs.sandbox import DockerDriverConfig, ResourceLimits, SandboxConfig
from coder_eval.schema.records.common import FailureBoundary
from tests.factories import env_spec
from tests.fakes import OK, FakeDocker
from tests.process import gone


pytestmark = pytest.mark.skipif(os.name == "nt", reason="docker needs a POSIX host (ADR 0010#docker-needs-a-posix)")


IMAGE = "coder-eval-agent:latest"


def _spec(
    tmp_path: Path,
    *,
    limits: ResourceLimits | None = None,
    working_dir: str | None = None,
    user: Literal["root"] | int = DockerDriverConfig().user,
) -> EnvSpec:
    return env_spec(
        tmp_path,
        preservation=PreservationMode.MOVE_ON_WRITE,
        sandbox=SandboxConfig(
            driver="docker",
            docker=DockerDriverConfig(image=IMAGE, working_dir=working_dir, user=user),
            limits=limits or ResourceLimits(),
        ),
        task_id="Suite/Row 1",
    )


def _env(tmp_path: Path, docker: FakeDocker, **kwargs: object) -> DockerEnvironment:
    """An environment whose only contact with the outside world is the recorded client."""
    environment = DockerEnvironment(_spec(tmp_path, **kwargs))  # type: ignore[arg-type]
    environment._docker = docker  # type: ignore[method-assign, assignment]
    return environment


async def _restored(source: DockerEnvironment, docker: FakeDocker) -> DockerEnvironment:
    """``source`` committed as ``sha256:committed`` and restored, with ``docker`` as the new client."""
    source._docker = FakeDocker({"commit": CommandResult(command="d", exit_code=0, stdout="sha256:committed\n")})  # type: ignore[method-assign, assignment]
    restored = await source.restored()
    restored._docker = docker  # type: ignore[method-assign, assignment]
    return restored


DEADLINE = 1700000000
"""A wrapper's late-start deadline in epoch seconds, for a case that does not read the clock."""

WRAPPER_DEADLINE = re.compile(r'\[ "\$\(\S+/date \+%s\)" -lt (\d+) \]')
"""The deadline that a spawned wrapper's guard compares the grader's clock with."""


class TestTheWrapper:
    def test_it_prepends_the_path_and_execs_the_command(self) -> None:
        argv = wrapped(["echo", "hi"], ["/opt/bin"], deadline=DEADLINE)
        assert argv[0] == GRADER_SH
        assert argv[4] == "/opt/bin"
        assert argv[-2:] == ["echo", "hi"]
        assert 'exec "$@"' in argv[2]

    def test_a_shell_string_runs_on_the_grader_shell(self) -> None:
        argv = wrapped("echo hi | tr a b", (), deadline=DEADLINE)
        assert argv[-3:] == [GRADER_SH, "-c", "echo hi | tr a b"]

    def test_the_handshake_is_written_before_the_exec(self) -> None:
        """The pid on stderr is the pid the command will have, because `exec` keeps it."""
        script = wrapped(["true"], (), deadline=DEADLINE)[2]
        assert script.index(PID_MARK) < script.index('exec "$@"')
        assert "/proc/$$/stat" in script


class TestTheSweepScript:
    def test_it_spares_pid_one_the_sleeper_and_itself(self) -> None:
        script = sweep_script(7)
        assert 'spare="1 7 $$"' in script
        assert "kill -9" in script

    def test_an_unknown_sleeper_is_simply_not_spared(self) -> None:
        assert 'spare="1 $$"' in sweep_script(None)

    async def test_it_reports_the_pids_it_killed(self, tmp_path: Path) -> None:
        docker = FakeDocker({"ps -o pid=": CommandResult(command="d", exit_code=0, stdout=" 12 15 \n")})
        environment = _env(tmp_path, docker)
        assert (await environment.sweep()).pids == (12, 15)

    async def test_it_reports_nothing_when_nothing_was_left(self, tmp_path: Path) -> None:
        assert (await _env(tmp_path, FakeDocker()).sweep()).count == 0

    def test_every_sweep_in_the_environment_passes_the_spare(self) -> None:
        """A sweep that leaves the spare out kills the live adapter of the replicate."""
        calls = [
            node
            for node in ast.walk(ast.parse(Path(docker_module.__file__).read_text(encoding="utf-8")))
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "sweep_script"
        ]
        unspared = [
            call.lineno for call in calls if len(call.args) < 2 and "spared" not in {k.arg for k in call.keywords}
        ]
        assert calls
        assert unspared == []

    def test_the_sweep_script_fails_when_ps_fails(self) -> None:
        assert "pids=$(ps -o pid= -A) || exit 1;" in sweep_script(7)

    @staticmethod
    def _run(
        tmp_path: Path, *passes: str, script: str = sweep_script(7), ticks: str = ""
    ) -> subprocess.CompletedProcess[str]:
        """The script under ``/bin/sh``, with ``ps`` listing one line of ``passes`` per call,
        ``kill`` logging its pid and ``cut`` answering ``ticks``: shell functions, because ``kill``
        is a builtin a PATH stub cannot shadow."""
        (tmp_path / "lists").write_text("".join(f"{line}\n" for line in passes), encoding="utf-8")
        (tmp_path / "n").write_text("0", encoding="utf-8")
        stubs = (
            f"D={shlex.quote(str(tmp_path))}; "
            + 'ps() { n=$(cat "$D/n"); echo $((n + 1)) > "$D/n"; sed -n "$((n + 1))p" "$D/lists" | tr " " "\\n"; }; '
            + 'kill() { echo "$2" >> "$D/killed"; }; '
            + f"cut() {{ echo {shlex.quote(ticks)}; }}; "
        )
        return subprocess.run(
            ["/bin/sh", "-c", stubs + script],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )

    def test_a_second_pass_kills_a_process_the_first_one_let_start(self, tmp_path: Path) -> None:
        done = self._run(tmp_path, "1 7 12", "1 7 12 15", "1 7 12 15")
        assert done.returncode == 0, done.stderr
        assert done.stdout.split() == ["12", "15"]

    def test_a_zombie_still_listed_is_not_killed_again(self, tmp_path: Path) -> None:
        done = self._run(tmp_path, "1 12", "1 12", "1 12")
        assert done.returncode == 0, done.stderr
        assert (tmp_path / "killed").read_text(encoding="utf-8").split() == ["12"]

    def test_five_passes_that_each_kill_fail_with_the_last_pids(self, tmp_path: Path) -> None:
        done = self._run(tmp_path, *(f"1 {pid}" for pid in range(20, 26)))
        assert done.returncode == 1
        assert f"still killing after {SWEEP_PASSES} passes: 24" in done.stderr

    def test_a_spared_pid_whose_ticks_match_is_not_killed(self, tmp_path: Path) -> None:
        done = self._run(tmp_path, "1 7 12 30", "1 7 30", script=sweep_script(7, (30, "555")), ticks="555")
        assert done.returncode == 0, done.stderr
        assert done.stdout.split() == ["12"]

    def test_a_spared_pid_whose_ticks_differ_is_killed(self, tmp_path: Path) -> None:
        """A recycled pid has other start ticks, so it inherits nothing from the spare."""
        done = self._run(tmp_path, "1 7 12 30", "1 7", script=sweep_script(7, (30, "555")), ticks="999")
        assert done.returncode == 0, done.stderr
        assert done.stdout.split() == ["12", "30"]

    async def test_the_sweep_spares_the_spared_process_by_its_ticks(self, tmp_path: Path) -> None:
        docker = FakeDocker()
        environment = _env(tmp_path, docker)
        environment.spare(Process(proc=await _bare_proc(), inner_pid=30, start_ticks="555"))
        await environment.sweep()
        assert docker.scripts()[-1].endswith(sweep_script(None, (30, "555")))

    async def test_spare_none_clears_it(self, tmp_path: Path) -> None:
        docker = FakeDocker()
        environment = _env(tmp_path, docker)
        environment.spare(Process(proc=await _bare_proc(), inner_pid=30, start_ticks="555"))
        environment.spare(None)
        await environment.sweep()
        assert docker.scripts()[-1].endswith(sweep_script(None))

    @pytest.mark.parametrize(("inner_pid", "ticks"), [(None, "555"), (30, None)], ids=["no-pid", "no-ticks"])
    async def test_a_process_without_an_identity_is_refused(
        self, tmp_path: Path, inner_pid: int | None, ticks: str | None
    ) -> None:
        """A client that ended before its pid line leaves the ticks unset, and a spare by pid alone
        spares a recycled one."""
        handle = Process(proc=await _bare_proc(), inner_pid=inner_pid, start_ticks=ticks)
        with pytest.raises(EnvError, match="start ticks"):
            _env(tmp_path, FakeDocker()).spare(handle)

    async def test_a_sweep_that_did_not_run_raises(self, tmp_path: Path) -> None:
        docker = FakeDocker({"ps -o pid=": CommandResult(command="d", exit_code=1, stderr="Error: No such container")})
        environment = _env(tmp_path, docker)
        why = "exit 1: Error: No such container"
        with pytest.raises(EnvError, match=f"could not sweep {environment.container}: {why}"):
            await environment.sweep()

    async def test_a_sweep_that_timed_out_raises(self, tmp_path: Path) -> None:
        docker = FakeDocker({"ps -o pid=": CommandResult(command="d", exit_code=None, error="timed out after 60s")})
        with pytest.raises(EnvError, match="timed out after 60s"):
            await _env(tmp_path, docker).sweep()
        assert len(docker.calls) == 2, "a sweep that failed runs once more, and no more"

    async def test_a_timed_out_sweep_runs_once_more(self, tmp_path: Path) -> None:
        docker = FakeDocker([CommandResult(command="d", error="timed out after 180s")])
        assert (await _env(tmp_path, docker).sweep()).count == 0
        assert [call[-1].endswith(sweep_script(None)) for call in docker.calls] == [True, True]
        assert docker.timeouts == [DOCKER_START_TIMEOUT_SECONDS, DOCKER_START_TIMEOUT_SECONDS]


@pytest.fixture
def far_from_utc() -> Iterator[None]:
    """A local zone 14 h east of UTC for one test, so a naive stamp read as local time is 14 h off."""
    if not hasattr(time, "tzset"):
        pytest.skip("time.tzset is POSIX only")
    try:
        with pytest.MonkeyPatch.context() as patch:
            patch.setenv("TZ", "Etc/GMT-14")
            time.tzset()
            assert time.timezone == -14 * 3600
            yield
    finally:
        time.tzset()


class TestTheLateStart:
    """A grader script that starts after its client gave up does nothing (ADR 0010#late-grader-start-does-nothing)."""

    @pytest.mark.usefixtures("far_from_utc")
    async def test_the_deadline_is_the_wait_less_the_margin(self) -> None:
        docker = FakeDocker()
        before = time.time()
        await run_grader(docker, "box", "true", timeout_seconds=60)
        after = time.time()
        [deadline] = re.findall(r'\[ "\$\(date \+%s\)" -lt (\d+) \]', docker.calls[0][-1])
        assert (
            int(before + 60) - LATE_START_MARGIN_SECONDS <= int(deadline) <= int(after + 60) - LATE_START_MARGIN_SECONDS
        )
        assert docker.timeouts == [60]
        assert LATE_START_MARGIN_SECONDS == 2

    async def test_every_grader_call_has_a_guard(self, tmp_path: Path) -> None:
        docker = FakeDocker()
        environment = _env(tmp_path, docker, user=1000)
        await environment.start()
        try:
            await environment.sweep()
            await environment.remove("/work/x")
        finally:
            await environment.stop()
        scripts = [call[-1] for call in docker.calls if call[0] == "exec"]
        assert scripts
        assert [script for script in scripts if LATE_START_MARK not in script] == []

    @pytest.mark.usefixtures("far_from_utc")
    @pytest.mark.parametrize("as_agent", [True, False], ids=["agent", "framework"])
    async def test_the_wrapper_starts_with_a_guard_whose_deadline_is_the_handshake_wait_less_the_margin(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, as_agent: bool
    ) -> None:
        """The argv of a spawn: the guard is the wrapper's first statement, its deadline is the handshake's
        wait less the margin from the spawn's clock, and it comes before the pid line and the ``exec``.
        `test_docker_args.py::TestTheWrapperGuard` runs the guard under `/bin/sh`."""
        before = time.time()
        argv = await _spawned_argv(_env(tmp_path, FakeDocker(), user=1000), monkeypatch, as_agent=as_agent)
        after = time.time()
        script = next(token for token in argv if 'exec "$@"' in token)
        found = WRAPPER_DEADLINE.match(script)
        assert found is not None, f"the wrapper does not start with the guard: {script!r}"
        wait = docker_module.DOCKER_START_TIMEOUT_SECONDS
        low, high = int(before + wait) - LATE_START_MARGIN_SECONDS, int(after + wait) - LATE_START_MARGIN_SECONDS
        assert low <= int(found.group(1)) <= high
        assert script.index(LATE_START_MARK) < script.index(PID_MARK) < script.index('exec "$@"')

    async def test_a_handshake_that_reads_the_late_start_mark_kills_the_client_and_says_so(
        self, tmp_path: Path
    ) -> None:
        """The command never ran, so the handshake must not take the exit 124 for the command's own."""
        handle = await _handle(LATE_START_MARK, stays_alive=True)
        with pytest.raises(EnvError, match="started after its handshake deadline"):
            await _env(tmp_path, FakeDocker())._handshake(handle, ["claude"])
        assert handle.returncode is not None


class TestTheMainPid:
    async def test_one_child_of_pid_one_is_the_sleeper(self) -> None:
        docker = FakeDocker({"children": CommandResult(command="d", exit_code=0, stdout="8\n")})
        assert await read_main_pid(docker) == 8

    @pytest.mark.parametrize("stdout", ["", "8 9 10\n"], ids=["none", "several"])
    async def test_anything_else_is_unknown_rather_than_guessed(self, stdout: str) -> None:
        """Right after `docker run --init` it is exactly one; if it is not, the read is not sound."""
        docker = FakeDocker({"children": CommandResult(command="d", exit_code=0, stdout=stdout)})
        assert await read_main_pid(docker) is None


STORAGE_OPT_REFUSED = (
    "docker: Error response from daemon: "
    + "--storage-opt is supported only for overlay over xfs with 'pquota' mount option"
)
"""What the daemon of a GitHub-hosted Ubuntu runner answers a `docker run --storage-opt size=`."""


class TestTheDiskLimit:
    async def test_no_limit_asks_nothing(self) -> None:
        docker = FakeDocker()
        await require_disk_limit_enforced(docker, None)
        assert docker.calls == []

    async def test_a_filesystem_within_the_limit_passes(self) -> None:
        docker = FakeDocker({"df": CommandResult(command="d", exit_code=0, stdout="60\n")})
        await require_disk_limit_enforced(docker, 64)

    async def test_a_limit_the_daemon_ignored_is_refused(self) -> None:
        """Docker Desktop accepts `--storage-opt` and applies nothing, so only `df` can tell."""
        docker = FakeDocker({"df": CommandResult(command="d", exit_code=0, stdout="1048576\n")})
        with pytest.raises(BuildError, match="max_disk_mb=64 is not enforced"):
            await require_disk_limit_enforced(docker, 64)

    @pytest.mark.parametrize(
        "answer",
        [
            CommandResult(command="d", exit_code=1, stderr="no df"),
            CommandResult(command="d", exit_code=0, stdout="abc\n"),
            CommandResult(command="d", error="timed out after 30s"),
        ],
        ids=["df-failed", "not-a-number", "timed-out"],
    )
    async def test_a_size_the_probe_cannot_read_is_refused(self, answer: CommandResult) -> None:
        """Enforced or refused, never ignored: an unreadable size cannot prove the limit holds."""
        with pytest.raises(BuildError, match="max_disk_mb=64 could not be verified"):
            await require_disk_limit_enforced(FakeDocker({"df": answer}), 64)

    async def test_a_filesystem_at_the_limit_passes(self) -> None:
        await require_disk_limit_enforced(
            FakeDocker({"df": CommandResult(command="d", exit_code=0, stdout="64\n")}), 64
        )

    def test_a_run_the_daemon_refused_for_the_limit_names_the_limit(self) -> None:
        """A Linux daemon on overlay2 over ext4 refuses `--storage-opt` at `docker run`."""
        started = CommandResult(command="d", exit_code=125, stderr=STORAGE_OPT_REFUSED)
        refusal = str(run_refusal("c1", started, 64))
        assert refusal.startswith("max_disk_mb=64 is not enforced by this docker daemon (it refused --storage-opt")
        assert "pquota" in refusal

    @pytest.mark.parametrize(
        ("stderr", "limit"), [("no space left on device", 64), (STORAGE_OPT_REFUSED, None)], ids=["other", "no-limit"]
    )
    def test_any_other_failed_run_is_named_as_the_run(self, stderr: str, limit: int | None) -> None:
        started = CommandResult(command="d", exit_code=125, stderr=stderr)
        assert str(run_refusal("c1", started, limit)).startswith("docker run failed for c1: exit 125: ")


class TestTheGraderVolume:
    async def test_a_populated_volume_is_reused(self) -> None:
        docker = FakeDocker()
        assert await ensure_grader_volume(docker) == GRADER_VOLUME
        assert not any("create" in call for call in docker.calls)

    async def test_an_absent_volume_is_created_and_populated_at_its_runtime_path(self) -> None:
        """The applet links are absolute, so populating it anywhere else leaves 400 dangling."""
        answers = {"inspect": CommandResult(command="d", exit_code=1, stderr="no such volume")}
        docker = FakeDocker(answers)
        with pytest.raises(BuildError, match="has no"):
            await ensure_grader_volume(docker)
        populate = next(call for call in docker.calls if "run" in call)
        assert f"{GRADER_VOLUME}:{CONTAINER_GRADER_DIR}" in populate
        assert GRADER_IMAGE in populate
        assert populate[-5:-1] == ("flock", CONTAINER_GRADER_DIR, "sh", "-c"), "one populate at a time"

    async def test_a_populate_that_failed_names_the_volume(self) -> None:
        class Failing(FakeDocker):
            async def __call__(self, *args: str, **kwargs: object) -> CommandResult:
                self.calls.append(args)
                if "inspect" in args:
                    return CommandResult(command="d", exit_code=1)
                return CommandResult(command="d", exit_code=1, stderr="no space left")

        with pytest.raises(BuildError, match="could not populate"):
            await ensure_grader_volume(Failing())

    async def test_a_populate_that_timed_out_names_the_timeout(self) -> None:
        class TimingOut(FakeDocker):
            async def __call__(self, *args: str, **kwargs: object) -> CommandResult:
                if "inspect" in args:
                    return CommandResult(command="d", exit_code=1)
                return CommandResult(command="d", error="timed out after 300s")

        with pytest.raises(BuildError, match=r"could not populate .*: timed out after 300s"):
            await ensure_grader_volume(TimingOut())

    @staticmethod
    async def _populate_script() -> str:
        docker = FakeDocker({"inspect": CommandResult(command="d", exit_code=1, stderr="no such volume")})
        with pytest.raises(BuildError, match="has no"):
            await ensure_grader_volume(docker)
        return next(call for call in docker.calls if "run" in call)[-1]

    async def test_the_populate_never_writes_over_the_live_binary(self) -> None:
        """A container that runs the grader's busybox meanwhile keeps its inode: `mv` is a rename.

        Busybox `cp` onto the live file unlinks and recreates it, and other containers' grader
        execs then fail with "Text file busy" or "not found" (arch#docker).
        """
        script = await self._populate_script()
        staged = re.fullmatch(
            rf".* \|\| {{ cp /bin/busybox ({CONTAINER_GRADER_DIR}/\.busybox\.[0-9a-f]{{32}}) "
            rf"&& mv -f \1 {CONTAINER_GRADER_DIR}/busybox "
            r"&& for tool in .*; }",
            script,
        )
        assert staged is not None, script

    async def test_two_populates_use_different_temporary_names(self) -> None:
        """Two hosts populating one volume at once must not share a staged file."""
        assert await self._populate_script() != await self._populate_script()


class TestTheHostSideFiles:
    def test_an_overlay_becomes_a_file_of_lines(self, tmp_path: Path) -> None:
        path = write_env_file({"A": "1", "B": "two"}, tmp_path)
        assert path.read_text(encoding="utf-8") == "A=1\nB=two\n"

    def test_a_newline_in_a_value_is_refused_and_leaves_no_file(self, tmp_path: Path) -> None:
        """`--env-file` has no escaping, so the value would silently become two variables.

        An `EnvError`, not a `ValueError`: it is a limit of how the driver carries an overlay,
        not a caller passing something the API forbids — so `exec` reports it as a failed command
        unless the caller asks for the raise (arch#environment's "a command always has a result").
        """
        with pytest.raises(EnvError, match="newline in the value of A"):
            write_env_file({"A": "one\ntwo"}, tmp_path)
        assert list(tmp_path.iterdir()) == []

    def test_an_empty_overlay_is_no_flag_at_all(self, tmp_path: Path) -> None:
        with env_file({}, tmp_path, keep=False) as flags:
            assert flags == []
        assert list(tmp_path.iterdir()) == []

    def test_a_file_is_removed_when_it_is_not_held(self, tmp_path: Path) -> None:
        with env_file({"A": "1"}, tmp_path, keep=False) as flags:
            assert Path(flags[1]).exists()
        assert list(tmp_path.iterdir()) == []

    def test_a_held_file_outlives_the_block(self, tmp_path: Path) -> None:
        """A streamed command's handle outlives it, and `docker exec` reads the file as it starts."""
        with env_file({"A": "1"}, tmp_path, keep=True) as flags:
            held = Path(flags[1])
        assert held.exists()


def _member(
    name: str, kind: bytes = tarfile.REGTYPE, *, data: bytes = b"x", link: str = "", mode: int = 0o644
) -> tuple[tarfile.TarInfo, bytes | None]:
    member = tarfile.TarInfo(name)
    member.type, member.linkname, member.mode = kind, link, mode
    if kind == tarfile.REGTYPE:
        member.size = len(data)
        return member, data
    return member, None


def _archive(*members: tuple[tarfile.TarInfo, bytes | None]) -> bytes:
    """A tar stream as `docker cp <c>:<dir>/. -` writes one: every name under ``./``."""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as archive:
        for member, data in members:
            archive.addfile(member, io.BytesIO(data) if data is not None else None)
    return buffer.getvalue()


def _extracted(tmp_path: Path, *members: tuple[tarfile.TarInfo, bytes | None]) -> Path:
    local = tmp_path / "captured"
    local.mkdir()
    docker_files._extract(io.BytesIO(_archive(*members)), local, frozenset(WORKSPACE_CAPTURE_IGNORE))
    return local


def _written(local: Path) -> set[str]:
    return {path.relative_to(local).as_posix() for path in local.rglob("*")}


class TestTheCaptureFilter:
    """arch#docker: the capture writes nothing the filter drops, on success or on failure."""

    def test_a_denylisted_name_is_never_extracted(self, tmp_path: Path) -> None:
        local = _extracted(
            tmp_path,
            _member("./.netrc"),
            _member("./.ssh", tarfile.DIRTYPE, mode=0o700),
            _member("./.ssh/id_rsa"),
            _member("./deep", tarfile.DIRTYPE, mode=0o755),
            _member("./deep/.config/gh/hosts.yml"),
            _member("./app.py", data=b"keep"),
        )
        assert _written(local) == {"app.py", "deep"}

    def test_a_file_named_like_a_dependency_tree_is_kept_and_the_tree_is_not(self, tmp_path: Path) -> None:
        """The prune keeps such a file as the agent's work; a credential file of any name stays dropped."""
        local = _extracted(
            tmp_path,
            _member("./node_modules", data=b"a file"),
            _member("./src", tarfile.DIRTYPE, mode=0o755),
            _member("./src/node_modules", tarfile.DIRTYPE, mode=0o755),
            _member("./src/node_modules/x.js"),
            _member("./src/.venv", data=b"also a file"),
            _member("./.netrc"),
        )
        assert _written(local) == {"node_modules", "src", "src/.venv"}

    def test_a_hard_link_to_a_denylisted_file_is_not_extracted(self, tmp_path: Path) -> None:
        local = _extracted(
            tmp_path,
            _member("./.netrc"),
            _member("./src", tarfile.DIRTYPE, mode=0o755),
            _member("./src/notes.txt", tarfile.LNKTYPE, link="./.netrc"),
            _member("./src/after.txt"),
        )
        assert _written(local) == {"src", "src/after.txt"}, "a member after the dropped link still lands"

    def test_a_hard_link_to_a_skipped_special_file_is_not_extracted(self, tmp_path: Path) -> None:
        """`mkfifo p && ln p q`: the link has nothing to point at, and the rest still lands."""
        local = _extracted(
            tmp_path, _member("./p", tarfile.FIFOTYPE), _member("./q", tarfile.LNKTYPE, link="./p"), _member("./app.py")
        )
        assert _written(local) == {"app.py"}

    def test_a_special_file_is_skipped(self, tmp_path: Path) -> None:
        local = _extracted(
            tmp_path, _member("./fifo", tarfile.FIFOTYPE), _member("./tty", tarfile.CHRTYPE), _member("./app.py")
        )
        assert _written(local) == {"app.py"}

    def test_a_mode_000_directory_is_extracted_with_its_files(self, tmp_path: Path) -> None:
        local = _extracted(
            tmp_path, _member("./locked", tarfile.DIRTYPE, mode=0o000), _member("./locked/data.txt", data=b"d")
        )
        assert (local / "locked" / "data.txt").read_bytes() == b"d"
        assert stat.S_IMODE((local / "locked").stat().st_mode) & stat.S_IRWXU == stat.S_IRWXU

    def test_links_keep_their_form(self, tmp_path: Path) -> None:
        local = _extracted(
            tmp_path,
            _member("./dangling", tarfile.SYMTYPE, link="gone.txt"),
            _member("./absolute", tarfile.SYMTYPE, link="/etc/hostname"),
        )
        assert (local / "dangling").readlink() == Path("gone.txt")
        assert (local / "absolute").readlink() == Path("/etc/hostname")

    @pytest.mark.parametrize("link", ["/etc/hostname", "../outside.txt"])
    def test_a_hard_link_out_of_the_tree_is_refused(self, tmp_path: Path, link: str) -> None:
        (tmp_path / "outside.txt").write_text("host", encoding="utf-8")
        with pytest.raises(tarfile.LinkOutsideDestinationError):
            _extracted(tmp_path, _member("./h", tarfile.LNKTYPE, link=link))
        assert not (tmp_path / "captured" / "h").exists()

    def test_a_root_host_keeps_the_files_as_its_own(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """`docker cp` writes as the invoking user; a root host must not take the archive's owners."""
        chowned: list[str] = []
        monkeypatch.setattr(os, "geteuid", lambda: 0)
        monkeypatch.setattr(os, "chown", lambda path, *_: chowned.append(str(path)))
        monkeypatch.setattr(os, "lchown", lambda path, *_: chowned.append(str(path)), raising=False)
        _extracted(tmp_path, _member("./app.py"), _member("./link", tarfile.SYMTYPE, link="app.py"))
        assert chowned == []

    def test_a_member_that_escapes_is_refused(self, tmp_path: Path) -> None:
        with pytest.raises(tarfile.FilterError):
            _extracted(tmp_path, _member("../evil"))
        assert not (tmp_path / "evil").exists()


CLIENT_START_SECONDS = 3.0
"""The capture timeout in the client tests: room for a fake client on a busy host to write its pid."""


@pytest.mark.skipif(os.name == "nt", reason="a POSIX script stands in for the docker client")
class TestTheCaptureClient:
    """`capture_tree` over a fake `docker cp`: its errors, its timeout and its cancel."""

    @staticmethod
    def _client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, body: str) -> Path:
        pid_file = tmp_path / "client.pid"
        script = tmp_path / "docker"
        written = f"with open({str(pid_file)!r} + '.part', 'w') as f: f.write(str(os.getpid()))"
        script.write_text(
            f"#!{sys.executable}\nimport os, sys, time\n{written}\n"
            f"os.replace({str(pid_file)!r} + '.part', {str(pid_file)!r})\n{body}\n",
            encoding="utf-8",
        )
        script.chmod(0o755)
        monkeypatch.setattr(docker_files, "DOCKER", str(script))
        return pid_file

    @staticmethod
    def _thread_ends(monkeypatch: pytest.MonkeyPatch) -> threading.Event:
        ended = threading.Event()
        real = docker_files._extract

        def watched(stream: io.RawIOBase, local: Path, ignore: frozenset[str]) -> None:
            try:
                real(stream, local, ignore)
            finally:
                ended.set()

        monkeypatch.setattr(docker_files, "_extract", watched)
        return ended

    async def _capture(
        self, tmp_path: Path, *, timeout_seconds: float = 30, extra_ignore: frozenset[str] = frozenset()
    ) -> Path:
        local = tmp_path / "captured"
        await capture_tree(
            "c",
            "/app",
            local,
            env={"PATH": os.environ["PATH"]},
            timeout_seconds=timeout_seconds,
            extra_ignore=extra_ignore,
        )
        return local

    def _serve(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """A client that writes a tree holding two harness HOME folders and the agent's own file."""
        archive = tmp_path / "archive.tar"
        archive.write_bytes(
            _archive(
                _member("./.codex", tarfile.DIRTYPE, mode=0o700),
                _member("./.codex/auth.json", data=b"codex login"),
                _member("./.claude", tarfile.DIRTYPE, mode=0o700),
                _member("./.claude/.credentials.json", data=b"claude login"),
                _member("./.claude.json", data=b"claude state"),
                _member("./src", tarfile.DIRTYPE, mode=0o755),
                _member("./src/main.py", data=b"keep"),
            )
        )
        self._client(tmp_path, monkeypatch, f"sys.stdout.buffer.write(open({str(archive)!r}, 'rb').read())")

    async def test_a_folder_the_contracts_name_is_never_extracted(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._serve(tmp_path, monkeypatch)
        local = await self._capture(tmp_path, extra_ignore=frozenset({".codex"}))
        assert ".codex" not in _written(local)
        assert ".codex/auth.json" not in _written(local)
        assert "src/main.py" in _written(local)

    async def test_the_base_set_names_no_harness_folder(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """With no contract names a harness folder is captured: only `EnvSpec.capture_ignore` drops one."""
        self._serve(tmp_path, monkeypatch)
        local = await self._capture(tmp_path)
        assert {".codex/auth.json", ".claude/.credentials.json", ".claude.json", "src/main.py"} <= _written(local)

    async def test_no_registered_harnesss_home_state_is_extracted(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """What `env_spec` hands every capture: Claude's `.claude.json` beside its `.claude`, and Codex's `.codex`."""
        self._serve(tmp_path, monkeypatch)
        local = await self._capture(tmp_path, extra_ignore=harness_home_names())
        assert _written(local) == {"src", "src/main.py"}

    async def test_only_what_the_filter_keeps_lands(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        archive = tmp_path / "archive.tar"
        archive.write_bytes(_archive(_member("./app.py", data=b"keep"), _member("./.netrc")))
        self._client(tmp_path, monkeypatch, f"sys.stdout.buffer.write(open({str(archive)!r}, 'rb').read())")
        assert _written(await self._capture(tmp_path)) == {"app.py"}

    async def test_a_client_that_fails_names_its_error(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self._client(tmp_path, monkeypatch, "sys.stderr.write('Error: No such container: c'); sys.exit(1)")
        with pytest.raises(EnvError, match="could not capture c:/app: Error: No such container: c"):
            await self._capture(tmp_path)

    async def test_a_capture_that_times_out_kills_its_client(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        pid_file = self._client(tmp_path, monkeypatch, "time.sleep(30)")
        ended = self._thread_ends(monkeypatch)
        with pytest.raises(EnvError, match=re.escape(f"timed out after {CLIENT_START_SECONDS}s")):
            await asyncio.wait_for(self._capture(tmp_path, timeout_seconds=CLIENT_START_SECONDS), 10)
        assert not psutil.pid_exists(int(pid_file.read_text(encoding="utf-8")))
        assert ended.is_set()

    async def test_a_timeout_kills_a_child_that_holds_the_pipe(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        child_file = tmp_path / "child.pid"
        body = (
            "import subprocess; child = subprocess.Popen(['sleep', '30'])\n"
            f"open({str(child_file)!r}, 'w').write(str(child.pid)); child.wait()"
        )
        self._client(tmp_path, monkeypatch, body)
        ended = self._thread_ends(monkeypatch)
        with pytest.raises(EnvError, match=re.escape(f"timed out after {CLIENT_START_SECONDS}s")):
            await asyncio.wait_for(self._capture(tmp_path, timeout_seconds=CLIENT_START_SECONDS), 10)
        assert ended.is_set()
        child = int(child_file.read_text(encoding="utf-8"))
        for _ in range(50):
            if gone(child):
                break
            await asyncio.sleep(0.1)
        assert gone(child)

    async def test_a_cancelled_capture_kills_its_client(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        pid_file = self._client(tmp_path, monkeypatch, "time.sleep(30)")
        ended = self._thread_ends(monkeypatch)
        capture = asyncio.create_task(self._capture(tmp_path))
        for _ in range(200):
            if pid_file.exists():
                break
            await asyncio.sleep(0.05)
        capture.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(capture, 10)
        assert not psutil.pid_exists(int(pid_file.read_text(encoding="utf-8")))
        assert ended.is_set()


class TestTheHandshakeLine:
    async def test_a_line_is_read_and_stripped(self) -> None:
        handle = await _handle(f"{PID_MARK} 12 999")
        assert await wrapper_line(handle, 5) == (f"{PID_MARK} 12 999", None)

    async def test_a_silent_stream_times_out_rather_than_waiting(self) -> None:
        handle = await _handle("", sleep=2)
        assert await wrapper_line(handle, 0.2) == (None, None)

    async def test_other_lines_are_skipped_and_the_first_is_kept(self) -> None:
        handle = await _handle(f"a\n\nb\n{PID_MARK} x\n{PID_MARK} 12 999")
        assert await wrapper_line(handle, 5) == (f"{PID_MARK} 12 999", "a")

    async def test_eof_is_an_empty_line(self) -> None:
        handle = await _handle("a")
        assert await wrapper_line(handle, 5) == ("", "a")


async def _handle(text: str, *, sleep: float = 0, stays_alive: bool = False) -> Process:
    """A process standing in for `docker exec`.

    ``text`` can hold more than one line. ``stays_alive`` writes ``text``, closes stderr and keeps
    running -- with no text, the wrapper-swallowed-stderr case, where the driver is left holding a
    live command it has no pid for. Without it the process has exited by the time the driver looks,
    which is a different case with a different answer.
    """
    emit = f"printf '%s\\n' {shlex.quote(text)} >&2" if text else "true"
    script = f"sleep {sleep}; {emit}" if sleep else emit
    if stays_alive:
        script = f"{emit}; exec 2>&-; sleep 30"
    proc = await asyncio.create_subprocess_shell(
        script,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    return Process(proc=proc)


class TestTheEnvironmentsOwnShape:
    def test_the_container_name_is_docker_safe_and_unique(self, tmp_path: Path) -> None:
        first = DockerEnvironment(_spec(tmp_path))
        second = DockerEnvironment(_spec(tmp_path))
        assert first.container.startswith("coder-eval-suite_row_1-")
        assert first.container != second.container

    def test_it_reports_a_container_with_a_grader_layer(self, tmp_path: Path) -> None:
        capabilities = DockerEnvironment(_spec(tmp_path)).capabilities
        assert capabilities.isolation == "container"
        assert capabilities.user == str(DockerDriverConfig().user)
        assert capabilities.grader_layer

    def test_it_reports_the_configured_uid(self, tmp_path: Path) -> None:
        assert DockerEnvironment(_spec(tmp_path, user=1000)).capabilities.user == "1000"

    def test_the_roots_are_the_container_paths(self, tmp_path: Path) -> None:
        environment = DockerEnvironment(_spec(tmp_path))
        assert str(environment.workspace_root) == "/work"
        assert str(environment.scratch_root) == CONTAINER_SCRATCH_DIR

    def test_the_host_workspace_is_the_bind_mount_source(self, tmp_path: Path) -> None:
        spec = _spec(tmp_path)
        assert DockerEnvironment(spec).host_workspace == spec.workspace

    async def test_a_restored_environment_runs_the_committed_image(self, tmp_path: Path) -> None:
        restored = await _restored(DockerEnvironment(_spec(tmp_path)), FakeDocker())
        assert restored._pinned_image == "sha256:committed"

    def test_an_adapter_runs_on_the_kit_from_the_read_only_mounts(self, tmp_path: Path) -> None:
        adapter = AdapterFiles(package_dir=tmp_path / "pkg", module_file=tmp_path / "adapter.py")
        runtime = DockerEnvironment(dataclasses.replace(_spec(tmp_path), adapter=adapter)).adapter_runtime
        assert runtime == AdapterRuntime(
            python="/opt/coder-eval/python/bin/python3",
            site_packages="/opt/coder-eval/site-packages",
            launcher="/opt/coder-eval/adapter/coder_eval_adapter/run.py",
            module="/opt/coder-eval/adapter/adapter.py",
        )

    def test_no_adapter_files_is_no_adapter_runtime(self, tmp_path: Path) -> None:
        with pytest.raises(EnvError, match="no adapter files"):
            _ = DockerEnvironment(_spec(tmp_path)).adapter_runtime


class TestTheClientEnvironment:
    """What the `docker` CLI itself sees: its own configuration, never the task's credentials."""

    @staticmethod
    def _client(tmp_path: Path, environ: dict[str, str]) -> dict[str, str]:
        spec = dataclasses.replace(_spec(tmp_path), environ=environ)
        return DockerEnvironment(spec)._client_env()

    def test_the_client_keeps_its_builder_selection(self, tmp_path: Path) -> None:
        client = self._client(tmp_path, {"BUILDX_BUILDER": "remote", "BUILDX_CONFIG": "/cfg", "PATH": "/bin"})
        assert client["BUILDX_BUILDER"] == "remote"
        assert client["BUILDX_CONFIG"] == "/cfg"

    def test_the_client_never_holds_a_task_credential(self, tmp_path: Path) -> None:
        environ = {
            "PATH": "/bin",
            "PATHEXT": ".EXE",
            "HOME": "/home/me",
            "HOMEDRIVE": "C:",
            "HOMEPATH": "\\Users\\me",
            "HOMEBREW_GITHUB_API_TOKEN": "ghp-not-real",
            "PATH_SECRET": "not-real",
            "DOCKER_HOST": "unix:///var/run/docker.sock",
            "BUILDX_BUILDER": "remote",
            "ANTHROPIC_API_KEY": "sk-ant-not-real",
            "NPM_TOKEN": "npm-not-real",
            "SSH_AUTH_SOCK": "/private/agent.sock",
        }
        client = self._client(tmp_path, environ)
        assert client.keys() == {"PATH", "PATHEXT", "HOME", "HOMEDRIVE", "HOMEPATH", "DOCKER_HOST", "BUILDX_BUILDER"}

    def test_the_run_client_holds_a_forwarded_plain_value_and_no_credential(self, tmp_path: Path) -> None:
        """`docker run` sets no credential-named variable, so its client needs no such value (ADR 0009)."""
        environ = {"PATH": "/bin", "API_BACKEND": "anthropic", "ANTHROPIC_API_KEY": "sk-ant-not-real"}
        environment = DockerEnvironment(dataclasses.replace(_spec(tmp_path), environ=environ))
        assert environment._run_env() == {"PATH": "/bin", "API_BACKEND": "anthropic"}


async def _env_file_lines(
    environment: DockerEnvironment, monkeypatch: pytest.MonkeyPatch, *, env: dict[str, str] | None = None
) -> list[str]:
    """The lines of the env-file `exec_stream` hands the client, read at spawn, where it is refused."""
    seen: list[str] = []

    async def refuse(argv: list[str], **_: object) -> None:
        if "--env-file" in argv:
            text = await asyncio.to_thread(Path(argv[argv.index("--env-file") + 1]).read_text, encoding="utf-8")
            seen.extend(text.splitlines())
        raise EnvError("recorded, not spawned")

    monkeypatch.setattr("coder_eval.env.docker.spawn", refuse)
    try:
        with pytest.raises(EnvError, match="recorded"):
            await environment.exec_stream(["true"], env=env)
    finally:
        await environment.stop()
    return seen


class TestTheTaskSecrets:
    """Each exec gets the task secrets through its 0600 env-file (ADR 0009#no-credential-value-reaches)."""

    SECRET = "uipath-not-real-0005"  # noqa: S105 — the fake value the env-file must carry

    def _with_secrets(self, tmp_path: Path) -> DockerEnvironment:
        environment = DockerEnvironment(
            dataclasses.replace(_spec(tmp_path), secrets={"UIPATH_ACCESS_TOKEN": self.SECRET})
        )
        environment._docker = FakeDocker()  # type: ignore[method-assign, assignment]
        return environment

    async def test_an_exec_with_no_overlay_gets_the_secrets(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        lines = await _env_file_lines(self._with_secrets(tmp_path), monkeypatch)
        assert lines == [f"UIPATH_ACCESS_TOKEN={self.SECRET}"]

    async def test_the_overlay_joins_the_secrets_and_wins_on_a_shared_name(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        overlay = {"UIPATH_ACCESS_TOKEN": "", "PLAIN": "1"}
        lines = await _env_file_lines(self._with_secrets(tmp_path), monkeypatch, env=overlay)
        assert sorted(lines) == ["PLAIN=1", "UIPATH_ACCESS_TOKEN="]

    async def test_no_secret_and_no_overlay_is_no_env_file(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        argv = await _spawned_argv(_env(tmp_path, FakeDocker()), monkeypatch, as_agent=False)
        assert "--env-file" not in argv

    async def test_a_path_in_the_overlay_is_still_refused(self, tmp_path: Path) -> None:
        with pytest.raises(ValueError, match="PATH in an environment overlay"):
            await self._with_secrets(tmp_path).exec_stream(["true"], env={"PATH": "/evil"})

    def test_the_repr_masks_every_secret(self, tmp_path: Path) -> None:
        spec = dataclasses.replace(_spec(tmp_path), secrets={"UIPATH_ACCESS_TOKEN": self.SECRET})
        assert self.SECRET not in repr(spec)
        assert "UIPATH_ACCESS_TOKEN" in repr(spec)


class TestHealth:
    async def test_it_asks_docker_inspect_whether_the_container_runs(self, tmp_path: Path) -> None:
        docker = FakeDocker({"inspect": CommandResult(command="d", exit_code=0, stdout="true\n")})
        environment = _env(tmp_path, docker)
        assert await environment.healthy()
        assert docker.calls == [("inspect", "-f", "{{.State.Running}}", environment.container)]

    @pytest.mark.parametrize(
        "answer",
        [
            CommandResult(command="d", exit_code=0, stdout="false\n"),
            CommandResult(command="d", exit_code=1, stderr="Error: No such object"),
        ],
        ids=["stopped", "removed"],
    )
    async def test_a_container_that_is_not_running_is_not_healthy(self, tmp_path: Path, answer: CommandResult) -> None:
        assert await _env(tmp_path, FakeDocker({"inspect": answer})).healthy() is False

    async def test_a_client_that_did_not_answer_says_nothing(self, tmp_path: Path) -> None:
        answer = CommandResult(command="d", error="timed out after 10s")
        assert await _env(tmp_path, FakeDocker({"inspect": answer})).healthy() is None


class TestTheReaders:
    async def test_read_asks_the_grader_layer_for_the_bytes(self, tmp_path: Path) -> None:
        """Through `base64` on the grader layer: the client's stdout is text, so `cat` of a
        non-UTF-8 file came back as U+FFFD and re-encoded to bytes the file never held."""
        encoded = base64.b64encode(b"hello").decode()
        docker = FakeDocker({"base64 ": CommandResult(command="d", exit_code=0, stdout=encoded)})
        assert await _env(tmp_path, docker).read("/work/a.txt") == b"hello"
        assert any("base64" in call[-1] for call in docker.calls if GRADER_SH in call)

    async def test_read_carries_bytes_no_text_round_trip_survives(self, tmp_path: Path) -> None:
        raw = bytes([0x00, 0xFF, 0xFE, 0x89, 0x50])
        docker = FakeDocker({"base64 ": CommandResult(command="d", exit_code=0, stdout=base64.b64encode(raw).decode())})
        assert await _env(tmp_path, docker).read("/work/a.bin") == raw

    async def test_a_reply_that_is_not_base64_names_the_path(self, tmp_path: Path) -> None:
        docker = FakeDocker({"base64 ": CommandResult(command="d", exit_code=0, stdout="!!not base64!!")})
        with pytest.raises(EnvError, match=re.escape("/work/a.txt")):
            await _env(tmp_path, docker).read("/work/a.txt")

    async def test_a_read_is_one_docker_exec(self, tmp_path: Path) -> None:
        docker = FakeDocker(
            {"base64 ": CommandResult(command="d", exit_code=0, stdout=base64.b64encode(b"x").decode())}
        )
        await _env(tmp_path, docker).read("/work/a.txt")
        assert len(docker.scripts()) == 1

    async def test_a_read_that_base64_fails_is_an_env_error(self, tmp_path: Path) -> None:
        docker = FakeDocker({"; base64 ": CommandResult(command="d", exit_code=1)})
        with pytest.raises(EnvError, match=re.escape("/work/a.txt")):
            await _env(tmp_path, docker).read("/work/a.txt")

    async def test_reading_a_directory_says_so(self, tmp_path: Path) -> None:
        docker = FakeDocker({"-d ": CommandResult(command="d", exit_code=3)})
        with pytest.raises(IsADirectoryError):
            await _env(tmp_path, docker).read("/work/d")

    async def test_reading_what_is_not_there_says_so(self, tmp_path: Path) -> None:
        docker = FakeDocker({"-d ": CommandResult(command="d", exit_code=4)})
        with pytest.raises(FileNotFoundError):
            await _env(tmp_path, docker).read("/work/nope")

    async def test_walk_is_relative_and_sorted(self, tmp_path: Path) -> None:
        listing = "/work/z.py\0/work/a/b.py\0/elsewhere/x\0"
        docker = FakeDocker({"find ": CommandResult(command="d", exit_code=0, stdout=listing)})
        assert await _env(tmp_path, docker).walk("/work") == ["a/b.py", "z.py"]

    async def test_a_newline_in_a_filename_is_one_path_not_two(self, tmp_path: Path) -> None:
        """`-print0`: NUL is the only separator a filename cannot contain, and an agent picks names."""
        docker = FakeDocker({"find ": CommandResult(command="d", exit_code=0, stdout="/work/a\netc/passwd\0")})
        assert await _env(tmp_path, docker).walk("/work") == ["a\netc/passwd"]
        assert "-print0" in docker.scripts()[-1]

    async def test_realpath_raises_when_nothing_resolved(self, tmp_path: Path) -> None:
        docker = FakeDocker({"readlink": CommandResult(command="d", exit_code=1)})
        with pytest.raises(FileNotFoundError, match="/work/a"):
            await _env(tmp_path, docker).realpath("/work/a")

    async def test_exists_is_the_shells_own_test(self, tmp_path: Path) -> None:
        assert await _env(tmp_path, FakeDocker()).exists("/work/a")

    async def test_diff_is_none_when_the_daemon_will_not_say(self, tmp_path: Path) -> None:
        docker = FakeDocker({"diff": CommandResult(command="d", exit_code=1)})
        assert await _env(tmp_path, docker).diff() is None

    async def test_diff_masks_the_mounts_parsed_at_start_after_a_source_vanished(self, tmp_path: Path) -> None:
        """The mounts are checked once, at `start()`: a source gone during the run still masks its destination."""
        source = tmp_path / "data"
        source.mkdir()
        output = "A /data/x\nA /usr/local/bin/x\n"
        environment = _env(tmp_path, FakeDocker({"diff": CommandResult(command="d", exit_code=0, stdout=output)}))
        docker = environment.spec.sandbox.docker.model_copy(update={"extra_mounts": [f"{source}:/data"]})
        spec = dataclasses.replace(
            environment.spec, sandbox=environment.spec.sandbox.model_copy(update={"docker": docker})
        )
        environment._extra_mounts = extra_mounts(spec)
        source.rmdir()
        assert await environment.diff() == ["/usr/local/bin/x"]

    async def test_diff_masks_the_frameworks_own_paths(self, tmp_path: Path) -> None:
        output = "A /work\nA /work/app.py\nA /usr/local/bin/x\n"
        docker = FakeDocker({"diff": CommandResult(command="d", exit_code=0, stdout=output)})
        assert await _env(tmp_path, docker).diff() == ["/usr/local/bin/x"]

    async def test_a_restored_environment_carries_the_committed_id(self, tmp_path: Path) -> None:
        docker = FakeDocker({"commit": CommandResult(command="d", exit_code=0, stdout="sha256:abc\n")})
        assert (await _env(tmp_path, docker).restored())._committed_image == "sha256:abc"

    async def test_a_restored_environment_keeps_the_source_clock(self, tmp_path: Path) -> None:
        docker = FakeDocker({"commit": CommandResult(command="d", exit_code=0, stdout="sha256:abc\n")})
        source = _env(tmp_path, docker)
        assert (await source.restored())._clock is source._clock

    async def test_a_commit_that_timed_out_names_the_timeout(self, tmp_path: Path) -> None:
        docker = FakeDocker({"commit": CommandResult(command="d", error="timed out after 30s")})
        with pytest.raises(EnvError, match=r"could not commit .*: timed out after 30s"):
            await _env(tmp_path, docker).restored()

    async def test_a_commit_that_failed_is_an_error(self, tmp_path: Path) -> None:
        docker = FakeDocker({"commit": CommandResult(command="d", exit_code=1, stderr="no space")})
        with pytest.raises(EnvError, match="could not commit"):
            await _env(tmp_path, docker).restored()


async def _shell_client(script: str) -> Process:
    """A `docker exec` stand-in that runs ``script`` under the shell."""
    return Process(
        proc=await asyncio.create_subprocess_shell(
            script,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    )


CLIENT_LINE = "WARNING: Error loading config file: /cfg/config.json: permission denied"
"""A line that the docker client itself writes on stderr, before the wrapper's own lines."""


class TestTheHandshake:
    """The pid comes from the wrapper's pid line only (ADR 0010#exec-pid-from-wrapper-line).

    A client that ends without the line is an exit with no pid. A client that still runs without
    it is a command the driver cannot signal, so the client is killed rather than left holding a
    process nothing can reach, and so is the client of a cancelled handshake.
    """

    async def test_the_handshake_waits_the_start_timeout(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        waits: list[float] = []

        async def recorded(*_args: object, timeout_seconds: float) -> None:
            waits.append(timeout_seconds)

        monkeypatch.setattr("coder_eval.env.docker.docker_proc.handshake", recorded)
        await _env(tmp_path, FakeDocker())._handshake(Process(proc=await _bare_proc()), ["sleep", "300"])
        assert waits == [DOCKER_START_TIMEOUT_SECONDS]

    async def test_a_client_that_ends_without_its_line_is_an_exit(self, tmp_path: Path) -> None:
        """The line came a moment before the exit, so the handshake waits for the exit, not for a pid."""
        handle = await _handle("Error response from daemon: x")
        await _env(tmp_path, FakeDocker())._handshake(handle, ["sleep", "300"])
        assert handle.inner_pid is None
        assert handle.returncode is not None

    async def test_a_running_client_without_its_line_is_killed_and_raises(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A command still RUNNING that the driver cannot name is the case that must fail."""
        monkeypatch.setattr("coder_eval.env.docker_proc.SIGNAL_TIMEOUT_SECONDS", 0.5)
        environment = _env(tmp_path, FakeDocker())
        handle = await _handle("", stays_alive=True)
        with pytest.raises(EnvError, match=f"docker exec closed its stderr with no {PID_MARK} line: "):
            await environment._handshake(handle, ["sleep", "300"])
        assert handle.returncode is not None

    async def test_a_client_line_before_the_pid_line_is_skipped(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The docker client writes its own lines on the stderr that the wrapper writes its pid line on."""
        monkeypatch.setattr("coder_eval.env.docker_proc.SIGNAL_TIMEOUT_SECONDS", 0.5)
        lines = shlex.join([CLIENT_LINE, f"{PID_MARK} 23 49369"])
        handle = await _shell_client(f"printf '%s\\n' {lines} >&2; exec sleep 30")
        try:
            (outcome,) = await asyncio.gather(
                _env(tmp_path, FakeDocker())._handshake(handle, ["sleep", "300"]), return_exceptions=True
            )
            assert outcome is None
            assert (handle.inner_pid, handle.start_ticks, handle.returncode) == (23, "49369", None)
        finally:
            if handle.returncode is None:
                handle.proc.kill()
            await handle.wait()

    async def test_a_running_client_with_only_a_client_line_is_killed_and_names_it(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr("coder_eval.env.docker_proc.SIGNAL_TIMEOUT_SECONDS", 0.5)
        handle = await _handle(CLIENT_LINE, stays_alive=True)
        with pytest.raises(EnvError, match="closed its stderr") as raised:
            await _env(tmp_path, FakeDocker())._handshake(handle, ["sleep", "300"])
        assert CLIENT_LINE in str(raised.value)
        assert "within" not in str(raised.value)
        assert handle.returncode is not None

    async def test_client_lines_do_not_extend_the_wait(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """One budget for the whole read: a line every 50 ms does not restart it. The stand-in closes
        stderr after 3 s, so a wait per line would end at EOF with the other text. The raise names the
        first client line."""
        monkeypatch.setattr("coder_eval.env.docker_proc.SIGNAL_TIMEOUT_SECONDS", 0.5)
        handle = await _shell_client(
            f"for i in $(seq 60); do echo {shlex.quote(CLIENT_LINE)} >&2; sleep 0.05; done; exec 2>&-; sleep 30"
        )
        with pytest.raises(EnvError, match=f"no {PID_MARK} line from docker exec within 1s") as raised:
            await handshake(handle, ["sleep", "300"], timeout_seconds=1)
        assert CLIENT_LINE in str(raised.value)
        assert handle.returncode is not None

    @pytest.mark.parametrize("stays_alive", [False, True], ids=["in-the-read", "in-the-exit-wait"])
    async def test_a_cancelled_handshake_kills_its_client(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stays_alive: bool
    ) -> None:
        """The task deadline cancels a slow start; the client must not outlive it. The stand-in's
        `sleep` keeps the pipes open, so the kill's own wait can run to `SIGNAL_TIMEOUT_SECONDS`.

        The spy on `await_exit` tells where the cancel lands: in the exit wait only once the
        handshake waits there, and in the read only while it has not reached the wait.
        """
        monkeypatch.setattr("coder_eval.env.docker_proc.SIGNAL_TIMEOUT_SECONDS", 5)
        in_the_exit_wait = asyncio.Event()

        async def spied(waited: Process, seconds: float) -> None:
            in_the_exit_wait.set()
            await await_exit(waited, seconds)

        monkeypatch.setattr("coder_eval.env.docker_proc.await_exit", spied)
        handle = await (_handle("", stays_alive=True) if stays_alive else _handle("", sleep=30))
        handshake = asyncio.create_task(_env(tmp_path, FakeDocker())._handshake(handle, ["sleep", "300"]))
        if stays_alive:
            await asyncio.wait_for(in_the_exit_wait.wait(), 10)
        else:
            await asyncio.sleep(0.1)
            assert not in_the_exit_wait.is_set()
        handshake.cancel()
        (outcome,) = await asyncio.gather(handshake, return_exceptions=True)
        assert isinstance(outcome, asyncio.CancelledError), outcome
        assert handle.returncode is not None

    async def test_a_killed_client_leaves_the_exit_net(self) -> None:
        proc = await host.spawn(["sleep", "30"], cwd=None, env=dict(os.environ), stdin=asyncio.subprocess.DEVNULL)
        assert proc in host._SPAWNED
        await kill_client(Process(proc=proc))
        assert proc not in host._SPAWNED

    async def test_a_client_that_outlives_its_kill_stays_in_the_exit_net(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr("coder_eval.env.docker_proc.SIGNAL_TIMEOUT_SECONDS", 0.1)
        proc = await host.spawn(["sleep", "30"], cwd=None, env=dict(os.environ), stdin=asyncio.subprocess.DEVNULL)
        real_kill = proc.kill
        monkeypatch.setattr(proc, "kill", lambda: None)
        try:
            await kill_client(Process(proc=proc))
            assert proc in host._SPAWNED
        finally:
            real_kill()
            await proc.wait()
            host.forget([proc])

    async def test_a_command_that_finished_before_its_pid_arrived_is_not_a_failure(self, tmp_path: Path) -> None:
        """Nothing is left to signal, so there is nothing the missing pid would have been for.

        Raising here discarded the result of a command that ran correctly, which is what a short
        command on a loaded daemon does whenever its pid line arrives late (arch#docker).
        """
        handle = await _handle("")
        await handle.wait()
        await _env(tmp_path, FakeDocker())._handshake(handle, ["true"])
        assert handle.inner_pid is None

    async def test_a_pid_line_that_arrives_is_parsed_whole(self, tmp_path: Path) -> None:
        environment = _env(tmp_path, FakeDocker())
        handle = await _handle(f"{PID_MARK} 23 49369")
        await environment._handshake(handle, ["sleep", "300"])
        assert handle.inner_pid == 23
        assert handle.start_ticks == "49369"


class TestSignalling:
    async def test_signalling_a_running_process_without_an_in_container_pid_is_refused(self, tmp_path: Path) -> None:
        """The only thing the signal could name is pid 1, which would end the container.

        The handle must be RUNNING. This case used to build one from an exited process, which
        made it pass for the wrong reason: a dead process is refused by having nothing to signal,
        not by the guard the docstring names.
        """
        proc = await _live_proc()
        try:
            handle = Process(proc=proc)
            with pytest.raises(EnvError, match="refusing to signal the container itself"):
                await _env(tmp_path, FakeDocker()).kill(handle)
        finally:
            proc.kill()
            await proc.wait()

    async def test_signalling_an_exited_process_without_a_pid_does_nothing(self, tmp_path: Path) -> None:
        """The reap signals unconditionally, so raising here fails a command that finished."""
        docker = FakeDocker()
        handle = Process(proc=await _bare_proc())
        await _env(tmp_path, docker).kill(handle)
        assert docker.scripts() == []

    async def test_a_group_signal_is_not_gated_on_the_leader_still_existing(self, tmp_path: Path) -> None:
        """A group outlives its leader, which is the whole reason the reap signals one."""
        docker = FakeDocker()
        handle = Process(proc=await _bare_proc(), inner_pid=12, start_ticks="999")
        await _env(tmp_path, docker).kill(handle)
        script = docker.scripts()[-1]
        assert "kill -KILL -12" in script
        assert "/proc/12/stat" not in script

    async def test_an_interrupt_sends_sigint_to_the_in_container_group(self, tmp_path: Path) -> None:
        docker = FakeDocker()
        handle = Process(proc=await _bare_proc(), inner_pid=12, start_ticks="999")
        await _env(tmp_path, docker).interrupt(handle)
        assert "kill -INT -12" in docker.scripts()[-1]

    async def test_liveness_reads_the_containers_process_table(self, tmp_path: Path) -> None:
        docker = FakeDocker({"ps -o pid=,stat=": CommandResult(command="d", exit_code=0, stdout="S\n")})
        handle = Process(proc=await _bare_proc(), inner_pid=12)
        assert await _env(tmp_path, docker).is_alive(handle)

    async def test_a_zombie_is_not_alive(self, tmp_path: Path) -> None:
        docker = FakeDocker({"ps -o pid=,stat=": CommandResult(command="d", exit_code=0, stdout="Z\n")})
        handle = Process(proc=await _bare_proc(), inner_pid=12)
        assert not await _env(tmp_path, docker).is_alive(handle)


async def _bare_proc() -> asyncio.subprocess.Process:
    """A handle whose process has already exited."""
    proc = await asyncio.create_subprocess_exec("true", stdin=asyncio.subprocess.DEVNULL)
    await proc.wait()
    return proc


async def _live_proc() -> asyncio.subprocess.Process:
    """A handle whose process is still running. The caller kills it."""
    return await asyncio.create_subprocess_exec("sleep", "30", stdin=asyncio.subprocess.DEVNULL)


class TestTheProtocolPromises:
    """`exec` answers with a result unless the caller asks for the raise, and `stop` honours what the spec asked for."""

    async def test_a_command_that_could_not_be_spawned_is_a_result_not_an_exception(self, tmp_path: Path) -> None:
        """`CommandsStep` is written on this promise; a grade command asks for the raise (arch#environment).

        The handshake failing is the realistic way in: a container that died, or a daemon that
        restarted under a run.
        """
        environment = _env(tmp_path, FakeDocker())

        async def refuse(*_args: object, **_kwargs: object) -> Process:
            raise EnvError("the daemon went away")

        environment.exec_stream = refuse  # type: ignore[method-assign, assignment]
        done = await environment.exec(["true"])
        assert done.exit_code is None
        assert done.error == "the daemon went away"

    async def test_an_overlay_value_that_cannot_be_written_is_a_result_too(self, tmp_path: Path) -> None:
        """A newline in an overlay value cannot go through `--env-file`; the local driver takes it."""
        environment = _env(tmp_path, FakeDocker())
        try:
            done = await environment.exec(["true"], env={"BAD": "two\nlines"})
        finally:
            await environment.stop()
        assert done.exit_code is None
        assert done.error is not None

    async def test_stop_removes_the_workspace_under_preservation_none(self, tmp_path: Path) -> None:
        """The mode an operator picks to leave nothing behind. The local driver already honours it."""
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        (workspace / "left_by_the_agent.txt").write_text("x", encoding="utf-8")
        spec = dataclasses.replace(_spec(tmp_path), preservation=PreservationMode.NONE)
        environment = DockerEnvironment(spec)
        environment._docker = FakeDocker()  # type: ignore[method-assign, assignment]
        await environment.stop()
        assert not workspace.exists()

    async def test_stop_keeps_the_workspace_under_every_other_mode(self, tmp_path: Path) -> None:
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        environment = _env(tmp_path, FakeDocker())
        await environment.stop()
        assert workspace.exists()

    async def test_stop_removes_an_image_it_was_restored_from(self, tmp_path: Path) -> None:
        """One full container filesystem per replicate under `fresh`, or the daemon fills up."""
        docker = FakeDocker()
        restored = await _restored(DockerEnvironment(_spec(tmp_path)), docker)
        await restored.stop()
        assert any("rmi" in call and "sha256:committed" in call for call in docker.calls), docker.calls

    async def test_stop_removes_no_image_it_did_not_commit(self, tmp_path: Path) -> None:
        """The execute environment's image is the task's, and removing it would be a disaster."""
        docker = FakeDocker()
        environment = _env(tmp_path, docker)
        await environment.stop()
        assert not any("rmi" in call for call in docker.calls)

    @staticmethod
    async def _with_a_capture(tmp_path: Path, docker: FakeDocker) -> DockerEnvironment:
        """A started environment with a `working_dir` to capture and a scratch directory to remove."""
        environment = _env(tmp_path, docker, working_dir="/app")
        environment._workdir = "/app"
        write_env_file({"A": "1"}, environment._scratch_dir())
        LIVE_CONTAINERS.add(environment.container)
        return environment

    async def test_a_cancelled_capture_still_removes_the_container_and_the_scratch(self, tmp_path: Path) -> None:
        """A Ctrl-C during the capture: the scratch and the container are removed, then the cancel propagates."""
        docker = FakeDocker()
        environment = await self._with_a_capture(tmp_path, docker)
        scratch = environment._host_scratch
        assert scratch is not None

        async def cancelled() -> None:
            raise asyncio.CancelledError

        environment._capture_working_dir = cancelled  # type: ignore[method-assign, assignment]
        with pytest.raises(asyncio.CancelledError):
            await environment.stop()
        assert not scratch.exists()
        assert ("rm", "-f", environment.container) in docker.calls
        assert environment.container not in LIVE_CONTAINERS

    async def test_a_failed_working_dir_capture_keeps_its_reason_and_removes_everything(self, tmp_path: Path) -> None:
        """`preserve` otherwise reports "no host-side workspace" with no trace of the cause."""
        docker = FakeDocker()
        environment = await self._with_a_capture(tmp_path, docker)
        scratch = environment._host_scratch
        assert scratch is not None

        async def fail() -> None:
            raise EnvError("docker cp: no such container")

        environment._capture_working_dir = fail  # type: ignore[method-assign, assignment]
        await environment.stop()
        assert environment.capture_error == "docker cp: no such container"
        assert not scratch.exists()
        assert ("rm", "-f", environment.container) in docker.calls


class TestTheStart:
    async def test_start_pulls_before_it_runs(self, tmp_path: Path) -> None:
        """Pulled before `resolve_working_dir`, whose `auto` inspect of a missing image says `/root`."""
        docker = FakeDocker({"{{.Id}}": CommandResult(command="d", exit_code=1, stderr="No such image")})
        environment = _env(tmp_path, docker, working_dir="auto")
        environment._capture_working_dir = _nothing  # type: ignore[method-assign]
        await environment.start()
        await environment.stop()
        pull = docker.calls.index(("pull", IMAGE))
        workdir = next(i for i, call in enumerate(docker.calls) if "{{.Config.WorkingDir}}" in call)
        run = next(i for i, call in enumerate(docker.calls) if call[:2] == ("run", "-d"))
        assert pull < workdir < run

    async def test_the_container_names_this_process_as_its_owner(self, tmp_path: Path) -> None:
        """The sweep removes a container only when the pid its label names is dead."""
        docker = FakeDocker()
        environment = _env(tmp_path, docker)
        environment._capture_working_dir = _nothing  # type: ignore[method-assign]
        await environment.start()
        await environment.stop()
        run = next(call for call in docker.calls if call[:2] == ("run", "-d"))
        labels = [run[i + 1] for i, item in enumerate(run) if item == "--label"]
        assert labels == [
            f"org.coder-eval.owner-host={this_process().host}",
            f"org.coder-eval.owner-pid={os.getpid()}",
        ]

    async def test_a_run_that_timed_out_says_so(self, tmp_path: Path) -> None:
        """A timed-out client has no stderr; the reason is its error."""
        docker = FakeDocker({"--init": CommandResult(command="d", error="timed out after 60s")})
        environment = _env(tmp_path, docker)
        with pytest.raises(BuildError, match=r"docker run failed for .*: timed out after 60s"):
            await environment.start()
        assert ("rm", "-f", environment.container) in docker.calls

    @pytest.mark.parametrize("rm_code", [1, 0], ids=["rm-failed", "rm-succeeded"])
    async def test_a_failed_run_whose_rm_failed_is_left_to_the_exit_net(self, tmp_path: Path, rm_code: int) -> None:
        """It never started, so `stop()` must not try to capture from it: not a live container."""

        class RmAnswers(FakeDocker):
            async def __call__(self, *args: str, **kwargs: Any) -> CommandResult:
                if args[:2] == ("rm", "-f"):
                    self.calls.append(args)
                    return CommandResult(command="d", exit_code=rm_code, stderr="busy")
                return await super().__call__(*args, **kwargs)

        docker = RmAnswers({"--init": CommandResult(command="d", exit_code=125, stderr="conflict")})
        environment = _env(tmp_path, docker)
        with pytest.raises(BuildError, match="docker run failed"):
            await environment.start()
        try:
            assert (environment.container in UNREMOVED) is (rm_code != 0)
            assert environment.container not in LIVE_CONTAINERS
        finally:
            UNREMOVED.discard(environment.container)


def _plant_half(local: Path) -> None:
    local.mkdir(parents=True)
    (local / "half.txt").write_text("x", encoding="utf-8")


def _names(directory: Path) -> list[str]:
    return sorted(path.name for path in directory.iterdir())


class TestTheWorkingDirCapture:
    """A capture lands whole or not at all, so a detached grade never scores half a tree."""

    @staticmethod
    def _capturing(monkeypatch: pytest.MonkeyPatch, *, fails: bool) -> None:
        async def capture_tree(container: str, remote: str, local: Path, **_: object) -> None:
            _plant_half(local)
            if fails:
                raise EnvError("could not capture: broken pipe")

        monkeypatch.setattr(docker_module, "capture_tree", capture_tree)

    async def test_a_failed_capture_leaves_no_workspace_and_no_partial_tree(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._capturing(monkeypatch, fails=True)
        environment = _env(tmp_path, FakeDocker(), working_dir="/app")
        with pytest.raises(EnvError, match="broken pipe"):
            await environment._capture_working_dir()
        assert _names(tmp_path) == []

    async def test_a_complete_capture_becomes_the_workspace(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._capturing(monkeypatch, fails=False)
        environment = _env(tmp_path, FakeDocker(), working_dir="/app")
        await environment._capture_working_dir()
        assert _names(tmp_path) == ["workspace"]
        assert _names(tmp_path / "workspace") == ["half.txt"]

    async def test_the_capture_drops_the_names_the_spec_ignores(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        handed: list[object] = []

        async def capture_tree(container: str, remote: str, local: Path, **kwargs: object) -> None:
            handed.append(kwargs["extra_ignore"])
            _plant_half(local)

        monkeypatch.setattr(docker_module, "capture_tree", capture_tree)
        spec = dataclasses.replace(_spec(tmp_path, working_dir="/app"), capture_ignore=frozenset({".codex"}))
        environment = DockerEnvironment(spec)
        environment._docker = FakeDocker()  # type: ignore[method-assign, assignment]
        await environment._capture_working_dir()
        assert handed == [frozenset({".codex"})]

    async def test_a_working_dir_start_makes_no_workspace(self, tmp_path: Path) -> None:
        """Only the capture fills it; an empty one would read as a kept, empty workspace."""
        environment = _env(tmp_path, FakeDocker(), working_dir="/app")
        environment._capture_working_dir = _nothing  # type: ignore[method-assign]
        await environment.start()
        await environment.stop()
        assert not (tmp_path / "workspace").exists()


class TestTheImageUser:
    """A uid agent needs an image whose own ``USER`` is root."""

    @staticmethod
    def _user(value: str) -> dict[str, CommandResult]:
        return {"{{.Config.User}}": CommandResult(command="d", exit_code=0, stdout=f"{value}\n")}

    async def test_a_uid_agent_on_a_non_root_image_user_is_refused(self, tmp_path: Path) -> None:
        docker = FakeDocker(self._user("1000"))
        environment = _env(tmp_path, docker, user=1000)
        with pytest.raises(BuildError, match=rf"{IMAGE}.*USER '1000'.*user: root") as refused:
            await environment.start()
        assert refused.value.boundary is FailureBoundary.TASK
        assert not [call for call in docker.calls if call[:2] == ("run", "-d")], "refused before docker run"
        assert not [call for call in docker.calls if call[:1] == ("commit",)], "refused before the hand-over"

    @pytest.mark.parametrize("value", ["", "root", "0", "0:0", "root:root"])
    async def test_a_root_image_user_is_accepted(self, tmp_path: Path, value: str) -> None:
        docker = FakeDocker(self._user(value))
        environment = _env(tmp_path, docker, user=1000)
        environment._capture_working_dir = _nothing  # type: ignore[method-assign]
        await environment.start()
        await environment.stop()
        assert [call for call in docker.calls if "{{.Config.User}}" in call], "the USER was read"

    @pytest.mark.parametrize(
        ("user", "root"),
        [
            ("", True),
            ("root", True),
            ("0", True),
            ("0:0", True),
            ("root:1000", True),
            ("app", False),
            ("1000", False),
            ("1000:0", False),
            ("ROOT", False),
            ("toor", False),
            (":0", True),
        ],
    )
    def test_is_root_user(self, user: str, root: bool) -> None:
        assert is_root_user(user) is root

    async def test_a_failed_user_inspect_fails_closed(self, tmp_path: Path) -> None:
        answers = {"{{.Config.User}}": CommandResult(command="d", exit_code=1, stderr="the daemon is gone")}
        docker = FakeDocker(answers)
        with pytest.raises(BuildError, match=f"could not inspect {IMAGE}: exit 1: the daemon is gone"):
            await _env(tmp_path, docker, user=1000).start()
        assert not [call for call in docker.calls if call[:2] == ("run", "-d")]

    async def test_a_root_agent_is_not_inspected(self, tmp_path: Path) -> None:
        docker = FakeDocker(self._user("1000"))
        environment = _env(tmp_path, docker, user="root")
        environment._capture_working_dir = _nothing  # type: ignore[method-assign]
        await environment.start()
        await environment.stop()
        assert not [call for call in docker.calls if "{{.Config.User}}" in call]

    async def test_a_root_agent_on_a_non_root_image_is_accepted(self, tmp_path: Path) -> None:
        environment = _env(tmp_path, FakeDocker(self._user("1000")), user="root")
        environment._capture_working_dir = _nothing  # type: ignore[method-assign]
        await environment.start()
        await environment.stop()


async def _nothing() -> None:
    return None


class TestTheOwner:
    """The owner host names the pid namespace, so a pid is read only where it means something."""

    def test_a_host_with_a_pid_namespace_link_names_it(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        link = tmp_path / "pid"
        link.symlink_to("pid:[4026531836]")
        monkeypatch.setattr(docker_owner, "PID_NAMESPACE_LINK", link)
        monkeypatch.setattr(docker_owner.socket, "gethostname", lambda: "ci-runner")
        assert this_process().host == "ci-runner/pid:[4026531836]"

    def test_a_host_without_the_link_is_its_name_alone(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(docker_owner, "PID_NAMESPACE_LINK", tmp_path / "missing")
        monkeypatch.setattr(docker_owner.socket, "gethostname", lambda: "laptop")
        assert this_process().host == "laptop"

    def test_the_pid_is_this_process(self) -> None:
        assert this_process().pid == os.getpid()


class TestARestoredEnvironment:
    """A restored container shares the source's `/work` and owns only itself."""

    @staticmethod
    async def _restored_in(tmp_path: Path, docker: FakeDocker, **fields: object) -> DockerEnvironment:
        spec = _spec(tmp_path, **fields)  # type: ignore[arg-type]
        spec = dataclasses.replace(spec, preservation=PreservationMode.NONE)
        restored = await _restored(DockerEnvironment(spec), docker)
        LIVE_CONTAINERS.add(restored.container)
        return restored

    async def test_a_restored_environment_never_removes_the_shared_workspace(self, tmp_path: Path) -> None:
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        (workspace / "graded.txt").write_text("x", encoding="utf-8")
        docker = FakeDocker()
        restored = await self._restored_in(tmp_path, docker)
        await restored.stop()
        assert (workspace / "graded.txt").exists()
        assert ("rm", "-f", restored.container) in docker.calls
        assert any("rmi" in call and "sha256:committed" in call for call in docker.calls)

    async def test_a_second_stop_still_leaves_the_shared_workspace(self, tmp_path: Path) -> None:
        """A restored start that fails stops itself, and `prepare_grade` then stops it again."""
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        restored = await self._restored_in(tmp_path, FakeDocker())
        await restored.stop()
        await restored.stop()
        assert workspace.exists()

    async def test_a_restored_working_dir_container_is_not_captured(self, tmp_path: Path) -> None:
        docker = FakeDocker()
        restored = await self._restored_in(tmp_path, docker, working_dir="/app")
        restored._workdir = "/app"
        captured: list[bool] = []

        async def capture() -> None:
            captured.append(True)

        restored._capture_working_dir = capture  # type: ignore[method-assign]
        await restored.stop()
        assert captured == []
        assert ("rm", "-f", restored.container) in docker.calls

    async def test_a_restored_uid_container_gives_nothing_back(self, tmp_path: Path) -> None:
        """The execute environment gives `/work` back; it is still live when the grade closes."""
        docker = FakeDocker()
        restored = await self._restored_in(tmp_path, docker, user=1000)
        await restored.stop()
        assert not any("chown" in " ".join(call) for call in docker.calls)
        assert ("rm", "-f", restored.container) in docker.calls


class TestCopying:
    async def test_a_directory_upload_copies_its_contents(self, tmp_path: Path) -> None:
        """`docker cp <dir>/. <c>:<dst>` is the form that merges rather than nesting."""
        source = tmp_path / "tree"
        source.mkdir()
        docker = FakeDocker()
        await _env(tmp_path, docker).upload(source, "/work/into")
        copy = next(call for call in docker.calls if "cp" in call)
        assert copy[1].endswith("/.")

    async def test_a_file_upload_creates_its_parent_first(self, tmp_path: Path) -> None:
        source = tmp_path / "one.txt"
        source.write_text("x", encoding="utf-8")
        docker = FakeDocker()
        await _env(tmp_path, docker).upload(source, "/work/deep/one.txt")
        assert any("mkdir -p /work/deep" in script for script in docker.scripts())

    async def test_a_mode_is_applied_to_files_only(self, tmp_path: Path) -> None:
        source = tmp_path / "one.txt"
        source.write_text("x", encoding="utf-8")
        docker = FakeDocker()
        await _env(tmp_path, docker).upload(source, "/work/one.txt", mode=0o555)
        assert any("-type f -exec chmod 0555" in script for script in docker.scripts())

    async def test_a_failed_copy_names_both_ends(self, tmp_path: Path) -> None:
        source = tmp_path / "one.txt"
        source.write_text("x", encoding="utf-8")
        docker = FakeDocker({"cp": CommandResult(command="d", exit_code=1, stderr="no such container")})
        with pytest.raises(EnvError, match="could not copy"):
            await _env(tmp_path, docker).upload(source, "/work/one.txt")

    async def test_a_failed_download_names_both_ends(self, tmp_path: Path) -> None:
        docker = FakeDocker({"cp": CommandResult(command="d", exit_code=1, stderr="no such container")})
        with pytest.raises(EnvError, match="could not copy"):
            await _env(tmp_path, docker).download("/work", tmp_path / "out")

    async def test_an_upload_that_timed_out_names_the_timeout(self, tmp_path: Path) -> None:
        source = tmp_path / "one.txt"
        source.write_text("x", encoding="utf-8")
        docker = FakeDocker({"cp": CommandResult(command="d", error="timed out after 30s")})
        with pytest.raises(EnvError, match=r"could not copy .*: timed out after 30s"):
            await _env(tmp_path, docker).upload(source, "/work/one.txt")

    async def test_a_download_that_timed_out_names_the_timeout(self, tmp_path: Path) -> None:
        docker = FakeDocker({"cp": CommandResult(command="d", error="timed out after 30s")})
        with pytest.raises(EnvError, match=r"could not copy .*: timed out after 30s"):
            await _env(tmp_path, docker).download("/work", tmp_path / "out")

    async def test_remove_is_a_recursive_force(self, tmp_path: Path) -> None:
        docker = FakeDocker()
        await _env(tmp_path, docker).remove("/work/gone")
        assert docker.scripts()[-1].startswith(f"PATH={CONTAINER_GRADER_DIR}")
        assert "rm -rf /work/gone" in docker.scripts()[-1]

    async def test_remove_quotes_the_copied_home_path_a_vendor_step_hands_it(self, tmp_path: Path) -> None:
        """The remediation of a leaked ``node_modules/@uipath`` is one quoted ``rm -rf``."""
        docker = FakeDocker()
        await _env(tmp_path, docker).remove("/scratch/home dir/node_modules/@uipath")
        assert docker.scripts()[-1].endswith("rm -rf '/scratch/home dir/node_modules/@uipath'")


def _removals(docker: FakeDocker) -> list[tuple[str, ...]]:
    """The container removals among ``docker``'s calls, without the give-back before each."""
    return [call for call in docker.calls if call[0] == "rm"]


class TestStopping:
    async def test_stopping_an_environment_that_never_started_does_nothing(self, tmp_path: Path) -> None:
        docker = FakeDocker()
        await _env(tmp_path, docker).stop()
        assert not any("rm" in call for call in docker.calls)

    def test_constructing_an_environment_makes_no_directory(self, tmp_path: Path) -> None:
        assert _env(tmp_path, FakeDocker())._host_scratch is None

    async def test_the_scratch_directory_goes_with_it(self, tmp_path: Path) -> None:
        environment = _env(tmp_path, FakeDocker())
        write_env_file({"A": "1"}, environment._scratch_dir())
        scratch = environment._host_scratch
        assert scratch is not None
        assert any(scratch.iterdir()), "the env file lives in the scratch directory"
        await environment.stop()
        assert not scratch.exists()
        assert environment._host_scratch is None

    async def test_two_consumers_share_one_scratch_directory(self, tmp_path: Path) -> None:
        environment = _env(tmp_path, FakeDocker())
        first = write_env_file({"A": "1"}, environment._scratch_dir())
        second = write_env_file({"B": "2"}, environment._scratch_dir())
        assert first.parent == second.parent == environment._host_scratch
        await environment.stop()

    @staticmethod
    def _started(tmp_path: Path, docker: FakeDocker) -> DockerEnvironment:
        environment = _env(tmp_path, docker, user="root")
        LIVE_CONTAINERS.add(environment.container)
        return environment

    async def test_a_container_that_could_not_be_removed_stays_for_the_exit_net(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        environment = self._started(
            tmp_path, FakeDocker({"rm": CommandResult(command="d", exit_code=1, stderr="busy")})
        )
        try:
            with caplog.at_level("WARNING", logger="coder_eval.env.docker"):
                await environment.stop()
            assert environment.container in LIVE_CONTAINERS
            assert [r.getMessage() for r in caplog.records] == [
                f"could not remove container {environment.container}: exit 1: busy; it stays for the exit net"
            ]
        finally:
            LIVE_CONTAINERS.discard(environment.container)

    async def test_a_removed_container_leaves_the_exit_net(self, tmp_path: Path) -> None:
        docker = FakeDocker()
        environment = self._started(tmp_path, docker)
        await environment.stop()
        assert environment.container not in LIVE_CONTAINERS
        assert _removals(docker) == [("rm", "-f", environment.container)]

    async def test_a_second_stop_retries_the_removal(self, tmp_path: Path) -> None:
        docker = FakeDocker({"rm": CommandResult(command="d", exit_code=1, stderr="busy")})
        environment = self._started(tmp_path, docker)
        try:
            await environment.stop()
            docker.answers.clear()
            await environment.stop()
            assert _removals(docker) == [("rm", "-f", environment.container)] * 2
            assert environment.container not in LIVE_CONTAINERS
        finally:
            LIVE_CONTAINERS.discard(environment.container)

    async def test_the_container_is_removed_even_when_give_back_raises(self, tmp_path: Path) -> None:
        docker = FakeDocker()
        environment = self._started(tmp_path, docker)

        async def refuse() -> None:
            raise EnvError("give-back refused")

        environment.give_back = refuse  # type: ignore[method-assign]
        with pytest.raises(EnvError, match="give-back refused"):
            await environment.stop()
        assert docker.calls == [("rm", "-f", environment.container)]
        assert environment.container not in LIVE_CONTAINERS

    async def test_the_workspace_is_removed_under_none_even_when_give_back_raises(self, tmp_path: Path) -> None:
        spec = dataclasses.replace(_spec(tmp_path, user="root"), preservation=PreservationMode.NONE)
        spec.workspace.mkdir()
        environment = DockerEnvironment(spec)
        environment._docker = FakeDocker()  # type: ignore[method-assign, assignment]
        LIVE_CONTAINERS.add(environment.container)

        async def refuse() -> None:
            raise EnvError("give-back refused")

        environment.give_back = refuse  # type: ignore[method-assign]
        with pytest.raises(EnvError, match="give-back refused"):
            await environment.stop()
        assert not spec.workspace.exists()

    async def test_the_committed_image_is_removed_even_when_the_container_removal_raises(self, tmp_path: Path) -> None:
        recorded = FakeDocker()

        async def rm_raises(*args: str, **_: object) -> CommandResult:
            if args[0] == "rm":
                recorded.calls.append(args)
                raise EnvError("docker is gone")
            return await recorded(*args)

        restored = await _restored(DockerEnvironment(_spec(tmp_path)), recorded)
        restored._docker = rm_raises  # type: ignore[method-assign, assignment]
        LIVE_CONTAINERS.add(restored.container)
        try:
            with pytest.raises(EnvError, match="docker is gone"):
                await restored.stop()
            assert recorded.calls == [("rm", "-f", restored.container), ("rmi", "-f", "sha256:committed")]
        finally:
            LIVE_CONTAINERS.discard(restored.container)

    async def test_a_failed_image_removal_is_logged(self, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        docker = FakeDocker({"rmi": CommandResult(command="d", exit_code=1, stderr="image is in use")})
        restored = await _restored(DockerEnvironment(_spec(tmp_path)), docker)
        with caplog.at_level("WARNING", logger="coder_eval.env.docker"):
            await restored.stop()
        assert [r.getMessage() for r in caplog.records] == [
            "could not remove image sha256:committed: exit 1: image is in use"
        ]


async def _spawned_argv(
    environment: DockerEnvironment, monkeypatch: pytest.MonkeyPatch, *, as_agent: bool
) -> list[str]:
    """The argv `exec_stream` hands the client, captured at spawn and refused there."""
    seen: list[list[str]] = []

    async def refuse(argv: list[str], **_: object) -> None:
        seen.append(argv)
        raise EnvError("recorded, not spawned")

    monkeypatch.setattr("coder_eval.env.docker.spawn", refuse)
    try:
        with pytest.raises(EnvError, match="recorded"):
            await environment.exec_stream(["claude"], as_agent=as_agent)
    finally:
        await environment.stop()
    return seen[0]


class TestTheAgentsUser:
    """Only the agent's own commands carry `--user`, and only for a uid."""

    async def test_root_leaves_the_argv_exactly_as_it_was(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        environment = _env(tmp_path, FakeDocker(), user="root")
        argv = await _spawned_argv(environment, monkeypatch, as_agent=True)
        found = WRAPPER_DEADLINE.match(argv[8])
        assert found is not None
        wrapper = wrapped(["claude"], (), deadline=int(found.group(1)))
        assert argv == [DOCKER, "exec", "-i", "-w", "/work", environment.container, *wrapper]

    async def test_a_uid_agent_runs_as_the_uid(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        argv = await _spawned_argv(_env(tmp_path, FakeDocker(), user=1000), monkeypatch, as_agent=True)
        assert argv[1:5] == ["exec", "-i", "--user", "1000:1000"]

    async def test_a_framework_command_stays_the_images_user(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        argv = await _spawned_argv(_env(tmp_path, FakeDocker(), user=1000), monkeypatch, as_agent=False)
        assert "--user" not in argv


class TestAnAgentExec:
    """A grade command leaves no process: the agent-user kill runs after it, as the agent."""

    @staticmethod
    def _commanded(environment: DockerEnvironment, docker: FakeDocker) -> list[int]:
        """Each command's place in the client calls: the command runs before the calls after it."""
        places: list[int] = []

        async def command(*_args: object, **_kwargs: object) -> Process:
            places.append(len(docker.calls))
            proc = await asyncio.create_subprocess_exec(
                "true", stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE
            )
            return Process(proc=proc, inner_pid=12)

        environment.exec_stream = command  # type: ignore[method-assign, assignment]
        return places

    async def test_the_kill_runs_as_the_agent_after_the_command(self, tmp_path: Path) -> None:
        docker = FakeDocker()
        environment = _env(tmp_path, docker, user=1000)
        environment.spare(Process(proc=await _bare_proc(), inner_pid=30, start_ticks="555"))
        places = self._commanded(environment, docker)
        done = await environment.exec(["pytest"], as_agent=True)
        assert done.exit_code == 0
        assert places == [0]
        assert [call[:3] for call in docker.calls] == [("exec", "--user", "1000:1000")]
        assert docker.calls[0][-1].endswith(sweep_script(None, (30, "555")))

    async def test_the_agent_kill_runs_once_more_after_a_timeout(self, tmp_path: Path) -> None:
        docker = FakeDocker([CommandResult(command="d", error="timed out after 180s")])
        environment = _env(tmp_path, docker, user=1000)
        self._commanded(environment, docker)
        assert (await environment.exec(["pytest"], as_agent=True)).exit_code == 0
        assert [call[:3] for call in docker.calls] == [("exec", "--user", "1000:1000")] * 2
        assert all(call[-1].endswith(sweep_script(None)) for call in docker.calls)
        assert docker.timeouts == [DOCKER_START_TIMEOUT_SECONDS, DOCKER_START_TIMEOUT_SECONDS]

    async def test_a_framework_exec_kills_nothing(self, tmp_path: Path) -> None:
        docker = FakeDocker()
        environment = _env(tmp_path, docker, user=1000)
        self._commanded(environment, docker)
        assert (await environment.exec(["true"])).exit_code == 0
        assert docker.calls == []

    async def test_a_kill_that_fails_raises(self, tmp_path: Path) -> None:
        docker = FakeDocker({"ps -o pid= -A": CommandResult(command="d", exit_code=1, stderr="No such container")})
        environment = _env(tmp_path, docker, user=1000)
        self._commanded(environment, docker)
        with pytest.raises(EnvError, match=f"could not kill the agent's processes in {environment.container}"):
            await environment.exec(["pytest"], as_agent=True)

    async def test_a_timed_out_command_is_interrupted_then_swept(self, tmp_path: Path) -> None:
        docker = FakeDocker({"ps -o pid=,stat=": CommandResult(command="d", exit_code=0, stdout="S")})
        environment = _env(tmp_path, docker, user=1000)
        stand_in = await asyncio.create_subprocess_exec(
            "sleep", "30", stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE
        )

        async def command(*_args: object, **_kwargs: object) -> Process:
            return Process(proc=stand_in, inner_pid=12)

        async def client(*args: str, **kwargs: Any) -> CommandResult:
            """The interrupt of the command's group ends the stand-in, as it ends the command."""
            if any("kill -INT -12" in arg for arg in args):
                stand_in.kill()
            return await docker(*args, **kwargs)

        environment.exec_stream = command  # type: ignore[method-assign, assignment]
        environment._docker = client  # type: ignore[method-assign, assignment]
        try:
            done = await asyncio.wait_for(environment.exec(["pytest"], as_agent=True, timeout_seconds=0.2), 10)
        finally:
            if stand_in.returncode is None:
                stand_in.kill()
                await stand_in.wait()
        assert done.error == "timed out after 0.2s"
        interrupt = next(index for index, call in enumerate(docker.calls) if "kill -INT -12" in call[-1])
        assert interrupt < len(docker.calls) - 1
        assert docker.calls[-1][:3] == ("exec", "--user", "1000:1000")
        assert docker.calls[-1][-1].endswith(sweep_script(None))

    async def test_a_kill_that_fails_after_an_unspawned_command_raises(self, tmp_path: Path) -> None:
        """A spawn that failed may have started the command: the sweep still runs, and its failure escalates."""
        docker = FakeDocker({"ps -o pid= -A": CommandResult(command="d", exit_code=1, stderr="No such container")})
        environment = _env(tmp_path, docker, user=1000)

        async def refuse(*_args: object, **_kwargs: object) -> Process:
            raise EnvError("the daemon went away")

        environment.exec_stream = refuse  # type: ignore[method-assign, assignment]
        with pytest.raises(EnvError, match=f"could not kill the agent's processes in {environment.container}"):
            await environment.exec(["pytest"], as_agent=True)
        assert [call[:3] for call in docker.calls] == [("exec", "--user", "1000:1000")] * 2

    async def test_an_unstarted_grade_command_raises_after_the_sweep(self, tmp_path: Path) -> None:
        docker = FakeDocker()
        environment = _env(tmp_path, docker, user=1000)

        async def refuse(*_args: object, **_kwargs: object) -> Process:
            raise EnvError("the daemon went away")

        environment.exec_stream = refuse  # type: ignore[method-assign, assignment]
        with pytest.raises(EnvError, match="the daemon went away"):
            await environment.exec(["pytest"], as_agent=True, raise_unstarted=True)
        assert [call[:3] for call in docker.calls] == [("exec", "--user", "1000:1000")]
        assert docker.calls[-1][-1].endswith(sweep_script(None))

    async def test_a_kill_that_fails_after_an_unstarted_grade_command_raises(self, tmp_path: Path) -> None:
        docker = FakeDocker({"ps -o pid= -A": CommandResult(command="d", exit_code=1, stderr="No such container")})
        environment = _env(tmp_path, docker, user=1000)
        spawn_error = EnvError("the daemon went away")

        async def refuse(*_args: object, **_kwargs: object) -> Process:
            raise spawn_error

        environment.exec_stream = refuse  # type: ignore[method-assign, assignment]
        with pytest.raises(
            EnvError, match=f"could not kill the agent's processes in {environment.container}"
        ) as caught:
            await environment.exec(["pytest"], as_agent=True, raise_unstarted=True)
        assert caught.value.__context__ is spawn_error

    async def test_a_pid_line_that_never_came_raises_from_exec(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        stand_in = await asyncio.create_subprocess_exec(
            "sleep",
            "30",
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )

        async def silent(*_args: object, **_kwargs: object) -> asyncio.subprocess.Process:
            return stand_in

        monkeypatch.setattr("coder_eval.env.docker.spawn", silent)
        monkeypatch.setattr("coder_eval.env.docker.DOCKER_START_TIMEOUT_SECONDS", 0.2)
        docker = FakeDocker()
        environment = _env(tmp_path, docker, user=1000)
        try:
            with pytest.raises(EnvError, match=f"no {PID_MARK} line"):
                await environment.exec(["python3", "check.py"], as_agent=True, raise_unstarted=True)
            calls = list(docker.calls)
            client_ended = stand_in.returncode is not None
        finally:
            if stand_in.returncode is None:
                stand_in.kill()
                await stand_in.wait()
            await environment.stop()
        assert client_ended
        assert calls[-1][-1].endswith(sweep_script(None))


def _build(home: str | None = "/root") -> WorkspaceBuild:
    return WorkspaceBuild(
        root=PurePosixPath("/work"), scratch=PurePosixPath(CONTAINER_SCRATCH_DIR), ignore=frozenset(), home=home
    )


class TestTheHandOver:
    async def test_root_runs_no_docker_command(self, tmp_path: Path) -> None:
        docker = FakeDocker()
        await _env(tmp_path, docker, user="root").hand_over(_build())
        assert docker.calls == []

    async def test_a_uid_kills_the_agent_then_chowns_as_uid_zero(self, tmp_path: Path) -> None:
        """No live agent process may swap a directory for a link while root walks it."""
        docker = FakeDocker()
        await _env(tmp_path, docker, user=1000).hand_over(_build())
        kill, call = docker.calls
        assert kill[:3] == ("exec", "--user", "1000:1000")
        assert kill[-1].endswith(sweep_script(None)), "the uid's sweep spares pid 1, the sleeper and itself"
        assert call[:3] == ("exec", "-u", "0")
        script = call[-1]
        assert script.endswith(
            chown_script("1000:1000", ["/work", "/root"], [f"{CONTAINER_SCRATCH_DIR}/recorder/calls.jsonl"])
        )

    async def test_the_kill_before_the_chown_spares_the_spared_process(self, tmp_path: Path) -> None:
        docker = FakeDocker()
        environment = _env(tmp_path, docker, user=1000)
        environment.spare(Process(proc=await _bare_proc(), inner_pid=30, start_ticks="555"))
        await environment.hand_over(_build())
        assert docker.calls[0][-1].endswith(sweep_script(None, (30, "555")))

    async def test_a_failed_chown_is_a_sandbox_build_failure(self, tmp_path: Path) -> None:
        docker = FakeDocker({"find ": CommandResult(command="d", exit_code=1, stderr="Read-only file system")})
        with pytest.raises(BuildError, match="Read-only file system") as raised:
            await _env(tmp_path, docker, user=1000).hand_over(_build())
        assert raised.value.boundary is FailureBoundary.SANDBOX

    async def test_a_root_that_holds_the_framework_is_refused(self, tmp_path: Path) -> None:
        """A `working_dir` of `/opt` would give the agent the recorder and the toolchain."""
        docker = FakeDocker()
        build = WorkspaceBuild(
            root=PurePosixPath("/opt"), scratch=PurePosixPath(CONTAINER_SCRATCH_DIR), ignore=frozenset()
        )
        with pytest.raises(BuildError, match="holds /opt/coder-eval") as raised:
            await _env(tmp_path, docker, user=1000).hand_over(build)
        assert (raised.value.boundary, docker.calls) == (FailureBoundary.SANDBOX, [])

    async def test_an_agent_that_cannot_be_stopped_is_not_chowned_under(self, tmp_path: Path) -> None:
        docker = FakeDocker({"ps -o pid= -A": CommandResult(command="d", error="timed out after 60s")})
        with pytest.raises(BuildError, match="could not stop uid 1000"):
            await _env(tmp_path, docker, user=1000).hand_over(_build())
        assert not any("chown" in call[-1] for call in docker.calls)

    async def test_a_home_of_slash_is_refused_before_any_command(self, tmp_path: Path) -> None:
        docker = FakeDocker()
        with pytest.raises(BuildError, match="refusing to chown /") as raised:
            await _env(tmp_path, docker, user=1000).hand_over(_build(home="/"))
        assert (raised.value.boundary, docker.calls) == (FailureBoundary.SANDBOX, [])


class TestTheGiveBack:
    async def test_a_uid_run_gives_the_workspace_to_the_host_user_before_rm(self, tmp_path: Path) -> None:
        docker = FakeDocker()
        environment = _env(tmp_path, docker, user=1000)
        LIVE_CONTAINERS.add(environment.container)
        await environment.stop()
        owner = f"{os.getuid()}:{os.getgid()}"
        kill = next(index for index, call in enumerate(docker.calls) if "--user" in call)
        chown = next(index for index, call in enumerate(docker.calls) if "-u" in call)
        remove = next(index for index, call in enumerate(docker.calls) if "rm" in call)
        assert kill < chown < remove
        assert docker.calls[chown][-1].endswith(chown_script(owner, ["/work"]))

    async def test_stop_clears_the_spare_before_the_give_backs_kill(self, tmp_path: Path) -> None:
        """`stop()` is what kills a spared process that nothing else ended."""
        docker = FakeDocker()
        environment = _env(tmp_path, docker, user=1000)
        environment.spare(Process(proc=await _bare_proc(), inner_pid=30, start_ticks="555"))
        LIVE_CONTAINERS.add(environment.container)
        await environment.stop()
        kill = next(call for call in docker.calls if "--user" in call)
        assert kill[-1].endswith(sweep_script(None))

    async def test_a_root_run_gives_the_workspace_back_too(self, tmp_path: Path) -> None:
        """A root run's files are the image user's, which the host user cannot move or remove."""
        docker = FakeDocker()
        environment = _env(tmp_path, docker, user="root")
        LIVE_CONTAINERS.add(environment.container)
        await environment.stop()
        owner = f"{os.getuid()}:{os.getgid()}"
        assert any(call[-1].endswith(chown_script(owner, ["/work"])) for call in docker.calls if "-u" in call)

    async def test_nothing_is_given_back_for_a_working_dir(self, tmp_path: Path) -> None:
        docker = FakeDocker()
        environment = _env(tmp_path, docker, user=1000, working_dir="/app")
        environment._workdir = "/app"
        environment._captured = True
        LIVE_CONTAINERS.add(environment.container)
        await environment.stop()
        assert not any("chown" in " ".join(call) for call in docker.calls)

    async def test_a_stopped_container_gives_nothing_back(self, tmp_path: Path) -> None:
        docker = FakeDocker()
        await _env(tmp_path, docker).give_back()
        assert docker.calls == []


class TestFrameworkMaterialIsRoots:
    async def test_under_root_an_upload_with_a_mode_runs_no_chown(self, tmp_path: Path) -> None:
        """The root path is unchanged: an image whose own USER is not root keeps its log."""
        source = tmp_path / "material"
        source.mkdir()
        docker = FakeDocker()
        await _env(tmp_path, docker, user="root").upload(source, "/opt/material", mode=0o555)
        assert not any("chown" in call[-1] for call in docker.calls)

    async def test_an_upload_with_a_mode_is_chmodded_then_chowned_to_root_in_one_exec(self, tmp_path: Path) -> None:
        source = tmp_path / "material"
        source.mkdir()
        docker = FakeDocker()
        await _env(tmp_path, docker, user=1000).upload(source, "/opt/material", mode=0o555)
        (call,) = [call for call in docker.calls if GRADER_SH in call and "chown -hR" in call[-1]]
        assert call[-1].index("chmod 0555") < call[-1].index("chown -hR 0:0 /opt/material")
        assert call[-1].index("-type d -exec chmod 0755") < call[-1].index("chown -hR 0:0 /opt/material")
        assert "-u" in call

    @pytest.mark.parametrize("step", ["chmod 0555", "chown -hR"])
    async def test_framework_material_that_cannot_be_made_roots_is_an_error(self, tmp_path: Path, step: str) -> None:
        """Fail closed: under a uid, material left with the host's uid may be the agent's."""
        source = tmp_path / "material"
        source.mkdir()
        docker = FakeDocker({step: CommandResult(command="d", exit_code=1, stderr="Operation not permitted")})
        with pytest.raises(EnvError, match="Operation not permitted"):
            await _env(tmp_path, docker, user=1000).upload(source, "/opt/material", mode=0o555)

    async def test_an_upload_without_a_mode_is_not_chowned(self, tmp_path: Path) -> None:
        source = tmp_path / "one.txt"
        source.write_text("x", encoding="utf-8")
        docker = FakeDocker()
        await _env(tmp_path, docker).upload(source, "/work/one.txt")
        assert not any("chown" in call[-1] for call in docker.calls)


SCRATCH_MKDIR = f"mkdir -p {CONTAINER_SCRATCH_DIR}"


def _as_root(call: tuple[str, ...]) -> bool:
    return call[:3] == ("exec", "-u", "0")


def _scripts_with(docker: FakeDocker, text: str) -> list[tuple[str, ...]]:
    return [call for call in docker.calls if GRADER_SH in call and text in call[-1]]


class TestScratchIsRoots:
    """Under every image ``USER``, framework material under scratch is root's."""

    async def test_start_makes_scratch_as_root(self, tmp_path: Path) -> None:
        docker = FakeDocker()
        environment = _env(tmp_path, docker, user=1000)
        environment._capture_working_dir = _nothing  # type: ignore[method-assign]
        await environment.start()
        await environment.stop()
        [made] = _scripts_with(docker, SCRATCH_MKDIR)
        assert _as_root(made)
        assert made[-1].endswith(f"chown 0:0 {CONTAINER_SCRATCH_DIR} && chmod 0755 {CONTAINER_SCRATCH_DIR}")

    async def test_a_scratch_that_cannot_be_made_stops_the_container(self, tmp_path: Path) -> None:
        docker = FakeDocker({SCRATCH_MKDIR: CommandResult(command="d", exit_code=1, stderr="Permission denied")})
        environment = _env(tmp_path, docker, user=1000)
        environment._capture_working_dir = _nothing  # type: ignore[method-assign]
        with pytest.raises(EnvError, match=f"could not create {CONTAINER_SCRATCH_DIR}: exit 1: Permission denied"):
            await environment.start()
        assert ("rm", "-f", environment.container) in docker.calls
        assert environment.container not in LIVE_CONTAINERS

    async def test_a_directory_upload_into_scratch_is_made_as_root(self, tmp_path: Path) -> None:
        source = tmp_path / "references"
        source.mkdir()
        docker = FakeDocker()
        await _env(tmp_path, docker, user=1000).upload(source, f"{CONTAINER_SCRATCH_DIR}/references", mode=0o555)
        [made] = _scripts_with(docker, f"mkdir -p {CONTAINER_SCRATCH_DIR}/references")
        assert _as_root(made)

    async def test_a_mode_less_upload_into_scratch_is_made_roots(self, tmp_path: Path) -> None:
        """``docker cp`` would leave a mode-less upload the host's uid (the agent's, maybe)."""
        source = tmp_path / "staged"
        source.mkdir()
        docker = FakeDocker()
        await _env(tmp_path, docker, user=1000).upload(source, f"{CONTAINER_SCRATCH_DIR}/staged")
        [chowned] = _scripts_with(docker, "chown -hR 0:0")
        assert _as_root(chowned)
        assert "chmod" not in chowned[-1]

    async def test_a_mode_less_upload_into_scratch_under_root_is_not_chowned(self, tmp_path: Path) -> None:
        source = tmp_path / "staged"
        source.mkdir()
        docker = FakeDocker()
        await _env(tmp_path, docker, user="root").upload(source, f"{CONTAINER_SCRATCH_DIR}/staged")
        assert not _scripts_with(docker, "chown")

    async def test_an_upload_into_the_workspace_keeps_the_image_user(self, tmp_path: Path) -> None:
        source = tmp_path / "x"
        source.write_text("x", encoding="utf-8")
        docker = FakeDocker()
        await _env(tmp_path, docker, user=1000).upload(source, "/work/x")
        [made] = _scripts_with(docker, "mkdir -p /work")
        assert not _as_root(made)

    @pytest.mark.parametrize(
        ("path", "root"),
        [
            (f"{CONTAINER_SCRATCH_DIR}/staged", True),
            (CONTAINER_SCRATCH_DIR, True),
            ("/work/x", False),
            (f"{CONTAINER_SCRATCH_DIR}/../../etc", False),
        ],
        ids=["under-scratch", "scratch-itself", "workspace", "escapes-scratch"],
    )
    async def test_a_removal_runs_as_root_only_under_scratch(self, tmp_path: Path, path: str, root: bool) -> None:
        docker = FakeDocker()
        await _env(tmp_path, docker, user=1000).remove(path)
        [removed] = _scripts_with(docker, "rm -rf")
        assert _as_root(removed) is root


class TestAnUploadAsTheAgent:
    async def test_under_root_it_is_a_plain_copy(self, tmp_path: Path) -> None:
        source = tmp_path / "prompt.md"
        source.write_text("be brief", encoding="utf-8")
        docker = FakeDocker()
        environment = _env(tmp_path, docker, user="root")
        await environment.upload(source, "/root/.config/prompt.md", as_agent=True)
        copies = [call[2] for call in docker.calls if call[0] == "cp"]
        assert copies == [f"{environment.container}:/root/.config/prompt.md"]

    async def test_under_a_uid_the_agent_copies_it_from_a_root_owned_staging(self, tmp_path: Path) -> None:
        """A link the agent planted at the destination gets only the agent's own rights."""
        source = tmp_path / "prompt.md"
        source.write_text("be brief", encoding="utf-8")
        docker = FakeDocker()
        environment = _env(tmp_path, docker, user=1000)
        await environment.upload(source, "/root/.config/prompt.md", as_agent=True)
        [copied] = [call for call in docker.calls if call[0] == "cp"]
        assert copied[2].startswith(f"{environment.container}:{CONTAINER_SCRATCH_DIR}/handoff/")
        handed = next(call for call in docker.calls if call[1:3] == ("--user", "1000:1000"))
        assert "cp " in handed[-1]
        assert "/root/.config/prompt.md" in handed[-1]
        assert any("rm -rf" in call[-1] and "handoff" in call[-1] for call in docker.calls if GRADER_SH in call)

    async def test_a_copy_the_agent_could_not_make_is_an_error(self, tmp_path: Path) -> None:
        source = tmp_path / "prompt.md"
        source.write_text("be brief", encoding="utf-8")
        docker = FakeDocker({"cp -R": CommandResult(command="d", exit_code=1, stderr="Permission denied")})
        with pytest.raises(EnvError, match="Permission denied"):
            await _env(tmp_path, docker, user=1000).upload(source, "/etc/prompt.md", as_agent=True)


BASE_ID = "sha256:0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"
TAG = "coder-eval-handed-over:0123456789ab-1000"


OLD_TAG = f"{HANDED_OVER_REPO}:fedcba987654-1000"
GONE_ID = "sha256:" + "f" * 64


class HandOverDocker:
    """A `docker` client that holds a tag once a `commit` of it ran; ``fail`` names a refused step.

    ``images`` maps each handed-over tag to its label, ``bases`` holds the base ids the daemon
    holds, and ``rmi`` refuses a tag in ``used``.
    """

    def __init__(self, fail: str | None = None) -> None:
        self.fail = fail
        self.calls: list[tuple[str, ...]] = []
        self.images: dict[str, str] = {}
        self.bases: set[str] = {BASE_ID}
        self.used: set[str] = set()

    async def __call__(
        self, *args: str, env: object = None, timeout_seconds: float = 30, stdin: int = 0
    ) -> CommandResult:
        _ = (env, timeout_seconds, stdin)
        self.calls.append(args)
        await asyncio.sleep(0)
        if args[:2] == ("image", "inspect"):
            if args[3] == "{{.Id}}":
                held, stdout = args[-1] in self.bases, args[-1]
            else:
                held, stdout = args[-1] in self.images, self.images.get(args[-1], "")
            stdout, stderr = (stdout, "") if held else ("", "No such image")
            return CommandResult(command="docker", exit_code=0 if held else 1, stdout=stdout, stderr=stderr)
        if args[0] == self.fail:
            return CommandResult(command="docker", exit_code=1, stderr=f"{self.fail} refused")
        if args[0] == "commit":
            self.images[args[-1]] = args[2].rpartition("=")[2]
        if args[:2] == ("image", "ls"):
            return CommandResult(command="docker", exit_code=0, stdout="\n".join(self.images))
        if args[0] == "rmi":
            if args[-1] in self.used:
                return CommandResult(command="docker", exit_code=1, stderr="conflict: container is using it")
            del self.images[args[-1]]
        return OK

    def verbs(self) -> list[str]:
        return [" ".join(call[:2]) if call[0] == "image" else call[0] for call in self.calls]


@pytest.fixture(autouse=True)
def _no_tag_handed_out() -> Iterator[None]:
    """`_HANDED_OUT` lives for the process; each test starts and ends with it empty."""
    docker_image._HANDED_OUT.clear()  # pyright: ignore[reportPrivateUsage]
    yield
    docker_image._HANDED_OUT.clear()  # pyright: ignore[reportPrivateUsage]


async def _hand_over(docker: HandOverDocker) -> str | None:
    return await ensure_handed_over(IMAGE, BASE_ID, 1000, docker=docker, grader_volume=GRADER_VOLUME)


class TestEnsureHandedOver:
    def test_the_tag_names_the_base_id_and_the_uid(self) -> None:
        assert handed_over_tag(BASE_ID, 1000) == TAG

    async def test_an_existing_tag_is_reused_and_nothing_runs(self) -> None:
        docker = HandOverDocker()
        docker.images[TAG] = BASE_ID
        assert await _hand_over(docker) == TAG
        assert docker.verbs() == ["image inspect"]

    async def test_a_tag_whose_label_names_another_base_is_prepared_again(self) -> None:
        """The tag holds 12 hex of the id; the label holds all of it, and it is what is trusted."""
        docker = HandOverDocker()
        docker.images[TAG] = "sha256:another"
        assert await _hand_over(docker) == TAG
        assert docker.verbs().count("commit") == 1
        assert docker.images[TAG] == BASE_ID

    async def test_a_prepare_container_that_could_not_be_removed_stays_for_the_exit_net(self) -> None:
        docker = HandOverDocker(fail="rm")
        assert await _hand_over(docker) == TAG
        name = docker.calls[2][docker.calls[2].index("--name") + 1]
        try:
            assert name in LIVE_CONTAINERS
        finally:
            LIVE_CONTAINERS.discard(name)

    async def test_a_failed_prepare_run_whose_rm_failed_is_left_to_the_exit_net(self) -> None:
        """`docker run -d` can create a container and still fail; one `rm` cannot remove is never live."""

        class RunAndRmFail(HandOverDocker):
            async def __call__(self, *args: str, **kwargs: Any) -> CommandResult:
                if args[0] in {"run", "rm"}:
                    self.calls.append(args)
                    return CommandResult(command="docker", exit_code=1, stderr=f"{args[0]} refused")
                return await super().__call__(*args, **kwargs)

        docker = RunAndRmFail()
        assert await _hand_over(docker) is None
        run = next(call for call in docker.calls if call[0] == "run")
        name = run[run.index("--name") + 1]
        try:
            assert name in UNREMOVED
            assert name not in LIVE_CONTAINERS
        finally:
            UNREMOVED.discard(name)

    async def test_an_absent_tag_is_prepared_and_committed(self) -> None:
        docker = HandOverDocker()
        assert await _hand_over(docker) == TAG
        assert docker.verbs() == ["image inspect", "image inspect", "run", "exec", "commit", "rm", "image ls"]
        run, exec_, commit, rm = docker.calls[2:6]
        assert f"{GRADER_VOLUME}:{CONTAINER_GRADER_DIR}:ro" in run
        assert run[run.index("--entrypoint") + 1] == "sleep"
        assert run[-2] == BASE_ID, "the prepare runs the id it labels, not a tag that can move"
        assert not {"-e", "--env", "--env-file"} & set(run), "no credential may reach the committed image"
        assert "--label" not in run, "docker commit keeps labels: a committed owner would be stale (ADR 0010)"
        assert not any("owner" in arg for arg in commit)
        name = run[run.index("--name") + 1]
        assert exec_[:4] == ("exec", "-u", "0", name)
        assert exec_[4] == GRADER_SH
        assert exec_[-1].endswith(chown_script("1000:1000", ["/root"]))
        assert LATE_START_MARK in exec_[-1], "the hand-over chown is a grader command, so it carries the deadline"
        assert commit == ("commit", "--change", f"LABEL {HANDED_OVER_LABEL}={BASE_ID}", name, TAG)
        assert rm == ("rm", "-f", name)
        assert name not in LIVE_CONTAINERS

    async def test_a_tag_another_process_committed_during_a_failed_prepare_is_used(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        class Raced(HandOverDocker):
            async def __call__(self, *args: str, **kwargs: Any) -> CommandResult:
                if args[0] == "commit":
                    self.calls.append(args)
                    self.images[TAG] = BASE_ID
                    return CommandResult(command="docker", exit_code=1, stderr="AlreadyExists")
                return await super().__call__(*args, **kwargs)

        docker = Raced()
        with caplog.at_level("WARNING", logger="coder_eval.env.docker_image"):
            assert await _hand_over(docker) == TAG
        assert not caplog.records

    @pytest.mark.parametrize("step", ["run", "exec", "commit"])
    async def test_a_refused_step_is_a_warning_and_none(self, step: str, caplog: pytest.LogCaptureFixture) -> None:
        docker = HandOverDocker(fail=step)
        with caplog.at_level("WARNING", logger="coder_eval.env.docker_image"):
            assert await _hand_over(docker) is None
        assert docker.verbs()[-2:] == ["rm", "image inspect"]
        assert TAG not in docker.images
        assert any(f"{step} refused" in r.getMessage() and "uid 1000" in r.getMessage() for r in caplog.records)

    async def test_a_prepare_says_so_before_and_after(self, caplog: pytest.LogCaptureFixture) -> None:
        with caplog.at_level("INFO", logger="coder_eval.env.docker_image"):
            await _hand_over(HandOverDocker())
        before, after = (r.getMessage() for r in caplog.records)
        assert IMAGE in before
        assert "uid 1000" in before
        assert TAG in after

    async def test_two_concurrent_calls_commit_once(self) -> None:
        docker = HandOverDocker()
        assert await asyncio.gather(_hand_over(docker), _hand_over(docker)) == [TAG, TAG]
        assert docker.verbs().count("commit") == 1


class TestTheSweepOfOrphanedHandedOverImages:
    """After a prepare, a handed-over image whose base is gone is removed, unless this process handed it out."""

    async def test_a_tag_whose_base_is_gone_is_removed_without_force(self) -> None:
        docker = HandOverDocker()
        docker.images[OLD_TAG] = GONE_ID
        assert await _hand_over(docker) == TAG
        assert ("rmi", OLD_TAG) in docker.calls
        assert OLD_TAG not in docker.images
        assert TAG in docker.images

    async def test_a_tag_whose_base_is_held_stays(self) -> None:
        docker = HandOverDocker()
        docker.images[OLD_TAG] = GONE_ID
        docker.bases.add(GONE_ID)
        await _hand_over(docker)
        assert "rmi" not in docker.verbs()
        assert OLD_TAG in docker.images

    async def test_a_tag_this_process_handed_out_stays_when_its_base_is_gone(self) -> None:
        docker = HandOverDocker()
        docker.images[OLD_TAG] = GONE_ID
        docker_image._HANDED_OUT.add(OLD_TAG)  # pyright: ignore[reportPrivateUsage]
        await _hand_over(docker)
        assert "rmi" not in docker.verbs()
        assert OLD_TAG in docker.images

    async def test_a_refused_listing_is_logged_and_the_prepare_still_returns_its_tag(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        docker = HandOverDocker(fail="image")
        docker.images[OLD_TAG] = GONE_ID
        with caplog.at_level("INFO", logger="coder_eval.env.docker_image"):
            assert await _hand_over(docker) == TAG
        assert OLD_TAG in docker.images
        assert any("could not list the handed-over images" in r.getMessage() for r in caplog.records)

    async def test_a_refused_removal_is_logged_and_the_next_tag_is_still_removed(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        docker = HandOverDocker()
        later = f"{HANDED_OVER_REPO}:fedcba987655-1000"
        docker.images |= {OLD_TAG: GONE_ID, later: GONE_ID}
        docker.used.add(OLD_TAG)
        with caplog.at_level("INFO", logger="coder_eval.env.docker_image"):
            await _hand_over(docker)
        assert OLD_TAG in docker.images
        assert later not in docker.images
        assert any(f"kept {OLD_TAG}" in r.getMessage() for r in caplog.records)

    @pytest.mark.parametrize(
        ("template", "refusal"),
        [
            ("{{.Id}}", CommandResult(command="docker", error="timed out after 30s")),
            ("{{.Id}}", CommandResult(command="docker", exit_code=1, stderr="permission denied")),
            ("label", CommandResult(command="docker", exit_code=1, stderr="permission denied")),
            ("label", CommandResult(command="docker", exit_code=0, stdout="")),
        ],
        ids=["base-timed-out", "base-refused", "label-refused", "label-empty"],
    )
    async def test_an_inspect_that_does_not_say_the_base_is_gone_keeps_the_tag(
        self, template: str, refusal: CommandResult
    ) -> None:
        class InspectRefused(HandOverDocker):
            async def __call__(self, *args: str, **kwargs: Any) -> CommandResult:
                target = GONE_ID if template == "{{.Id}}" else OLD_TAG
                if args[:2] == ("image", "inspect") and args[-1] == target:
                    self.calls.append(args)
                    return refusal
                return await super().__call__(*args, **kwargs)

        docker = InspectRefused()
        docker.images[OLD_TAG] = GONE_ID
        assert await _hand_over(docker) == TAG
        assert "rmi" not in docker.verbs()
        assert OLD_TAG in docker.images

    async def test_a_tag_handed_out_while_the_sweep_inspects_it_is_kept(self) -> None:
        class HandsOutDuringInspect(HandOverDocker):
            async def __call__(self, *args: str, **kwargs: Any) -> CommandResult:
                if args[:2] == ("image", "inspect") and args[-1] == GONE_ID:
                    docker_image._HANDED_OUT.add(OLD_TAG)  # pyright: ignore[reportPrivateUsage]
                return await super().__call__(*args, **kwargs)

        docker = HandsOutDuringInspect()
        docker.images[OLD_TAG] = GONE_ID
        await _hand_over(docker)
        assert "rmi" not in docker.verbs()

    async def test_a_tag_being_prepared_is_protected_before_its_commit(self) -> None:
        class SeesTheSet(HandOverDocker):
            protected_at_commit = False

            async def __call__(self, *args: str, **kwargs: Any) -> CommandResult:
                if args[0] == "commit":
                    self.protected_at_commit = TAG in docker_image._HANDED_OUT  # pyright: ignore[reportPrivateUsage]
                return await super().__call__(*args, **kwargs)

        docker = SeesTheSet()
        await _hand_over(docker)
        assert docker.protected_at_commit

    async def test_a_tag_that_is_already_held_runs_no_sweep(self) -> None:
        docker = HandOverDocker()
        docker.images |= {TAG: BASE_ID, OLD_TAG: GONE_ID}
        assert await _hand_over(docker) == TAG
        assert docker.verbs() == ["image inspect"]
        assert OLD_TAG in docker.images


class TestTheHandedOverStart:
    """`start()` runs the handed-over image for a uid, unless the image is a restored commit."""

    @staticmethod
    async def _run_image(environment: DockerEnvironment, docker: FakeDocker) -> str:
        await environment.start()
        LIVE_CONTAINERS.discard(environment.container)
        run = next(call for call in docker.calls if call[:2] == ("run", "-d") and environment.container in call)
        return run[run.index("--entrypoint") + 2]

    @staticmethod
    def _docker() -> FakeDocker:
        return FakeDocker({"{{.Id}}": CommandResult(command="d", exit_code=0, stdout=BASE_ID)})

    async def test_a_uid_runs_the_handed_over_image(self, tmp_path: Path) -> None:
        docker = self._docker()
        environment = _env(tmp_path, docker, user=1000)
        assert await self._run_image(environment, docker) == TAG
        assert environment.image_digest == BASE_ID

    async def test_root_runs_the_base_image(self, tmp_path: Path) -> None:
        docker = self._docker()
        environment = _env(tmp_path, docker, user="root")
        assert await self._run_image(environment, docker) == IMAGE
        assert environment.image_digest == BASE_ID

    async def test_a_pinned_base_image_runs_its_handed_over_copy(self, tmp_path: Path) -> None:
        docker = self._docker()
        environment = DockerEnvironment(_spec(tmp_path, user=1000), image="sha256:pinned")
        environment._docker = docker  # type: ignore[method-assign, assignment]
        assert await self._run_image(environment, docker) == TAG
        assert environment.image_digest == BASE_ID

    async def test_a_restored_commit_is_run_as_it_is(self, tmp_path: Path) -> None:
        docker = self._docker()
        restored = await _restored(_env(tmp_path, FakeDocker(), user=1000), docker)
        assert await self._run_image(restored, docker) == "sha256:committed"
        assert not any("commit" in call for call in docker.calls)

    async def test_a_failed_prepare_runs_the_base_image(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        async def refused(*_args: object, **_kwargs: object) -> None:
            return None

        monkeypatch.setattr("coder_eval.env.docker.ensure_handed_over", refused)
        docker = self._docker()
        environment = _env(tmp_path, docker, user=1000)
        assert await self._run_image(environment, docker) == IMAGE
        assert environment.image_digest == BASE_ID
