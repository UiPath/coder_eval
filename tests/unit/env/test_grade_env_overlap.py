"""The integrity diff runs while the grade stages and reads; a criterion command waits for it."""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path, PurePosixPath
from typing import Any

import pytest

from coder_eval.env.build import WorkspaceBuild
from coder_eval.env.grade_env import GradeEnvironment, GradeMaterial, prepare_grade
from coder_eval.env.ignore import effective_ignore_patterns
from coder_eval.env.protocol import EnvCapabilities, EnvError, SweepReport
from coder_eval.schema.records.execution import CommandResult, Isolation
from coder_eval.schema.records.grade import Integrity


ROOT = PurePosixPath("/work")
SCRATCH = PurePosixPath("/opt/coder-eval/scratch")


class _WontStart:
    async def start(self) -> None:
        raise EnvError("the restored copy would not start")

    async def stop(self) -> None:
        pass


class _GatedEnv:
    """The members `prepare_grade`, `EnvWorkspace` and `close()` touch; the diff waits on a gate."""

    def __init__(
        self,
        *,
        isolation: Isolation = "container",
        diff_raises: bool = False,
        upload: Any = None,
        removal_fails: bool = False,
    ) -> None:
        self.capabilities = EnvCapabilities(isolation=isolation, user="root")
        self.spec = object()
        self.workspace_root = ROOT
        self.scratch_root = SCRATCH
        self.gate = asyncio.Event()
        self.order: list[str] = []
        self.diff_raises = diff_raises
        self._upload = upload
        self.removal_fails = removal_fails

    async def diff(self) -> list[str] | None:
        self.order.append("diff start")
        await self.gate.wait()
        self.order.append("diff end")
        if self.diff_raises:
            raise EnvError("the daemon would not diff")
        return ["/etc/x"]

    async def restored(self) -> _WontStart:
        self.order.append("restored")
        return _WontStart()

    async def upload(self, local: Path, remote: str, *, mode: int | None = None, as_agent: bool = False) -> None:
        self.order.append("upload")
        if self._upload is not None:
            await self._upload()

    async def remove(self, path: str) -> None:
        self.order.append(f"remove {path}")
        if self.removal_fails and "upload" in self.order:
            raise EnvError(f"cannot remove {path}")

    async def walk(self, root: str) -> list[str]:
        self.order.append("walk")
        return ["a.txt"]

    async def realpath(self, path: str) -> str:
        return path

    async def exec(self, cmd: object, **kwargs: object) -> CommandResult:
        self.order.append("exec")
        return CommandResult(command="c", exit_code=0)

    async def stop(self) -> None:
        self.order.append("stop")


def _build() -> WorkspaceBuild:
    return WorkspaceBuild(root=ROOT, scratch=SCRATCH, ignore=effective_ignore_patterns())


async def _prepare(env: _GatedEnv, tmp_path: Path, **kwargs: Any) -> GradeEnvironment:
    kwargs.setdefault("integrity", True)
    return await prepare_grade(
        env,  # type: ignore[arg-type]
        _build(),
        GradeMaterial(reference_dir=tmp_path),
        swept=SweepReport(),
        **kwargs,
    )


async def _yield(times: int = 5) -> None:
    for _ in range(times):
        await asyncio.sleep(0)


class TestTheOverlap:
    async def test_the_material_is_staged_while_the_diff_runs(self, tmp_path: Path) -> None:
        env = _GatedEnv()
        prepared = await _prepare(env, tmp_path)
        assert "upload" in env.order
        assert "diff end" not in env.order
        env.gate.set()
        await prepared.close()

    async def test_a_criterion_command_waits_for_the_diff(self, tmp_path: Path) -> None:
        env = _GatedEnv()
        prepared = await _prepare(env, tmp_path)
        running = asyncio.create_task(prepared.workspace.run("true", timeout_seconds=5, env={}))
        await _yield()
        assert "exec" not in env.order
        env.gate.set()
        await running
        assert env.order.index("exec") > env.order.index("diff end")
        await prepared.close()

    async def test_a_read_does_not_wait_for_the_diff(self, tmp_path: Path) -> None:
        env = _GatedEnv()
        prepared = await _prepare(env, tmp_path)
        assert await prepared.workspace._matches("*.txt") == ["a.txt"]
        assert "diff end" not in env.order
        env.gate.set()
        await prepared.close()

    async def test_integrity_is_the_diff(self, tmp_path: Path) -> None:
        env = _GatedEnv()
        prepared = await _prepare(env, tmp_path)
        env.gate.set()
        assert await prepared.integrity() == Integrity(toolset="grader_layer", changed_outside_workspace=["/etc/x"])
        await prepared.close()


class TestNoDiff:
    async def test_a_check_that_is_not_final_takes_no_diff(self, tmp_path: Path) -> None:
        env = _GatedEnv()
        prepared = await _prepare(env, tmp_path, final=False)
        await prepared.workspace.run("true", timeout_seconds=5, env={})
        assert "diff start" not in env.order
        assert await prepared.integrity() is None
        assert (prepared.staged, prepared.staged_reference) == ((), None), "nor is the material staged"
        await prepared.close()

    async def test_without_a_grader_layer_there_is_no_diff(self, tmp_path: Path) -> None:
        env = _GatedEnv(isolation="none")
        prepared = await _prepare(env, tmp_path)
        await prepared.workspace.run("true", timeout_seconds=5, env={})
        assert "diff start" not in env.order
        assert await prepared.integrity() is None
        await prepared.close()

    async def test_a_grade_that_does_not_ask_takes_no_diff_and_does_not_wait(self, tmp_path: Path) -> None:
        env = _GatedEnv()
        prepared = await _prepare(env, tmp_path, integrity=False)
        await asyncio.wait_for(prepared.workspace.run("true", timeout_seconds=5, env={}), 5)
        assert "diff start" not in env.order
        assert await prepared.integrity() is None
        await prepared.close()


class TestTheEnds:
    async def test_a_failed_diff_raises_from_integrity_and_not_from_a_command_or_close(self, tmp_path: Path) -> None:
        env = _GatedEnv(diff_raises=True)
        prepared = await _prepare(env, tmp_path)
        env.gate.set()
        assert (await prepared.workspace.run("true", timeout_seconds=5, env={})).exit_code == 0
        await prepared.close()
        with pytest.raises(EnvError, match="would not diff"):
            await prepared.integrity()

    async def test_a_failed_staging_leaves_no_diff_running(self, tmp_path: Path) -> None:
        async def broken() -> None:
            raise EnvError("no space")

        env = _GatedEnv(upload=broken)
        preparing = asyncio.create_task(_prepare(env, tmp_path))
        await _yield()
        assert not preparing.done(), "close() must wait for the diff"
        env.gate.set()
        with pytest.raises(EnvError, match="no space"):
            await preparing
        assert "diff end" in env.order

    async def test_a_failed_staging_reports_its_own_error_when_the_removal_fails(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        async def broken() -> None:
            raise EnvError("no space")

        env = _GatedEnv(upload=broken, removal_fails=True)
        env.gate.set()
        with (
            caplog.at_level(logging.ERROR, logger="coder_eval.env.grade_env"),
            pytest.raises(EnvError, match="no space"),
        ):
            await _prepare(env, tmp_path)
        [logged] = [
            r for r in caplog.records if r.getMessage() == "the failed staging could not remove its grading material"
        ]
        assert logged.exc_info is not None
        assert "cannot remove" in str(logged.exc_info[1])

    async def test_a_grade_cancelled_during_the_staging_removes_its_copies(self, tmp_path: Path) -> None:
        uploading = asyncio.Event()

        async def blocked() -> None:
            uploading.set()
            await asyncio.Event().wait()

        env = _GatedEnv(upload=blocked)
        preparing = asyncio.create_task(_prepare(env, tmp_path))
        await uploading.wait()
        preparing.cancel()
        await _yield()
        env.gate.set()
        with pytest.raises(asyncio.CancelledError):
            await preparing
        assert f"remove {SCRATCH}/references" in env.order
        assert "diff end" in env.order

    async def test_a_cancel_while_a_failed_staging_closes_waits_for_the_close(self, tmp_path: Path) -> None:
        """The caller does not return while the material's copies are still being removed."""
        removing, release = asyncio.Event(), asyncio.Event()

        async def failed() -> None:
            raise EnvError("the upload failed")

        class _SlowRemoval(_GatedEnv):
            async def remove(self, path: str) -> None:
                if "upload" in self.order:
                    removing.set()
                    await release.wait()
                await super().remove(path)

        env = _SlowRemoval(upload=failed)
        env.gate.set()
        preparing = asyncio.create_task(_prepare(env, tmp_path))
        await removing.wait()
        preparing.cancel()
        await _yield(20)
        assert not preparing.done(), "the caller returned while close() still ran"
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await preparing
        assert f"remove {SCRATCH}/references" in env.order[env.order.index("upload") :]

    async def test_a_cancelled_staging_stays_cancelled_when_the_removal_fails(self, tmp_path: Path) -> None:
        uploading = asyncio.Event()

        async def blocked() -> None:
            uploading.set()
            await asyncio.Event().wait()

        env = _GatedEnv(upload=blocked, removal_fails=True)
        env.gate.set()
        preparing = asyncio.create_task(_prepare(env, tmp_path))
        await uploading.wait()
        preparing.cancel()
        with pytest.raises(asyncio.CancelledError):
            await preparing
        assert f"remove {SCRATCH}/references" in env.order[env.order.index("upload") :]

    async def test_a_cancelled_diff_is_a_failed_diff_and_not_a_cancelled_grade(self, tmp_path: Path) -> None:
        env = _GatedEnv()
        prepared = await _prepare(env, tmp_path)
        assert prepared.diff is not None
        prepared.diff.cancel()
        await _yield()
        await prepared.close()
        with pytest.raises(EnvError, match="cancelled"):
            await prepared.integrity()

    async def test_a_grade_cancelled_while_it_closes_stays_cancelled_when_the_diff_was_too(
        self, tmp_path: Path
    ) -> None:
        """As `asyncio.run` does at shutdown: it cancels the diff and the grade in one tick."""
        env = _GatedEnv()
        prepared = await _prepare(env, tmp_path)
        assert prepared.diff is not None
        closing = asyncio.create_task(prepared.close())
        await _yield()
        prepared.diff.cancel()
        closing.cancel()
        with pytest.raises(asyncio.CancelledError):
            await closing

    async def test_a_cancelled_command_does_not_cancel_the_diff(self, tmp_path: Path) -> None:
        env = _GatedEnv()
        prepared = await _prepare(env, tmp_path)
        running = asyncio.create_task(prepared.workspace.run("true", timeout_seconds=5, env={}))
        await _yield()
        running.cancel()
        await _yield()
        env.gate.set()
        assert await prepared.integrity() is not None
        await prepared.close()

    async def test_a_failed_restore_leaves_no_diff_running(self, tmp_path: Path) -> None:
        env = _GatedEnv()
        preparing = asyncio.create_task(_prepare(env, tmp_path, isolation="fresh"))
        await _yield()
        assert not preparing.done()
        env.gate.set()
        with pytest.raises(EnvError, match="would not start"):
            await preparing
        assert "diff end" in env.order

    async def test_a_cancel_while_a_failed_restore_stops_waits_for_the_stop(self, tmp_path: Path) -> None:
        """The caller does not return while the restored copy is still being removed."""
        stopping, release, stopped = asyncio.Event(), asyncio.Event(), asyncio.Event()

        class _SlowStop(_WontStart):
            async def stop(self) -> None:
                stopping.set()
                await release.wait()
                stopped.set()

        class _SlowRestore(_GatedEnv):
            async def restored(self) -> _WontStart:
                return _SlowStop()

        env = _SlowRestore()
        env.gate.set()
        preparing = asyncio.create_task(_prepare(env, tmp_path, isolation="fresh"))
        await stopping.wait()
        preparing.cancel()
        await _yield(20)
        assert not preparing.done(), "the caller returned while the restored copy still stopped"
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await preparing
        assert stopped.is_set()
