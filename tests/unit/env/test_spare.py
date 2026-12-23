"""`LocalEnvironment.spare`: the one process a sweep leaves alive, and `adapter_runtime`.

Each sleeper is `sleep 3597`, a tag no other test spawns, and each test kills only the pids it
spawned, in a `finally`.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import sys
import sysconfig
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import pytest

from coder_eval.env.host import POSIX
from coder_eval.env.local import LocalEnvironment
from coder_eval.env.protocol import DEVNULL, AdapterFiles, AdapterRuntime, EnvError, EnvSpec, Process
from tests.factories import env_spec
from tests.process import gone


pytestmark = pytest.mark.skipif(not POSIX, reason="the local sweep kills a POSIX process group")

SLEEPER = ["sleep", "3597"]
REAP_SECONDS = 5.0


def _spec(tmp_path: Path, *, adapter: AdapterFiles | None = None) -> EnvSpec:
    return env_spec(tmp_path, environ={"PATH": os.environ["PATH"]}, adapter=adapter)


@asynccontextmanager
async def _killed_at_the_end(procs: list[Process]) -> AsyncIterator[None]:
    try:
        yield
    finally:
        for proc in procs:
            with contextlib.suppress(ProcessLookupError):
                proc.proc.kill()
            await _reaped(proc)


@asynccontextmanager
async def _started(tmp_path: Path) -> AsyncIterator[LocalEnvironment]:
    environment = LocalEnvironment(_spec(tmp_path))
    await environment.start()
    try:
        yield environment
    finally:
        await environment.stop()


async def _reaped(proc: Process) -> None:
    await asyncio.wait_for(proc.wait(), REAP_SECONDS)


class TestTheSpare:
    async def test_a_sweep_leaves_the_spared_process_alive_and_kills_the_other(self, tmp_path: Path) -> None:
        procs: list[Process] = []
        async with _killed_at_the_end(procs), _started(tmp_path) as environment:
            procs += [await environment.exec_stream(SLEEPER), await environment.exec_stream(SLEEPER)]
            spared, other = procs
            environment.spare(spared)
            assert (await environment.sweep()).pids == (other.pid,)
            await _reaped(other)
            assert await environment.is_alive(spared)
            assert not gone(spared.pid)

    async def test_a_second_sweep_still_spares_it(self, tmp_path: Path) -> None:
        procs: list[Process] = []
        async with _killed_at_the_end(procs), _started(tmp_path) as environment:
            procs.append(spared := await environment.exec_stream(SLEEPER))
            environment.spare(spared)
            assert (await environment.sweep()).count == 0
            assert (await environment.sweep()).count == 0
            assert not gone(spared.pid)

    async def test_spare_none_gives_it_back_to_the_sweep(self, tmp_path: Path) -> None:
        procs: list[Process] = []
        async with _killed_at_the_end(procs), _started(tmp_path) as environment:
            procs.append(spared := await environment.exec_stream(SLEEPER))
            environment.spare(spared)
            environment.spare(None)
            assert (await environment.sweep()).pids == (spared.pid,)
            await _reaped(spared)

    async def test_stop_kills_the_spared_process(self, tmp_path: Path) -> None:
        procs: list[Process] = []
        async with _killed_at_the_end(procs):
            environment = LocalEnvironment(_spec(tmp_path))
            await environment.start()
            try:
                procs.append(spared := await environment.exec_stream(SLEEPER))
                environment.spare(spared)
            finally:
                await environment.stop()
            await _reaped(spared)
            assert gone(spared.pid)

    async def test_a_process_the_environment_did_not_spawn_is_refused(self, tmp_path: Path) -> None:
        foreign = Process(proc=await asyncio.create_subprocess_exec(*SLEEPER, stdin=DEVNULL))
        async with _killed_at_the_end([foreign]), _started(tmp_path) as environment:
            with pytest.raises(EnvError, match="did not spawn"):
                environment.spare(foreign)


class TestTheAdapterRuntime:
    def test_the_host_interpreter_runs_the_installed_files_in_place(self, tmp_path: Path) -> None:
        adapter = AdapterFiles(package_dir=tmp_path / "coder_eval_adapter", module_file=tmp_path / "adapter.py")
        assert LocalEnvironment(_spec(tmp_path, adapter=adapter)).adapter_runtime == AdapterRuntime(
            python=sys.executable,
            site_packages=sysconfig.get_paths()["purelib"],
            launcher=str(tmp_path / "coder_eval_adapter" / "run.py"),
            module=str(tmp_path / "adapter.py"),
        )

    def test_no_adapter_files_is_no_adapter_runtime(self, tmp_path: Path) -> None:
        with pytest.raises(EnvError, match="no adapter files"):
            _ = LocalEnvironment(_spec(tmp_path)).adapter_runtime
