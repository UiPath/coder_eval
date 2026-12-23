"""Containment under docker: an adapter that blocks its own loop stops only its own replicate.

Two replicates share this test's event loop, each in its own container. Replicate A's fake
adapter blocks its event loop with `time.sleep` in turn 1, as a vendor SDK's synchronous call
would; replicate B runs two turns beside it. No model: the adapters are scripted. The image is
the framework image with the kit (`make docker-image`).
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
from collections.abc import AsyncIterator
from pathlib import Path

import pytest

from coder_eval.env.docker import DockerEnvironment
from coder_eval.env.protocol import AdapterFiles
from coder_eval.harness.attempt import AttemptResult, RunnerBudgets
from coder_eval.harness.runner import TurnRunner
from coder_eval.schema.inputs.sandbox import DockerDriverConfig, SandboxConfig
from coder_eval.schema.records.common import Outcome
from coder_eval.schema.records.extension import Requested
from coder_eval.schema.records.stream import AttemptEnded, HarnessLine, ProcessSpawned, ReapDone, RunnerLine
from coder_eval.testing import write_fake_adapter
from coder_eval.testing.conformance import conformance_spec
from tests.contract.env.conftest import DOCKER_USERS, FRAMEWORK_IMAGE, docker_is_usable, with_agent_user
from tests.factories import env_spec
from tests.hermetic import hermetic_path
from tests.unit.harness.fake_adapter_harness import CLEAN, PACKAGE_DIR, FakeAdapterHarness
from tests.unit.harness.fake_harness import FakeAgentConfig


pytestmark = pytest.mark.docker

BUDGETS = RunnerBudgets(turn_timeout_s=4.0, interrupt_seconds=1.0, reap_seconds=1.0)
SLACK_SECONDS = 2.0
"""What the retire may take past the turn budget and both kill budgets."""

LONGEST_GAP_SECONDS = 0.5
"""The longest a 10 ms host ticker may wait; the spike measured 14-57 ms."""

TICK_SECONDS = 0.01

BLOCKS_ITS_LOOP_ON_TURN_ONE = "if turn.turn == 1:\n    time.sleep(3600)\n" + CLEAN

REQUESTS_IN_THE_CONTAINER = "/tmp/coder-eval-fake-requests.jsonl"  # noqa: S108 — a path inside the container
"""Where the fake adapter records its requests: the module mount is read-only."""


@pytest.fixture
def usable() -> None:
    if (why := docker_is_usable()) is not None:
        pytest.skip(why)


def _installed(directory: Path, body: str) -> AdapterFiles:
    """A fake adapter file that the container's agent can read: `0644` in a `0755` directory."""
    module = write_fake_adapter(directory, body, requests_file=REQUESTS_IN_THE_CONTAINER)
    directory.chmod(0o755)
    module.chmod(0o644)
    return AdapterFiles(PACKAGE_DIR, module)


class Ticker:
    """A host task that wakes every 10 ms; the longest gap says whether the loop froze."""

    def __init__(self) -> None:
        self.longest = 0.0
        self._task: asyncio.Task[None] | None = None

    async def _run(self) -> None:
        loop = asyncio.get_running_loop()
        while True:
            before = loop.time()
            await asyncio.sleep(TICK_SECONDS)
            self.longest = max(self.longest, loop.time() - before - TICK_SECONDS)

    @contextlib.asynccontextmanager
    async def running(self) -> AsyncIterator[Ticker]:
        self._task = asyncio.create_task(self._run())
        try:
            yield self
        finally:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task


@contextlib.asynccontextmanager
async def _container(tmp_path: Path, name: str, body: str) -> AsyncIterator[DockerEnvironment]:
    base = env_spec(
        tmp_path / name,
        sandbox=SandboxConfig(docker=DockerDriverConfig(image=FRAMEWORK_IMAGE)),
        task_id=f"contract/adapter-{name}",
        environ={"PATH": hermetic_path(), "HOME": str(tmp_path / name)},
    )
    spec = dataclasses.replace(
        with_agent_user(base, DOCKER_USERS["docker"]), adapter=_installed(tmp_path / f"{name}-fake", body)
    )
    environment = DockerEnvironment(spec)
    await environment.start()
    try:
        yield environment
    finally:
        await environment.stop()


async def _two_turns(environment: DockerEnvironment, lines: list[HarnessLine | RunnerLine]) -> list[AttemptResult]:
    runner = TurnRunner(
        FakeAdapterHarness(),
        environment,
        requested=Requested(model="fake/model"),
        contract=FakeAdapterHarness.contract,
        limits=None,
        armed=(),
        stream=lines.append,
        budgets=BUDGETS,
        retries=False,
    )
    await runner.open()
    spec = conformance_spec(FakeAgentConfig(), workspace_cwd=str(environment.workspace_root))
    try:
        return [await runner.run_turn(spec), await runner.run_turn(spec)]
    finally:
        await runner.close()


async def test_a_blocked_adapter_stops_only_its_own_replicate(usable: None, tmp_path: Path) -> None:
    lines_a: list[HarnessLine | RunnerLine] = []
    lines_b: list[HarnessLine | RunnerLine] = []
    async with (
        _container(tmp_path, "a", BLOCKS_ITS_LOOP_ON_TURN_ONE) as env_a,
        _container(tmp_path, "b", CLEAN) as env_b,
        Ticker().running() as ticker,
    ):
        blocked, other = await asyncio.gather(_two_turns(env_a, lines_a), _two_turns(env_b, lines_b))
    assert [turn.line.outcome for turn in other] == [Outcome.COMPLETED, Outcome.COMPLETED]
    assert [turn.line.outcome for turn in blocked] == [Outcome.TIMEOUT, Outcome.COMPLETED]
    spawned = [line for line in lines_a if isinstance(line, ProcessSpawned)]
    assert [line.turn for line in spawned] == [1, 2]
    assert spawned[0].pid != spawned[1].pid
    (reaped,) = [line for line in lines_a if isinstance(line, ReapDone)]
    assert reaped.signal == "SIGKILL"
    ended = next(line for line in lines_a if isinstance(line, AttemptEnded))
    took = (ended.t - spawned[0].t).total_seconds()
    assert took <= BUDGETS.turn_timeout_s + BUDGETS.interrupt_seconds + BUDGETS.reap_seconds + SLACK_SECONDS
    assert ticker.longest < LONGEST_GAP_SECONDS, f"the host loop froze for {ticker.longest:.3f}s"
    assert len([line for line in lines_b if isinstance(line, ProcessSpawned)]) == 1
