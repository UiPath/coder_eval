"""Fixtures for the registry suite: install a fake entry point, then put the real six back."""

from __future__ import annotations

import importlib.metadata
from collections.abc import AsyncIterator, Callable, Iterator, Mapping, Sequence
from pathlib import Path
from typing import Any

import pytest

from coder_eval.env.local import LocalEnvironment
from coder_eval.env.protocol import Environment, EnvSpec
from coder_eval.env.recorder import RecorderLog
from coder_eval.harness.attempt import RunnerBudgets
from coder_eval.harness.base import Harness
from coder_eval.harness.follow import Follower, FollowSink
from coder_eval.harness.launch import FollowedFile, LaunchSpec
from coder_eval.harness.lines import LineWriter
from coder_eval.harness.registry import HARNESS_GROUP, load_harnesses
from coder_eval.harness.registry import _reset_for_tests as reset_registry
from coder_eval.harness.runner import TurnRunner
from coder_eval.kernel.ports import LiveVerdict
from coder_eval.schema.inputs.agent_config import _reset_kind_configs as reset_kind_configs
from coder_eval.schema.inputs.enums import PreservationMode
from coder_eval.schema.inputs.harness_contract import HarnessContract
from coder_eval.schema.inputs.limits import RunLimits
from coder_eval.schema.inputs.sandbox import SandboxConfig
from coder_eval.schema.records.extension import Requested
from coder_eval.schema.records.stream import HarnessLine, RunnerLine
from coder_eval.testing.conformance import conformance_spec, write_fake_cli
from coder_eval_claude import launch as claude_launch
from tests.hermetic import hermetic_path
from tests.unit.harness.fake_harness import BODIES, FAKE_EXECUTABLE, FAKE_VERSION, FakeAgentConfig


FAKE_MODULE = "tests.unit.harness.fake_harness"
"""Where a fake `EntryPoint` points: a real module, loaded the way a real plugin is."""

KILLED = ["attempt_started", "process_spawned", "interrupt_sent", "reap_done", "process_exited", "attempt_ended"]
"""One attempt the runner ended itself: the interrupt, then the reap's two lines, then the exit."""

type Install = Callable[[Sequence[importlib.metadata.EntryPoint]], Mapping[str, type[Harness]]]


def entry_point(name: str, attribute: str, module: str = FAKE_MODULE) -> importlib.metadata.EntryPoint:
    """One entry point in the harness group, built the way `importlib.metadata` builds them."""
    return importlib.metadata.EntryPoint(name=name, value=f"{module}:{attribute}", group=HARNESS_GROUP)


def _restore() -> None:
    reset_registry()
    reset_kind_configs()
    load_harnesses()


@pytest.fixture(autouse=True)
def non_root_host(monkeypatch: pytest.MonkeyPatch) -> None:
    """A host uid of 1000, so a Claude Code launch on a root host is not refused."""
    monkeypatch.setattr(claude_launch, "_host_uid", lambda: 1000)


@pytest.fixture
def installed() -> Iterator[Install]:
    """Load exactly the entry points a case names, then restore the real six afterwards."""

    def install(points: Sequence[importlib.metadata.EntryPoint]) -> Mapping[str, type[Harness]]:
        return load_harnesses(entry_points=lambda group: list(points) if group == HARNESS_GROUP else [])

    reset_registry()
    reset_kind_configs()
    try:
        yield install
    finally:
        _restore()


@pytest.fixture
def real_registry() -> Iterator[None]:
    """A case that resets the registry itself, with the real six restored afterwards."""
    try:
        yield
    finally:
        _restore()


def env_spec(tmp_path: Path, *, task_id: str = "unit/harness") -> EnvSpec:
    """The spec every environment these suites build shares: nothing of the host's own in it."""
    return EnvSpec(
        workspace=tmp_path / "workspace",
        preservation=PreservationMode.NONE,
        sandbox=SandboxConfig(),
        task_id=task_id,
        capture_ignore=frozenset(),
        environ={"PATH": hermetic_path(), "HOME": str(tmp_path / "home")},
    )


def local_environment(tmp_path: Path, *, task_id: str = "unit/harness") -> LocalEnvironment:
    """A local environment over ``tmp_path``, with nothing of the host's own environment in it."""
    return LocalEnvironment(env_spec(tmp_path, task_id=task_id))


@pytest.fixture
async def env(tmp_path: Path) -> AsyncIterator[LocalEnvironment]:
    """A started local environment over ``tmp_path``, stopped however the test ends.

    A scenario that ends leaves no child: the sweep after a passing test is what says so, for
    every case in every suite this fixture serves.
    """
    environment = local_environment(tmp_path)
    await environment.start()
    try:
        yield environment
        assert (await environment.sweep()).count == 0, "the scenario left a child process behind"
    finally:
        await environment.stop()


def install_fake(directory: Path, scenario: str, *, version: str = FAKE_VERSION) -> Path:
    """Write one scenario's child as `fake-cli` in ``directory``."""
    return write_fake_cli(directory, FAKE_EXECUTABLE, body=BODIES[scenario], version=version)


def spec_for(
    environment: Environment,
    directory: Path,
    *,
    prompt: str = "go",
) -> LaunchSpec:
    """The `LaunchSpec` the runner's own suites drive, with the fake first on PATH."""
    return conformance_spec(
        FakeAgentConfig(),
        workspace_cwd=str(environment.workspace_root),
        prompt=prompt,
        path_prepend=(str(directory),),
    )


def runner_for(
    harness: Harness,
    environment: Environment,
    directory: Path,
    *,
    lines: list[HarnessLine | RunnerLine],
    budgets: RunnerBudgets | None = None,
    limits: RunLimits | None = None,
    armed: Sequence[LiveVerdict] = (),
    jitter: Callable[[], float] = lambda: 0.0,
    recorder: RecorderLog | None = None,
    retries: bool = True,
    contract: HarnessContract | None = None,
) -> TurnRunner:
    """A runner collecting every line into ``lines``, with the fake directory on PATH, under ``contract``
    (the harness's class constant by default)."""
    return TurnRunner(
        harness,
        environment,
        requested=Requested(model="fake/model"),
        contract=contract if contract is not None else type(harness).contract,
        limits=limits,
        armed=armed,
        stream=lines.append,
        budgets=budgets if budgets is not None else RunnerBudgets(interrupt_seconds=0.5, reap_seconds=0.5),
        path_prepend=(str(directory),),
        jitter=jitter,
        recorder=recorder,
        retries=retries,
    )


class CountingFollower(Follower):
    """A `Follower` that counts its `poll` and `read` calls and then does what the real one does.

    A `poll` reads through `read`, so ``reads`` counts the reads of a poll too.
    """

    def __init__(self, env: Environment, writer: LineWriter) -> None:
        super().__init__(env, writer)
        self.polls = 0
        self.reads = 0

    async def poll(self, follow: tuple[FollowedFile, ...], sink: FollowSink) -> None:
        self.polls += 1
        await super().poll(follow, sink)

    async def read(self, follow: tuple[FollowedFile, ...], sink: FollowSink, *, final: bool = False) -> None:
        self.reads += 1
        await super().read(follow, sink, final=final)


def events(lines: Sequence[HarnessLine | RunnerLine]) -> list[str]:
    """The runner events in order, with every harness line collapsed to its ``src``."""
    return [line.src if isinstance(line, HarnessLine) else line.event for line in lines]


def runner_events(lines: Sequence[HarnessLine | RunnerLine]) -> list[str]:
    """The runner's OWN lines in order, with the harness lines dropped.

    What a scenario pins: where a teed line falls between two runner events depends on when the
    pipe delivered it, but the runner's own order is the decision sequence and never races.
    """
    return [line.event for line in lines if not isinstance(line, HarnessLine)]


def sources(lines: Sequence[HarnessLine | RunnerLine]) -> list[str]:
    """The ``src`` of every harness line, in order."""
    return [line.src for line in lines if isinstance(line, HarnessLine)]


def record_as_agent(monkeypatch: pytest.MonkeyPatch) -> list[bool]:
    """Every `exec_stream` the local driver serves, by whether it was the agent's."""
    seen: list[bool] = []
    real = LocalEnvironment.exec_stream

    async def recorded(self: LocalEnvironment, cmd: Any, **kwargs: Any) -> Any:
        seen.append(kwargs.get("as_agent", False))
        return await real(self, cmd, **kwargs)

    monkeypatch.setattr(LocalEnvironment, "exec_stream", recorded)
    return seen
