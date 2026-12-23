"""`finished`: a cleanup runs to its end even when its caller is cancelled."""

from __future__ import annotations

import asyncio

import pytest

from coder_eval.kernel.cancel import finished, finishing


class TestFinished:
    """`finished`: a cleanup runs to its end even when its caller is cancelled (the backlog row
    "A cleanup waits through `kernel/cancel.py::finished`")."""

    @staticmethod
    async def _cleanup(log: list[str], release: asyncio.Event) -> None:
        log.append("started")
        await release.wait()
        log.append("ended")

    async def test_a_cancel_waits_for_the_work_then_reaches_the_caller(self) -> None:
        log: list[str] = []
        release = asyncio.Event()
        caller = asyncio.create_task(finished(self._cleanup(log, release)))
        await asyncio.sleep(0)
        caller.cancel()
        await asyncio.sleep(0)
        assert not caller.done(), "the caller returned while the cleanup still ran"
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await caller
        assert log == ["started", "ended"]

    async def test_a_second_cancel_during_the_wait_also_waits(self) -> None:
        log: list[str] = []
        release = asyncio.Event()
        caller = asyncio.create_task(finished(self._cleanup(log, release)))
        await asyncio.sleep(0)
        caller.cancel()
        await asyncio.sleep(0)
        caller.cancel()
        await asyncio.sleep(0)
        assert not caller.done()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await caller
        assert log == ["started", "ended"]

    async def test_without_a_cancel_the_work_s_own_exception_is_raised(self) -> None:
        async def failing() -> None:
            raise RuntimeError("cleanup failed")

        with pytest.raises(RuntimeError, match="cleanup failed"):
            await finished(failing())

    async def test_a_cancel_carries_the_work_s_exception_as_its_cause(self) -> None:
        release = asyncio.Event()

        async def failing() -> None:
            await release.wait()
            raise RuntimeError("cleanup failed")

        caller = asyncio.create_task(finished(failing()))
        await asyncio.sleep(0)
        caller.cancel()
        await asyncio.sleep(0)
        release.set()
        with pytest.raises(asyncio.CancelledError) as raised:
            await caller
        assert isinstance(raised.value.__cause__, RuntimeError)


class TestFinishing:
    """`finishing`: what a second Ctrl-C asks before it decides to wait."""

    async def test_it_is_true_while_a_work_runs_and_false_after(self) -> None:
        release = asyncio.Event()

        async def cleanup() -> None:
            await release.wait()

        assert not finishing()
        caller = asyncio.create_task(finished(cleanup()))
        await asyncio.sleep(0)
        assert finishing()
        release.set()
        await caller
        assert not finishing()

    async def test_it_is_false_after_a_work_that_raised(self) -> None:
        async def failing() -> None:
            raise RuntimeError("cleanup failed")

        with pytest.raises(RuntimeError):
            await finished(failing())
        assert not finishing()
