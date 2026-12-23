"""The agent's HOME: what the docker copy carries, and the host HOME a local run keeps as it is.

`TestTheLoginFiles` holds the docker HOME to the files a contract lists (ADR 0011); the Claude
list itself is the Claude harness's own test.

`TestTheLoginShellHome` holds the login-shell HOME of a local run; the codex plugin's launch
tests hold two more cases. The profiles are written on every POSIX host and on no Windows host.
The dir is written once per build under the scratch directory, which `env.stop` removes.
"""

from __future__ import annotations

import asyncio
import os
import shlex
import shutil
import subprocess
from collections.abc import AsyncIterator, Callable, Iterator, Sequence
from pathlib import Path, PurePosixPath
from typing import cast

import pytest

from coder_eval.env import host as env_host
from coder_eval.env.build import WorkspaceBuild
from coder_eval.env.home import (
    LOGIN_PROFILES,
    LOGIN_SHELL_SUBDIR,
    ZSH_LOGIN_PROFILES,
    HomeStep,
    _materialise,
    _write_login_shell_home,
    login_profile_content,
)
from coder_eval.env.local import LocalEnvironment
from coder_eval.env.protocol import EnvCapabilities, Environment, EnvSpec
from coder_eval.env.workspace import build_steps, build_workspace
from coder_eval.harness.launch import home_copies
from coder_eval.harness.registry import registry
from coder_eval.schema.inputs.container_paths import CONTAINER_HOME
from coder_eval.schema.inputs.enums import PreservationMode
from coder_eval.schema.inputs.routing import DirectRoute
from coder_eval.schema.inputs.sandbox import SandboxConfig
from coder_eval.schema.inputs.task import TaskDefinition
from coder_eval.schema.records.plan import StagedPlugins, TaskPlan
from tests.factories import task_plan
from tests.hermetic import hermetic_path


BASE_PATH = "/usr/bin:/bin"
"""What the probe shell starts with, so the assertion names the whole result."""
POSIX_SHELL = "/bin/sh"
"""Absolute, so the probe does not resolve through the PATH it is probing."""
POSIX_SHELL_ONLY = pytest.mark.skipif(
    os.name == "nt", reason="the probe sources the profile with /bin/sh, which Windows lacks"
)
LOGIN = (".claude/.credentials.json", ".claude/settings.json")
"""A two-file list in the shape a contract gives, over the tree `_claude` writes."""


def _claude(home: Path) -> Path:
    root = home / ".claude"
    (root / "projects" / "deep").mkdir(parents=True)
    (root / "projects" / "deep" / "churn.json").write_text("{}", encoding="utf-8")
    (root / "statsig").mkdir()
    (root / "statsig" / "x").write_text("x", encoding="utf-8")
    (root / "plugins").mkdir()
    (root / "plugins" / "marketplace.json").write_text("{}", encoding="utf-8")
    (root / "settings.json").write_text('{"k": 1}', encoding="utf-8")
    (root / ".credentials.json").write_text('{"token": "t"}', encoding="utf-8")
    (root / "history.jsonl").write_text("{}\n", encoding="utf-8")
    (root / "session.lock").write_text("", encoding="utf-8")
    return root


def _files(staged: Path) -> set[str]:
    """Every file and directory under ``staged``, relative, links not followed."""
    return {path.relative_to(staged).as_posix() for path in staged.rglob("*")}


Materialise = Callable[[Path, Sequence[str], Sequence[str]], Path]


@pytest.fixture
def materialise() -> Iterator[Materialise]:
    """`_materialise`, with every tree it returns removed after the case, as `stage_tree` would."""
    made: list[Path] = []

    def build(host_home: Path, copies: Sequence[str], path_prepend: Sequence[str]) -> Path:
        made.append(Path(_materialise(host_home, copies, path_prepend)))
        return made[-1]

    yield build
    for staged in made:
        shutil.rmtree(staged, ignore_errors=True)


class TestTheMaterialisedTree:
    def test_an_absent_source_is_skipped_rather_than_refused(self, tmp_path: Path, materialise: Materialise) -> None:
        """A host that never ran the CLI is a normal state for a `type: none` task."""
        staged = materialise(tmp_path / "empty-home", LOGIN, [])
        assert list(staged.iterdir()) == []

    def test_the_profiles_export_the_prepend(self, tmp_path: Path, materialise: Materialise) -> None:
        _claude(tmp_path / "home")
        staged = materialise(tmp_path / "home", LOGIN, ["/opt/recorder", "/work/mocks"])
        for name in (".profile", ".bashrc"):
            exported = (staged / name).read_text(encoding="utf-8")
            assert exported == 'export PATH=/opt/recorder:/work/mocks:"$PATH"\n'

    @POSIX_SHELL_ONLY
    def test_a_prepend_holding_shell_metacharacters_is_quoted(self, tmp_path: Path, materialise: Materialise) -> None:
        """These are paths, not shell. A workspace path with a space or a `$` must survive.

        Unquoted, `/work/$(id)/mocks` would run `id` when the agent's shell sourced the profile,
        and `/tmp/my dir/mocks` would split into two PATH entries that name nothing.
        """
        _claude(tmp_path / "home")
        staged = materialise(tmp_path / "home", LOGIN, ["/opt/my dir/mocks", "/work/$(id)/m"])
        exported = (staged / ".profile").read_text(encoding="utf-8")
        assert exported == "export PATH='/opt/my dir/mocks:/work/$(id)/m':\"$PATH\"\n"
        done = subprocess.run(
            [POSIX_SHELL, "-c", f'. {shlex.quote(str(staged / ".profile"))}; printf %s "$PATH"'],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            env={"PATH": BASE_PATH},
            timeout=30,
            check=False,
        )
        assert done.stdout == f"/opt/my dir/mocks:/work/$(id)/m:{BASE_PATH}", done.stderr

    def test_the_login_shell_profiles_source_the_posix_one(self, tmp_path: Path, materialise: Materialise) -> None:
        """Codex issues every command through a LOGIN shell, which resets PATH before these run.

        `bash -l` reads `.bash_profile` and then STOPS looking, so `.profile` alone would never
        be read; zsh reads `.zprofile` after `/etc/zprofile`'s own path_helper (arch#codex).
        """
        _claude(tmp_path / "home")
        staged = materialise(tmp_path / "home", LOGIN, ["/opt/recorder"])
        for name in (".bash_profile", ".zprofile"):
            assert (staged / name).read_text(encoding="utf-8") == '. "$HOME/.profile"\n'

    @POSIX_SHELL_ONLY
    def test_a_login_shell_reaches_the_prepend_through_them(self, tmp_path: Path, materialise: Materialise) -> None:
        """The whole point: sourcing the login file alone must put the mocks in front."""
        _claude(tmp_path / "home")
        staged = materialise(tmp_path / "home", LOGIN, ["/opt/recorder"])
        done = subprocess.run(
            [POSIX_SHELL, "-c", f'. {shlex.quote(str(staged / ".bash_profile"))}; printf %s "$PATH"'],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            env={"PATH": BASE_PATH, "HOME": str(staged)},
            timeout=30,
            check=False,
        )
        assert done.stdout == f"/opt/recorder:{BASE_PATH}", done.stderr

    def test_no_profile_is_written_without_a_prepend(self, tmp_path: Path, materialise: Materialise) -> None:
        _claude(tmp_path / "home")
        staged = materialise(tmp_path / "home", LOGIN, [])
        for name in (".profile", ".bashrc", ".bash_profile", ".zprofile"):
            assert not (staged / name).exists()

    def test_two_home_files_land_side_by_side(self, tmp_path: Path, materialise: Materialise) -> None:
        home = tmp_path / "home"
        _claude(home)
        (home / ".uipath").mkdir()
        (home / ".uipath" / "config").write_text("c", encoding="utf-8")
        staged = materialise(home, [*LOGIN, ".uipath/config"], [])
        assert (staged / ".claude" / "settings.json").exists()
        assert (staged / ".uipath" / "config").exists()


class TestTheLoginFiles:
    """Under docker the HOME carries the listed files and nothing else of their directory."""

    def test_the_tree_holds_exactly_the_login_files(self, tmp_path: Path, materialise: Materialise) -> None:
        root = _claude(tmp_path / "home")
        (root / "skills" / "y").mkdir(parents=True)
        (root / "skills" / "y" / "SKILL.md").write_text("s", encoding="utf-8")
        (root / "CLAUDE.md").write_text("memory", encoding="utf-8")
        staged = materialise(tmp_path / "home", LOGIN, [])
        assert _files(staged) == {".claude", *LOGIN}
        assert (staged / ".claude" / ".credentials.json").read_text(encoding="utf-8") == '{"token": "t"}'

    def test_a_missing_login_file_is_skipped(self, tmp_path: Path, materialise: Materialise) -> None:
        """A macOS host keeps the Claude login in the keychain: `.credentials.json` is absent."""
        root = _claude(tmp_path / "home")
        (root / ".credentials.json").unlink()
        staged = materialise(tmp_path / "home", LOGIN, [])
        assert _files(staged) == {".claude", ".claude/settings.json"}

    def test_a_linked_login_file_is_copied_as_its_content(self, tmp_path: Path, materialise: Materialise) -> None:
        root = _claude(tmp_path / "home")
        (root / "settings.json").unlink()
        real = tmp_path / "dotfiles" / "settings.json"
        real.parent.mkdir()
        real.write_text('{"linked": true}', encoding="utf-8")
        (root / "settings.json").symlink_to(real)
        staged = materialise(tmp_path / "home", LOGIN, [])
        copied = staged / ".claude" / "settings.json"
        assert not copied.is_symlink()
        assert copied.read_text(encoding="utf-8") == '{"linked": true}'

    def test_a_login_file_that_is_a_directory_is_skipped(self, tmp_path: Path, materialise: Materialise) -> None:
        root = _claude(tmp_path / "home")
        (root / "settings.json").unlink()
        (root / "settings.json").mkdir()
        (root / "settings.json" / "inner").write_text("x", encoding="utf-8")
        staged = materialise(tmp_path / "home", LOGIN, [])
        assert _files(staged) == {".claude", ".claude/.credentials.json"}

    def test_a_file_that_vanishes_during_the_copy_is_skipped(
        self, tmp_path: Path, materialise: Materialise, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _claude(tmp_path / "home")
        real = shutil.copy2
        vanished: list[str] = []

        def vanishing(source: Path, target: Path) -> object:
            if not vanished:
                vanished.append(Path(source).name)
                raise FileNotFoundError(source)
            return real(source, target)

        monkeypatch.setattr(shutil, "copy2", vanishing)
        staged = materialise(tmp_path / "home", LOGIN, [])
        kept = {relative for relative in LOGIN if Path(relative).name not in vanished}
        assert _files(staged) == {".claude", *kept}


class TestTheContractList:
    """The steps copy the list the caller gives, which is the running harness's contract."""

    async def test_a_claude_container_gets_the_login_files(self, tmp_path: Path) -> None:
        uploaded = await _isolated_home(
            tmp_path, home_copies(registry()["claude-code"].contract, DirectRoute(), {}, no_mount=False)
        )
        assert {".claude/.credentials.json", ".claude/settings.json"} <= uploaded

    async def test_a_codex_container_gets_no_claude_files(self, tmp_path: Path) -> None:
        uploaded = await _isolated_home(tmp_path, registry()["codex"].contract.home_files)
        assert not {path for path in uploaded if path.startswith(".claude")}

    def test_only_claude_lists_a_file(self) -> None:
        listing = {
            kind for kind, harness in registry().items() if harness.contract.home_files or harness.contract.login_files
        }
        assert listing == {"claude-code"}

    def test_the_steps_copy_nothing_unless_given_a_list(self) -> None:
        steps = build_steps(_none_task_plan(), host_home=Path("/home/u"))
        assert next(step for step in steps if isinstance(step, HomeStep)).copies == ()

    def test_a_nested_listed_path_lands_at_its_own_path(self, tmp_path: Path, materialise: Materialise) -> None:
        home = tmp_path / "home"
        (home / ".config" / "tool").mkdir(parents=True)
        (home / ".config" / "tool" / "auth").write_text("a", encoding="utf-8")
        staged = materialise(home, [".config/tool/auth", ".absent/file"], [])
        assert _files(staged) == {".config", ".config/tool", ".config/tool/auth"}


class _IsolatedEnvironment:
    """An isolated environment that keeps each tree uploaded to its HOME, and runs nothing."""

    def __init__(self, root: Path) -> None:
        self._root = root
        self.uploads: dict[str, Path] = {}

    @property
    def capabilities(self) -> EnvCapabilities:
        return EnvCapabilities(isolation="container", user="1000")

    async def upload(self, local: Path, remote: str, *, mode: int | None = None) -> None:
        kept = self._root / f"upload-{len(self.uploads)}"
        await asyncio.to_thread(shutil.copytree, local, kept)
        self.uploads[remote] = kept


def _none_task_plan() -> TaskPlan:
    task = TaskDefinition.model_validate(
        {
            "task_id": "t",
            "description": "d",
            "agent": {"type": "none"},
            "success_criteria": [{"type": "file_exists", "path": "x", "description": "x"}],
        }
    )
    return task_plan(task=task, load_error=None)


async def _isolated_home(tmp_path: Path, home_files: tuple[str, ...]) -> set[str]:
    """Build the steps with ``home_files``, apply the HOME step isolated, and list what reached HOME."""
    host = tmp_path / "host-home"
    _claude(host)
    steps = build_steps(_none_task_plan(), host_home=host, home_files=home_files)
    home_step = next(step for step in steps if isinstance(step, HomeStep))
    env = _IsolatedEnvironment(tmp_path / "uploads")
    build = WorkspaceBuild(root=PurePosixPath("/work"), scratch=PurePosixPath("/scratch"), ignore=frozenset())
    await home_step.apply(cast(Environment, env), build)
    assert build.home == CONTAINER_HOME
    return _files(env.uploads[CONTAINER_HOME])


def _tree(root: Path) -> dict[str, tuple[bytes, int]]:
    """Every file and link under ``root``: its bytes (a link's target) and its mode, not followed."""
    found: dict[str, tuple[bytes, int]] = {}
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        for name in [*dirnames, *filenames]:
            path = Path(dirpath) / name
            mode = path.lstat().st_mode
            if path.is_symlink():
                found[str(path.relative_to(root))] = (str(path.readlink()).encode(), mode)
            elif path.is_file():
                found[str(path.relative_to(root))] = (path.read_bytes(), mode)
            else:
                found[str(path.relative_to(root))] = (b"", mode)
    return found


def _host_home(root: Path) -> Path:
    home = root / "host-home"
    (home / ".claude" / "projects").mkdir(parents=True)
    (home / ".claude" / "settings.json").write_text('{"k": 1}', encoding="utf-8")
    (home / ".claude" / "projects" / "x.jsonl").write_text("{}\n", encoding="utf-8")
    (home / "Library" / "Keychains").mkdir(parents=True)
    (home / "Library" / "Keychains" / "k").write_text("k", encoding="utf-8")
    (home / ".profile").write_text("export A=1\n", encoding="utf-8")
    (home / ".profile").chmod(0o640)
    return home


@pytest.fixture
async def local_env(tmp_path: Path) -> AsyncIterator[LocalEnvironment]:
    env = LocalEnvironment(
        EnvSpec(
            workspace=tmp_path / "work",
            preservation=PreservationMode.NONE,
            sandbox=SandboxConfig(),
            task_id="t",
            capture_ignore=frozenset(),
            environ={"PATH": BASE_PATH},
        )
    )
    await env.start()
    try:
        yield env
    finally:
        await env.stop()


def _build(env: LocalEnvironment, prepend: Sequence[str] = ()) -> WorkspaceBuild:
    return WorkspaceBuild(
        root=env.workspace_root, scratch=env.scratch_root, ignore=frozenset(), path_prepend=list(prepend)
    )


class TestTheLocalHome:
    """A local environment keeps the host HOME: no copy, no staging, no write."""

    async def test_the_home_is_the_host_home(self, tmp_path: Path, local_env: LocalEnvironment) -> None:
        host = _host_home(tmp_path)
        build = _build(local_env)
        await HomeStep(host).apply(local_env, build)
        assert build.home == str(host)

    async def test_the_host_home_is_unchanged(self, tmp_path: Path, local_env: LocalEnvironment) -> None:
        host = _host_home(tmp_path)
        before = _tree(host)
        await HomeStep(host).apply(local_env, _build(local_env, ["/opt/mocks"]))
        assert _tree(host) == before

    async def test_no_scratch_home_is_made(self, tmp_path: Path, local_env: LocalEnvironment) -> None:
        build = _build(local_env, ["/opt/mocks"])
        await HomeStep(_host_home(tmp_path)).apply(local_env, build)
        assert not await asyncio.to_thread(Path(f"{build.scratch}/home").exists)

    async def test_no_login_shell_dir_without_a_prepend(self, tmp_path: Path, local_env: LocalEnvironment) -> None:
        build = _build(local_env)
        await HomeStep(_host_home(tmp_path)).apply(local_env, build)
        assert build.login_shell_home is None
        assert not await asyncio.to_thread(Path(f"{build.scratch}/{LOGIN_SHELL_SUBDIR}").exists)

    async def test_a_windows_host_gets_no_login_shell_dir(
        self, tmp_path: Path, local_env: LocalEnvironment, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Codex shells through PowerShell or ``cmd`` there, which read no profile."""
        monkeypatch.setattr(env_host, "POSIX", False)
        home = _host_home(tmp_path)
        build = _build(local_env, ["/opt/mocks"])
        await HomeStep(home).apply(local_env, build)
        assert (build.home, build.login_shell_home) == (str(home), None)
        assert not await asyncio.to_thread(Path(f"{build.scratch}/{LOGIN_SHELL_SUBDIR}").exists)

    async def test_the_login_shell_dir_holds_the_five_profiles(
        self, tmp_path: Path, local_env: LocalEnvironment, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(env_host, "POSIX", True)
        build = _build(local_env, ["/opt/mocks"])
        await HomeStep(_host_home(tmp_path)).apply(local_env, build)
        assert build.login_shell_home is not None
        assert Path(build.login_shell_home) == Path(str(build.scratch), LOGIN_SHELL_SUBDIR)
        written = await asyncio.to_thread(
            lambda: sorted(path.name for path in Path(str(build.login_shell_home)).iterdir())
        )
        assert written == sorted(LOGIN_PROFILES)

    async def test_the_zsh_profiles_source_the_host_zdotdir_from_the_spec(self, tmp_path: Path) -> None:
        """Read from the frozen `EnvSpec.environ`, never from ``os.environ`` (R06)."""
        zdotdir = tmp_path / "host-zdot"
        env = LocalEnvironment(
            EnvSpec(
                workspace=tmp_path / "work",
                preservation=PreservationMode.NONE,
                sandbox=SandboxConfig(),
                task_id="t",
                capture_ignore=frozenset(),
                environ={"PATH": BASE_PATH, "ZDOTDIR": str(zdotdir)},
            )
        )
        await env.start()
        try:
            build = _build(env, ["/opt/mocks"])
            with pytest.MonkeyPatch.context() as posix_host:
                posix_host.setattr(env_host, "POSIX", True)
                await HomeStep(_host_home(tmp_path)).apply(env, build)
            assert build.login_shell_home is not None
            zshrc = (Path(build.login_shell_home) / ".zshrc").read_text(encoding="utf-8")
        finally:
            await env.stop()
        assert f". {shlex.quote(str(zdotdir))}/.zshrc" in zshrc


ZSH_NAMES = (".zshenv", ".zprofile", ".zshrc")
BASH = shutil.which("bash") if os.name == "posix" else None
ZSH = shutil.which("zsh") if os.name == "posix" else None


def _login_home(tmp_path: Path, prepend: Sequence[str], *, original_zdotdir: str | None = None) -> tuple[Path, Path]:
    """The generated dir and the original HOME it restores, both under ``tmp_path``."""
    original = tmp_path / "orig-home"
    generated = tmp_path / "login-shell"
    _write_login_shell_home(
        generated, prepend, original_home=str(original), original_zdotdir=original_zdotdir or str(original)
    )
    return generated, original


class TestTheLoginShellHome:
    """Codex runs every command in a login shell, which resets PATH; these profiles restore it."""

    def test_setup_writes_profiles_with_mock_prepend(self, tmp_path: Path) -> None:
        home, _ = _login_home(tmp_path, ["/sandbox/mocks", "/sandbox/bins"])
        for name in LOGIN_PROFILES:
            assert 'export PATH=/sandbox/mocks:/sandbox/bins:"$PATH"' in (home / name).read_text(encoding="utf-8")

    def test_bash_profile_sources_original_home_first_found_chain(self, tmp_path: Path) -> None:
        """`.bash_profile` mimics bash's chain; `.profile` sources only `.profile` (bashisms)."""
        home, orig = _login_home(tmp_path, ["/sandbox/mocks"])
        qorig = shlex.quote(str(orig))
        bash_profile = (home / ".bash_profile").read_text(encoding="utf-8")
        for name in (".bash_profile", ".bash_login", ".profile"):
            assert f". {qorig}/{name}" in bash_profile
        profile = (home / ".profile").read_text(encoding="utf-8")
        assert f". {qorig}/.profile" in profile
        assert f". {qorig}/.bash_profile" not in profile

    def test_zsh_profiles_source_exact_counterparts_and_pin_zdotdir(self, tmp_path: Path) -> None:
        """zsh reads every file, so each sources its own; `.zshenv` re-pins ZDOTDIR after it."""
        home, orig = _login_home(tmp_path, ["/sandbox/mocks"])
        qorig = shlex.quote(str(orig))
        assert set(ZSH_NAMES) == ZSH_LOGIN_PROFILES
        for name in ZSH_NAMES:
            content = (home / name).read_text(encoding="utf-8")
            assert f". {qorig}/{name}" in content
            for other in LOGIN_PROFILES:
                if other != name:
                    assert f". {qorig}/{other}" not in content
        zshenv = (home / ".zshenv").read_text(encoding="utf-8")
        pin = zshenv.index(f"export ZDOTDIR={shlex.quote(str(home))}")
        assert pin > zshenv.index(f". {qorig}/.zshenv")
        assert pin < zshenv.index("export PATH=")
        for name in (".zprofile", ".zshrc"):
            assert "export ZDOTDIR" not in (home / name).read_text(encoding="utf-8")

    def test_zsh_profiles_source_from_original_zdotdir_when_set(self, tmp_path: Path) -> None:
        zdot = tmp_path / "orig-zdot"
        home, _ = _login_home(tmp_path, ["/sandbox/mocks"], original_zdotdir=str(zdot))
        for name in ZSH_NAMES:
            assert f". {shlex.quote(str(zdot))}/{name}" in (home / name).read_text(encoding="utf-8")
        assert str(zdot) not in (home / ".bash_profile").read_text(encoding="utf-8")

    def test_mock_dirs_with_shell_metacharacters_are_quoted(self, tmp_path: Path) -> None:
        weird = "/sandbox/mo cks/$(evil)"
        home, _ = _login_home(tmp_path, [weird])
        assert f'export PATH={shlex.quote(weird)}:"$PATH"' in (home / ".bash_profile").read_text(encoding="utf-8")

    def test_a_host_home_with_a_space_or_a_dollar_is_quoted(self, tmp_path: Path) -> None:
        original = tmp_path / "my $home"
        home = tmp_path / "login-shell"
        _write_login_shell_home(home, ["/m"], original_home=str(original), original_zdotdir=str(original))
        assert f"export HOME={shlex.quote(str(original))}" in (home / ".profile").read_text(encoding="utf-8")

    def test_profile_restores_original_home_before_sourcing(self, tmp_path: Path) -> None:
        home, orig = _login_home(tmp_path, ["/sandbox/mocks"])
        for name in LOGIN_PROFILES:
            content = (home / name).read_text(encoding="utf-8")
            export_home = content.index(f"export HOME={shlex.quote(str(orig))}")
            assert export_home < content.index(". ")
            assert export_home < content.index("export PATH=")

    def test_profile_without_original_home_only_prepends(self) -> None:
        content = login_profile_content(
            ".bash_profile",
            original_home="",
            original_zdotdir="",
            generated_home="",
            export_line='export PATH=/m:"$PATH"',
        )
        assert "export HOME" not in content
        assert ". " not in content
        assert 'export PATH=/m:"$PATH"' in content

    def test_generated_profiles_are_lf_only(self, tmp_path: Path) -> None:
        home, _ = _login_home(tmp_path, ["/sandbox/mocks"])
        for name in LOGIN_PROFILES:
            assert b"\r" not in (home / name).read_bytes()

    async def test_no_login_home_without_mock_dirs(self, tmp_path: Path, local_env: LocalEnvironment) -> None:
        build = _build(local_env)
        await HomeStep(tmp_path / "host-home").apply(local_env, build)
        assert build.login_shell_home is None

    @pytest.mark.skipif(os.name != "posix" or BASH is None, reason="needs a POSIX bash")
    def test_login_shell_restores_mock_prepend_end_to_end(self, tmp_path: Path) -> None:
        """A real `bash -lc` over an original `.bash_profile` that resets PATH (the worst case)."""
        orig = tmp_path / "orig-home"
        orig.mkdir()
        (orig / ".bash_profile").write_text(
            'export PATH="/usr/local/bin:/usr/bin:/bin"\n[ -r "$HOME/.bashrc" ] && . "$HOME/.bashrc"\n',
            encoding="utf-8",
            newline="\n",
        )
        (orig / ".bashrc").write_text("export BASHRC_SOURCED=1\n", encoding="utf-8", newline="\n")
        (tmp_path / "mocks").mkdir()
        home, _ = _login_home(tmp_path, [str(tmp_path / "mocks")])
        result = subprocess.run(
            [str(BASH), "-lc", 'echo "$PATH|$HOME|${BASHRC_SOURCED:-0}"'],
            stdin=subprocess.DEVNULL,
            env={"HOME": str(home), "PATH": BASE_PATH},
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=True,
            timeout=30,
        )
        path_value, home_value, bashrc_sourced = result.stdout.strip().split("|")
        assert path_value.split(":")[0] == str(tmp_path / "mocks")
        assert home_value == str(orig)
        assert bashrc_sourced == "1"

    @pytest.mark.skipif(ZSH is None, reason="needs zsh")
    def test_zsh_login_shell_restores_mock_prepend_end_to_end(self, tmp_path: Path) -> None:
        """`zsh -lc`, `zsh -lic` (codex's shell snapshot) and a nested `zsh -lc` keep the mocks first."""
        orig = tmp_path / "orig-home"
        orig.mkdir()
        reset = 'export PATH="/usr/local/bin:/usr/bin:/bin"\n'
        (orig / ".zshenv").write_text(reset + "export ZSHENV_SOURCED=1\n", encoding="utf-8", newline="\n")
        (orig / ".zprofile").write_text(reset + "export ZPROFILE_SOURCED=1\n", encoding="utf-8", newline="\n")
        (orig / ".zshrc").write_text(reset + "export ZSHRC_SOURCED=1\n", encoding="utf-8", newline="\n")
        (tmp_path / "mocks").mkdir()
        home, _ = _login_home(tmp_path, [str(tmp_path / "mocks")])
        env = {"HOME": str(home), "ZDOTDIR": str(home), "PATH": BASE_PATH}
        probe = 'echo "$PATH|$HOME|${ZSHENV_SOURCED:-0}${ZPROFILE_SOURCED:-0}${ZSHRC_SOURCED:-0}"'
        for args, sourced in (([str(ZSH), "-lc", probe], "110"), ([str(ZSH), "-lic", probe], "111")):
            result = subprocess.run(
                args,
                stdin=subprocess.DEVNULL,
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=True,
                timeout=30,
            )
            path_value, home_value, markers = result.stdout.strip().split("|")
            assert path_value.split(":")[0] == str(tmp_path / "mocks"), args
            assert home_value == str(orig), args
            assert markers == sourced, args
        nested = subprocess.run(
            [str(ZSH), "-lc", f"zsh -lc '{probe}'"],
            stdin=subprocess.DEVNULL,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=True,
            timeout=30,
        )
        assert nested.stdout.strip().split("|")[0].split(":")[0] == str(tmp_path / "mocks")


class TestTheWholeLocalBuild:
    """The whole build and the environment's stop leave the host HOME and the skill sources as they
    were: every link the build makes (the wrapper, the login-shell dir) is removed, never followed."""

    async def test_build_and_stop_change_neither_the_host_home_nor_the_sources(self, tmp_path: Path) -> None:
        host = _host_home(tmp_path)
        bare = tmp_path / "bare-skills"
        (bare / "alpha").mkdir(parents=True)
        (bare / "alpha" / "SKILL.md").write_text("---\nname: alpha\ndescription: d\n---\n", encoding="utf-8")
        task = TaskDefinition.model_validate(
            {
                "task_id": "t",
                "description": "d",
                "agent": {"type": "none"},
                "sandbox": {
                    "mock_path_dirs": ["mocks"],
                    "template_sources": [
                        {"type": "starter_files", "files": [{"path": "mocks/m", "content": "#!/bin/sh\n"}]}
                    ],
                },
                "success_criteria": [{"type": "file_exists", "path": "x", "description": "x"}],
            }
        )
        entry = task_plan(task=task, load_error=None, staged_plugins=StagedPlugins(sources=[str(bare)]))
        before = (_tree(host), _tree(bare))
        env = LocalEnvironment(
            EnvSpec(
                workspace=tmp_path / "work",
                preservation=PreservationMode.NONE,
                sandbox=task.sandbox,
                task_id="t",
                capture_ignore=frozenset(),
                environ={"PATH": hermetic_path()},
            )
        )
        await env.start()
        try:
            build = await build_workspace(env, entry, host_home=host)
            assert build.home == str(host)
            assert (build.login_shell_home is not None) is env_host.POSIX
            assert build.plugin_dirs
            assert build.plugin_dirs[0] != str(bare)
        finally:
            await env.stop()
        assert (_tree(host), _tree(bare)) == before
