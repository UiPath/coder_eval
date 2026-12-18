"""The builder steps, over every driver.

Each case drives the step against an `Environment`, so it runs under docker too.
"""

from __future__ import annotations

import asyncio
import os
import shutil
import subprocess
from collections.abc import Callable
from pathlib import Path

import pytest

from coder_eval.env.build import WorkspaceBuild
from coder_eval.env.ignore import effective_ignore_patterns
from coder_eval.env.protocol import BuildError, Environment, EnvSpec
from coder_eval.env.steps import MockPathStep, NodeEnvStep, PythonEnvStep, TemplateStep
from coder_eval.env.workspace import EnvWorkspace
from coder_eval.kernel.retry import CLONE_RETRY
from coder_eval.schema.inputs.sandbox import NodeEnvConfig, PythonEnvConfig
from coder_eval.schema.inputs.templates import RepoSource, StarterFile, StarterFilesSource, TemplateDirSource
from coder_eval.schema.records.common import FailureBoundary
from tests.contract.env.conftest import DOCKER_USERS, build_environment, plant, run_python, shim
from tests.hermetic import hermetic_path
from tests.unit.env.test_dockerfiles import FRAMEWORK, dockerfile_arg


def _build(env: Environment, *, ignore: tuple[str, ...] = ()) -> WorkspaceBuild:
    return WorkspaceBuild(root=env.workspace_root, scratch=env.scratch_root, ignore=effective_ignore_patterns(ignore))


def _template(tmp_path: Path, files: dict[str, str], *, name: str = "template") -> Path:
    root = tmp_path / name
    for relative, content in files.items():
        target = root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    root.mkdir(parents=True, exist_ok=True)
    return root


async def _listing(env: Environment) -> list[str]:
    return await env.walk(str(env.workspace_root))


async def _read(env: Environment, relative: str) -> str:
    return (await env.read(f"{env.workspace_root}/{relative}")).decode("utf-8")


class TestTemplateDir:
    async def test_a_template_directory_is_copied_whole(self, env: Environment, tmp_path: Path) -> None:
        source = _template(tmp_path, {"src/main.py": "print('hi')", "README.md": "# t"})
        await TemplateStep([TemplateDirSource(path=str(source))]).apply(env, _build(env))
        assert sorted(await _listing(env)) == ["README.md", "src/main.py"]
        assert await _read(env, "src/main.py") == "print('hi')"

    async def test_a_mount_point_nests_the_template(self, env: Environment, tmp_path: Path) -> None:
        source = _template(tmp_path, {"a.txt": "a"})
        await TemplateStep([TemplateDirSource(path=str(source), mount_point="sub/dir")]).apply(env, _build(env))
        assert await _listing(env) == ["sub/dir/a.txt"]

    async def test_the_default_mount_point_is_the_workspace_root(self, env: Environment, tmp_path: Path) -> None:
        """`TemplateDirSource.mount_point` defaults to ``"."``, which is the root, not a subdirectory."""
        source = _template(tmp_path, {"a.txt": "a"})
        await TemplateStep([TemplateDirSource(path=str(source))]).apply(env, _build(env))
        assert await _listing(env) == ["a.txt"]

    async def test_a_missing_template_directory_is_refused(self, env: Environment, tmp_path: Path) -> None:
        with pytest.raises(BuildError, match="template directory not found") as raised:
            await TemplateStep([TemplateDirSource(path=str(tmp_path / "absent"))]).apply(env, _build(env))
        assert raised.value.boundary is FailureBoundary.TASK

    async def test_a_template_path_that_is_a_file_is_refused(self, env: Environment, tmp_path: Path) -> None:
        plain = tmp_path / "plain.txt"
        plain.write_text("x", encoding="utf-8")
        with pytest.raises(BuildError, match="not a directory") as raised:
            await TemplateStep([TemplateDirSource(path=str(plain))]).apply(env, _build(env))
        assert raised.value.boundary is FailureBoundary.TASK

    async def test_no_sources_leaves_an_empty_workspace(self, env: Environment) -> None:
        await TemplateStep([]).apply(env, _build(env))
        assert await _listing(env) == []


class TestRepoSource:
    """A repo source is a command, not a copy, so it runs through the environment.

    The URL is a local repository: the gate must not need a network, and `git clone` treats a
    path exactly as it treats a remote.
    """

    @pytest.fixture(autouse=True)
    def _local_only(self, driver: str) -> None:
        """A local path is a repository only the local driver can reach.

        `git clone` treats a directory exactly as it treats a remote, which is what keeps these
        cases off the network — and is also why they cannot run inside a container, where that
        directory does not exist. The docker side of a repo source is a URL, and a suite that
        needed one would be a suite that needed the internet.
        """
        if driver != "local":
            pytest.skip("a repo source reachable from a container is a network URL")

    @staticmethod
    def _origin(tmp_path: Path) -> Path:
        origin = tmp_path / "origin"
        origin.mkdir()
        (origin / "app.py").write_bytes(b"print('v1')\n")
        identity = ["-c", "user.email=t@t", "-c", "user.name=t"]
        for argv in (
            [GIT, "init", "-q", "-b", "main"],
            [GIT, *identity, "add", "app.py"],
            [GIT, *identity, "commit", "-q", "-m", "one"],
        ):
            subprocess.run(argv, cwd=origin, check=True, capture_output=True, stdin=subprocess.DEVNULL, timeout=30)
        return origin

    async def test_a_repository_is_cloned_into_the_repo_subdirectory(self, env: Environment, tmp_path: Path) -> None:
        origin = await asyncio.to_thread(self._origin, tmp_path)
        await TemplateStep([RepoSource(url=str(origin))]).apply(env, _build(env))
        assert await _read(env, "repo/app.py") == "print('v1')\n"

    async def test_a_host_autocrlf_does_not_change_the_checked_out_bytes(
        self, driver: str, spec: Callable[..., EnvSpec], tmp_path: Path
    ) -> None:
        """A Windows host has ``core.autocrlf=true``; the clone keeps the commit's ``\\n``.

        ADR 0010#clone-keeps-bytes.
        """
        origin = await asyncio.to_thread(self._origin, tmp_path)
        global_config = tmp_path / "global.gitconfig"
        global_config.write_text("[core]\n\tautocrlf = true\n", encoding="utf-8")
        environ = {"PATH": hermetic_path(), "HOME": str(tmp_path), "GIT_CONFIG_GLOBAL": str(global_config)}
        env = build_environment(driver, spec(environ=environ))
        await env.start()
        try:
            await TemplateStep([RepoSource(url=str(origin))]).apply(env, _build(env))
            assert await env.read(f"{env.workspace_root}/repo/app.py") == b"print('v1')\n"
        finally:
            await env.stop()

    async def test_a_pinned_commit_is_checked_out(self, env: Environment, tmp_path: Path) -> None:
        origin = await asyncio.to_thread(self._origin, tmp_path)
        first = await asyncio.to_thread(_head, origin)
        await asyncio.to_thread((origin / "app.py").write_text, "print('v2')\n", encoding="utf-8")
        await asyncio.to_thread(_commit, origin, "two")
        await TemplateStep([RepoSource(url=str(origin), commit=first)]).apply(env, _build(env))
        assert await _read(env, "repo/app.py") == "print('v1')\n"

    async def test_a_clone_that_fails_names_the_url(self, env: Environment, tmp_path: Path, slept: list[float]) -> None:
        with pytest.raises(BuildError, match="could not clone") as raised:
            await TemplateStep([RepoSource(url=str(tmp_path / "not-a-repo"))]).apply(env, _build(env))
        assert raised.value.boundary is FailureBoundary.SANDBOX
        assert len(slept) == CLONE_RETRY.max_retries

    async def test_a_commit_that_does_not_exist_fails_the_build(self, env: Environment, tmp_path: Path) -> None:
        origin = await asyncio.to_thread(self._origin, tmp_path)
        with pytest.raises(BuildError, match="could not check out") as raised:
            await TemplateStep([RepoSource(url=str(origin), commit="0" * 40)]).apply(env, _build(env))
        assert raised.value.boundary is FailureBoundary.SANDBOX

    async def test_a_repo_and_a_template_directory_coexist(self, env: Environment, tmp_path: Path) -> None:
        """The clone targets ``repo/`` and the staging tree everything else, so they cannot collide."""
        origin = await asyncio.to_thread(self._origin, tmp_path)
        template = _template(tmp_path, {"notes.md": "n"})
        step = TemplateStep([RepoSource(url=str(origin)), TemplateDirSource(path=str(template))])
        build = _build(env)
        await step.apply(env, build)
        assert await EnvWorkspace(env, build)._matches("**/*") == ["notes.md", "repo/app.py"]
        assert any(entry.startswith("repo/.git/") for entry in await _listing(env)), (
            "the clone's own .git must be on disk; the ignore set is what keeps it out of a grade"
        )

    async def test_a_copy_lands_after_every_clone_whatever_the_order(self, env: Environment, tmp_path: Path) -> None:
        """The copies upload once, after the clones: a template file over ``repo/`` wins."""
        origin = await asyncio.to_thread(self._origin, tmp_path)
        template = _template(tmp_path, {"repo/app.py": "from the template"})
        step = TemplateStep([TemplateDirSource(path=str(template)), RepoSource(url=str(origin))])
        await step.apply(env, _build(env))
        assert await _read(env, "repo/app.py") == "from the template"


class TestTemplateIgnorePatterns:
    async def test_the_default_set_is_applied(self, env: Environment, tmp_path: Path) -> None:
        source = _template(
            tmp_path,
            {"keep.py": "k", "__pycache__/x.pyc": "c", ".venv/pyvenv.cfg": "v", "node_modules/a/i.js": "j"},
        )
        await TemplateStep([TemplateDirSource(path=str(source))]).apply(env, _build(env))
        assert await _listing(env) == ["keep.py"]

    async def test_a_negation_un_ignores_a_default(self, env: Environment, tmp_path: Path) -> None:
        source = _template(tmp_path, {"dist/bundle.js": "b", "keep.py": "k"})
        await TemplateStep([TemplateDirSource(path=str(source))], ["!dist"]).apply(env, _build(env))
        assert sorted(await _listing(env)) == ["dist/bundle.js", "keep.py"]

    async def test_an_addition_ignores_more(self, env: Environment, tmp_path: Path) -> None:
        source = _template(tmp_path, {"notes.bak": "b", "keep.py": "k"})
        await TemplateStep([TemplateDirSource(path=str(source))], ["*.bak"]).apply(env, _build(env))
        assert await _listing(env) == ["keep.py"]

    async def test_an_include_pattern_re_includes_an_ignored_path(self, env: Environment, tmp_path: Path) -> None:
        source = _template(tmp_path, {"dist/bundle.js": "b", "dist/other.js": "o"})
        step = TemplateStep([TemplateDirSource(path=str(source), include_patterns=["dist/bundle.js"])])
        await step.apply(env, _build(env))
        assert await _listing(env) == ["dist/bundle.js"]

    async def test_an_include_pattern_star_crosses_a_separator(self, env: Environment, tmp_path: Path) -> None:
        """``*`` does not stop at ``/`` here: an include can only widen what was rejected."""
        source = _template(tmp_path, {"tools/a/b/dist/x.js": "x", "other.py": "o"})
        step = TemplateStep([TemplateDirSource(path=str(source), include_patterns=["tools/*/dist/*"])])
        await step.apply(env, _build(env))
        assert sorted(await _listing(env)) == ["other.py", "tools/a/b/dist/x.js"]

    async def test_a_leading_dot_slash_is_stripped_from_an_include(self, env: Environment, tmp_path: Path) -> None:
        source = _template(tmp_path, {"build/out.txt": "o"})
        step = TemplateStep([TemplateDirSource(path=str(source), include_patterns=["./build/out.txt"])])
        await step.apply(env, _build(env))
        assert await _listing(env) == ["build/out.txt"]

    async def test_an_ancestor_name_does_not_filter_the_whole_template(self, env: Environment, tmp_path: Path) -> None:
        """The ignore test is template-relative: a template living under a directory named
        ``build`` would otherwise copy nothing at all."""
        source = _template(tmp_path / "build" / "env", {"a.py": "a"}, name="t")
        await TemplateStep([TemplateDirSource(path=str(source))]).apply(env, _build(env))
        assert await _listing(env) == ["a.py"]


class TestStarterFiles:
    async def test_inline_files_are_written(self, env: Environment) -> None:
        source = StarterFilesSource(
            files=[StarterFile(path="src/main.py", content="print('hello')"), StarterFile(path="t.txt", content="t")]
        )
        await TemplateStep([source]).apply(env, _build(env))
        assert sorted(await _listing(env)) == ["src/main.py", "t.txt"]
        assert await _read(env, "src/main.py") == "print('hello')"

    @pytest.mark.parametrize(
        "path",
        ["../evil.txt", "../../../../../../etc/passwd"],
        ids=["one-level", "nested"],
    )
    async def test_a_traversal_is_refused_before_anything_is_written(
        self, env: Environment, path: str, tmp_path: Path
    ) -> None:
        """A starter file whose path climbs out of the workspace is a task error."""
        source = StarterFilesSource(files=[StarterFile(path=path, content="malicious")])
        with pytest.raises(BuildError, match="escapes the workspace") as raised:
            await TemplateStep([source]).apply(env, _build(env))
        assert raised.value.boundary is FailureBoundary.TASK
        assert not await asyncio.to_thread((tmp_path / "evil.txt").exists)
        assert await _listing(env) == []

    async def test_an_absolute_path_is_refused(self, env: Environment) -> None:
        """An absolute starter-file path is refused.

        A *read* treats an absolute path as workspace-relative, because reading outside is
        impossible anyway. A *write* refuses: landing the file at ``<workspace>/etc/passwd``
        would do something other than what the author asked for, without saying so.
        """
        source = StarterFilesSource(files=[StarterFile(path="/etc/passwd", content="harmless")])
        with pytest.raises(BuildError, match="escapes the workspace") as raised:
            await TemplateStep([source]).apply(env, _build(env))
        assert raised.value.boundary is FailureBoundary.TASK
        assert await _listing(env) == []
        assert await asyncio.to_thread(_host_text, Path("/etc/passwd")) != "harmless"


class TestMultiSourceTemplates:
    async def test_a_later_source_overwrites_an_earlier_one(self, env: Environment, tmp_path: Path) -> None:
        first = _template(tmp_path, {"shared.txt": "first", "only_first.txt": "1"}, name="a")
        second = _template(tmp_path, {"shared.txt": "second"}, name="b")
        step = TemplateStep([TemplateDirSource(path=str(first)), TemplateDirSource(path=str(second))])
        await step.apply(env, _build(env))
        assert await _read(env, "shared.txt") == "second"
        assert await _read(env, "only_first.txt") == "1"

    async def test_a_starter_file_that_names_the_root_is_refused(self, env: Environment) -> None:
        starter = StarterFilesSource(files=[StarterFile(path=".", content="x")])
        with pytest.raises(BuildError, match="names no file") as raised:
            await TemplateStep([starter]).apply(env, _build(env))
        assert raised.value.boundary is FailureBoundary.TASK

    async def test_starter_files_overwrite_a_template_file(self, env: Environment, tmp_path: Path) -> None:
        template = _template(tmp_path, {"config.json": "{}"})
        starter = StarterFilesSource(files=[StarterFile(path="config.json", content='{"from": "starter"}')])
        await TemplateStep([TemplateDirSource(path=str(template)), starter]).apply(env, _build(env))
        assert await _read(env, "config.json") == '{"from": "starter"}'

    async def test_sources_at_different_mount_points_coexist(self, env: Environment, tmp_path: Path) -> None:
        first = _template(tmp_path, {"x.txt": "x"}, name="a")
        second = _template(tmp_path, {"y.txt": "y"}, name="b")
        step = TemplateStep(
            [
                TemplateDirSource(path=str(first), mount_point="one"),
                TemplateDirSource(path=str(second), mount_point="two"),
            ]
        )
        await step.apply(env, _build(env))
        assert sorted(await _listing(env)) == ["one/x.txt", "two/y.txt"]


class TestMultiSourcePathResolution:
    async def test_a_mount_point_that_escapes_is_refused(self, env: Environment, tmp_path: Path) -> None:
        """The model refuses ``..`` at plan time; the step refuses it again at build time.

        `model_construct` is how the second guard is reachable at all — which is the point: a
        source built in code rather than parsed from YAML still cannot write outside the tree.
        """
        source = _template(tmp_path, {"a.txt": "a"})
        unvalidated = TemplateDirSource.model_construct(
            type="template_dir", path=str(source), mount_point="../outside", include_patterns=[]
        )
        with pytest.raises(BuildError, match="escapes the workspace") as raised:
            await TemplateStep([unvalidated]).apply(env, _build(env))
        assert raised.value.boundary is FailureBoundary.TASK
        assert not await asyncio.to_thread((tmp_path.parent / "outside").exists)

    async def test_a_nested_mount_point_creates_its_parents(self, env: Environment, tmp_path: Path) -> None:
        source = _template(tmp_path, {"a.txt": "a"})
        step = TemplateStep([TemplateDirSource(path=str(source), mount_point="deep/er/still")])
        await step.apply(env, _build(env))
        assert await _listing(env) == ["deep/er/still/a.txt"]


class TestSymlinkPreservation:
    """A template symlink is copied as a link, and each source replaces what an earlier one left."""

    async def test_a_symlink_is_copied_as_a_link(self, env: Environment, tmp_path: Path) -> None:
        source = _template(tmp_path, {"real.txt": "content"})
        (source / "alias.txt").symlink_to("real.txt")
        await TemplateStep([TemplateDirSource(path=str(source))]).apply(env, _build(env))
        assert await env.realpath(f"{env.workspace_root}/alias.txt") == await env.realpath(
            f"{env.workspace_root}/real.txt"
        )

    async def test_a_dangling_symlink_survives_the_copy(self, env: Environment, tmp_path: Path) -> None:
        source = _template(tmp_path, {"real.txt": "c"})
        (source / "dangling.txt").symlink_to("nowhere.txt")
        await TemplateStep([TemplateDirSource(path=str(source))]).apply(env, _build(env))
        assert "dangling.txt" in await _listing(env)

    async def test_a_symlink_to_a_directory_is_a_link_not_a_copy(self, env: Environment, tmp_path: Path) -> None:
        source = _template(tmp_path, {"real/inner.txt": "i"})
        (source / "alias").symlink_to("real", target_is_directory=True)
        await TemplateStep([TemplateDirSource(path=str(source))]).apply(env, _build(env))
        listing = await _listing(env)
        assert "real/inner.txt" in listing
        assert "alias" in listing
        assert "alias/inner.txt" not in listing

    async def test_a_link_replaces_a_file_a_previous_source_left(self, env: Environment, tmp_path: Path) -> None:
        first = _template(tmp_path, {"target": "plain file"}, name="a")
        second = _template(tmp_path, {"real": "real content"}, name="b")
        (second / "target").symlink_to("real")
        step = TemplateStep([TemplateDirSource(path=str(first)), TemplateDirSource(path=str(second))])
        await step.apply(env, _build(env))
        assert await _read(env, "target") == "real content"

    async def test_a_link_replaces_a_directory_a_previous_source_left(self, env: Environment, tmp_path: Path) -> None:
        first = _template(tmp_path, {"target/inside.txt": "i"}, name="a")
        second = _template(tmp_path, {"real": "real content"}, name="b")
        (second / "target").symlink_to("real")
        step = TemplateStep([TemplateDirSource(path=str(first)), TemplateDirSource(path=str(second))])
        await step.apply(env, _build(env))
        assert await _read(env, "target") == "real content"
        assert "target/inside.txt" not in await _listing(env)

    async def test_a_file_replaces_a_directory_a_previous_source_left(self, env: Environment, tmp_path: Path) -> None:
        first = _template(tmp_path, {"target/inside.txt": "i"}, name="a")
        second = _template(tmp_path, {"target": "a file now"}, name="b")
        step = TemplateStep([TemplateDirSource(path=str(first)), TemplateDirSource(path=str(second))])
        await step.apply(env, _build(env))
        assert await _read(env, "target") == "a file now"
        assert "target/inside.txt" not in await _listing(env)

    async def test_a_starter_file_replaces_a_directory_a_template_left(self, env: Environment, tmp_path: Path) -> None:
        first = _template(tmp_path, {"target/inside.txt": "i"}, name="a")
        starter = StarterFilesSource(files=[StarterFile(path="target", content="a starter file")])
        await TemplateStep([TemplateDirSource(path=str(first)), starter]).apply(env, _build(env))
        assert await _read(env, "target") == "a starter file"

    async def test_a_directory_replaces_a_file_a_previous_source_left(self, env: Environment, tmp_path: Path) -> None:
        first = _template(tmp_path, {"target": "a file"}, name="a")
        second = _template(tmp_path, {"target/inside.txt": "i"}, name="b")
        step = TemplateStep([TemplateDirSource(path=str(first)), TemplateDirSource(path=str(second))])
        await step.apply(env, _build(env))
        assert await _read(env, "target/inside.txt") == "i"

    async def test_a_mount_point_under_a_link_out_is_refused_before_anything_is_made(
        self, env: Environment, tmp_path: Path
    ) -> None:
        outside = tmp_path / "outside"
        outside.mkdir()
        first = _template(tmp_path, {"keep": "k"}, name="a")
        (first / "x").symlink_to(outside)
        second = _template(tmp_path, {"f": "f"}, name="b")
        step = TemplateStep(
            [TemplateDirSource(path=str(first)), TemplateDirSource(path=str(second), mount_point="x/new")]
        )
        with pytest.raises(BuildError, match="through a link out of the workspace"):
            await step.apply(env, _build(env))
        assert not (outside / "new").exists()

    async def test_a_link_replaces_another_link(self, env: Environment, tmp_path: Path) -> None:
        first = _template(tmp_path, {"one": "one"}, name="a")
        (first / "target").symlink_to("one")
        second = _template(tmp_path, {"two": "two"}, name="b")
        (second / "target").symlink_to("two")
        step = TemplateStep([TemplateDirSource(path=str(first)), TemplateDirSource(path=str(second))])
        await step.apply(env, _build(env))
        assert await _read(env, "target") == "two"

    async def test_a_file_never_writes_through_a_link_a_previous_source_left(
        self, env: Environment, tmp_path: Path
    ) -> None:
        outside = tmp_path / "host.txt"
        outside.write_text("host", encoding="utf-8")
        first = _template(tmp_path, {}, name="a")
        (first / "target").symlink_to(outside)
        second = _template(tmp_path, {"target": "template"}, name="b")
        step = TemplateStep([TemplateDirSource(path=str(first)), TemplateDirSource(path=str(second))])
        await step.apply(env, _build(env))
        assert outside.read_text(encoding="utf-8") == "host"
        assert await _read(env, "target") == "template"

    async def test_a_starter_file_never_writes_through_a_link(self, env: Environment, tmp_path: Path) -> None:
        outside = tmp_path / "host.txt"
        outside.write_text("host", encoding="utf-8")
        first = _template(tmp_path, {}, name="a")
        (first / "target").symlink_to(outside)
        step = TemplateStep(
            [
                TemplateDirSource(path=str(first)),
                StarterFilesSource(files=[StarterFile(path="target", content="starter")]),
            ]
        )
        await step.apply(env, _build(env))
        assert outside.read_text(encoding="utf-8") == "host"
        assert await _read(env, "target") == "starter"

    async def test_a_write_under_a_linked_directory_is_refused(self, env: Environment, tmp_path: Path) -> None:
        outside = tmp_path / "host"
        outside.mkdir()
        first = _template(tmp_path, {}, name="a")
        (first / "config").symlink_to(outside, target_is_directory=True)
        step = TemplateStep(
            [
                TemplateDirSource(path=str(first)),
                StarterFilesSource(files=[StarterFile(path="config/keys", content="planted")]),
            ]
        )
        with pytest.raises(BuildError, match="through a link") as raised:
            await step.apply(env, _build(env))
        assert raised.value.boundary is FailureBoundary.TASK
        assert list(outside.iterdir()) == []


NO_EXECUTE_BIT = pytest.mark.skipif(
    os.name == "nt", reason="Windows has no execute bit, so the step sends no chmod (ADR 0010#windows-mock-dirs-no-bit)"
)


class TestMockPathDirs:
    async def test_no_entries_prepends_nothing(self, env: Environment) -> None:
        build = _build(env)
        await MockPathStep(()).apply(env, build)
        assert build.path_prepend == []

    async def test_a_missing_directory_is_skipped(self, env: Environment) -> None:
        build = _build(env)
        await MockPathStep(["mocks"]).apply(env, build)
        assert build.path_prepend == []

    @NO_EXECUTE_BIT
    async def test_the_execute_bit_is_applied_to_plain_files(self, env: Environment) -> None:
        mocks = f"{env.workspace_root}/mocks"
        await env.exec(f"mkdir -p {mocks} && printf '#!/bin/sh\\necho m\\n' > {mocks}/tool && chmod -x {mocks}/tool")
        build = _build(env)
        await MockPathStep(["mocks"]).apply(env, build)
        assert (await env.exec(["test", "-x", f"{env.workspace_root}/mocks/tool"])).exit_code == 0

    async def test_a_traversal_entry_is_refused(self, env: Environment) -> None:
        with pytest.raises(BuildError, match="escapes the workspace") as raised:
            await MockPathStep(["../mocks"]).apply(env, _build(env))
        assert raised.value.boundary is FailureBoundary.TASK

    @NO_EXECUTE_BIT
    async def test_a_dotfile_and_a_links_target_in_the_directory_get_the_execute_bit(self, env: Environment) -> None:
        """A link is never chmodded, but one to a file in the directory runs through its target."""
        mocks = f"{env.workspace_root}/mocks"
        await env.exec(
            f"mkdir -p {mocks}/sub && printf 'x' > {mocks}/real && printf 'x' > {mocks}/.hidden "
            f"&& ln -s real {mocks}/alias && chmod -x {mocks}/real {mocks}/.hidden"
        )
        build = _build(env)
        await MockPathStep(["mocks"]).apply(env, build)
        for name in ("real", ".hidden", "alias"):
            assert (await env.exec(["test", "-x", f"{mocks}/{name}"])).exit_code == 0, name

    async def test_the_prepend_order_matches_the_configured_order(self, env: Environment) -> None:
        await run_python(env, "import os; os.makedirs('one'); os.makedirs('two')")
        build = _build(env)
        await MockPathStep(["two", "one"]).apply(env, build)
        assert build.path_prepend == [f"{env.workspace_root}/two", f"{env.workspace_root}/one"]

    async def test_a_mock_resolves_ahead_of_the_host_path(self, env: Environment) -> None:
        await shim(env, f"{env.workspace_root}/mocks/echo", "mocked")
        build = _build(env)
        await MockPathStep(["mocks"]).apply(env, build)
        result = await env.exec(["echo", "real"], path_prepend=build.path_prepend)
        assert result.stdout.strip() == "mocked"


class TestPythonEnv:
    async def test_no_python_block_creates_no_venv(self, env: Environment) -> None:
        build = _build(env)
        await PythonEnvStep(None).apply(env, build)
        assert build.venv_bin is None
        assert not await env.exists(f"{env.workspace_root}/.venv")

    async def test_a_venv_is_created_and_recorded(self, env: Environment) -> None:
        build = _build(env)
        await PythonEnvStep(PythonEnvConfig()).apply(env, build)
        assert build.venv_bin is not None
        assert await env.exists(f"{build.venv_bin}/python") or await env.exists(f"{build.venv_bin}/python.exe")

    async def test_the_venv_can_import_the_system_site_packages(self, env: Environment) -> None:
        """``--system-site-packages`` is load-bearing: an isolated venv shadows the interpreter."""
        build = _build(env)
        await PythonEnvStep(PythonEnvConfig()).apply(env, build)
        assert build.venv_bin is not None
        probe = await env.exec([f"{build.venv_bin}/python", "-c", "import json, sys; print(sys.prefix)"])
        assert probe.exit_code == 0

    async def test_an_empty_package_list_installs_nothing(self, env: Environment) -> None:
        build = _build(env)
        await PythonEnvStep(PythonEnvConfig(env_packages=[])).apply(env, build)
        assert build.venv_bin is not None

    @pytest.mark.skipif(
        os.name == "nt", reason="Windows cannot hide the host's uv: CreateProcess also searches the parent's PATH"
    )
    async def test_without_uv_the_python3_venv_fallback_builds(
        self, driver: str, spec: Callable[..., EnvSpec], tmp_path: Path
    ) -> None:
        """The hermetic PATH links the host's `uv`; this case proves the fallback still builds."""
        if driver != "local":
            pytest.skip("a container runs the image's own tools, not the host's PATH")
        env = build_environment(driver, spec(environ={"PATH": hermetic_path(uv=False), "HOME": str(tmp_path)}))
        await env.start()
        try:
            build = _build(env)
            await PythonEnvStep(PythonEnvConfig(env_packages=[])).apply(env, build)
            assert build.venv_bin is not None
            pip = await env.exec(["sh", "-c", f"ls -d {env.workspace_root}/.venv/lib/python3*/site-packages/pip"])
            assert pip.exit_code == 0, "the python3 -m venv fallback seeds pip; uv does not"
        finally:
            await env.stop()

    async def test_a_python_env_is_a_small_uv_venv(
        self, driver: str, spec: Callable[..., EnvSpec], tmp_path: Path
    ) -> None:
        """A `uv venv` holds no pip; the `python3 -m venv` fallback is a pip-seeded tree, 24 MB
        under docker.

        The local driver runs the host's `uv`, so its PATH names it, and on a host without one the case
        skips on both drivers. A docker container does not take the host's PATH: it runs the image's `uv`.
        """
        host_uv = shutil.which("uv")
        if host_uv is None:
            pytest.skip("uv is not on this host: the case skips on both drivers")
        environ = {"PATH": f"{Path(host_uv).parent}:/usr/bin:/bin", "HOME": str(tmp_path)}
        env = build_environment(driver, spec(environ=environ))
        await env.start()
        try:
            await PythonEnvStep(PythonEnvConfig(env_packages=[])).apply(env, _build(env))
            venv = f"{env.workspace_root}/.venv"
            size = await env.exec(["du", "-sk", venv])
            assert size.exit_code == 0, size.stderr
            assert int(size.stdout.split()[0]) <= 2048
            assert (await env.exec(["sh", "-c", f"ls -d {venv}/lib/python3*/site-packages/pip"])).exit_code != 0
            if driver in DOCKER_USERS:
                version = (await env.exec([f"{venv}/bin/python", "--version"])).stdout.strip()
                assert version == f"Python {dockerfile_arg(FRAMEWORK.read_text(encoding='utf-8'), 'PYTHON_VERSION')}"
        finally:
            await env.stop()

    async def test_a_package_is_installed_into_the_venv(self, env: Environment) -> None:
        if shutil.which("uv") is None:
            pytest.skip("uv is not on this host; the stdlib fallback is covered by the venv cases")
        build = _build(env)
        await PythonEnvStep(PythonEnvConfig(env_packages=["six"])).apply(env, build)
        assert build.venv_bin is not None
        probe = await env.exec([f"{build.venv_bin}/python", "-c", "import six; print(six.__version__)"])
        assert probe.exit_code == 0, probe.stderr


class TestNodeEnv:
    async def test_no_node_block_installs_nothing(self, env: Environment) -> None:
        build = _build(env)
        await NodeEnvStep(None).apply(env, build)
        assert build.installed_tools == {}
        assert not await env.exists(f"{env.workspace_root}/node_modules")

    async def test_an_empty_package_list_installs_nothing(self, env: Environment) -> None:
        build = _build(env)
        await NodeEnvStep(NodeEnvConfig(env_packages=[])).apply(env, build)
        assert build.installed_tools == {}
        assert not await env.exists(f"{env.workspace_root}/node_modules")

    @pytest.mark.parametrize(
        ("requested", "name"),
        [
            ("@scope/pkg@1.2.3", "@scope/pkg"),
            ("@scope/pkg", "@scope/pkg"),
            ("left-pad@1.3.0", "left-pad"),
            ("left-pad", "left-pad"),
        ],
        ids=["scoped-with-version", "scoped-without-version", "unscoped-with-version", "unscoped-without-version"],
    )
    async def test_a_version_is_read_back_under_the_requested_name(
        self, env: Environment, requested: str, name: str
    ) -> None:
        """The package manifest is the source of a Node tool's version."""
        from coder_eval.env.steps import _node_versions

        await plant(env, {f"node_modules/{name}/package.json": '{"version": "9.9.9"}'})
        assert await _node_versions(env, env.workspace_root, [requested]) == {name: "9.9.9"}

    async def test_a_missing_manifest_is_skipped(self, env: Environment) -> None:
        from coder_eval.env.steps import _node_versions

        assert await _node_versions(env, env.workspace_root, ["absent"]) == {}

    async def test_multiple_packages_are_all_reported(self, env: Environment) -> None:
        from coder_eval.env.steps import _node_versions

        manifests = {
            f"node_modules/{name}/package.json": f'{{"version": "{version}"}}'
            for name, version in (("a", "1.0.0"), ("b", "2.0.0"))
        }
        await plant(env, manifests)
        assert await _node_versions(env, env.workspace_root, ["a", "b"]) == {"a": "1.0.0", "b": "2.0.0"}

    async def test_an_unreadable_manifest_is_skipped_rather_than_failing_the_build(self, env: Environment) -> None:
        from coder_eval.env.steps import _node_versions

        await plant(env, {"node_modules/broken/package.json": "not json"})
        assert await _node_versions(env, env.workspace_root, ["broken"]) == {}


def _host_text(path: Path) -> str | None:
    """The file's text, or ``None`` where the host has no such file (``/etc/passwd`` on Windows)."""
    return path.read_text(encoding="utf-8") if path.exists() else None


GIT = shutil.which("git") or "git"


def _head(repo: Path) -> str:
    done = subprocess.run(
        [GIT, "rev-parse", "HEAD"],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
        stdin=subprocess.DEVNULL,
        timeout=30,
    )
    return done.stdout.strip()


def _commit(repo: Path, message: str) -> None:
    identity = ["-c", "user.email=t@t", "-c", "user.name=t"]
    for argv in ([GIT, *identity, "add", "-A"], [GIT, *identity, "commit", "-q", "-m", message]):
        subprocess.run(argv, cwd=repo, check=True, capture_output=True, stdin=subprocess.DEVNULL, timeout=30)
