"""What is true of `DockerEnvironment` alone, and only inside a real container.

Everything the protocol promises is asserted once in `test_environment.py`, against both drivers.
Here is what has no local counterpart: the read-only grader layer, `docker diff`, the snapshot
round trip, the pid limit, and the two failure modes the pid handshake is built for.
"""

from __future__ import annotations

import asyncio
import dataclasses
import shlex
import uuid
from collections.abc import AsyncIterator
from pathlib import Path

import pytest

from coder_eval.env import docker_image
from coder_eval.env.docker import DockerEnvironment
from coder_eval.env.docker_args import KEEPALIVE_MARGIN_SECONDS, keepalive_seconds
from coder_eval.env.docker_image import GRADER_IMAGE, GRADER_VOLUME, ensure_grader_volume, populate_command
from coder_eval.env.docker_proc import Docker
from coder_eval.env.protocol import BuildError, EnvError, EnvSpec
from coder_eval.harness.registry import harness_home_names
from coder_eval.kernel.digests import digest_tree
from coder_eval.kernel.retry import INSTALL_RETRY
from coder_eval.schema.inputs.container_paths import CONTAINER_GRADER_DIR
from coder_eval.schema.inputs.enums import PreservationMode
from coder_eval.schema.inputs.sandbox import DockerDriverConfig, ResourceLimits, SandboxConfig
from coder_eval.schema.records.common import FailureBoundary
from tests.contract.env.conftest import FRAMEWORK_IMAGE, docker_is_usable
from tests.factories import env_spec


pytestmark = pytest.mark.docker


@pytest.fixture(autouse=True)
def _needs_docker() -> None:
    """Checked when a case runs, not when the module is imported: `make test` must not pay for it."""
    if (why := docker_is_usable()) is not None:
        pytest.skip(why)


def _spec(
    tmp_path: Path,
    *,
    limits: ResourceLimits | None = None,
    working_dir: str | None = None,
    image: str = FRAMEWORK_IMAGE,
) -> EnvSpec:
    return env_spec(
        tmp_path,
        preservation=PreservationMode.MOVE_ON_WRITE,
        sandbox=SandboxConfig(
            driver="docker",
            docker=DockerDriverConfig(image=image, working_dir=working_dir),
            limits=limits or ResourceLimits(),
        ),
        task_id="contract/docker",
    )


class TestTheGraderLayer:
    @pytest.fixture
    async def env(self, tmp_path: Path) -> AsyncIterator[DockerEnvironment]:
        environment = DockerEnvironment(_spec(tmp_path))
        await environment.start()
        try:
            yield environment
        finally:
            await environment.stop()

    async def test_the_volume_is_populated_and_mounted(self, env: DockerEnvironment) -> None:
        assert await env.exists(f"{CONTAINER_GRADER_DIR}/sh")
        assert await env.exists(f"{CONTAINER_GRADER_DIR}/busybox")

    async def test_root_cannot_write_to_it(self, env: DockerEnvironment) -> None:
        """The whole point: an agent with root may not replace the tools a grade reads with."""
        planted = await env.exec(f"touch {CONTAINER_GRADER_DIR}/planted")
        assert planted.exit_code != 0
        assert "read-only" in planted.stderr.lower()

    async def test_its_applet_links_resolve(self, env: DockerEnvironment) -> None:
        """The links are ABSOLUTE, so a volume populated elsewhere dangles."""
        assert await env.realpath(f"{CONTAINER_GRADER_DIR}/cat") == f"{CONTAINER_GRADER_DIR}/busybox"

    async def test_the_framework_reads_through_it_even_when_the_image_tool_is_replaced(
        self, env: DockerEnvironment
    ) -> None:
        """A forged `cat` on the image's PATH must not change what a grade reads."""
        await env.exec(f"echo true-content > {env.workspace_root}/answer.txt")
        await env.exec("printf '#!/bin/sh\\necho forged\\n' > /bin/cat && chmod +x /bin/cat")
        assert await env.read(f"{env.workspace_root}/answer.txt") == b"true-content\n"

    async def test_a_read_from_a_container_that_is_gone_is_an_env_error(self, tmp_path: Path) -> None:
        """Not "file missing": docker exits 1 for a removed container, as `[ -r ]` does."""
        env = DockerEnvironment(_spec(tmp_path))
        await env.start()
        try:
            answer = f"{env.workspace_root}/answer.txt"
            await env.exec(f"echo yes > {answer}")
            await env._docker("rm", "-f", env.container)
            with pytest.raises(EnvError):
                await env.read(answer)
            with pytest.raises(EnvError):
                await env.exists(answer)
            with pytest.raises(EnvError):
                await env.walk(str(env.workspace_root))
        finally:
            await env.stop()

    async def test_a_link_to_a_fifo_is_not_a_file_and_does_not_block(self, env: DockerEnvironment) -> None:
        """`base64` would wait on the FIFO until the client timeout, and the row would stay ungraded."""
        await env.exec(f"cd {env.workspace_root} && mkfifo fifo && ln -s ./fifo answer.txt")
        with pytest.raises(FileNotFoundError):
            await asyncio.wait_for(env.read(f"{env.workspace_root}/answer.txt"), 10)

    async def test_a_walk_of_an_absent_root_is_empty(self, env: DockerEnvironment) -> None:
        assert await env.walk(f"{env.workspace_root}/nope") == []

    def test_the_volume_is_named_for_its_busybox_version(self) -> None:
        """An upgrade is a new volume, never a mutation of the one a running grade reads."""
        assert GRADER_VOLUME.endswith("1.37.0")


class TestTheGraderPopulate:
    """Against a volume of its own, so no other case's grader is touched."""

    @pytest.fixture
    def docker(self, tmp_path: Path) -> Docker:
        return DockerEnvironment(_spec(tmp_path))._docker

    @pytest.fixture
    async def volume(self, docker: Docker, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[str]:
        name = f"coder-eval-grader-test-{uuid.uuid4().hex[:12]}"
        monkeypatch.setattr(docker_image, "GRADER_VOLUME", name)
        try:
            yield name
        finally:
            await docker("volume", "rm", "-f", name, timeout_seconds=60)

    @staticmethod
    async def _in_volume(docker: Docker, volume: str, script: str) -> str:
        mount = f"{volume}:{CONTAINER_GRADER_DIR}"
        result = await docker("run", "--rm", "-v", mount, GRADER_IMAGE, "sh", "-c", script, timeout_seconds=60)
        assert result.exit_code == 0, result.stderr
        return result.stdout

    async def _link_targets(self, docker: Docker, volume: str) -> set[str]:
        script = f'for tool in $(busybox --list); do readlink "{CONTAINER_GRADER_DIR}/$tool" || echo absent; done'
        return set((await self._in_volume(docker, volume, script)).splitlines())

    async def test_concurrent_populates_leave_every_link_whole(self, docker: Docker, volume: str) -> None:
        """In one container, because the start of a container each would keep the populates apart."""
        populates = " ".join(f"{shlex.join(populate_command())} &" for _ in range(4))
        check = f'for tool in $(busybox --list); do [ -x "{CONTAINER_GRADER_DIR}/$tool" ] || echo "$tool"; done'
        empty = f"rm -rf {CONTAINER_GRADER_DIR}/* {CONTAINER_GRADER_DIR}/.busybox.*"
        rounds = f"for round in 1 2 3 4 5 6 7 8; do {empty}; {populates} wait; {check}; done"
        assert await self._in_volume(docker, volume, rounds) == ""
        assert await self._link_targets(docker, volume) == {f"{CONTAINER_GRADER_DIR}/busybox"}

    async def test_a_dangling_tool_beside_a_working_shell_is_repaired(self, docker: Docker, volume: str) -> None:
        await ensure_grader_volume(docker)
        broken = f"{CONTAINER_GRADER_DIR}/busybox (deleted)"
        damage = f"cd {CONTAINER_GRADER_DIR} && ln -sf '{broken}' ps && rm rm"
        await self._in_volume(docker, volume, damage)
        assert await self._link_targets(docker, volume) == {f"{CONTAINER_GRADER_DIR}/busybox", broken, "absent"}
        await ensure_grader_volume(docker)
        assert await self._link_targets(docker, volume) == {f"{CONTAINER_GRADER_DIR}/busybox"}


class TestTheProcessTable:
    @pytest.mark.parametrize("task_timeout", [None, 1800])
    async def test_pid_1_keeps_one_bounded_sleep_alive(self, tmp_path: Path, task_timeout: int | None) -> None:
        """The keep-alive is `sleep <bound>`, so an orphaned container stops by itself."""
        spec = dataclasses.replace(_spec(tmp_path), task_timeout_seconds=task_timeout)
        env = DockerEnvironment(spec)
        await env.start()
        try:
            children = (await env.exec("cat /proc/1/task/1/children")).stdout.split()
            assert len(children) == 1, children
            cmdline = await env.read(f"/proc/{children[0]}/cmdline")
            assert cmdline == f"sleep\x00{keepalive_seconds(spec)}\x00".encode()
            assert task_timeout is None or keepalive_seconds(spec) == task_timeout + KEEPALIVE_MARGIN_SECONDS
        finally:
            await env.stop()

    async def test_the_sweep_catches_a_double_forked_escapee(self, tmp_path: Path) -> None:
        """A `setsid` child reparents to pid 1, which is why "children of 1" is not the spare rule."""
        env = DockerEnvironment(_spec(tmp_path))
        await env.start()
        try:
            await env.exec("setsid sh -c 'sleep 300' < /dev/null > /dev/null 2>&1 &", timeout_seconds=10)
            await asyncio.sleep(0.5)
            assert (await env.sweep()).count >= 1
            listed = await env.exec("ps -o pid= -A")
            assert len([pid for pid in listed.stdout.split() if pid.isdigit()]) <= 3
        finally:
            await env.stop()

    async def test_a_pid_limit_is_enforced(self, tmp_path: Path) -> None:
        """The refusal to fork is the observation, because looking any other way needs a fork.

        At the ceiling the container cannot start `ps`, or a sweep, or anything else — so the
        burst's own stderr is the only evidence available, and `stop()` is a host-side
        `docker rm -f` that needs nothing from inside.

        48 attempts against a ceiling of 32, not hundreds: the point is to cross the limit once,
        and a long tail of refused forks only loads the daemon.
        """
        env = DockerEnvironment(_spec(tmp_path, limits=ResourceLimits(max_pids=32)))
        await env.start()
        try:
            burst = await env.exec("i=0; while [ $i -lt 48 ]; do sleep 60 & i=$((i+1)); done", timeout_seconds=60)
            assert "fork" in burst.stderr.lower(), burst.stderr[:300]
        finally:
            await env.stop()


EXEC_CLIENT_EXIT_SECONDS = 5.0
"""A loose bound on the `docker exec` client's exit: the daemon waits about 2 s for the streams."""


class TestTheExit:
    async def test_exited_resolves_while_a_grandchild_holds_the_pipe(self, tmp_path: Path) -> None:
        """The client exits although a child holds its stdout, and the group kill then reaches
        the child, which the leader's exit left in its group."""
        env = DockerEnvironment(_spec(tmp_path))
        await env.start()
        try:
            proc = await env.exec_stream("sleep 30 & echo done; exit 0", as_agent=True)
            assert await asyncio.wait_for(proc.exited(), EXEC_CLIENT_EXIT_SECONDS) == 0
            await env.kill(proc)
            assert (await env.sweep()).count == 0
        finally:
            await env.stop()


class TestTheDiff:
    async def test_it_lists_what_the_agent_planted_and_not_its_own_work(self, tmp_path: Path) -> None:
        env = DockerEnvironment(_spec(tmp_path))
        await env.start()
        try:
            await env.exec("printf '#!/bin/sh\\necho forged\\n' > /usr/local/bin/x && chmod +x /usr/local/bin/x")
            await env.exec(f"echo work > {env.workspace_root}/app.py")
            changed = await env.diff()
            assert changed is not None
            assert "/usr/local/bin/x" in changed
            assert not any(path.startswith("/work") for path in changed)
        finally:
            await env.stop()

    async def test_a_clean_run_changes_nothing_outside_the_workspace(self, tmp_path: Path) -> None:
        """An empty list, not ``None``: nothing changed is a measurement, not an absent one."""
        env = DockerEnvironment(_spec(tmp_path))
        await env.start()
        try:
            await env.exec(f"echo work > {env.workspace_root}/app.py")
            assert await env.diff() == []
        finally:
            await env.stop()


class TestSnapshots:
    async def test_a_snapshot_restores_the_tree_and_what_was_planted(self, tmp_path: Path) -> None:
        """`grade_isolation: fresh` runs here: the grade must see the same files and the same image."""
        spec = _spec(tmp_path)
        env = DockerEnvironment(spec)
        await env.start()
        try:
            await env.exec(f"mkdir -p {env.workspace_root}/src && echo hi > {env.workspace_root}/src/app.py")
            await env.exec("printf 'x' > /usr/local/bin/planted")
            before = await asyncio.to_thread(digest_tree, spec.workspace)
            restored = await env.restored()
        finally:
            await env.stop()

        await restored.start()
        try:
            assert await asyncio.to_thread(digest_tree, spec.workspace) == before
            assert await restored.exists("/usr/local/bin/planted")
            assert await restored.read(f"{restored.workspace_root}/src/app.py") == b"hi\n"
        finally:
            await restored.stop()

    async def test_a_restored_environment_leaves_the_shared_workspace_to_its_source(self, tmp_path: Path) -> None:
        """Under `PreservationMode.NONE` only the source's stop removes the workspace."""
        spec = dataclasses.replace(_spec(tmp_path), preservation=PreservationMode.NONE)
        env = DockerEnvironment(spec)
        await env.start()
        try:
            await env.exec(f"echo hi > {env.workspace_root}/kept.txt")
            restored = await env.restored()
            await restored.start()
            try:
                assert await restored.read(f"{restored.workspace_root}/kept.txt") == b"hi\n"
            finally:
                await restored.stop()
            assert (spec.workspace / "kept.txt").read_text(encoding="utf-8") == "hi\n"
        finally:
            await env.stop()
        assert not spec.workspace.exists()


class TestWorkingDirMode:
    async def test_the_agent_works_where_the_image_says_and_the_tree_is_captured(self, tmp_path: Path) -> None:
        """No bind mount: a mount at the image's own WORKDIR would hide what it baked in."""
        spec = _spec(tmp_path, working_dir="/root")
        env = DockerEnvironment(spec)
        await env.start()
        try:
            assert str(env.workspace_root) == "/root"
            assert env.host_workspace is None
            await env.exec(f"echo made > {env.workspace_root}/out.txt")
        finally:
            await env.stop()
        assert env.host_workspace == spec.workspace
        assert (spec.workspace / "out.txt").read_text(encoding="utf-8").strip() == "made"

    async def test_auto_on_the_framework_image_is_refused(self, tmp_path: Path) -> None:
        """Its WORKDIR *is* the bind-mount target, so `auto` resolves to a reserved path.

        A task that wants `working_dir` brings its own image, whose WORKDIR is its own.
        """
        env = DockerEnvironment(_spec(tmp_path, working_dir="auto"))
        with pytest.raises(BuildError, match="framework-reserved") as refused:
            await env.start()
        assert refused.value.boundary is FailureBoundary.TASK
        await env.stop()

    async def test_the_capture_tolerates_a_dangling_symlink(self, tmp_path: Path) -> None:
        """The capture copies a tree that holds a dangling link.

        An agent leaves whatever it leaves, and a link to a file it then removed must not make the
        copy-out fail — the workspace is evidence either way.
        """
        spec = _spec(tmp_path, working_dir="/root")
        env = DockerEnvironment(spec)
        await env.start()
        try:
            await env.exec("echo kept > /root/real.txt && ln -s /root/gone.txt /root/dangling")
        finally:
            await env.stop()
        assert (spec.workspace / "real.txt").read_text(encoding="utf-8").strip() == "kept"
        assert (spec.workspace / "dangling").is_symlink()

    async def test_a_hostile_tree_is_captured_without_its_secrets(self, tmp_path: Path) -> None:
        """A mode-000 `.ssh`, a `.netrc` with a hard link to it, and a FIFO: none lands (arch#docker).

        A mode-000 directory made a plain `docker cp` fail; the filtered capture takes it whole.
        """
        spec = _spec(tmp_path, working_dir="/root")
        env = DockerEnvironment(spec)
        await env.start()
        try:
            await env.exec(
                "mkdir -p /root/.ssh /root/locked /root/src && echo key > /root/.ssh/id_rsa && chmod 000 /root/.ssh"
                + " && echo secret > /root/.netrc && ln /root/.netrc /root/src/notes.txt && mkfifo /root/fifo"
                + " && echo data > /root/locked/data.txt && chmod 000 /root/locked && echo app > /root/app.py"
                + " && ln /root/app.py /root/app-link.py"
            )
        finally:
            await env.stop()
        assert env.capture_error is None
        assert (spec.workspace / "app.py").read_text(encoding="utf-8").strip() == "app"
        assert (spec.workspace / "app-link.py").read_text(encoding="utf-8").strip() == "app"
        assert (spec.workspace / "locked" / "data.txt").read_text(encoding="utf-8").strip() == "data"
        for dropped in (".ssh", ".netrc", "src/notes.txt", "fifo"):
            assert not (spec.workspace / dropped).exists(), dropped

    async def test_capturing_into_the_source_itself_is_not_destructive(self, tmp_path: Path) -> None:
        """A capture into its own source leaves the tree intact."""
        spec = _spec(tmp_path, working_dir="/root")
        env = DockerEnvironment(spec)
        await env.start()
        try:
            await env.exec("echo once > /root/only.txt")
            await env._capture_working_dir()
            await env._capture_working_dir()
        finally:
            await env.stop()
        assert (spec.workspace / "only.txt").read_text(encoding="utf-8").strip() == "once"

    async def test_the_capture_drops_a_credential_store(self, tmp_path: Path) -> None:
        """The capture extracts the tree through the denylist, so a harness login it names is never written."""
        spec = dataclasses.replace(_spec(tmp_path, working_dir="/root"), capture_ignore=harness_home_names())
        env = DockerEnvironment(spec)
        await env.start()
        try:
            await env.exec("mkdir -p /root/.claude && echo secret > /root/.claude/.credentials.json")
            await env.exec("echo work > /root/app.py")
        finally:
            await env.stop()
        assert (spec.workspace / "app.py").exists()
        assert not (spec.workspace / ".claude").exists()


class TestDiskLimit:
    async def test_a_limit_this_daemon_cannot_enforce_is_refused(self, tmp_path: Path) -> None:
        """Docker Desktop accepts a disk limit and ignores it.

        Either the daemon enforces the limit, or `start()` refuses. What it must never do is run
        a task that asked for a bound nothing applies.
        """
        env = DockerEnvironment(_spec(tmp_path, limits=ResourceLimits(max_disk_mb=64)))
        refusal: BuildError | None = None
        try:
            await env.start()
        except BuildError as exc:
            refusal = exc
        if refusal is not None:
            assert "max_disk_mb=64 is not enforced" in str(refusal)
            return
        try:
            measured = await env.exec("df -m / | awk 'NR==2 {print $2}'")
            assert int(measured.stdout.strip()) <= 64
        finally:
            await env.stop()


class TestCleanup:
    async def test_stopping_removes_the_container(self, tmp_path: Path) -> None:
        env = DockerEnvironment(_spec(tmp_path))
        await env.start()
        name = env.container
        await env.stop()
        listed = await env._docker("ps", "-aq", "--filter", f"name=^{name}$")
        assert listed.stdout.strip() == ""

    async def test_a_start_that_fails_leaves_nothing_running(self, tmp_path: Path, slept: list[float]) -> None:
        """An image nobody can pull fails at the pull, with the daemon's reason, before `docker run`."""
        env = DockerEnvironment(_spec(tmp_path, image="coder-eval-no-such-image:never"))
        with pytest.raises(BuildError, match=r"could not pull coder-eval-no-such-image:never: .+") as raised:
            await env.start()
        assert raised.value.boundary is FailureBoundary.SANDBOX
        assert len(slept) == INSTALL_RETRY.max_retries
        listed = await env._docker("ps", "-aq", "--filter", f"name=^{env.container}$")
        assert listed.stdout.strip() == ""

    async def test_a_run_that_creates_the_container_and_fails_leaves_nothing_behind(self, tmp_path: Path) -> None:
        """A file mounted over `/etc` passes `docker create` and fails the start of a named container."""
        mounted = tmp_path / "a-file"
        mounted.write_text("x", encoding="utf-8")
        docker = DockerDriverConfig(image=FRAMEWORK_IMAGE, extra_mounts=[f"{mounted}:/etc:ro"])
        spec = _spec(tmp_path)
        env = DockerEnvironment(dataclasses.replace(spec, sandbox=SandboxConfig(driver="docker", docker=docker)))
        with pytest.raises(BuildError, match=r"docker run failed for .+: .+"):
            await env.start()
        listed = await env._docker("ps", "-aq", "--filter", f"name=^{env.container}$")
        assert listed.stdout.strip() == ""
