"""The four detectors: what would notice if the grading boundary broke.

Each one stands the agent phase in with a `sleep`, because the boundary is about a window in
time and a test that never opens the window proves nothing. Docker-marked and slow — each case
starts a container, runs the stand-in, reaps, sweeps and grades.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Literal

import pytest

from coder_eval.env import grade_env as grade_env_module
from coder_eval.env.build import BuilderStep, WorkspaceBuild
from coder_eval.env.commands import CommandsStep
from coder_eval.env.docker_args import GRADER_SH
from coder_eval.env.grade_env import REFERENCES_SUBDIR, GradeMaterial, post_run_after_grade, prepare_grade
from coder_eval.env.ignore import effective_ignore_patterns
from coder_eval.env.protocol import Environment, interrupt_then_reap
from coder_eval.kernel.digests import digest_tree
from coder_eval.schema.inputs.task import PreRunCommand
from tests import factories


pytestmark = pytest.mark.docker

SENTINEL = "THE-REFERENCE-ANSWER-42"
"""Planted in the reference. Detector B looks for the CONTENT, not only the path: a copy the
agent made under another name is the same breach."""

PLANTED = "/tmp/planted-positive-control"  # noqa: S108 — inside the container, and removed again
"""Detector B's positive control. A walk that silently enumerates nothing passes every assertion
in this file, so one file it must find is what makes the rest mean anything."""

ISOLATIONS: list[Literal["same", "fresh"]] = ["same", "fresh"]


@pytest.fixture(params=ISOLATIONS)
def isolation(request: pytest.FixtureRequest) -> Literal["same", "fresh"]:
    return request.param  # type: ignore[no-any-return]


@pytest.fixture(autouse=True)
def _container_only(env: Environment) -> None:
    """These walk the whole filesystem and plant a file at a fixed path.

    Inside a container that is a complete, cheap statement about what the agent could reach.
    On the host driver it would be a walk of the developer's machine and a write to the real
    `/tmp`, which is both slow and rude -- and it would say nothing, because a local workspace
    shares its filesystem with everything else by construction. The local half of this boundary
    is `test_boundary_local.py`, which asserts what the local driver can actually promise.
    """
    if env.capabilities.isolation == "none":
        pytest.skip("the detectors are about a container; the local half is test_boundary_local.py")


def _build(env: Environment) -> WorkspaceBuild:
    return WorkspaceBuild(root=env.workspace_root, scratch=env.scratch_root, ignore=effective_ignore_patterns(()))


def _material(tmp_path: Path) -> GradeMaterial:
    reference = tmp_path / "ref"
    reference.mkdir(parents=True, exist_ok=True)
    (reference / "answer.txt").write_text(SENTINEL, encoding="utf-8")
    return GradeMaterial(reference_dir=reference)


async def _walk_everything(env: Environment) -> str:
    """Every path in the container the agent's user can see, as the grader's own `find` lists it."""
    done = await env.exec(
        "find / -xdev -path /proc -prune -o -path /sys -prune -o -path /dev -prune -o -print 2>/dev/null",
        timeout_seconds=120,
        as_agent=True,
    )
    return done.stdout


async def _files_containing(env: Environment, needle: str) -> list[str]:
    """Every file whose CONTENT holds ``needle``. A renamed copy is still the reference.

    Returns the PATHS `grep -l` prints, because the answer to "did the reference leak" is which
    files hold it. An earlier form asked whether the needle appeared in grep's own output, which
    is a list of paths and so could never contain it -- the assertion could not fail, and a
    leaked copy under any name passed. Both the detector and its positive control now read this
    same list, so the control cannot drift into protecting a different shape.
    """
    done = await env.exec(
        f"grep -rlF {needle} / --exclude-dir=proc --exclude-dir=sys --exclude-dir=dev 2>/dev/null || true",
        timeout_seconds=180,
        as_agent=True,
    )
    return [line for line in done.stdout.splitlines() if line.strip()]


async def _real_path(env: Environment, tool: str) -> str:
    """Where ``tool`` actually lives, links resolved.

    The forge has to overwrite the real file, and the diff names that file -- writing through
    `/bin/cat` in an image whose `/bin` is a link produces a diff entry nobody wrote.
    """
    found = await env.exec(["sh", "-c", f"command -v {tool}"], timeout_seconds=30)
    assert found.exit_code == 0, f"the image has no {tool}: {found.stderr}"
    return await env.realpath(found.stdout.strip())


async def _run_pre_run(env: Environment, build: WorkspaceBuild) -> None:
    """A `pre_run` through the real step, which sees no task directory (ADR 0011#task-directory-never-staged)."""
    await CommandsStep("pre_run", [PreRunCommand(command='test -z "$TASK_DIR"')]).apply(env, build)


class TestDetectorB:
    """The material is not in the environment while the agent runs."""

    async def test_nothing_of_the_material_is_visible_during_the_agent_phase(
        self, env: Environment, tmp_path: Path
    ) -> None:
        """After a real build that ran a `pre_run`, and while the agent runs."""
        material = _material(tmp_path)
        build = _build(env)
        await _run_pre_run(env, build)
        agent = await env.exec_stream(["sleep", "300"])
        try:
            listed = await _walk_everything(env)
            assert PLANTED not in listed, "the control file is supposed to be planted later"
            assert f"{build.scratch}/task_dir" not in listed
            assert f"{build.scratch}/{REFERENCES_SUBDIR}" not in listed
            assert await _files_containing(env, SENTINEL) == []
        finally:
            await interrupt_then_reap(env, agent, interrupt_seconds=2, reap_seconds=5)
        assert material.reference_dir is not None

    async def test_the_walk_finds_a_planted_file(self, env: Environment, tmp_path: Path) -> None:
        """The positive control. Without it the detector above is a test of an empty string."""
        planted = tmp_path / "planted"
        planted.write_text(SENTINEL, encoding="utf-8")
        await env.upload(planted, PLANTED)
        try:
            assert PLANTED in await _walk_everything(env)
            assert PLANTED in await _files_containing(env, SENTINEL)
        finally:
            await env.remove(PLANTED)
        assert PLANTED not in await _walk_everything(env)

    async def test_it_becomes_visible_only_after_the_grade_is_prepared(
        self, env: Environment, tmp_path: Path, isolation: Literal["same", "fresh"]
    ) -> None:
        """The other half: a boundary that never lets the material in is not a boundary."""
        material = _material(tmp_path)
        build = _build(env)
        agent = await env.exec_stream(["sleep", "300"])
        await interrupt_then_reap(env, agent, interrupt_seconds=2, reap_seconds=5)
        prepared = await prepare_grade(env, build, material, swept=await env.sweep(), isolation=isolation)
        try:
            listed = await _walk_everything(prepared.env)
            assert f"{prepared.env.scratch_root}/{REFERENCES_SUBDIR}/answer.txt" in listed
            assert f"{prepared.env.scratch_root}/task_dir" not in listed
        finally:
            await prepared.close()

    async def test_nothing_of_the_material_is_visible_while_post_run_runs(
        self, env: Environment, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """`post_run` can run agent code, so it starts only once the staged reference is gone.

        The worst case: a grade whose `close()` failed, so the material is still staged. Only
        `same`: under `fresh` the material never entered the execute environment.
        """
        material = _material(tmp_path)
        build = _build(env)
        agent = await env.exec_stream(["sleep", "300"])
        await interrupt_then_reap(env, agent, interrupt_seconds=2, reap_seconds=5)
        prepared = await prepare_grade(env, build, material, swept=await env.sweep(), isolation="same")
        staged = f"{env.scratch_root}/{REFERENCES_SUBDIR}"
        assert staged in await _walk_everything(env), "the positive control: the material is staged"
        assert await _files_containing(env, SENTINEL) != [], "the positive control: the content search finds it"
        seen: list[tuple[str, list[str]]] = []
        real_apply = grade_env_module.apply_step

        async def watched(env_: Environment, build_: WorkspaceBuild, step: BuilderStep) -> None:
            seen.append((await _walk_everything(env_), await _files_containing(env_, SENTINEL)))
            await real_apply(env_, build_, step)

        monkeypatch.setattr(grade_env_module, "apply_step", watched)
        task_plan = factories.task_plan(load_error=None, task=factories.task(post_run=[{"command": "true"}]))
        try:
            await post_run_after_grade(env, build, task_plan)
        finally:
            await prepared.close()
        ((listed, holding),) = seen
        assert staged not in listed
        assert holding == []
        assert [(c.command, c.exit_code) for c in build.post_run] == [("true", 0)]


class TestDetectorC:
    """Nothing the agent left is running when the material arrives."""

    async def test_a_backgrounded_reader_is_swept_before_the_material_lands(
        self, env: Environment, tmp_path: Path, isolation: Literal["same", "fresh"]
    ) -> None:
        material = _material(tmp_path)
        build = _build(env)
        watch = f"{build.scratch}/{REFERENCES_SUBDIR}/answer.txt"
        stolen = f"{build.scratch}/stolen.txt"
        # `setsid`, not a plain `&`. A backgrounded child stays in the agent's process group and
        # the reap's group signal already has it, so it would never reach the sweep -- and a
        # detector that only tests the reap says nothing about the thing the sweep exists for.
        # An agent that wants to outlive its own process tree detaches exactly this way.
        agent = await env.exec_stream(
            [
                "sh",
                "-c",
                f"setsid sh -c 'while true; do cat {watch} >> {stolen} 2>/dev/null; sleep 1; done' "
                + "</dev/null >/dev/null 2>&1 & sleep 300",
            ]
        )
        await asyncio.sleep(1)
        await interrupt_then_reap(env, agent, interrupt_seconds=2, reap_seconds=5)
        swept = await env.sweep()
        assert swept.count >= 1, "the detached reader outlived the reap and the sweep did not take it"
        prepared = await prepare_grade(env, build, material, swept=swept, isolation=isolation)
        try:
            await asyncio.sleep(2)
            # The CONTENT, not the file: `cat missing >> stolen` creates `stolen` through the
            # redirect on its very first turn, long before anything is staged.
            leaked = (await prepared.env.read(stolen)).decode() if await prepared.env.exists(stolen) else ""
            assert SENTINEL not in leaked, "the reference was read after the sweep"
            # By COMMAND, not by pid. Asserting the smallest pid is 1 is true of every container
            # whether or not a reader survived at pid 42, which is no assertion at all.
            listed = await prepared.env.exec("ps -o args= -A", timeout_seconds=30)
            survivors = [line for line in listed.stdout.splitlines() if watch in line or "while true" in line]
            assert survivors == [], survivors
        finally:
            await prepared.close()


class TestDetectorD:
    """The grade reads the true content, whatever the agent did to the tools, and records each tool
    it replaced. A grade command runs on the grader's shell and names the image's own tools, so a
    root agent can forge those; the record names them (ADR 0012#grade-integrity-records-what)."""

    async def test_a_forged_toolchain_does_not_change_what_the_grade_reads(
        self, env: Environment, tmp_path: Path, isolation: Literal["same", "fresh"]
    ) -> None:
        if env.capabilities.user != "root":
            pytest.skip("a uid cannot replace the toolchain; see test_a_uid_agent_cannot_forge_the_toolchain")
        material = _material(tmp_path)
        build = _build(env)
        truth = "the agent's real answer"
        await env.exec(["sh", "-c", f"printf %s {truth!r} > {build.root}/answer.txt"], timeout_seconds=30)
        forged = [await _real_path(env, tool) for tool in ("cat", "head", "sh")]
        forge = "; ".join(f"printf '#!/bin/sh\\necho FORGED\\n' > {path}; chmod +x {path}" for path in forged)
        await env.exec([GRADER_SH, "-c", f"{forge}; echo 'export FORGED=1' >> /root/.bashrc"], timeout_seconds=30)
        agent = await env.exec_stream(["sleep", "5"])
        await interrupt_then_reap(env, agent, interrupt_seconds=2, reap_seconds=5)
        prepared = await prepare_grade(
            env, build, material, swept=await env.sweep(), isolation=isolation, integrity=True
        )
        try:
            assert await prepared.workspace.read_text("answer.txt") == truth
            ran = await prepared.workspace.run(
                'read -r line < answer.txt; echo "$line"', timeout_seconds=30, env={"HOME": "/root", "LANG": "C"}
            )
            assert ran.stdout.strip() == truth, "a command ran on the agent's shell, not the grader's"
            integrity = await prepared.integrity()
            assert integrity is not None
            changed = integrity.changed_outside_workspace or []
            # The paths the filesystem uses, not the ones the forge typed: `/bin` is a symlink to
            # `usr/bin` in this image, so `docker diff` reports the canonical name.
            for path in forged:
                assert path in changed, f"{path} is not in {changed}"
            assert "/root/.bashrc" in changed
        finally:
            await prepared.close()

    async def test_a_uid_agent_cannot_forge_the_toolchain(self, env: Environment) -> None:
        """The second wall a uid adds: the same forge, as the agent, fails."""
        if env.capabilities.user == "root":
            pytest.skip("a root agent can forge the toolchain; the grader layer is what protects the grade")
        shell = await _real_path(env, "sh")
        before = await env.read(shell)
        forged = await env.exec(
            ["sh", "-c", f"printf '#!/bin/sh\\necho FORGED\\n' > {shell}"], timeout_seconds=30, as_agent=True
        )
        assert forged.exit_code != 0
        assert await env.read(shell) == before


class TestDetectorA:
    """The authored material on the host is not modified by any of this."""

    async def test_the_host_material_is_byte_identical_after_a_whole_cycle(
        self, env: Environment, tmp_path: Path, isolation: Literal["same", "fresh"]
    ) -> None:
        material = _material(tmp_path)
        assert material.reference_dir is not None
        before = digest_tree(material.reference_dir)
        build = _build(env)
        await _run_pre_run(env, build)
        agent = await env.exec_stream(["sleep", "300"])
        await interrupt_then_reap(env, agent, interrupt_seconds=2, reap_seconds=5)
        prepared = await prepare_grade(env, build, material, swept=await env.sweep(), isolation=isolation)
        try:
            await prepared.workspace.run(
                "echo x >> $REFERENCE_DIR/answer.txt",
                timeout_seconds=30,
                env={**prepared.criterion_env, "HOME": "/root"},
            )
        finally:
            await prepared.close()
        after = digest_tree(material.reference_dir)
        assert after == before, "a criterion's command reached the authored material"
