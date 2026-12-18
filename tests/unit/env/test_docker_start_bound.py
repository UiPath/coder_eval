"""Container starts are bounded in each process, and a start waits its own timeout
(ADR 0010#container-starts-are-bounded)."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from coder_eval.env.docker_owner import UNREMOVED
from coder_eval.env.docker_proc import DOCKER_START_TIMEOUT_SECONDS, MAX_CONCURRENT_STARTS, start_slot
from coder_eval.env.protocol import BuildError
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
        try:
            with pytest.raises(BuildError, match="docker run failed"):
                await environment.start()
        finally:
            UNREMOVED.discard(environment.container)
        slot = start_slot()
        assert not slot.locked()
        assert all([await asyncio.wait_for(slot.acquire(), 1) for _ in range(MAX_CONCURRENT_STARTS)])
        for _ in range(MAX_CONCURRENT_STARTS):
            slot.release()

    async def test_the_run_and_its_removal_wait_the_start_timeout(self, tmp_path: Path) -> None:
        docker = FakeDocker({"--init": CommandResult(command="d", error="timed out")})
        environment = _env(tmp_path, docker)
        try:
            with pytest.raises(BuildError, match="timed out"):
                await environment.start()
        finally:
            UNREMOVED.discard(environment.container)
        waits = {call[:2]: timeout for call, timeout in zip(docker.calls, docker.timeouts, strict=True)}
        assert waits[("run", "-d")] == waits[("rm", "-f")] == DOCKER_START_TIMEOUT_SECONDS
        probes = [timeout for call, timeout in zip(docker.calls, docker.timeouts, strict=True) if "-x" in call]
        assert probes == [DOCKER_START_TIMEOUT_SECONDS], "the grader volume's probe starts a container too"
