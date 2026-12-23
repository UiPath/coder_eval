"""`prepare_grade`: the material arrives after the sweep, read-only, and leaves with `close()`.

A reference is copied in, never mounted, and is never in the environment while the agent runs,
so no case asserts a mount or a per-turn permission window.

Run once per driver and, under docker, once per isolation mode. A host grade is `same`: the local
driver has no isolated copy to restore.
"""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
from typing import Any, Literal

import pytest

from coder_eval.env.build import WorkspaceBuild
from coder_eval.env.docker import DockerEnvironment
from coder_eval.env.grade_env import (
    CHECKER_ENV,
    REFERENCE_DIR_VAR,
    REFERENCES_SUBDIR,
    UNSTAGED_MATERIAL_PATH,
    GradeEnvironment,
    GradeMaterial,
    prepare_grade,
    verify_reference,
)
from coder_eval.env.ignore import effective_ignore_patterns
from coder_eval.env.protocol import EnvError, Environment
from coder_eval.env.recorder import write_workspace_log
from coder_eval.schema.inputs.container_paths import CONTAINER_HOME
from coder_eval.schema.inputs.recorded_cli import RECORD_CLI_DIR, RECORD_CLI_LOG
from tests.contract.env.conftest import is_docker, plant, python_command, symlink


ISOLATIONS: list[Literal["same", "fresh"]] = ["same", "fresh"]


@pytest.fixture(params=ISOLATIONS)
def isolation(request: pytest.FixtureRequest, driver: str) -> Literal["same", "fresh"]:
    """Both modes, every docker case. A mode only one test exercises is a mode nothing protects."""
    if request.param == "fresh" and not is_docker(driver):
        pytest.skip("a host grade is 'same'")
    return request.param  # type: ignore[no-any-return]


def _build(env: Environment) -> WorkspaceBuild:
    return WorkspaceBuild(root=env.workspace_root, scratch=env.scratch_root, ignore=effective_ignore_patterns(()))


AGENT_HOME = "/agent/home"
"""A HOME no image and no host gives anyone, so a command that prints it read the build's."""


def _reference(tmp_path: Path, content: str = "SOLUTION=42") -> Path:
    reference = tmp_path / "ref"
    reference.mkdir(parents=True, exist_ok=True)
    (reference / "solution.py").write_text(content, encoding="utf-8")
    return reference


async def _prepare(
    env: Environment, material: GradeMaterial, isolation: Literal["same", "fresh"], *, integrity: bool = False
) -> GradeEnvironment:
    return await prepare_grade(
        env, _build(env), material, swept=await env.sweep(), isolation=isolation, integrity=integrity
    )


async def _handed_over(
    env: Environment, material: GradeMaterial, isolation: Literal["same", "fresh"], *, home: str | None = None
) -> GradeEnvironment:
    """`_prepare` over a workspace the agent owns, as the run's grade sees it after `hand_over`.

    ``home`` is set after the hand-over, so it need not exist.
    """
    build = _build(env)
    await env.hand_over(build)
    build.home = home
    return await prepare_grade(env, build, material, swept=await env.sweep(), isolation=isolation)


class TestTheMaterialArrives:
    async def test_only_the_reference_lands_under_scratch_and_is_named(
        self, env: Environment, tmp_path: Path, isolation: Literal["same", "fresh"]
    ) -> None:
        """ADR 0011#task-directory-never-staged: the reference is the one piece of material staged."""
        prepared = await _prepare(env, GradeMaterial(reference_dir=_reference(tmp_path)), isolation)
        try:
            scratch = prepared.env.scratch_root
            assert prepared.criterion_env == {**CHECKER_ENV, REFERENCE_DIR_VAR: f"{scratch}/{REFERENCES_SUBDIR}"}
            assert "TASK_DIR" not in prepared.criterion_env
            assert prepared.staged == (f"{scratch}/{REFERENCES_SUBDIR}",)
            assert await prepared.env.exists(f"{scratch}/{REFERENCES_SUBDIR}/solution.py")
            assert not await prepared.env.exists(f"{scratch}/task_dir")
        finally:
            await prepared.close()

    async def test_no_material_names_nothing_and_copies_nothing(
        self, env: Environment, isolation: Literal["same", "fresh"]
    ) -> None:
        prepared = await _prepare(env, GradeMaterial(), isolation)
        try:
            assert prepared.criterion_env == CHECKER_ENV
            assert prepared.staged == ()
            assert prepared.reference_digest is None
        finally:
            await prepared.close()

    async def test_unstaged_material_copies_nothing_and_keeps_the_host_reference(
        self, env: Environment, tmp_path: Path, isolation: Literal["same", "fresh"]
    ) -> None:
        """A between-turn check reads the host paths and puts nothing in the environment."""
        reference = _reference(tmp_path)
        material = GradeMaterial(reference_dir=reference)
        prepared = await prepare_grade(
            env, _build(env), material, swept=await env.sweep(), isolation=isolation, final=False
        )
        try:
            scratch = prepared.env.scratch_root
            assert (prepared.staged, prepared.staged_reference) == ((), None)
            assert prepared.criterion_env == {**CHECKER_ENV, REFERENCE_DIR_VAR: UNSTAGED_MATERIAL_PATH}
            assert not await prepared.env.exists(UNSTAGED_MATERIAL_PATH)
            assert prepared.host_reference == reference
            assert not await prepared.env.exists(f"{scratch}/{REFERENCES_SUBDIR}")
            await verify_reference(prepared)
        finally:
            await prepared.close()

    async def test_the_reference_is_outside_the_workspace(
        self, env: Environment, tmp_path: Path, isolation: Literal["same", "fresh"]
    ) -> None:
        """A checker's glob must never see the answer as one of the agent's files."""
        prepared = await _prepare(env, GradeMaterial(reference_dir=_reference(tmp_path)), isolation)
        try:
            assert await prepared.env.walk(str(prepared.env.workspace_root)) == []
            assert await prepared.workspace._matches("**/*") == []
        finally:
            await prepared.close()

    async def test_the_copy_arrives_without_write_permission(
        self, env: Environment, tmp_path: Path, isolation: Literal["same", "fresh"]
    ) -> None:
        prepared = await _prepare(env, GradeMaterial(reference_dir=_reference(tmp_path)), isolation)
        try:
            staged = f"{prepared.env.scratch_root}/{REFERENCES_SUBDIR}/solution.py"
            if os.name == "nt":
                assert not await asyncio.to_thread(os.access, staged, os.W_OK)
                return
            listed = await prepared.env.exec(["ls", "-l", staged], timeout_seconds=30)
            assert listed.stdout.startswith("-r-xr-xr-x"), listed.stdout
        finally:
            await prepared.close()

    async def test_the_staged_material_is_roots(
        self, env: Environment, tmp_path: Path, isolation: Literal["same", "fresh"]
    ) -> None:
        """`docker cp` keeps the host's uid, which a uid agent may share; the upload gives it to 0."""
        if env.capabilities.isolation != "container" or env.capabilities.user == "root":
            pytest.skip("only a uid agent could share the host's uid; a root run keeps docker cp's owners")
        prepared = await _prepare(env, GradeMaterial(reference_dir=_reference(tmp_path)), isolation)
        try:
            staged = f"{prepared.env.scratch_root}/{REFERENCES_SUBDIR}/solution.py"
            assert isinstance(prepared.env, DockerEnvironment)
            owners = await prepared.env._grader(f"stat -c %u {staged}")
            assert owners.stdout.split() == ["0"], owners.stdout
        finally:
            await prepared.close()

    async def test_a_write_is_refused_unless_the_environment_runs_as_root(
        self, env: Environment, tmp_path: Path, isolation: Literal["same", "fresh"]
    ) -> None:
        """What the mode buys, and where it buys nothing.

        As an ordinary user the mode turns an accidental write into an error. Root ignores
        permission bits, so under docker -- where a framework command runs as the image's root,
        whoever the agent is -- the write succeeds and the mode is documentation. What protects
        the authored reference there is that this is a copy, which
        `test_the_host_reference_is_a_copy_not_the_checkout` asserts. A grade command runs as the
        agent (`TestAGradeCommandRunsAsTheAgent`).
        """
        prepared = await _prepare(env, GradeMaterial(reference_dir=_reference(tmp_path)), isolation)
        try:
            staged = f"{prepared.env.scratch_root}/{REFERENCES_SUBDIR}/solution.py"
            done = await prepared.env.exec(["sh", "-c", f"echo forged > {staged}"], timeout_seconds=30)
            if prepared.env.capabilities.isolation == "container":
                assert done.exit_code == 0, "root is expected to get through; the copy is the guard"
            else:
                assert done.exit_code != 0, "the staged reference accepted a write"
                assert (await prepared.env.read(staged)).decode() == "SOLUTION=42"
        finally:
            await prepared.close()

    async def test_the_host_reference_is_a_copy_not_the_checkout(
        self, env: Environment, tmp_path: Path, isolation: Literal["same", "fresh"]
    ) -> None:
        """The staged reference is a copy: writing it does not reach the authored tree.

        Copy-in makes this structural, and this test is what says so.
        """
        reference = _reference(tmp_path)
        prepared = await _prepare(env, GradeMaterial(reference_dir=reference), isolation)
        try:
            staged = f"{prepared.env.scratch_root}/{REFERENCES_SUBDIR}/extra.py"
            await prepared.env.exec(["sh", "-c", f"echo x > {staged} 2>/dev/null || true"], timeout_seconds=30)
            assert sorted(p.name for p in reference.iterdir()) == ["solution.py"]
            assert (reference / "solution.py").read_text(encoding="utf-8") == "SOLUTION=42"
        finally:
            await prepared.close()


class TestAGradeCommandRunsAsTheAgent:
    """ADR 0012#grade-commands-run-as-agent: code the agent wrote never runs as root in a uid grade."""

    async def test_it_runs_as_the_agents_uid(
        self, env: Environment, tmp_path: Path, isolation: Literal["same", "fresh"]
    ) -> None:
        if env.capabilities.isolation == "none":
            pytest.skip("the local driver runs every command as the host user")
        prepared = await _handed_over(env, GradeMaterial(reference_dir=_reference(tmp_path)), isolation)
        try:
            ran = await prepared.workspace.run("id -u", timeout_seconds=30, env={})
        finally:
            await prepared.close()
        user = env.capabilities.user
        assert ran.stdout.strip() == ("0" if user == "root" else user), ran

    async def test_it_writes_the_workspace_but_not_the_reference_or_etc(
        self, env: Environment, tmp_path: Path, isolation: Literal["same", "fresh"]
    ) -> None:
        if env.capabilities.isolation != "container" or env.capabilities.user == "root":
            pytest.skip("only a uid grade command meets the permission bits")
        prepared = await _handed_over(env, GradeMaterial(reference_dir=_reference(tmp_path)), isolation)
        try:
            staged = f"{prepared.env.scratch_root}/{REFERENCES_SUBDIR}/solution.py"
            own = await prepared.workspace.run("touch ./mine", timeout_seconds=30, env={})
            forged = await prepared.workspace.run(f"echo forged > {staged}", timeout_seconds=30, env={})
            planted = await prepared.workspace.run("touch /etc/ce-grade-wrote-this", timeout_seconds=30, env={})
            assert own.exit_code == 0, own
            assert forged.exit_code != 0, forged
            assert planted.exit_code != 0, planted
            assert (await prepared.env.read(staged)).decode() == "SOLUTION=42"
            assert not await prepared.env.exists("/etc/ce-grade-wrote-this")
        finally:
            await prepared.close()

    async def test_it_sees_the_builds_home_unless_the_criterion_names_one(
        self, env: Environment, isolation: Literal["same", "fresh"]
    ) -> None:
        prepared = await _handed_over(env, GradeMaterial(), isolation, home=AGENT_HOME)
        try:
            show = python_command(prepared.env, "import os; print(os.environ['HOME'])")
            agents = await prepared.workspace.run(show, timeout_seconds=30, env={})
            criterions = await prepared.workspace.run(show, timeout_seconds=30, env={"HOME": "/criterion/home"})
        finally:
            await prepared.close()
        assert agents.stdout.strip() == AGENT_HOME, agents
        assert criterions.stdout.strip() == "/criterion/home", criterions

    async def test_it_reads_the_staged_reference(
        self, env: Environment, tmp_path: Path, isolation: Literal["same", "fresh"]
    ) -> None:
        prepared = await _handed_over(env, GradeMaterial(reference_dir=_reference(tmp_path)), isolation)
        try:
            show = python_command(
                prepared.env, "import os; print(open(os.path.join(os.environ['REFERENCE_DIR'], 'solution.py')).read())"
            )
            read = await prepared.workspace.run(show, timeout_seconds=30, env=prepared.criterion_env)
        finally:
            await prepared.close()
        assert read.stdout.strip() == "SOLUTION=42", read


RECORDED = '{"tool": "uip", "argv": ["login"], "exit": 0}\n{"tool": "uip", "argv": ["status"], "exit": 1}\n'
"""Two recorder lines as `workspace_log` joins them."""

AGENT_WRITTEN = {RECORD_CLI_LOG: '{"tool": "uip", "argv": ["forged"], "exit": 0}\n', f"{RECORD_CLI_DIR}/x": "x"}
"""A `cli_mocks/` the agent wrote itself: a forged log and an extra file."""


class TestTheRecorderLogArrives:
    """ADR 0011#final-grade-writes-recorder-log: the agent's own calls, at the path a 0.12 checker opens."""

    async def test_the_log_lands_in_the_workspace_and_is_not_material(
        self, env: Environment, isolation: Literal["same", "fresh"]
    ) -> None:
        prepared = await _handed_over(env, GradeMaterial(), isolation)
        try:
            await write_workspace_log(prepared.env, RECORDED)
            root = prepared.env.workspace_root
            assert (await prepared.env.read(f"{root}/{RECORD_CLI_LOG}")).decode() == RECORDED
            assert prepared.criterion_env == CHECKER_ENV
        finally:
            await prepared.close()

    async def test_an_agent_written_directory_is_replaced_by_the_log(
        self, env: Environment, isolation: Literal["same", "fresh"]
    ) -> None:
        await plant(env, AGENT_WRITTEN)
        prepared = await _handed_over(env, GradeMaterial(), isolation)
        try:
            await write_workspace_log(prepared.env, RECORDED)
            directory = f"{prepared.env.workspace_root}/{RECORD_CLI_DIR}"
            assert await prepared.env.walk(directory) == ["calls.jsonl"]
            assert (await prepared.env.read(f"{directory}/calls.jsonl")).decode() == RECORDED
        finally:
            await prepared.close()

    async def test_no_log_removes_an_agent_written_directory(
        self, env: Environment, isolation: Literal["same", "fresh"]
    ) -> None:
        """A checker then reports a missing log, never grades a forged one."""
        await plant(env, AGENT_WRITTEN)
        prepared = await _handed_over(env, GradeMaterial(), isolation)
        try:
            await write_workspace_log(prepared.env, None)
            assert not await prepared.env.exists(f"{prepared.env.workspace_root}/{RECORD_CLI_DIR}")
        finally:
            await prepared.close()

    async def test_a_grade_command_run_as_the_agent_reads_the_log(
        self, env: Environment, isolation: Literal["same", "fresh"]
    ) -> None:
        prepared = await _handed_over(env, GradeMaterial(), isolation)
        try:
            await write_workspace_log(prepared.env, RECORDED)
            show = python_command(prepared.env, f"print(len(open('{RECORD_CLI_LOG}').readlines()))")
            read = await prepared.workspace.run(show, timeout_seconds=30, env={})
        finally:
            await prepared.close()
        assert (read.exit_code, read.stdout.strip()) == (0, "2"), read

    async def test_a_planted_link_is_replaced_and_its_target_is_untouched(
        self, env: Environment, tmp_path: Path, isolation: Literal["same", "fresh"]
    ) -> None:
        if env.capabilities.isolation != "none":
            pytest.skip("a link to a host directory exists only under the local driver")
        outside = _reference(tmp_path / "outside")
        await symlink(env, str(outside), RECORD_CLI_DIR, directory=True)
        prepared = await _handed_over(env, GradeMaterial(), isolation)
        try:
            await write_workspace_log(prepared.env, RECORDED)
            directory = f"{prepared.env.workspace_root}/{RECORD_CLI_DIR}"
            assert not await asyncio.to_thread(Path(directory).is_symlink)
            assert (await prepared.env.read(f"{directory}/calls.jsonl")).decode() == RECORDED
        finally:
            await prepared.close()
        assert await prepared.env.walk(str(outside)) == ["solution.py"]
        assert (await prepared.env.read(f"{outside}/solution.py")).decode() == "SOLUTION=42"


class TestClosing:
    async def test_it_takes_the_material_away(
        self, env: Environment, tmp_path: Path, isolation: Literal["same", "fresh"]
    ) -> None:
        prepared = await _prepare(env, GradeMaterial(reference_dir=_reference(tmp_path)), isolation)
        scratch, graded = prepared.env.scratch_root, prepared.env
        await prepared.close()
        if isolation == "same":
            assert not await graded.exists(f"{scratch}/{REFERENCES_SUBDIR}")

    async def test_it_is_idempotent(
        self, env: Environment, tmp_path: Path, isolation: Literal["same", "fresh"]
    ) -> None:
        prepared = await _prepare(env, GradeMaterial(reference_dir=_reference(tmp_path)), isolation)
        await prepared.close()
        await prepared.close()


class _StubEnv:
    """Just enough of an `Environment` for the cleanup paths: it records, and fails on demand."""

    def __init__(self, *, remove_raises: bool = False, start_raises: bool = False) -> None:
        self.remove_raises = remove_raises
        self.start_raises = start_raises
        self.stopped = 0
        self.removals: list[str] = []

    async def remove(self, path: str) -> None:
        self.removals.append(path)
        if self.remove_raises:
            raise EnvError(f"cannot remove {path}")

    async def start(self) -> None:
        if self.start_raises:
            raise EnvError("the restored copy would not start")

    async def stop(self) -> None:
        self.stopped += 1


class TestTheCleanupOfAFreshGrade:
    async def test_a_removal_that_fails_still_stops_the_environment_it_owns(self, tmp_path: Path) -> None:
        stub = _StubEnv(remove_raises=True)
        prepared = GradeEnvironment(
            env=stub,  # type: ignore[arg-type]
            workspace=None,  # type: ignore[arg-type]
            staged=("/scratch/references",),
            owns_env=True,
        )
        with pytest.raises(EnvError, match="cannot remove"):
            await prepared.close()
        assert stub.stopped == 1

    async def test_a_removal_that_fails_does_not_stop_the_other_removals(self) -> None:
        """The execute environment of a dialog grade is not this one's to stop; its copies still go."""
        stub = _StubEnv(remove_raises=True)
        prepared = GradeEnvironment(
            env=stub,  # type: ignore[arg-type]
            workspace=None,  # type: ignore[arg-type]
            staged=("/scratch/references", "/scratch/other"),
        )
        with pytest.raises(EnvError, match="cannot remove /scratch/references"):
            await prepared.close()
        assert stub.removals == ["/scratch/references", "/scratch/other"]
        assert stub.stopped == 0

    async def test_a_restored_copy_that_will_not_start_is_stopped(
        self, env: Environment, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        stub = _StubEnv(start_raises=True)

        async def restored(_self: Environment) -> _StubEnv:
            return stub

        monkeypatch.setattr(type(env), "restored", restored)
        with pytest.raises(EnvError, match="would not start"):
            await _prepare(env, GradeMaterial(), "fresh")
        assert stub.stopped == 1


class TestIntegrity:
    async def test_it_is_unmeasured_without_a_grader_layer(
        self, env: Environment, isolation: Literal["same", "fresh"]
    ) -> None:
        """`None` means unmeasured (R04), never a clean result nobody looked for."""
        prepared = await _prepare(env, GradeMaterial(), isolation, integrity=True)
        try:
            integrity = await prepared.integrity()
            if env.capabilities.grader_layer:
                assert integrity is not None
                assert integrity.toolset == "grader_layer"
            else:
                assert integrity is None
        finally:
            await prepared.close()

    async def test_the_record_is_what_the_agent_left(
        self, env: Environment, tmp_path: Path, isolation: Literal["same", "fresh"]
    ) -> None:
        """The staging, the reads, a criterion command and the removal add no path."""
        if not env.capabilities.grader_layer:
            pytest.skip("no grader layer, no diff")
        await env.exec(["sh", "-c", "touch /etc/ce-agent-was-here"], timeout_seconds=30)
        await env.exec(["sh", "-c", f"printf x > {env.workspace_root}/answer.txt"], timeout_seconds=30)
        build = _build(env)
        build.home = CONTAINER_HOME
        await env.hand_over(build)
        swept = await env.sweep()
        expected = await env.diff()
        assert expected is not None
        assert "/etc/ce-agent-was-here" in expected
        material = GradeMaterial(reference_dir=_reference(tmp_path))
        prepared = await prepare_grade(env, build, material, swept=swept, isolation=isolation, integrity=True)
        try:
            assert await prepared.workspace.read_text("answer.txt") == "x"
            ran = await prepared.workspace.run('touch "$HOME/ce-grade-wrote-this"', timeout_seconds=30, env={})
            assert ran.exit_code == 0, ran
            integrity = await prepared.integrity()
        finally:
            await prepared.close()
        assert integrity is not None
        assert integrity.changed_outside_workspace == expected
        assert f"{CONTAINER_HOME}/ce-grade-wrote-this" not in integrity.changed_outside_workspace


class TestTheReferenceDigest:
    """The staged reference is digested before the checkers read it.

    The STAGED copy is digested, against the digest taken from the source when it was staged.
    That is what the checkers read, and it is what an agent that survived the sweep would edit;
    digesting the source instead would only repeat what Detector A asserts about the authored
    tree.
    """

    async def test_an_unmodified_reference_passes(
        self, env: Environment, tmp_path: Path, isolation: Literal["same", "fresh"]
    ) -> None:
        prepared = await _prepare(env, GradeMaterial(reference_dir=_reference(tmp_path)), isolation)
        try:
            await verify_reference(prepared)
        finally:
            await prepared.close()

    async def test_an_overwritten_staged_reference_is_an_error_not_a_score(
        self, env: Environment, tmp_path: Path, isolation: Literal["same", "fresh"]
    ) -> None:
        """Exactly what a surviving `cp my_answer.py <staged reference>/` does."""
        prepared = await _prepare(env, GradeMaterial(reference_dir=_reference(tmp_path)), isolation)
        try:
            if env.capabilities.isolation != "none":
                await verify_reference(prepared)  # a no-op under docker, by decision
                return
            assert prepared.staged_reference is not None
            forged = Path(prepared.staged_reference) / "solution.py"
            await asyncio.to_thread(forged.chmod, 0o644)
            await asyncio.to_thread(forged.write_text, "def whatever_the_agent_wrote(): ...", encoding="utf-8")
            with pytest.raises(EnvError, match="reference modified during grading"):
                await verify_reference(prepared)
        finally:
            await prepared.close()

    async def test_a_file_added_to_the_staged_copy_is_detected(
        self, env: Environment, tmp_path: Path, isolation: Literal["same", "fresh"]
    ) -> None:
        prepared = await _prepare(env, GradeMaterial(reference_dir=_reference(tmp_path)), isolation)
        try:
            if env.capabilities.isolation != "none":
                return
            assert prepared.staged_reference is not None
            staged = Path(prepared.staged_reference)
            await asyncio.to_thread(staged.chmod, 0o755)
            await asyncio.to_thread((staged / "extra.py").write_text, "", encoding="utf-8")
            with pytest.raises(EnvError):
                await verify_reference(prepared)
        finally:
            await prepared.close()

    async def test_a_copy_that_did_not_deliver_the_source_is_detected(
        self, env: Environment, tmp_path: Path, isolation: Literal["same", "fresh"]
    ) -> None:
        """The half digesting the source could never see: a staged tree that never matched.

        Simulated by moving the digest, because a faithful copy is what the code does -- the
        point is that the comparison is between the source's digest and the COPY.
        """
        prepared = await _prepare(env, GradeMaterial(reference_dir=_reference(tmp_path)), isolation)
        try:
            if env.capabilities.isolation != "none":
                return
            prepared.reference_digest = "sha256:a-tree-that-was-never-staged"
            with pytest.raises(EnvError, match="reference modified during grading"):
                await verify_reference(prepared)
        finally:
            await prepared.close()

    async def test_no_reference_is_never_a_tamper(self, env: Environment, isolation: Literal["same", "fresh"]) -> None:
        prepared = await _prepare(env, GradeMaterial(), isolation)
        try:
            await verify_reference(prepared)
        finally:
            await prepared.close()


class TestAFailedStaging:
    async def test_close_removes_what_had_already_been_copied(
        self, env: Environment, tmp_path: Path, isolation: Literal["same", "fresh"], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An upload that copies the reference and then fails must not leave it behind.

        Under `same` that leftover sits in the execute container, which is the one place the
        material must never be once grading is over.
        """
        real_upload = type(env).upload

        async def upload(self: Environment, local: Path, remote: str, **kwargs: Any) -> None:
            await real_upload(self, local, remote, **kwargs)
            raise EnvError("the upload stopped")

        monkeypatch.setattr(type(env), "upload", upload)
        with pytest.raises(EnvError, match="the upload stopped"):
            await _prepare(env, GradeMaterial(reference_dir=_reference(tmp_path)), isolation)
        if isolation == "same":
            assert not await env.exists(f"{env.scratch_root}/{REFERENCES_SUBDIR}")
