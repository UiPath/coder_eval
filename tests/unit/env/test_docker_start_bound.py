"""Container starts are bounded in each process, a start waits its own timeout, and a start that
timed out runs once more (ADR 0010#container-starts-are-bounded)."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator, Sequence
from pathlib import Path
from typing import Any

import pytest

from coder_eval.env import docker as docker_module
from coder_eval.env.docker_image import GRADER_IMAGE
from coder_eval.env.docker_owner import LIVE_CONTAINERS, UNREMOVED
from coder_eval.env.docker_proc import DOCKER_START_TIMEOUT_SECONDS, MAX_CONCURRENT_STARTS, start_slot
from coder_eval.env.protocol import BuildError
from coder_eval.kernel.retry import TIMED_OUT_RETRY, RetryPolicy
from coder_eval.schema.records.execution import CommandResult
from tests.fakes import FakeDocker
from tests.unit.env.test_docker_unit import _env, _nothing


class _CountsStarts(FakeDocker):
    """A client that yields on every call, so concurrent starts overlap in each step and can be counted."""

    def __init__(self) -> None:
        super().__init__()
        self.in_flight = 0
        self.most = 0

    async def __call__(self, *args: str, **kwargs: Any) -> CommandResult:
        if args[:2] == ("run", "-d"):
            self.in_flight += 1
            self.most = max(self.most, self.in_flight)
            await asyncio.sleep(0.01)
        await asyncio.sleep(0)
        return await super().__call__(*args, **kwargs)


TIMED_OUT = CommandResult(command="d", error="timed out after 180s")
CONFLICT = CommandResult(command="d", exit_code=125, stderr="Conflict. The container name is already in use")


class _StartAnswers(FakeDocker):
    """A client whose `run -d` and `rm -f` calls answer from their own lists in order; past a list, they succeed.

    Each `run -d` call records whether the start slot was held, as ``held`` says.
    """

    def __init__(
        self, runs: Sequence[CommandResult] = (), removals: Sequence[CommandResult] = (), held: list[bool] | None = None
    ) -> None:
        super().__init__()
        self.runs = list(runs)
        self.removals = list(removals)
        self.held = held
        self.in_slot: list[bool] = []

    async def __call__(self, *args: str, **kwargs: Any) -> CommandResult:
        answer = await super().__call__(*args, **kwargs)
        if args[:2] == ("run", "-d"):
            if self.held is not None:
                self.in_slot.append(self.held[0])
            return self.runs.pop(0) if self.runs else answer
        if args[:2] == ("rm", "-f") and self.removals:
            return self.removals.pop(0)
        return answer

    def starts(self) -> list[tuple[str, ...]]:
        """The `run -d` and `rm -f` calls, in order."""
        return [call[:2] for call in self.calls if call[:2] in {("run", "-d"), ("rm", "-f")}]

    def names(self) -> list[str]:
        """The container that each `run -d` call names, and that each `rm -f` call removes, in order."""
        return [_named(call) for call in self.calls if call[:2] in {("run", "-d"), ("rm", "-f")}]


def _named(call: tuple[str, ...]) -> str:
    return call[call.index("--name") + 1] if call[:2] == ("run", "-d") else call[2]


class _MeetsTheFirstName(_StartAnswers):
    """A daemon that creates the first container after its client timed out, so a later `run -d` with
    that name conflicts."""

    def __init__(self) -> None:
        super().__init__(runs=[TIMED_OUT])
        self.first: str | None = None

    async def __call__(self, *args: str, **kwargs: Any) -> CommandResult:
        answer = await super().__call__(*args, **kwargs)
        if args[:2] != ("run", "-d"):
            return answer
        if self.first is None:
            self.first = _named(args)
            return answer
        return CONFLICT if _named(args) == self.first else answer


class _HangsOn(_StartAnswers):
    """A client whose first call that starts with ``prefix`` waits until it is cancelled; ``reached`` is set when it
    does, and ``hung_on`` names the container of that call."""

    def __init__(self, prefix: tuple[str, str], runs: Sequence[CommandResult] = ()) -> None:
        super().__init__(runs=runs)
        self.prefix = prefix
        self.reached = asyncio.Event()
        self.hung_on: str | None = None

    async def __call__(self, *args: str, **kwargs: Any) -> CommandResult:
        if args[:2] == self.prefix and self.hung_on is None:
            self.hung_on = _named(args)
            self.reached.set()
            await asyncio.Event().wait()
        return await super().__call__(*args, **kwargs)


class TestTheStartBound:
    async def test_no_more_than_the_bound_start_at_once(self, tmp_path: Path) -> None:
        docker = _CountsStarts()
        environments = [_env(tmp_path / str(i), docker) for i in range(MAX_CONCURRENT_STARTS + 3)]
        for environment in environments:
            environment._capture_working_dir = _nothing  # type: ignore[method-assign]

        async def start(environment: Any) -> None:
            await environment.start()
            docker.in_flight -= 1

        try:
            await asyncio.gather(*(start(environment) for environment in environments))
        finally:
            for environment in environments:
                await environment.stop()
        assert docker.most == MAX_CONCURRENT_STARTS

    async def test_a_failed_start_gives_its_slot_back(self, tmp_path: Path) -> None:
        docker = FakeDocker({"--init": CommandResult(command="d", exit_code=125, stderr="conflict")})
        environment = _env(tmp_path, docker)
        with pytest.raises(BuildError, match="docker run failed"):
            await environment.start()
        slot = start_slot()
        assert not slot.locked()
        assert all([await asyncio.wait_for(slot.acquire(), 1) for _ in range(MAX_CONCURRENT_STARTS)])
        for _ in range(MAX_CONCURRENT_STARTS):
            slot.release()

    async def test_the_run_and_its_removal_wait_the_start_timeout(self, tmp_path: Path) -> None:
        docker = FakeDocker({"--init": CommandResult(command="d", error="timed out")})
        environment = _env(tmp_path, docker)
        with pytest.raises(BuildError, match="timed out"):
            await environment.start()
        waits = {call[:2]: timeout for call, timeout in zip(docker.calls, docker.timeouts, strict=True)}
        assert waits[("run", "-d")] == waits[("rm", "-f")] == DOCKER_START_TIMEOUT_SECONDS
        probes = [timeout for call, timeout in zip(docker.calls, docker.timeouts, strict=True) if GRADER_IMAGE in call]
        assert probes == [DOCKER_START_TIMEOUT_SECONDS], "the grader volume's probe starts a container too"

    async def test_a_timed_out_start_runs_once_more_under_a_new_name(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        held = [False]

        @contextlib.asynccontextmanager
        async def slot() -> AsyncIterator[None]:
            held[0] = True
            try:
                yield
            finally:
                held[0] = False

        monkeypatch.setattr(docker_module, "start_slot", slot)
        docker = _StartAnswers(runs=[TIMED_OUT], held=held)
        environment = _env(tmp_path, docker)
        try:
            await environment.start()
            starts, names = docker.starts(), docker.names()
        finally:
            await environment.stop()
        assert starts == [("run", "-d"), ("rm", "-f"), ("run", "-d")]
        first, removed, second = names
        assert first != second
        assert removed == first
        assert first in UNREMOVED
        assert second not in UNREMOVED
        assert environment.container == second
        assert docker.in_slot == [True, True]
        assert RetryPolicy(max_retries=1, backoff_multiplier=1.0, initial_delay_s=0.0) == TIMED_OUT_RETRY

    async def test_a_start_that_always_times_out_runs_twice(self, tmp_path: Path) -> None:
        docker = _StartAnswers(runs=[TIMED_OUT, TIMED_OUT])
        environment = _env(tmp_path, docker)
        with pytest.raises(BuildError, match="timed out"):
            await environment.start()
        assert docker.starts().count(("run", "-d")) == 2
        first, second = docker.names()[0], docker.names()[2]
        assert {first, second} <= UNREMOVED
        assert first != environment.container == second
        assert environment.container not in LIVE_CONTAINERS

    @pytest.mark.parametrize(
        ("prefix", "runs"),
        [(("run", "-d"), []), (("rm", "-f"), [TIMED_OUT])],
        ids=["during-the-run", "during-the-abandon"],
    )
    async def test_a_start_cancelled_in_flight_leaves_its_name_to_the_exit_net(
        self, tmp_path: Path, prefix: tuple[str, str], runs: list[CommandResult]
    ) -> None:
        """The daemon can still create the container after the cancel, and nothing but the exit net removes it."""
        docker = _HangsOn(prefix, runs=runs)
        environment = _env(tmp_path, docker)
        start = asyncio.create_task(environment.start())
        await asyncio.wait_for(docker.reached.wait(), 5)
        start.cancel()
        with pytest.raises(asyncio.CancelledError):
            await start
        assert docker.hung_on in UNREMOVED
        assert docker.hung_on not in LIVE_CONTAINERS

    async def test_a_refused_start_runs_once(self, tmp_path: Path) -> None:
        docker = _StartAnswers(runs=[CONFLICT])
        environment = _env(tmp_path, docker)
        with pytest.raises(BuildError, match="docker run failed"):
            await environment.start()
        assert docker.starts() == [("run", "-d"), ("rm", "-f")]

    async def test_a_late_first_container_does_not_stop_the_second_start(self, tmp_path: Path) -> None:
        """The daemon made the first container after its removal, so a second run under that name would meet it."""
        docker = _MeetsTheFirstName()
        environment = _env(tmp_path, docker)
        try:
            await environment.start()
        finally:
            await environment.stop()
        assert docker.starts()[:3] == [("run", "-d"), ("rm", "-f"), ("run", "-d")]

    async def test_a_timed_out_start_whose_removal_failed_still_runs_again(self, tmp_path: Path) -> None:
        docker = _StartAnswers(runs=[TIMED_OUT], removals=[CommandResult(command="d", exit_code=1, stderr="busy")])
        environment = _env(tmp_path, docker)
        try:
            await environment.start()
            names = docker.names()
        finally:
            await environment.stop()
        assert docker.starts()[:3] == [("run", "-d"), ("rm", "-f"), ("run", "-d")]
        assert names[0] in UNREMOVED
        assert names[2] == environment.container != names[0]
