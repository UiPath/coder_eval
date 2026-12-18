"""`DockerEnvironment.spare` and the adapter mounts, inside a real container (docs/adr/0010).

The agent is uid 1000, so the hand-over runs its kill. Each sleeper is `sleep 3597`; the
container goes at `stop()`, and a sleeper with it.
"""

from __future__ import annotations

import dataclasses
from collections.abc import AsyncIterator, Callable
from pathlib import Path

import pytest

from coder_eval.env.build import WorkspaceBuild
from coder_eval.env.docker import DockerEnvironment
from coder_eval.env.ignore import effective_ignore_patterns
from coder_eval.env.protocol import AdapterFiles, EnvSpec, Process
from coder_eval.schema.inputs.container_paths import CONTAINER_ADAPTER_DIR
from tests.contract.env.conftest import DOCKER_USERS, docker_is_usable, with_agent_user


pytestmark = pytest.mark.docker

SLEEPER = ["sleep", "3597"]
LAUNCHER_TEXT = "print('the launcher')\n"
MODULE_TEXT = "ADAPTER = None\n"


@pytest.fixture
def usable() -> None:
    if (why := docker_is_usable()) is not None:
        pytest.skip(why)


def _adapter_files(tmp_path: Path) -> AdapterFiles:
    """An installed layout: `0644` files in `0755` directories, as a wheel or a checkout has them."""
    package = tmp_path / "installed" / "coder_eval_adapter"
    package.mkdir(parents=True)
    (package / "run.py").write_text(LAUNCHER_TEXT, encoding="utf-8")
    plugin = tmp_path / "installed" / "coder_eval_plugin"
    plugin.mkdir()
    (plugin / "adapter.py").write_text(MODULE_TEXT, encoding="utf-8")
    for directory in (tmp_path / "installed", package, plugin):
        directory.chmod(0o755)
    for file in (package / "run.py", plugin / "adapter.py"):
        file.chmod(0o644)
    return AdapterFiles(package_dir=package, module_file=plugin / "adapter.py")


@pytest.fixture
async def env(usable: None, spec: Callable[..., EnvSpec], tmp_path: Path) -> AsyncIterator[DockerEnvironment]:
    """A started container whose agent is uid 1000, with the adapter files mounted."""
    base = with_agent_user(spec(), DOCKER_USERS["docker"])
    environment = DockerEnvironment(dataclasses.replace(base, adapter=_adapter_files(tmp_path)))
    await environment.start()
    try:
        yield environment
    finally:
        await environment.stop()


def _build(env: DockerEnvironment) -> WorkspaceBuild:
    return WorkspaceBuild(
        root=env.workspace_root, scratch=env.scratch_root, ignore=effective_ignore_patterns(()), home="/root"
    )


async def _sleepers(env: DockerEnvironment) -> tuple[Process, Process]:
    spared = await env.exec_stream(SLEEPER, as_agent=True)
    other = await env.exec_stream(SLEEPER, as_agent=True)
    assert spared.inner_pid is not None
    assert spared.start_ticks is not None
    return spared, other


class TestTheSpare:
    async def test_a_sweep_kills_the_other_and_leaves_the_spared_one(self, env: DockerEnvironment) -> None:
        spared, other = await _sleepers(env)
        env.spare(spared)
        killed = (await env.sweep()).pids
        assert other.inner_pid in killed
        assert spared.inner_pid not in killed
        assert await env.is_alive(spared)

    async def test_the_hand_overs_kill_spares_it(self, env: DockerEnvironment) -> None:
        spared, other = await _sleepers(env)
        env.spare(spared)
        await env.hand_over(_build(env))
        assert await env.is_alive(spared)
        assert not await env.is_alive(other)

    async def test_a_forged_identity_is_not_spared(self, env: DockerEnvironment) -> None:
        """The same pid with other start ticks is what a recycled pid looks like."""
        spared, _ = await _sleepers(env)
        env.spare(Process(proc=spared.proc, inner_pid=spared.inner_pid, start_ticks="0"))
        assert spared.inner_pid in (await env.sweep()).pids
        assert not await env.is_alive(spared)

    async def test_stop_removes_it_with_the_container(self, usable: None, env: DockerEnvironment) -> None:
        spared, _ = await _sleepers(env)
        env.spare(spared)
        await env.stop()
        listed = await env._docker("ps", "-aq", "--filter", f"name=^{env.container}$")
        assert listed.stdout.strip() == ""


class TestTheAdapterMounts:
    async def test_the_agent_reads_both_files(self, env: DockerEnvironment) -> None:
        runtime = env.adapter_runtime
        for path, text in ((runtime.launcher, LAUNCHER_TEXT), (runtime.module, MODULE_TEXT)):
            read = await env.exec(["cat", path], as_agent=True)
            assert (read.exit_code, read.stdout) == (0, text), read.stderr

    @pytest.mark.parametrize(
        "target",
        [f"{CONTAINER_ADAPTER_DIR}/coder_eval_adapter/planted.py", f"{CONTAINER_ADAPTER_DIR}/adapter.py"],
        ids=["package", "module"],
    )
    @pytest.mark.parametrize("as_agent", [True, False], ids=["agent", "root"])
    async def test_neither_mount_is_writable(self, env: DockerEnvironment, target: str, as_agent: bool) -> None:
        planted = await env.exec(["touch", target], as_agent=as_agent)
        assert planted.exit_code != 0
