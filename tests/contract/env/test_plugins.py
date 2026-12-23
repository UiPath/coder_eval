"""`PluginStep`, over every driver: the skills arrive, and nothing else does.

A staged skill is a copy, not a link. Each case drives the step against an `Environment`, so it
runs under docker too.

The copy is the isolated branch: it builds one tree for each distinct `StagedPlugins` in the run's
trees directory, which a docker container mounts read-only (ADR 0028). On the local driver the
module's `env` is a `ContainerShapedEnvironment` and the build runs under `make verify` too.
`TestTheLocalReference` takes the plain local environment: tempdir references the sources (ADR
0010).
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from collections.abc import AsyncIterator, Callable, Iterator
from pathlib import Path
from typing import Any, Literal

import pytest

from coder_eval.env.build import WorkspaceBuild
from coder_eval.env.grade_env import GradeMaterial, prepare_grade
from coder_eval.env.ignore import effective_ignore_patterns
from coder_eval.env.local import LocalEnvironment
from coder_eval.env.plugins import PLUGIN_LINKS_SUBDIR, PLUGINS_SUBDIR, PluginStep, skill_trees, tree_key
from coder_eval.env.protocol import BuildError, Environment, EnvSpec
from coder_eval.kernel.digests import digest_tree
from coder_eval.schema.records.common import FailureBoundary
from coder_eval.schema.records.plan import StagedPlugins
from coder_eval.testing.conformance import ContainerShapedEnvironment
from tests.contract.env.conftest import build_environment, is_docker
from tests.hermetic import shell_python


@pytest.fixture
def trees() -> Iterator[Path]:
    """The run's host directory of skill trees."""
    with skill_trees() as root:
        yield root


@pytest.fixture
async def env(driver: str, spec: Callable[..., EnvSpec], trees: Path) -> AsyncIterator[Environment]:
    """An environment that takes the copy: docker itself, or the local driver shaped as a container."""
    shaped = spec(skill_trees=trees)
    environment = ContainerShapedEnvironment(shaped) if driver == "local" else build_environment(driver, shaped)
    await environment.start()
    try:
        yield environment
    finally:
        await environment.stop()


@pytest.fixture
async def local_env(driver: str, spec: Callable[..., EnvSpec]) -> AsyncIterator[Environment]:
    """The plain local environment, which references the sources; a docker driver has no such branch."""
    if driver != "local":
        pytest.skip("only a local environment references the sources")
    environment = LocalEnvironment(spec())
    await environment.start()
    try:
        yield environment
    finally:
        await environment.stop()


def _build(env: Environment) -> WorkspaceBuild:
    return WorkspaceBuild(root=env.workspace_root, scratch=env.scratch_root, ignore=effective_ignore_patterns(()))


def _skill(parent: Path, name: str, *, frontmatter_name: str | None = None) -> Path:
    skill_dir = parent / name
    skill_dir.mkdir(parents=True)
    declared = name if frontmatter_name is None else frontmatter_name
    (skill_dir / "SKILL.md").write_text(f"---\nname: {declared}\ndescription: d\n---\nbody\n", encoding="utf-8")
    return skill_dir


def _named(root: Path, name: str) -> None:
    root.joinpath(".claude-plugin").mkdir(parents=True, exist_ok=True)
    root.joinpath(".claude-plugin", "plugin.json").write_text(json.dumps({"name": name}), encoding="utf-8")


def _staged(*roots: Path, digests: dict[str, str] | None = None) -> StagedPlugins:
    """What `plan` recorded for these roots. Digests are taken now unless a test forces one."""
    return StagedPlugins(sources=[str(root) for root in roots], digests=digests or {})


async def _apply(env: Environment, *roots: Path, digests: dict[str, str] | None = None) -> WorkspaceBuild:
    build = _build(env)
    await PluginStep(_staged(*roots, digests=digests)).apply(env, build)
    return build


async def _keys(trees: Path) -> list[str]:
    """The key directories the run's trees directory holds."""
    return await asyncio.to_thread(lambda: sorted(path.name for path in trees.iterdir()))


async def _listing(env: Environment, build: WorkspaceBuild) -> list[str]:
    assert build.plugin_root is not None
    return sorted(await env.walk(build.plugin_root))


class TestTheStagedTree:
    async def test_the_staged_root_has_no_merged_manifest(self, env: Environment, tmp_path: Path) -> None:
        """A manifest at the root would make the whole staging dir read as one plugin."""
        _skill(tmp_path / "plugin" / "skills", "alpha")
        build = await _apply(env, tmp_path / "plugin")
        assert not await env.exists(f"{build.plugin_root}/.claude-plugin/plugin.json")

    async def test_both_views_carry_the_skill(self, env: Environment, tmp_path: Path) -> None:
        """Claude Code reads `plugins/<name>/skills/<skill>` and a flat `skills/<skill>`."""
        _skill(tmp_path / "plugin" / "skills", "alpha")
        build = await _apply(env, tmp_path / "plugin")
        assert await _listing(env, build) == [
            "plugins/plugin/.claude-plugin/plugin.json",
            "plugins/plugin/skills/alpha/SKILL.md",
            "skills/alpha/SKILL.md",
        ]

    async def test_the_plugin_name_is_the_manifest_name_else_the_directory_name(
        self, env: Environment, tmp_path: Path
    ) -> None:
        _skill(tmp_path / "renamed-dir" / "skills", "baz")
        _named(tmp_path / "renamed-dir", "realname")
        _skill(tmp_path / "nomanifest" / "skills", "bar")
        build = await _apply(env, tmp_path / "renamed-dir", tmp_path / "nomanifest")
        staged = await _listing(env, build)
        assert [entry for entry in staged if entry.startswith(f"{PLUGINS_SUBDIR}/")] == [
            "plugins/nomanifest/.claude-plugin/plugin.json",
            "plugins/nomanifest/skills/bar/SKILL.md",
            "plugins/realname/.claude-plugin/plugin.json",
            "plugins/realname/skills/baz/SKILL.md",
        ]

    async def test_a_single_skill_root_is_copied_whole(self, env: Environment, tmp_path: Path) -> None:
        """A root holding `SKILL.md` is one skill, named by its own frontmatter."""
        root = tmp_path / "solo"
        root.mkdir()
        (root / "SKILL.md").write_text("---\nname: solo\ndescription: d\n---\n", encoding="utf-8")
        build = await _apply(env, root)
        assert "skills/solo/SKILL.md" in await _listing(env, build)

    async def test_a_manifest_plugin_with_skills_under_the_root_is_wrapped_under_its_manifest_name(
        self, env: Environment, tmp_path: Path
    ) -> None:
        root = tmp_path / "mroot"
        _skill(root, "zed")
        _named(root, "manifroot")
        build = await _apply(env, root)
        assert "plugins/manifroot/skills/zed/SKILL.md" in await _listing(env, build)

    async def test_a_bare_skills_directory_is_wrapped_with_a_name_only_manifest(
        self, env: Environment, tmp_path: Path
    ) -> None:
        """A manifest `skills` key makes the Claude CLI load no skill at all."""
        bare = tmp_path / "bare"
        _skill(bare, "foo")
        build = await _apply(env, bare)
        manifest = await env.read(f"{build.plugin_root}/plugins/bare/.claude-plugin/plugin.json")
        assert json.loads(manifest) == {"name": "bare"}

    async def test_an_unreadable_manifest_names_the_plugin_by_its_directory(
        self, env: Environment, tmp_path: Path
    ) -> None:
        root = tmp_path / "broken"
        _skill(root / "skills", "alpha")
        root.joinpath(".claude-plugin").mkdir()
        root.joinpath(".claude-plugin", "plugin.json").write_text("{", encoding="utf-8")
        build = await _apply(env, root)
        assert "plugins/broken/skills/alpha/SKILL.md" in await _listing(env, build)

    async def test_both_authored_layouts_stage_the_same_skills(self, env: Environment, tmp_path: Path) -> None:
        """A plugin root and a bare skills directory offering one name arrive identically."""
        _skill(tmp_path / "plugin" / "skills", "alpha")
        _skill(tmp_path / "bare", "alpha")
        through_plugin = await _listing(env, await _apply(env, tmp_path / "plugin"))
        through_bare = await _listing(env, await _apply(env, tmp_path / "bare"))
        flat = [entry for entry in through_plugin if entry.startswith("skills/")]
        assert flat == [entry for entry in through_bare if entry.startswith("skills/")]

    async def test_the_same_staged_plugins_reuse_one_tree(self, env: Environment, tmp_path: Path, trees: Path) -> None:
        _skill(tmp_path / "plugin" / "skills", "alpha")
        first = await _apply(env, tmp_path / "plugin")
        skill = trees / tree_key(_staged(tmp_path / "plugin")) / "skills" / "alpha" / "SKILL.md"
        built = skill.stat().st_mtime_ns
        second = await _apply(env, tmp_path / "plugin")
        assert second.plugin_root == first.plugin_root
        assert await _keys(trees) == [tree_key(_staged(tmp_path / "plugin"))]
        assert skill.stat().st_mtime_ns == built

    async def test_different_staged_plugins_get_different_trees(self, env: Environment, tmp_path: Path) -> None:
        """A tree is never merged into: a skill another plan offered must not stand beside these."""
        _skill(tmp_path / "first" / "skills", "stale")
        first = await _apply(env, tmp_path / "first")
        _skill(tmp_path / "second" / "skills", "fresh")
        build = await _apply(env, tmp_path / "second")
        assert build.plugin_root != first.plugin_root
        assert [entry for entry in await _listing(env, build) if entry.startswith("skills/")] == [
            "skills/fresh/SKILL.md"
        ]

    async def test_the_staged_root_is_absolute(self, env: Environment, tmp_path: Path) -> None:
        """Every harness runs with the workspace as cwd, so a relative root would name nothing."""
        _skill(tmp_path / "plugin" / "skills", "alpha")
        build = await _apply(env, tmp_path / "plugin")
        assert build.plugin_root is not None
        assert Path(build.plugin_root).is_absolute()

    async def test_the_plugin_dirs_and_the_skill_roots_are_the_staged_paths(
        self, env: Environment, tmp_path: Path
    ) -> None:
        _skill(tmp_path / "plugin" / "skills", "alpha")
        build = await _apply(env, tmp_path / "plugin")
        root = build.plugin_root
        assert build.plugin_dirs == (f"{root}/{PLUGINS_SUBDIR}/plugin",)
        assert build.skill_roots == (f"{root}/skills",)


class TestOnlySkillsTravel:
    async def test_content_outside_a_skill_is_absent(self, env: Environment, tmp_path: Path) -> None:
        """The digest `plan` records is per skill, so a skill is the largest unit this can prove.

        0.12.7 links the root whole, and everything under it travels. Nothing outside a
        skill does now, which is a deliberate narrowing, not an oversight.
        """
        root = tmp_path / "plugin"
        _skill(root / "skills", "alpha")
        _named(root, "plugin")
        for relative in ["README.md", "agents/a.md", "commands/c.md", "hooks/hooks.json", ".mcp.json"]:
            root.joinpath(relative).parent.mkdir(parents=True, exist_ok=True)
            root.joinpath(relative).write_text("x", encoding="utf-8")
        build = await _apply(env, root)
        assert await _listing(env, build) == [
            "plugins/plugin/.claude-plugin/plugin.json",
            "plugins/plugin/skills/alpha/SKILL.md",
            "skills/alpha/SKILL.md",
        ]

    async def test_a_skills_own_files_all_travel(self, env: Environment, tmp_path: Path) -> None:
        """Inside a skill, everything goes: a checklist the SKILL.md points at is the skill."""
        skill = _skill(tmp_path / "plugin" / "skills", "alpha")
        skill.joinpath("checklists").mkdir()
        skill.joinpath("checklists", "one.md").write_text("c", encoding="utf-8")
        build = await _apply(env, tmp_path / "plugin")
        assert "skills/alpha/checklists/one.md" in await _listing(env, build)


class TestTheDigestGate:
    async def test_a_skill_that_changed_since_plan_fails_the_build(self, env: Environment, tmp_path: Path) -> None:
        """The run offered a specific tree; the agent must get that tree or no run at all."""
        _skill(tmp_path / "plugin" / "skills", "alpha")
        with pytest.raises(BuildError, match="'alpha' changed since plan") as raised:
            await _apply(env, tmp_path / "plugin", digests={"alpha": "sha256:not-what-is-there"})
        assert raised.value.boundary is FailureBoundary.TASK

    async def test_a_failed_build_leaves_no_partial_tree(self, env: Environment, tmp_path: Path, trees: Path) -> None:
        _skill(tmp_path / "plugin" / "skills", "alpha")
        for _ in range(2):
            with pytest.raises(BuildError, match="changed since plan"):
                await _apply(env, tmp_path / "plugin", digests={"alpha": "sha256:not-what-is-there"})
            assert await _keys(trees) == []

    async def test_the_digest_plan_recorded_passes(self, env: Environment, tmp_path: Path) -> None:
        skill = _skill(tmp_path / "plugin" / "skills", "alpha")
        build = await _apply(env, tmp_path / "plugin", digests={"alpha": digest_tree(skill)})
        assert "skills/alpha/SKILL.md" in await _listing(env, build)

    async def test_a_skill_the_plan_never_digested_is_not_gated(self, env: Environment, tmp_path: Path) -> None:
        """An older plan record carries no digest for it; the absence is not a mismatch."""
        _skill(tmp_path / "plugin" / "skills", "alpha")
        build = await _apply(env, tmp_path / "plugin", digests={"other": "sha256:unrelated"})
        assert "skills/alpha/SKILL.md" in await _listing(env, build)


class TestNoSkillTrees:
    async def test_an_isolated_environment_without_skill_trees_fails_at_the_framework(
        self, driver: str, spec: Callable[..., EnvSpec], tmp_path: Path
    ) -> None:
        if driver != "local":
            pytest.skip("the local driver shaped as a container is enough to reach the branch")
        environment = ContainerShapedEnvironment(spec())
        await environment.start()
        try:
            _skill(tmp_path / "plugin" / "skills", "alpha")
            with pytest.raises(BuildError, match="only through the run's skill trees") as raised:
                await _apply(environment, tmp_path / "plugin")
            assert raised.value.boundary is FailureBoundary.FRAMEWORK
        finally:
            await environment.stop()


class TestAnUnsharedTreesDirectory:
    async def test_a_tree_the_environment_cannot_see_fails_at_the_framework(
        self, driver: str, env: Environment, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A daemon that cannot see the host temp dir mounts an empty directory: no silent loss of skills."""
        if driver != "local":
            pytest.skip("the local driver shaped as a container is enough to reach the check")

        async def unseen(_path: str) -> bool:
            return False

        monkeypatch.setattr(env, "exists", unseen)
        _skill(tmp_path / "plugin" / "skills", "alpha")
        with pytest.raises(BuildError, match="cannot see the run's skill tree") as raised:
            await _apply(env, tmp_path / "plugin")
        assert raised.value.boundary is FailureBoundary.FRAMEWORK


class TestNoPlugins:
    async def test_no_sources_leaves_no_plugin_root(self, env: Environment) -> None:
        build = _build(env)
        await PluginStep(StagedPlugins()).apply(env, build)
        assert (build.plugin_root, build.plugin_dirs, build.skill_roots) == (None, (), ())

    async def test_no_sources_on_a_local_environment_offers_nothing(self, local_env: Environment) -> None:
        build = _build(local_env)
        await PluginStep(StagedPlugins()).apply(local_env, build)
        assert (build.plugin_root, build.plugin_dirs, build.skill_roots) == (None, (), ())


def _tree(root: Path) -> dict[str, tuple[bytes, int]]:
    """Every file, dir and link under ``root``: its bytes (a link's target) and its mode, not followed."""
    found: dict[str, tuple[bytes, int]] = {}
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        for name in [*dirnames, *filenames]:
            path = Path(dirpath) / name
            content = (
                str(path.readlink()).encode() if path.is_symlink() else path.read_bytes() if path.is_file() else b""
            )
            found[str(path.relative_to(root))] = (content, path.lstat().st_mode)
    return found


class TestTheLocalReference:
    """tempdir references the authored sources: no copy, no digest."""

    async def test_nothing_is_copied(self, local_env: Environment, tmp_path: Path) -> None:
        _skill(tmp_path / "plugin" / "skills", "alpha")
        build = await _apply(local_env, tmp_path / "plugin")
        assert not await local_env.exists(f"{build.scratch}/{PLUGINS_SUBDIR}")
        assert build.plugin_root is None

    async def test_the_plugin_dirs_are_the_sources(self, local_env: Environment, tmp_path: Path) -> None:
        _skill(tmp_path / "first" / "skills", "alpha")
        _skill(tmp_path / "second" / "skills", "beta")
        build = await _apply(local_env, tmp_path / "first", tmp_path / "second")
        assert build.plugin_dirs == (str(tmp_path / "first"), str(tmp_path / "second"))

    async def test_the_skill_roots_are_the_source_folders(self, local_env: Environment, tmp_path: Path) -> None:
        _skill(tmp_path / "first" / "skills", "alpha")
        _skill(tmp_path / "bare", "beta")
        build = await _apply(local_env, tmp_path / "first", tmp_path / "bare")
        assert build.skill_roots == (str(tmp_path / "first" / "skills"), str(tmp_path / "bare"))

    async def test_a_skill_changed_since_plan_is_not_gated(self, local_env: Environment, tmp_path: Path) -> None:
        _skill(tmp_path / "plugin" / "skills", "alpha")
        build = await _apply(local_env, tmp_path / "plugin", digests={"alpha": "sha256:not-what-is-there"})
        assert build.skill_roots == (str(tmp_path / "plugin" / "skills"),)

    async def test_the_sources_are_unchanged(self, local_env: Environment, tmp_path: Path) -> None:
        _skill(tmp_path / "plugin" / "skills", "alpha")
        _skill(tmp_path / "bare", "beta")
        before = await asyncio.to_thread(_tree, tmp_path / "plugin"), await asyncio.to_thread(_tree, tmp_path / "bare")
        await _apply(local_env, tmp_path / "plugin", tmp_path / "bare")
        after = await asyncio.to_thread(_tree, tmp_path / "plugin"), await asyncio.to_thread(_tree, tmp_path / "bare")
        assert after == before

    async def test_a_bare_source_gets_a_one_link_wrapper(self, local_env: Environment, tmp_path: Path) -> None:
        """Claude loads no skill from a bare folder passed as a plugin dir."""
        bare = tmp_path / "bare"
        _skill(bare, "beta")
        build = await _apply(local_env, bare)
        wrapper = Path(f"{build.scratch}/{PLUGIN_LINKS_SUBDIR}/bare")
        assert build.plugin_dirs == (str(wrapper),)
        entries = await asyncio.to_thread(lambda: list(wrapper.iterdir()))
        assert [entry.name for entry in entries] == ["skills"]
        assert entries[0].is_symlink()
        assert entries[0].resolve() == bare.resolve()


class TestInsideTheContainer:
    @pytest.mark.docker
    async def test_the_authored_root_is_not_there_and_the_staged_one_is(
        self, driver: str, env: Environment, tmp_path: Path
    ) -> None:
        """A skill is reachable only through the staged root.

        0.12.7 mounts the authored root at its own path and masks it with a tmpfs. Copy-in
        makes the mask unnecessary, and this is the assertion that says so — asked of a shell
        inside the environment, not of the host.
        """
        if not is_docker(driver):
            pytest.skip("the local driver shares the host filesystem, so the authored root is there by construction")
        root = tmp_path / "plugin"
        _skill(root / "skills", "alpha")
        build = await _apply(env, root)
        assert not await env.exists(str(root))
        assert await env.exists(f"{build.plugin_root}/skills/alpha/SKILL.md")
        seen = await env.exec(["sh", "-c", f"cat {build.plugin_root}/skills/alpha/SKILL.md"])
        assert "name: alpha" in seen.stdout

    async def test_a_wrapper_name_that_is_not_one_segment_is_refused(
        self, local_env: Environment, tmp_path: Path
    ) -> None:
        """`plan` checks the name; a manifest edited after it must not put the wrapper outside scratch."""
        bare = tmp_path / "bare"
        _skill(bare, "beta")
        _named(bare, "../escaped")
        with pytest.raises(BuildError, match="not one path segment"):
            await _apply(local_env, bare)
        assert not await asyncio.to_thread((tmp_path / "escaped").exists)

    @pytest.mark.docker
    async def test_the_tree_is_read_only_in_the_container(self, driver: str, env: Environment, tmp_path: Path) -> None:
        """Mounted `:ro`: neither the agent nor root can change an offered skill."""
        if not is_docker(driver):
            pytest.skip("only a container mounts the trees")
        _skill(tmp_path / "plugin" / "skills", "alpha")
        build = await _apply(env, tmp_path / "plugin")
        target = f"{build.plugin_root}/skills/alpha/x"
        assert (await env.exec(["touch", target], timeout_seconds=30, as_agent=True)).exit_code != 0
        assert (await env.exec(["touch", target], timeout_seconds=30)).exit_code != 0
        assert not await env.exists(target)

    @pytest.mark.docker
    async def test_the_uid_agent_can_read_an_offered_skill(self, driver: str, env: Environment, tmp_path: Path) -> None:
        if driver != "docker":
            pytest.skip("the uid driver is the one whose read is in question")
        _skill(tmp_path / "plugin" / "skills", "alpha")
        build = await _apply(env, tmp_path / "plugin")
        seen = await env.exec(["cat", f"{build.plugin_root}/skills/alpha/SKILL.md"], timeout_seconds=30, as_agent=True)
        assert "name: alpha" in seen.stdout


@pytest.fixture(params=["same", "fresh"])
def isolation(request: pytest.FixtureRequest, driver: str) -> Literal["same", "fresh"]:
    """Both modes, every docker case: a restored container must mount the same trees."""
    if request.param == "fresh" and not is_docker(driver):
        pytest.skip("a host grade is 'same'")
    return request.param  # type: ignore[no-any-return]


CHECK_CODE = (
    "import os; print(open(os.path.join(os.environ['PLUGIN_DIRS'], 'skills', 'alpha', 'scripts', 'check.txt')).read())"
)
"""What a grader that runs the skill's own script does first: find a skill file through the variable."""


async def _read_through_plugin_dirs(env: Environment, build: WorkspaceBuild, interpreter: str, **kwargs: Any) -> str:
    await env.hand_over(build)
    prepared = await prepare_grade(env, build, GradeMaterial(), swept=await env.sweep(), **kwargs)
    try:
        read = await prepared.workspace.run(
            shell_python(CHECK_CODE, interpreter=interpreter), timeout_seconds=30, env=prepared.criterion_env
        )
    finally:
        await prepared.close()
    assert read.exit_code == 0, read
    return read.stdout.strip()


def _checked_skill(tmp_path: Path, skills_dir: str = "plugin/skills") -> Path:
    """A skill ``alpha`` whose script the grade reads; the source root is ``skills_dir``'s first segment."""
    skill = _skill(tmp_path / skills_dir, "alpha")
    skill.joinpath("scripts").mkdir()
    skill.joinpath("scripts", "check.txt").write_text("CHECKED", encoding="utf-8")
    return tmp_path / Path(skills_dir).parts[0]


class TestTheGradeFindsThePlugin:
    """ADR 0012#grade-command-gets-plugin: a grade command reads the staged plugin through `PLUGIN_DIRS`."""

    async def test_a_grade_command_reads_a_skill_file_through_plugin_dirs(
        self, driver: str, env: Environment, tmp_path: Path, isolation: Literal["same", "fresh"]
    ) -> None:
        build = await _apply(env, _checked_skill(tmp_path))
        interpreter = "python3" if is_docker(driver) else sys.executable
        assert await _read_through_plugin_dirs(env, build, interpreter, isolation=isolation) == "CHECKED"

    @pytest.mark.parametrize("skills_dir", ["plugin/skills", "bare"], ids=["plugin", "bare-wrapped"])
    async def test_a_host_grade_reads_the_source_through_plugin_dirs(
        self, local_env: Environment, tmp_path: Path, skills_dir: str
    ) -> None:
        """tempdir references the source: a plugin as it is, a bare skills folder through its one-link wrapper."""
        build = await _apply(local_env, _checked_skill(tmp_path, skills_dir))
        assert await _read_through_plugin_dirs(local_env, build, sys.executable) == "CHECKED"
