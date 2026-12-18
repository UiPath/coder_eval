"""Detector A and the local half of B, under `LocalEnvironment`, in the cheap suite.

The docker detectors in `test_boundary.py` are the complete set, and they are slow and marked.
These two run in `make test`, because reaching for a host path is the most common way to break
this boundary and it is worth catching in the suite people actually run.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

from coder_eval.env.build import WorkspaceBuild
from coder_eval.env.grade_env import REFERENCES_SUBDIR, GradeMaterial, prepare_grade
from coder_eval.env.ignore import effective_ignore_patterns
from coder_eval.env.local import LocalEnvironment
from coder_eval.env.protocol import EnvSpec, interrupt_then_reap
from coder_eval.kernel.digests import digest_tree
from coder_eval.schema.inputs.enums import PreservationMode
from coder_eval.schema.inputs.sandbox import SandboxConfig


SENTINEL = "THE-REFERENCE-ANSWER-42"


def _material(tmp_path: Path) -> GradeMaterial:
    reference = tmp_path / "ref"
    reference.mkdir(parents=True, exist_ok=True)
    (reference / "answer.txt").write_text(SENTINEL, encoding="utf-8")
    return GradeMaterial(reference_dir=reference)


async def _started(tmp_path: Path) -> LocalEnvironment:
    env = LocalEnvironment(
        EnvSpec(
            workspace=tmp_path / "workspace",
            preservation=PreservationMode.NONE,
            sandbox=SandboxConfig(),
            task_id="boundary/local",
            capture_ignore=frozenset(),
            environ={"PATH": "/usr/bin:/bin", "HOME": str(tmp_path)},
        )
    )
    await env.start()
    return env


def _build(env: LocalEnvironment) -> WorkspaceBuild:
    return WorkspaceBuild(root=env.workspace_root, scratch=env.scratch_root, ignore=effective_ignore_patterns(()))


class TestDetectorBLocally:
    async def test_the_material_is_not_under_the_workspace_while_the_agent_runs(self, tmp_path: Path) -> None:
        """The local driver shares a filesystem with the host, so "outside the workspace" is the
        whole of the claim it can make — and it is the claim a checker's glob depends on."""
        env = await _started(tmp_path)
        try:
            material = _material(tmp_path)
            build = _build(env)
            agent = await env.exec_stream(["sleep", "30"])
            try:
                assert await env.walk(str(env.workspace_root)) == []
                assert not await env.exists(f"{build.scratch}/{REFERENCES_SUBDIR}")
            finally:
                await interrupt_then_reap(env, agent, interrupt_seconds=1, reap_seconds=3)
            assert material.reference_dir is not None
        finally:
            await env.stop()

    async def test_the_staged_material_stays_out_of_the_workspace(self, tmp_path: Path) -> None:
        env = await _started(tmp_path)
        try:
            build = _build(env)
            prepared = await prepare_grade(env, build, _material(tmp_path), swept=await env.sweep())
            try:
                assert await prepared.workspace._matches("**/*") == []
                assert await prepared.env.exists(f"{prepared.env.scratch_root}/{REFERENCES_SUBDIR}/answer.txt")
            finally:
                await prepared.close()
        finally:
            await env.stop()


class TestDetectorALocally:
    async def test_the_host_material_is_byte_identical_after_a_whole_cycle(self, tmp_path: Path) -> None:
        env = await _started(tmp_path)
        try:
            material = _material(tmp_path)
            assert material.reference_dir is not None
            before = digest_tree(material.reference_dir)
            agent = await env.exec_stream(["sleep", "30"])
            await interrupt_then_reap(env, agent, interrupt_seconds=1, reap_seconds=3)
            prepared = await prepare_grade(env, _build(env), material, swept=await env.sweep())
            try:
                await prepared.workspace.run(
                    "echo x >> $REFERENCE_DIR/answer.txt",
                    timeout_seconds=30,
                    env={**prepared.criterion_env, "HOME": str(tmp_path)},
                )
            finally:
                await prepared.close()
            after = digest_tree(material.reference_dir)
            assert after == before, "a criterion's command reached the authored material"
        finally:
            await env.stop()


class TestDetectorCLocally:
    async def test_a_backgrounded_reader_cannot_wait_for_the_material(self, tmp_path: Path) -> None:
        """The sweep takes the reader before anything is staged."""
        env = await _started(tmp_path)
        try:
            build = _build(env)
            watch = f"{build.scratch}/{REFERENCES_SUBDIR}/answer.txt"
            stolen = tmp_path / "stolen.txt"
            agent = await env.exec_stream(
                ["sh", "-c", f"(while true; do cat {watch} >> {stolen} 2>/dev/null; sleep 0.2; done) & sleep 30"]
            )
            await asyncio.sleep(0.5)
            await interrupt_then_reap(env, agent, interrupt_seconds=1, reap_seconds=3)
            swept = await env.sweep()
            prepared = await prepare_grade(env, build, _material(tmp_path), swept=swept, isolation="same")
            try:
                await asyncio.sleep(1)
                # The CONTENT, not the file: `cat missing >> stolen` still creates `stolen`
                # through the redirect, so its existence says nothing about what leaked.
                leaked = stolen.read_text(encoding="utf-8") if stolen.exists() else ""
                assert SENTINEL not in leaked, "the reference was read after the sweep"
            finally:
                await prepared.close()
        finally:
            await env.stop()
