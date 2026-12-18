"""`DockerEnvironment.hand_over` and the agent's uid, against a real container (docs/adr/0010).

Every case runs the agent's commands with ``as_agent=True`` and the framework's without, as the
pipeline does, and reads owners on the grader layer, whatever the image's own `stat` is.
"""

from __future__ import annotations

import contextlib
import dataclasses
import shlex
from collections.abc import AsyncIterator, Callable
from pathlib import Path, PurePosixPath

import pytest

from coder_eval.env.build import WorkspaceBuild
from coder_eval.env.docker import DockerEnvironment
from coder_eval.env.docker_image import handed_over_tag
from coder_eval.env.home import HomeStep
from coder_eval.env.ignore import effective_ignore_patterns
from coder_eval.env.protocol import EnvError, Environment, EnvSpec, interrupt_then_reap, stage_config_files
from tests.contract.env.conftest import FRAMEWORK_IMAGE, build_environment, docker_is_usable


pytestmark = pytest.mark.docker

HOME = "/root"
UID = "1000"
SEED = f"mkdir -p {HOME}/churn && i=0; while [ $i -lt 400 ]; do touch {HOME}/churn/f$i; i=$((i+1)); done"
CHURN = f"cd {HOME}/churn && while :; do for i in 1 2 3 4 5 6 7 8 9; do touch a$i.sending; done; rm -f a*.sending; done"


@pytest.fixture
def usable() -> None:
    if (why := docker_is_usable()) is not None:
        pytest.skip(why)


async def _started(driver: str, spec: EnvSpec) -> Environment:
    environment = build_environment(driver, spec)
    await environment.start()
    return environment


@pytest.fixture
async def env(usable: None, spec: Callable[..., EnvSpec]) -> AsyncIterator[Environment]:
    """A started container whose agent is uid 1000."""
    environment = await _started("docker", spec())
    try:
        yield environment
    finally:
        await environment.stop()


def _build(env: Environment, *, home: str | None = HOME) -> WorkspaceBuild:
    return WorkspaceBuild(
        root=env.workspace_root, scratch=env.scratch_root, ignore=effective_ignore_patterns(()), home=home
    )


async def _owner(env: Environment, path: str) -> str:
    """The numeric owner of ``path`` itself, a link not followed, read by the grader's `stat`."""
    assert isinstance(env, DockerEnvironment)
    done = await env._grader(f"stat -c %u {shlex.quote(path)}")
    assert done.exit_code == 0, done.stderr
    return done.stdout.strip()


async def _as_agent(env: Environment, script: str) -> int | None:
    return (await env.exec(["sh", "-c", script], timeout_seconds=30, as_agent=True)).exit_code


def _recorder(tmp_path: Path) -> Path:
    """A staged recorder tree, as `RecordCliStep` materialises one: a shim and the seeded log."""
    staged = tmp_path / "recorder"
    staged.mkdir()
    (staged / "tool").write_text("#!/bin/sh\necho recorded\n", encoding="utf-8")
    (staged / "calls.jsonl").write_text("", encoding="utf-8")
    return staged


class TestTheAgentsUser:
    async def test_the_agent_is_the_uid_and_the_framework_is_not(self, env: Environment) -> None:
        agent = await env.exec(["id", "-u"], timeout_seconds=30, as_agent=True)
        framework = await env.exec(["id", "-u"], timeout_seconds=30)
        assert (agent.stdout.strip(), framework.stdout.strip()) == (UID, "0")

    async def test_the_uid_cannot_signal_a_root_process(self, env: Environment) -> None:
        """The sweep stays root's: the agent cannot end what the framework runs."""
        framework = await env.exec_stream(["sleep", "300"])
        try:
            assert framework.inner_pid is not None
            assert await _as_agent(env, f"kill {framework.inner_pid}") != 0
            assert await env.is_alive(framework)
        finally:
            await interrupt_then_reap(env, framework, interrupt_seconds=1, reap_seconds=5)


class TestAfterTheHandOver:
    async def test_a_file_that_root_deletes_during_the_walk_does_not_fail_it(self, env: Environment) -> None:
        """`uip` deletes its telemetry files as root in the background."""
        seeded = await env.exec(["sh", "-c", SEED])
        assert seeded.exit_code == 0, seeded.stderr
        churn = await env.exec_stream(["sh", "-c", CHURN])
        try:
            for _ in range(10):
                await env.exec(["chown", "-R", "0:0", f"{HOME}/churn"])
                await env.hand_over(_build(env))
        finally:
            await interrupt_then_reap(env, churn, interrupt_seconds=1, reap_seconds=5)

    async def test_the_agent_writes_its_workspace_home_and_the_homes_own_state(self, env: Environment) -> None:
        await env.hand_over(_build(env))
        root = env.workspace_root
        assert await _as_agent(env, f"touch {root}/made && mkdir -p {HOME}/.claude && touch {HOME}/.claude/x") == 0
        assert await _as_agent(env, f"mkdir -p {HOME}/.config/new && touch {HOME}/.config/new/x") == 0
        # Owners inside the bind mount are the host's to report (Docker Desktop maps them), so the
        # owner is read in HOME, which lives in the container's own layer.
        assert await _owner(env, f"{HOME}/.claude/x") == UID

    async def test_the_recorder_log_is_the_agents_and_its_shims_stay_roots(
        self, env: Environment, tmp_path: Path
    ) -> None:
        recorder = f"{env.scratch_root}/recorder"
        await env.upload(_recorder(tmp_path), recorder, mode=0o755)
        assert await _owner(env, f"{recorder}/tool") == "0"
        await env.hand_over(_build(env))
        assert await _as_agent(env, f"echo call >> {recorder}/calls.jsonl") == 0
        assert await _as_agent(env, f"echo forged > {recorder}/tool") != 0
        assert await _owner(env, f"{recorder}/tool") == "0"

    async def test_a_root_only_directory_stays_unreadable(self, env: Environment) -> None:
        await env.exec(["sh", "-c", "mkdir -p /opt/secret && echo s > /opt/secret/a && chmod 700 /opt/secret"])
        await env.hand_over(_build(env))
        assert await _as_agent(env, "cat /opt/secret/a") != 0

    async def test_a_planted_symlink_does_not_hand_over_its_target(self, env: Environment) -> None:
        await env.hand_over(_build(env))
        assert await _as_agent(env, f"ln -s /etc/passwd {env.workspace_root}/link") == 0
        await env.hand_over(_build(env))
        assert await _owner(env, "/etc/passwd") == "0"
        assert await _owner(env, f"{env.workspace_root}/link") == UID

    async def test_a_hard_link_to_a_root_file_is_not_handed_over(self, env: Environment) -> None:
        """A root-made hard link in HOME (the agent cannot make one: `protected_hardlinks`)."""
        await env.exec(["ln", "/etc/shadow", f"{HOME}/shadow-link"])
        await env.hand_over(_build(env))
        assert await _owner(env, "/etc/shadow") == "0"

    async def test_no_agent_process_outlives_the_hand_over(self, env: Environment) -> None:
        """A live uid process could swap a directory for a link while root walks the tree."""
        agent = await env.exec_stream(["sleep", "300"], as_agent=True)
        await env.hand_over(_build(env))
        assert not await env.is_alive(agent)

    async def test_a_read_only_mount_under_home_is_left_alone(
        self, usable: None, spec: Callable[..., EnvSpec], tmp_path: Path
    ) -> None:
        """`extra_mounts` destinations are the host's: the walk prunes them, `ro` or not."""
        mounted = tmp_path / "aws"
        mounted.mkdir()
        (mounted / "config").write_text("[default]\n", encoding="utf-8")
        base = spec()
        docker = base.sandbox.docker.model_copy(update={"extra_mounts": [f"{mounted}:{HOME}/.aws:ro"]})
        environment = await _started(
            "docker", dataclasses.replace(base, sandbox=base.sandbox.model_copy(update={"docker": docker}))
        )
        try:
            await environment.hand_over(_build(environment))
            assert await _owner(environment, f"{HOME}/.aws/config") != UID
        finally:
            await environment.stop()

    async def test_a_home_that_is_a_symlink_hands_over_only_the_link(self, env: Environment) -> None:
        await env.exec(["ln", "-s", "/etc", "/tmp/linked-home"])  # noqa: S108 — inside the container
        await env.hand_over(_build(env, home="/tmp/linked-home"))  # noqa: S108 — inside the container
        assert await _owner(env, "/etc") == "0"
        assert await _owner(env, "/tmp/linked-home") == UID  # noqa: S108 — inside the container

    async def test_a_config_file_staged_after_it_is_readable_by_the_agent(self, env: Environment) -> None:
        """A launch's config file lands during the turn with the host's owner (`docker cp`)."""
        await env.hand_over(_build(env))
        await stage_config_files(env, [(f"{HOME}/.config/launch/prompt.md", b"be brief")])
        done = await env.exec(["cat", f"{HOME}/.config/launch/prompt.md"], timeout_seconds=30, as_agent=True)
        assert done.stdout == "be brief"


class TestAPlantedLink:
    async def test_a_config_file_written_through_a_planted_link_changes_nothing_of_roots(
        self, env: Environment
    ) -> None:
        """The launch writes it as the agent, so the link gets only the agent's rights."""
        await env.hand_over(_build(env))
        before = await env.read("/etc/passwd")
        prompt = f"{HOME}/.config/launch/prompt.md"
        assert await _as_agent(env, f"mkdir -p {HOME}/.config/launch && ln -s /etc/passwd {prompt}") == 0
        with contextlib.suppress(EnvError):
            await stage_config_files(env, [(prompt, b"be brief")])
        assert await env.read("/etc/passwd") == before
        assert await _owner(env, "/etc/passwd") == "0"


class TestTheDiff:
    async def test_a_uid_cycle_adds_no_changed_path_outside_home(
        self, usable: None, spec: Callable[..., EnvSpec], tmp_path: Path
    ) -> None:
        """The hand-over changes owners inside HOME by design; nothing outside it may move."""
        host_home = tmp_path / "host-home"
        (host_home / ".claude").mkdir(parents=True)
        (host_home / ".claude" / "settings.json").write_text("{}", encoding="utf-8")
        outside: list[list[str]] = []
        for driver in ("docker-root", "docker"):
            environment = await _started(driver, spec())
            try:
                build = _build(environment, home=None)
                await HomeStep(host_home, copies=(".claude/settings.json",)).apply(environment, build)
                await environment.hand_over(build)
                assert await _as_agent(environment, "true") == 0
                await environment.sweep()
                changed = await environment.diff()
                assert changed is not None
                outside.append([path for path in changed if not PurePosixPath(path).is_relative_to(HOME)])
            finally:
                await environment.stop()
        assert outside[0] == outside[1]


async def _created(env: DockerEnvironment, image: str) -> str:
    inspected = await env._docker("image", "inspect", "--format", "{{.Created}}", image)
    assert inspected.exit_code == 0, inspected.stderr
    return inspected.stdout.strip()


class TestTheHandedOverImage:
    """A uid container runs a committed image whose HOME is already the uid's."""

    async def test_a_second_environment_on_the_same_image_and_uid_reuses_the_tag(
        self, env: Environment, spec: Callable[..., EnvSpec]
    ) -> None:
        assert isinstance(env, DockerEnvironment)
        assert env.image_digest is not None
        tag = handed_over_tag(env.image_digest, int(UID))
        before = await _created(env, tag)
        second = await _started("docker", spec())
        try:
            assert second.image_digest == env.image_digest
            assert await _created(env, tag) == before
        finally:
            await second.stop()

    async def test_the_image_home_is_the_uids_and_the_hand_over_leaves_it_unchanged(self, env: Environment) -> None:
        """Only what the framework wrote is chowned: an image HOME entry is not in the diff.

        `.cache` is left out because the diff masks it, so it could not show a change.
        """
        assert isinstance(env, DockerEnvironment)
        listed = await env._docker("run", "--rm", "--entrypoint", "sh", FRAMEWORK_IMAGE, "-c", "ls -A /root")
        entries = [name for name in listed.stdout.split() if name != ".cache"]
        assert entries, listed.stderr
        own = f"{HOME}/{entries[0]}"
        await env.hand_over(_build(env))
        assert await _owner(env, own) == UID
        changed = await env.diff()
        assert changed is not None
        assert not [path for path in changed if PurePosixPath(path).is_relative_to(own)]
